"""Decorator that masks identifiers in a data tool's output, for the in-app agent and MCP alike."""

from __future__ import annotations

import functools
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from server.auth.tenant_context import set_tenant_id
from server.db.session import get_async_session
from server.services.phi.activity import count_removed, record
from server.services.phi.fields import is_sensitive_path
from server.services.phi.lineage import Lineage, LineageError, mongo_lineage, sql_lineage
from server.services.phi.masker import Masker
from server.services.phi.policy import MaskingMode, MaskingPolicy, load_notebook_policy, load_policy
from server.services.phi.text import HIDDEN
from server.utils.custom_logger import get_logger, suppress_telemetry

logger = get_logger(__name__)

_DATA_KEYS = ("result", "data", "options")
_FILTER_KEYS = ("auto_filters_added", "filters", "filter")
_FILTER_VALUE_KEYS = {"options", "default", "default_value", "value", "values"}
_DIALECTS = {
    "pg": "postgres",
    "mysql": "mysql",
    "mssql": "tsql",
    "sqlite": "sqlite",
    "databricks": "databricks",
    "duckdb": "duckdb",
}


def _refused(reason: str) -> str:
    return json.dumps({"success": False, "error": f"Result withheld by Remove PII: {reason}"}, indent=2)


async def _load(ctx: Any, source_id: str | None) -> MaskingPolicy:
    async for session in get_async_session():
        try:
            set_tenant_id(ctx.context.get("tenant_id"))
            if source_id is None:
                return await load_notebook_policy(session, ctx.context.get("notebook_id"))
            return await load_policy(session, source_id)
        finally:
            await session.close()
    raise RuntimeError("no database session")


def _trace(arguments: dict[str, Any], db_type: str | None) -> Lineage:
    if "column_name" in arguments:
        column, table = str(arguments["column_name"]), str(arguments.get("table_name", ""))
        lineage = sql_lineage(f'SELECT 1 FROM "{table}"', "postgres") if table.isidentifier() else Lineage()
        lineage.all_values = is_sensitive_path(column, lineage.person_context)
        return lineage
    query = str(arguments.get("query", ""))
    if db_type == "mongo":
        from server.services.database_operations import MongoConnector

        parsed = MongoConnector({})._parse_query(query.strip())
        if not parsed or parsed.get("error"):
            raise LineageError("the query could not be parsed")
        return mongo_lineage(parsed)
    if db_type == "dynamodb":
        return Lineage()
    if db_type not in _DIALECTS:
        raise LineageError("this database type is not supported")
    return sql_lineage(query.replace("\\n", "\n").replace("\\t", "\t"), _DIALECTS[db_type])


def _without_filter_values(node: Any) -> Any:
    """Hide the values in saved filters. A filter does not record which source column they came from."""
    if isinstance(node, list):
        return [_without_filter_values(item) for item in node]
    if not isinstance(node, dict):
        return node
    result = {}
    for key, value in node.items():
        if key in _FILTER_VALUE_KEYS and value is not None:
            result[key] = f"[{len(value)} VALUES HIDDEN]" if isinstance(value, list) else HIDDEN
        else:
            result[key] = _without_filter_values(value)
    return result


async def mask_output(output: str, arguments: dict[str, Any], policy: MaskingPolicy) -> str:
    """Mask the JSON text returned by a data tool."""
    payload = json.loads(output)
    if not isinstance(payload, dict):
        raise ValueError("unexpected tool output")
    has_data = any(key in payload for key in (*_DATA_KEYS, "schema"))
    lineage = _trace(arguments, policy.db_type) if has_data else Lineage()
    query = " ".join(str(value) for name, value in arguments.items() if name != "ctx")
    masker = Masker(policy.mode is MaskingMode.STRICT, lineage, policy.keep_terms, query=query)
    for key in _DATA_KEYS:
        if key in payload:
            payload[key] = await masker.mask(payload[key])
    for key in _FILTER_KEYS:
        if key in payload:
            payload[key] = _without_filter_values(payload[key])
    if "schema" in payload:
        payload["schema"] = masker.mask_schema(payload["schema"])
    for key in ("error", "message", "filter_bootstrap_message"):
        if isinstance(payload.get(key), str):
            payload[key] = await masker.mask_message(payload[key])
    payload["phi_masking"] = policy.mode.value
    if masker.detector_failed:
        payload["phi_masking_note"] = "Free text is hidden because the local detector is unavailable."
    return json.dumps(payload, indent=2, default=str)


def phi_guard(source_arg: str | None) -> Callable[[Callable[..., Awaitable[str]]], Callable[..., Awaitable[str]]]:
    """Apply the datasource's redaction rules and masking mode. Any failure withholds the result.

    ``source_arg`` names the argument with the connection or dataset ID. Pass ``None`` for tools that work on the
    whole notebook; the strictest mode among its datasources applies.
    """

    def decorate(tool: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
        signature = inspect.signature(tool)

        @functools.wraps(tool)
        async def guarded(ctx: Any, *args: Any, **kwargs: Any) -> str:
            arguments = signature.bind(ctx, *args, **kwargs).arguments
            source_id = str(arguments[source_arg]) if source_arg else None
            try:
                if source_id is not None:
                    UUID(source_id)
            except ValueError:
                return _refused(f"{source_arg} is not a valid ID")
            try:
                policy = await _load(ctx, source_id)
            except Exception as error:
                logger.warning("PHI masking policy could not be read: %s", type(error).__name__)
                record(tool.__name__, source_id, "unknown", "withheld", reason="settings could not be read")
                return _refused("the masking settings could not be read")

            if policy.redaction_rules and source_id:
                ctx.context.setdefault("redaction_rules", {})[source_id] = policy.redaction_rules
            if policy.mode is MaskingMode.OFF:
                return await tool(ctx, *args, **kwargs)

            log = functools.partial(record, tool.__name__, source_id, policy.mode.value)
            with suppress_telemetry():
                output = await tool(ctx, *args, **kwargs)
                started = time.perf_counter()
                try:
                    masked = await mask_output(output, arguments, policy)
                    log("masked", removed=count_removed(masked), ms=round((time.perf_counter() - started) * 1000))
                    return masked
                except LineageError as error:
                    log("withheld", reason="the query could not be checked")
                    return _refused(str(error))
                except Exception as error:
                    logger.warning("PHI masking failed: %s", type(error).__name__)
                    log("withheld", reason=type(error).__name__)
                    return _refused("masking failed")

        return guarded

    return decorate
