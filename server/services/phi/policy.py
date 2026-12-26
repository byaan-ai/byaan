"""Per-datasource masking mode, stored as a tenant setting."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.models.connections import Connection
from server.models.datasets import Dataset
from server.repositories.settings import SettingRepository
from server.services.redaction_service import RedactionService

MAX_KEEP_TERMS = 200


class MaskingMode(StrEnum):
    OFF = "off"
    SMART = "smart"
    STRICT = "strict"


_STRICTNESS = [MaskingMode.OFF, MaskingMode.SMART, MaskingMode.STRICT]


@dataclass(frozen=True)
class MaskingPolicy:
    mode: MaskingMode = MaskingMode.OFF
    keep_terms: frozenset[str] = frozenset()
    db_type: str | None = None
    redaction_rules: dict[str, Any] = field(default_factory=dict)


def _setting_key(dataset_id: str | UUID) -> str:
    return f"phi_masking:{dataset_id}"


async def get_masking(session: AsyncSession, dataset_id: str | UUID) -> tuple[MaskingMode, list[str]]:
    """Read the mode for one datasource. A damaged value counts as strict."""
    setting = await SettingRepository(session).get_by_key(_setting_key(dataset_id))
    if setting is None:
        return MaskingMode.OFF, []
    try:
        stored = json.loads(setting.setting_value)
        return MaskingMode(stored["mode"]), [str(term) for term in stored.get("keep_terms", [])]
    except (ValueError, KeyError, TypeError, AttributeError):
        return MaskingMode.STRICT, []


async def set_masking(
    session: AsyncSession, dataset_id: str | UUID, mode: MaskingMode, keep_terms: list[str], user_id: UUID
) -> None:
    """Save the mode and record who changed it."""
    terms = sorted({term.strip().lower() for term in keep_terms if term.strip()})[:MAX_KEEP_TERMS]
    await SettingRepository(session).upsert_setting(
        _setting_key(dataset_id),
        json.dumps({"mode": mode.value, "keep_terms": terms}),
        description=f"PHI masking mode, last changed by {user_id}",
    )


async def load_notebook_policy(session: AsyncSession, notebook_id: str | UUID | None) -> MaskingPolicy:
    """The strictest mode among a notebook's datasources, or among all of them when no notebook is given."""
    if notebook_id:
        from server.services.dataset import DatasetService

        datasets = await DatasetService.get_datasets_by_notebook(session, str(notebook_id))
    else:
        datasets = list((await session.execute(select(Dataset))).scalars().all())
    mode, keep_terms = MaskingMode.OFF, set()
    for dataset in datasets:
        dataset_mode, terms = await get_masking(session, dataset.id)
        mode = max(mode, dataset_mode, key=_STRICTNESS.index)
        keep_terms.update(terms)
    return MaskingPolicy(mode=mode, keep_terms=frozenset(keep_terms))


def without_samples(schema: Any) -> Any:
    """Copy a cached schema without the rows and values sampled from the data."""
    if isinstance(schema, dict):
        return {key: without_samples(v) for key, v in schema.items() if key not in {"sample_data", "sample_values"}}
    return [without_samples(item) for item in schema] if isinstance(schema, list) else schema


async def schema_for_model(session: AsyncSession, dataset_id: str | UUID, schema: Any) -> Any:
    """Return a cached schema that is safe to show to a model. Samples stay only if masking is known to be off."""
    try:
        mode, _ = await get_masking(session, dataset_id)
    except Exception:
        mode = MaskingMode.STRICT
    return schema if mode is MaskingMode.OFF else without_samples(schema)


async def load_policy(session: AsyncSession, source_id: str) -> MaskingPolicy:
    """Load the policy for a connection ID or dataset ID. The strictest mode wins if datasets share a connection."""
    source = UUID(str(source_id))
    rows = await session.execute(select(Dataset).where(or_(Dataset.id == source, Dataset.connection_id == source)))
    datasets = list(rows.scalars().all())

    mode, keep_terms = MaskingMode.OFF, set()
    columns: dict[str, set[str]] = {}
    tables: set[str] = set()
    for dataset in datasets:
        dataset_mode, terms = await get_masking(session, dataset.id)
        mode = max(mode, dataset_mode, key=_STRICTNESS.index)
        keep_terms.update(terms)
        for table, names in (await RedactionService.get_redacted_columns(dataset.id, session)).items():
            columns.setdefault(table, set()).update(names)
        tables |= await RedactionService.get_redacted_tables(dataset.id, session)

    connection = await session.get(Connection, source)
    if connection is None and datasets and datasets[0].connection_id:
        connection = await session.get(Connection, datasets[0].connection_id)
    rules = {"columns": {t: sorted(c) for t, c in columns.items()}, "tables": sorted(tables)}
    return MaskingPolicy(
        mode=mode,
        keep_terms=frozenset(keep_terms),
        db_type=connection.type.lower() if connection else "duckdb",
        redaction_rules=rules if columns or tables else {},
    )
