"""What a model receives: a real SQLite database queried through Byaan's real MCP tools. All data is invented."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid

import pytest
from fastmcp import Client, FastMCP
from sqlalchemy.ext.asyncio import async_sessionmaker

from server.auth.tenant_context import set_tenant_id
from server.mcp import tool_wrappers
from server.mcp.tools import register_all_tools
from server.models.connections import Connection
from server.models.datasets import Dataset
from server.models.tenant import Tenant
from server.models.user import User
from server.repositories.settings import SettingRepository
from server.services.phi import detector, guard
from server.services.phi.detector import DetectorUnavailable
from server.services.phi.policy import MaskingMode, MaskingPolicy, get_masking, set_masking
from server.services.phi.text import HIDDEN, Span
from server.tools import sql as sql_tool

SECRETS = ("Zubeida", "Quillfeather", "1951-03-14", "3344", "Maple", "zq@example.com")


def assert_nothing_leaked(output: str) -> None:
    assert [secret for secret in SECRETS if secret.lower() in output.lower()] == []


@pytest.fixture
async def byaan(test_engine, tmp_path, monkeypatch):
    """An MCP client connected to Byaan, with one clinic database registered."""
    monkeypatch.setenv("BYAAN_REMOVE_PII_LOG", str(tmp_path / "default.log"))
    path = tmp_path / "clinic.db"
    database = sqlite3.connect(path)
    database.executescript(
        """
        CREATE TABLE patients (id INTEGER, first_name TEXT, last_name TEXT, dob TEXT, phone TEXT, email TEXT,
                               address TEXT, status TEXT, pain INTEGER, note TEXT);
        INSERT INTO patients VALUES (1, 'Zubeida', 'Quillfeather', '1951-03-14', '555-201-3344', 'zq@example.com',
            '42 Maple Street', 'active', 3,
            'Zubeida walked 20 min. McMurray test positive. Call 555-201-3344. Pain 3/10 after ice.');
        INSERT INTO patients VALUES (2, 'Zubeida', 'Quillfeather', '1951-03-14', '555-201-3344', 'zq@example.com',
            '42 Maple Street', 'paused', 6, 'No change since last visit.');
        """
    )
    database.commit()
    database.close()

    factory = async_sessionmaker(bind=test_engine, expire_on_commit=False)

    async def sessions():
        async with factory() as session:
            yield session

    async def find_names(texts):
        return [[Span(m.start(), m.end(), "NAME") for m in re.finditer("Zubeida|McMurray", t)] for t in texts]

    async def no_skills(*_):
        return {}

    async def no_enabled_skills(*_):
        return {}, []

    monkeypatch.setattr(guard, "get_async_session", sessions)
    monkeypatch.setattr(sql_tool, "get_async_session", sessions)
    monkeypatch.setattr(detector, "detect", find_names)
    monkeypatch.setattr(tool_wrappers, "_load_custom_skills_for_mcp", no_skills)
    monkeypatch.setattr(tool_wrappers, "_load_enabled_skills_for_mcp", no_enabled_skills)

    tenant_id, user_id = uuid.uuid4(), uuid.uuid4()
    connection_id, dataset_id = uuid.uuid4(), uuid.uuid4()
    set_tenant_id(tenant_id)
    async with factory() as session:
        session.add(User(id=user_id, email="t@example.com", hashed_password="x", is_active=True, is_verified=True))
        await session.flush()
        session.add(Tenant(id=tenant_id, name="t", slug="t", owner_id=user_id))
        await session.flush()
        connection = Connection(id=connection_id, tenant_id=tenant_id, type="sqlite", name="clinic")
        connection.connection_obj_encrypted = json.dumps({"database": str(path)})
        session.add(connection)
        await session.flush()
        session.add(
            Dataset(id=dataset_id, tenant_id=tenant_id, type="connection", name="clinic", connection_id=connection_id)
        )
        await session.commit()

    async def mcp_session():
        return {"tenant_id": tenant_id, "user_id": user_id, "notebook_id": None, "session_id": "test"}

    server = FastMCP("test")
    register_all_tools(server, mcp_session)

    class Harness:
        dataset = dataset_id
        sessions = factory

        async def mode(self, mode, keep_terms=()):
            async with factory() as session:
                await set_masking(session, dataset_id, mode, list(keep_terms), user_id)

        async def query(self, query):
            async with Client(server) as client:
                arguments = {"connection_id": str(connection_id), "query": query}
                result = await client.call_tool("execute_sql_query", arguments)
            return result.content[0].text

    yield Harness()
    set_tenant_id(None)


def rows(output: str) -> list[dict]:
    return json.JSONDecoder().raw_decode(output)[0]["result"]


async def test_off_by_default_returns_the_original_data(byaan):
    output = await byaan.query("SELECT * FROM patients")
    assert "phi_masking" not in output
    assert rows(output)[0]["first_name"] == "Zubeida"


async def test_smart_mode_removes_identifiers_and_keeps_the_clinical_content(byaan):
    await byaan.mode(MaskingMode.SMART)
    output = await byaan.query("SELECT * FROM patients")
    assert_nothing_leaked(output)
    first, second = rows(output)
    assert first["note"] == "[NAME] walked 20 min. McMurray test positive. Call [PHONE]. Pain 3/10 after ice."
    assert (first["id"], first["status"], first["pain"]) == (1, "active", 3)
    assert second["note"] == "No change since last visit."


@pytest.mark.parametrize("mode", [MaskingMode.SMART, MaskingMode.STRICT])
@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM patients",
        "SELECT first_name AS status FROM patients",
        "SELECT first_name || ' ' || last_name AS label FROM patients",
        "SELECT UPPER(last_name) AS a, substr(phone, 9) AS b FROM patients",
        "WITH a AS (SELECT dob AS d FROM patients) SELECT d AS created FROM a",
        "SELECT status FROM patients UNION ALL SELECT last_name FROM patients",
        "SELECT group_concat(first_name) AS names_list FROM patients",
        "SELECT json_object('a', first_name, 'b', address) AS blob FROM patients",
        "SELECT x.y FROM (SELECT email AS y FROM patients) x",
        "SELECT note AS status FROM patients",
        "SELECT * FROM (SELECT first_name AS type, last_name AS code FROM patients)",
        "SELECT json_group_object(first_name, id) AS totals FROM patients",
        "SELECT json_object('status', last_name) AS state FROM patients",
        "SELECT CASE WHEN pain > 0 THEN first_name END AS category FROM patients",
        "SELECT a.status, b.role FROM patients a JOIN (SELECT id, last_name AS role FROM patients) b ON a.id = b.id",
        "SELECT (SELECT max(email) FROM patients) AS version",
        "SELECT max(address) OVER () AS stage FROM patients",
    ],
)
async def test_no_query_shape_leaks_an_identifier(byaan, mode, query):
    # Prove that the query runs and would expose an identifier without masking.
    unmasked = await byaan.query(query)
    assert any(secret.lower() in unmasked.lower() for secret in SECRETS)

    await byaan.mode(mode)
    output = await byaan.query(query)
    assert len(rows(output)) == len(rows(unmasked))
    assert_nothing_leaked(output)


async def test_a_query_that_cannot_be_traced_is_withheld(byaan):
    await byaan.mode(MaskingMode.SMART)
    output = await byaan.query("SELECT lower(first_name) FROM patients")
    assert_nothing_leaked(output)
    assert "withheld" in output and "alias" in output


async def test_query_errors_are_still_useful(byaan):
    await byaan.mode(MaskingMode.SMART)
    assert "missing_column" in await byaan.query("SELECT missing_column AS m FROM patients")


async def test_filters_and_counts_still_work(byaan):
    await byaan.mode(MaskingMode.STRICT)
    output = await byaan.query(
        "SELECT status, COUNT(*) AS n, AVG(pain) AS pain FROM patients WHERE last_name LIKE 'Q%' GROUP BY status"
    )
    assert rows(output) == [{"status": "active", "n": 1, "pain": 3.0}, {"status": "paused", "n": 1, "pain": 6.0}]


async def test_text_is_hidden_if_the_detector_stops(byaan, monkeypatch):
    async def stopped(texts):
        raise DetectorUnavailable("stopped")

    monkeypatch.setattr(detector, "detect", stopped)
    await byaan.mode(MaskingMode.SMART)
    output = await byaan.query("SELECT * FROM patients")
    assert_nothing_leaked(output)
    assert rows(output)[0]["note"] == HIDDEN
    assert "detector is unavailable" in output


async def test_result_is_withheld_if_the_settings_cannot_be_read(byaan, monkeypatch):
    async def broken(*_):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(guard, "load_policy", broken)
    output = await byaan.query("SELECT * FROM patients")
    assert_nothing_leaked(output)
    assert "withheld" in output


async def test_a_damaged_setting_counts_as_strict(byaan):
    await byaan.mode(MaskingMode.OFF)
    async with byaan.sessions() as session:
        await SettingRepository(session).upsert_setting(f"phi_masking:{byaan.dataset}", "garbage")
        assert (await get_masking(session, byaan.dataset))[0] is MaskingMode.STRICT


async def test_the_change_applies_to_the_next_query(byaan):
    for mode, visible in [(MaskingMode.SMART, False), (MaskingMode.OFF, True), (MaskingMode.STRICT, False)]:
        await byaan.mode(mode)
        assert ("Quillfeather" in await byaan.query("SELECT last_name FROM patients")) is visible


async def test_manual_redaction_rules_apply_over_mcp(byaan):
    from server.repositories.datasource_annotations import DatasourceAnnotationRepository

    async with byaan.sessions() as session:
        await DatasourceAnnotationRepository(session).upsert(
            byaan.dataset, "patients", "column_redaction", "redacted", "status"
        )
    assert "Access denied" in await byaan.query("SELECT status FROM patients")
    assert rows(await byaan.query("SELECT * FROM patients"))[0]["status"] == "****"


async def test_no_mcp_tool_can_change_the_setting():
    server = FastMCP("test")
    register_all_tools(server, lambda: None)
    async with Client(server) as client:
        names = [tool.name for tool in await client.list_tools()]
    assert not [name for name in names if "phi" in name or "mask" in name or "setting" in name]


async def test_toggle_api(test_client, test_session):
    tenant_id = uuid.UUID(test_client.headers["x-tenant-id"])
    dataset = Dataset(tenant_id=tenant_id, type="file", name="visits", storage_path="x")
    test_session.add(dataset)
    await test_session.commit()
    url = f"/api/datasources/{dataset.id}/phi-masking"

    assert (await test_client.get(url)).json()["data"] == {"mode": "off", "keep_terms": []}
    saved = await test_client.put(url, json={"mode": "smart", "keep_terms": [" Ava ", "ava", ""]})
    assert saved.status_code == 200, saved.text
    assert (await test_client.get(url)).json()["data"] == {"mode": "smart", "keep_terms": ["ava"]}
    assert (await test_client.put(url, json={"mode": "none"})).status_code == 422
    assert (await test_client.get(f"/api/datasources/{uuid.uuid4()}/phi-masking")).status_code == 404


async def test_mongo_results_are_traced_and_masked(monkeypatch):
    async def find_nothing(texts):
        return [[] for _ in texts]

    monkeypatch.setattr(detector, "detect", find_nothing)
    policy = MaskingPolicy(mode=MaskingMode.SMART, db_type="mongo")
    query = 'db.patients.aggregate([{$project: {status: "$firstName", pain: 1, kin: 1}}])'
    output = json.dumps(
        {"success": True, "data": [{"status": "Zubeida", "pain": 3, "kin": [{"lastName": "Quillfeather"}]}]}
    )
    masked = await guard.mask_output(output, {"query": query}, policy)
    assert_nothing_leaked(masked)
    assert json.loads(masked)["data"] == [{"status": HIDDEN, "pain": 3, "kin": [{"lastName": HIDDEN}]}]


async def test_filter_options_for_an_identifier_column_are_hidden():
    policy = MaskingPolicy(mode=MaskingMode.STRICT, db_type="pg")
    output = json.dumps({"success": True, "options": ["Zubeida"]})
    arguments = {"table_name": "patients", "column_name": "first_name"}
    assert json.loads(await guard.mask_output(output, arguments, policy))["options"] == [HIDDEN]


async def test_schema_samples_are_removed_only_while_masking(byaan):
    from server.services.phi.policy import schema_for_model

    schema = {
        "schema": {"t": {"columns": [{"name": "first_name", "sample_values": ["Zubeida"]}]}},
        "sample_data": {"t": [{"first_name": "Zubeida"}]},
    }
    async with byaan.sessions() as session:
        assert await schema_for_model(session, byaan.dataset, schema) == schema
    await byaan.mode(MaskingMode.SMART)
    async with byaan.sessions() as session:
        safe = await schema_for_model(session, byaan.dataset, schema)
    assert safe == {"schema": {"t": {"columns": [{"name": "first_name"}]}}}


async def test_saved_query_output_is_masked():
    policy = MaskingPolicy(mode=MaskingMode.STRICT, db_type="pg")
    arguments = {"query": "SELECT status, last_name FROM patients", "name": "q"}
    saved = {
        "success": True,
        "schema": {"type": "object", "properties": {"status": {"type": "string"}}},
        "auto_filters_added": [
            {"id": "f1", "field_name": "status", "options": ["Quillfeather", 3344], "operator": "eq"}
        ],
    }
    masked = json.loads(await guard.mask_output(json.dumps(saved), arguments, policy))
    assert masked["schema"] == saved["schema"]
    assert masked["auto_filters_added"] == [
        {"id": "f1", "field_name": "status", "options": "[2 VALUES HIDDEN]", "operator": "eq"}
    ]
    failed = json.dumps({"success": False, "error": "Key (last_name)=(Quillfeather) already exists"})
    assert_nothing_leaked(await guard.mask_output(failed, arguments, policy))


def test_every_tool_that_returns_data_is_guarded():
    import inspect

    from server.tools import agentic, databricks, dataframe, dynamodb, filters, mongo, sql

    expected = {
        sql: ["execute_sql_query"],
        mongo: ["execute_mongo_query"],
        dataframe: ["execute_duckdb_query"],
        dynamodb: ["execute_dynamodb_query"],
        databricks: ["execute_databricks_query"],
        agentic: ["save_query"],
        filters: ["get_filter_options", "get_dashboard_filter_config", "update_dashboard_filter"],
    }
    for module, names in expected.items():
        source = inspect.getsource(module)
        for name in names:
            assert re.search(rf"@phi_guard\([^)]*\)\nasync def {name}\(", source), name


async def test_activity_log_has_counts_and_no_values(byaan, tmp_path, monkeypatch):
    log = tmp_path / "remove-pii.log"
    monkeypatch.setenv("BYAAN_REMOVE_PII_LOG", str(log))
    query = "SELECT first_name, last_name, pain FROM patients WHERE last_name = 'Quillfeather'"
    await byaan.query(query)
    assert not log.exists()
    await byaan.mode(MaskingMode.STRICT)
    await byaan.query(query)
    entry = json.loads(log.read_text())
    assert (entry["tool"], entry["mode"], entry["status"]) == ("execute_sql_query", "strict", "masked")
    assert entry["removed"]["HIDDEN"] >= 2
    assert_nothing_leaked(log.read_text())
    monkeypatch.setenv("BYAAN_REMOVE_PII_LOG", str(tmp_path))  # A folder cannot be written.
    assert '"phi_masking": "strict"' in await byaan.query(query)
