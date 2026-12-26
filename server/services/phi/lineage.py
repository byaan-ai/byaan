"""Find output columns that carry identifiers under another name.

``SELECT first_name AS x`` and ``{$project: {x: "$firstName"}}`` return an identifier in a field called ``x``.
Field-name rules alone would miss it, so the query is inspected and ``x`` is reported as derived. An output name is
never proof that its content is safe: ``SELECT nickname AS status`` does not make a nickname a status.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from server.services.phi.fields import (
    has_sensitive_pair,
    is_categorical_field,
    is_person_container,
    is_sensitive_path,
)


class LineageError(ValueError):
    """The query cannot be checked, so its result must not be returned."""


@dataclass
class Lineage:
    # Lowercase output names computed from an identifier. Their values are hidden completely.
    derived: set[str] = field(default_factory=set)
    # Lowercase output names that the query assigns, and whether every source is a categorical field.
    categorical: dict[str, bool] = field(default_factory=dict)
    all_values: bool = False
    person_context: bool = False

    def add_derived(self, name: str) -> None:
        self.derived.add(name.lower())

    def add_source(self, name: str, is_categorical: bool) -> None:
        name = name.lower()
        self.categorical[name] = is_categorical and self.categorical.get(name, True)

    def is_categorical(self, name: str) -> bool:
        assigned = self.categorical.get(name.lower())
        return is_categorical_field(name) if assigned is None else assigned


def _until_stable(lineage: Lineage, step: Callable[[], None]) -> None:
    """Repeat until renames of renames have been followed."""
    for _ in range(50):
        before = (len(lineage.derived), dict(lineage.categorical))
        step()
        if (len(lineage.derived), lineage.categorical) == before:
            return
    raise LineageError("the query renames columns too many times to check")


# --- MongoDB -----------------------------------------------------------------------------------------------------

_KEEPS_FIELD_NAMES = {"$push", "$addToSet", "$first", "$last", "$mergeObjects"}
_ONLY_COUNTS = {"$size", "$count"}
_HIDES_FIELD_NAMES = {"$objectToArray", "$arrayToObject", "$setField", "$function", "$accumulator"}
_WHOLE_DOCUMENT = {"$$ROOT", "$$CURRENT"}


def _mongo_path(value: str) -> str:
    path = value.lstrip("$")
    if value.startswith("$$") and path.split(".")[0] in {"ROOT", "CURRENT"}:
        path = path.partition(".")[2]
    return path


def _mongo_uses_identifier(node: Any, lineage: Lineage) -> bool:
    if isinstance(node, str):
        if not node.startswith("$"):
            return False
        path = _mongo_path(node)
        if not path:
            return True  # The whole document inside an expression loses its field names.
        parts = path.lower().split(".")
        return is_sensitive_path(path, lineage.person_context) or any(part in lineage.derived for part in parts)
    if isinstance(node, list):
        return any(_mongo_uses_identifier(item, lineage) for item in node)
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _HIDES_FIELD_NAMES:
                return True
            if key in _ONLY_COUNTS or key == "$literal":
                continue
            if key == "$getField":
                name = value.get("field") if isinstance(value, dict) else value
                if not isinstance(name, str) or is_sensitive_path(name, lineage.person_context):
                    return True
            if _mongo_uses_identifier(value, lineage):
                return True
    return False


def _mongo_keys(node: Any) -> list[str]:
    """Every field name an expression reads, in order."""
    if isinstance(node, str):
        return _mongo_path(node).split(".") if node.startswith("$") else []
    if isinstance(node, list):
        return [key for item in node for key in _mongo_keys(item)]
    if not isinstance(node, dict):
        return []
    field = node.get("$getField")
    field = field.get("field") if isinstance(field, dict) else field
    keys = [key for operator, value in node.items() if operator != "$literal" for key in _mongo_keys(value)]
    return [*keys, field] if isinstance(field, str) else keys


def _mongo_assign(name: str, node: Any, lineage: Lineage) -> None:
    name = name.split(".")[-1]
    if isinstance(node, dict):
        operators = [key for key in node if key.startswith("$")]
        if not operators:
            for key, value in node.items():
                _mongo_assign(key, value, lineage)
            return
        if len(node) == 1 and operators[0] in _KEEPS_FIELD_NAMES:
            inner = node[operators[0]]
            for item in inner if isinstance(inner, list) else [inner]:
                _mongo_assign(name, item, lineage)
            return
    if isinstance(node, str) and node in _WHOLE_DOCUMENT:
        return  # Nested under this name with its field names intact.
    if _mongo_uses_identifier(node, lineage) or has_sensitive_pair(_mongo_keys(node)):
        lineage.add_derived(name)
    if isinstance(node, str) and node.startswith("$"):
        lineage.add_source(name, lineage.is_categorical(_mongo_path(node).split(".")[-1]))
    elif isinstance(node, dict | list):
        lineage.add_source(name, False)


def _mongo_walk(node: Any, lineage: Lineage) -> None:
    if isinstance(node, list):
        for item in node:
            _mongo_walk(item, lineage)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "$match":
                continue
            if key in {"$replaceRoot", "$replaceWith"}:
                root = value.get("newRoot") if key == "$replaceRoot" and isinstance(value, dict) else value
                _mongo_check_root(root, lineage)
            if key in {"$sortByCount", "groupBy"}:
                _mongo_assign("_id", value, lineage)
            elif not key.startswith("$"):
                _mongo_assign(key, value, lineage)
            _mongo_walk(value, lineage)


def _mongo_check_root(node: Any, lineage: Lineage) -> None:
    """A replaced document must keep field names that can still be checked."""
    if isinstance(node, dict) and set(node) == {"$mergeObjects"}:
        inner = node["$mergeObjects"]
        for item in inner if isinstance(inner, list) else [inner]:
            _mongo_check_root(item, lineage)
    elif isinstance(node, str) and node in _WHOLE_DOCUMENT:
        return
    elif isinstance(node, dict) and not any(key.startswith("$") for key in node):
        _mongo_assign("", node, lineage)
    elif not isinstance(node, str) or _mongo_uses_identifier(node, lineage):
        raise LineageError("the document is replaced by a computed value")


def mongo_lineage(parsed: dict[str, Any]) -> Lineage:
    """Trace a query already parsed by ``MongoConnector._parse_query``."""
    lineage = Lineage(person_context=is_person_container(str(parsed.get("collection") or "")))
    args = parsed.get("args") or []
    operation = parsed.get("operation")
    if operation == "distinct":
        column = str(args[0]) if args else ""
        lineage.all_values = not column or is_sensitive_path(column, lineage.person_context)
        lineage.add_source("", is_categorical_field(column.split(".")[-1]))
        return lineage
    if operation in {"find", "findOne"}:
        args = args[1:]  # The filter assigns nothing.
    _until_stable(lineage, lambda: _mongo_walk(args, lineage))
    return lineage


# --- SQL ---------------------------------------------------------------------------------------------------------

_ROW_TO_JSON = {"row_to_json", "to_json", "to_jsonb"}
_JSON_AGGREGATES = {"json_agg", "jsonb_agg"}
# These turn field names into values, so a name rule can no longer protect the value beside it.
_ROWS_FROM_FIELDS = {
    "json_each", "jsonb_each", "json_each_text", "jsonb_each_text", "json_tree", "json_table", "openjson", "each",
    "json_to_record", "json_to_recordset", "jsonb_to_record", "jsonb_to_recordset", "json_populate_record",
    "jsonb_populate_record", "jsonb_path_query", "xmltable", "map_entries", "query_to_xml", "table_to_xml",
}  # fmt: skip


def _function_names(node: exp.Expression) -> set[str]:
    names = {str(node.name).lower()} if isinstance(node, exp.Anonymous | exp.AnonymousAggFunc) else set()
    if isinstance(node, exp.Func):
        names.update(name.lower() for name in type(node).sql_names())
    return names


def _keeps_row_field_names(column: exp.Column) -> bool:
    """True for ``row_to_json(p)`` used directly as an output column, optionally inside ``json_agg``."""
    node = column.parent
    if isinstance(node, exp.Func) and _function_names(node) & _JSON_AGGREGATES:
        return isinstance(node.parent, exp.Alias)
    if not (isinstance(node, exp.Func) and _function_names(node) & _ROW_TO_JSON):
        return False
    node = node.parent
    if isinstance(node, exp.Func) and _function_names(node) & _JSON_AGGREGATES:
        node = node.parent
    return isinstance(node, exp.Alias)


def _sql_uses_identifier(node: exp.Expression, lineage: Lineage, tables: set[str]) -> bool:
    for column in node.find_all(exp.Column):
        name = column.name
        if not name or column.find_ancestor(exp.Count):
            continue
        if name.lower() in lineage.derived or is_sensitive_path(name, lineage.person_context):
            return True
        if name.lower() in tables and not column.table and not _keeps_row_field_names(column):
            return True
    # JSON paths such as payload->>'firstName'
    keys = [part for column in node.find_all(exp.Column) for part in (column.table, column.name)]
    for literal in node.find_all(exp.Literal, exp.JSONPathKey):
        text = str(literal.this)
        is_path = isinstance(literal, exp.JSONPathKey) or isinstance(literal.parent, exp.Binary | exp.Func)
        if is_path and " " not in text:
            keys.extend(part for part in re.split(r"[^\w-]+", text) if part and not part.isdigit())
            if is_sensitive_path(text.lstrip("$.")):
                return True
    return has_sensitive_pair(keys)


def _projections(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Subquery):
        node = node.this
    if isinstance(node, exp.SetOperation):
        return _projections(node.this)
    return list(node.expressions) if isinstance(node, exp.Select) else []


def _is_categorical_column(node: exp.Expression, lineage: Lineage) -> bool:
    return isinstance(node, exp.Column) and lineage.is_categorical(node.name)


def _sql_pass(tree: exp.Expression, lineage: Lineage, tables: set[str]) -> None:
    for alias in tree.find_all(exp.Alias):
        source = alias.this
        if _sql_uses_identifier(source, lineage, tables):
            lineage.add_derived(alias.alias)
        if source.find(exp.Column):
            lineage.add_source(alias.alias, _is_categorical_column(source, lineage))
            if not isinstance(source, exp.Column):
                # Text in the expression may become a field name, as in json_object('status', nickname).
                for literal in source.find_all(exp.Literal):
                    if literal.is_string:
                        lineage.add_source(str(literal.this), False)

    for table_alias in tree.find_all(exp.TableAlias):
        columns = table_alias.args.get("columns") or []
        source = table_alias.parent.this if table_alias.parent is not None else None
        if not columns:
            continue
        projections = _projections(source) if isinstance(source, exp.Expression) else []
        unsafe = not projections or any(p.is_star or _sql_uses_identifier(p, lineage, tables) for p in projections)
        for column in columns:
            lineage.add_source(column.name, False)
            if unsafe:
                lineage.add_derived(column.name)

    for operation in tree.find_all(exp.SetOperation):
        left, right = _projections(operation.this), _projections(operation.expression)
        if any(p.is_star for p in left) != any(p.is_star for p in right):
            raise LineageError("list the columns explicitly on both sides of the UNION")
        for left_column, right_column in zip(left, right, strict=False):
            if left_column.is_star:
                continue
            name = left_column.alias_or_name
            if _sql_uses_identifier(right_column, lineage, tables):
                lineage.add_derived(name)
            source = right_column.unalias()
            if source.find(exp.Column) and not _is_categorical_column(source, lineage):
                lineage.add_source(name, False)


def sql_lineage(query: str, dialect: str | None) -> Lineage:
    """Trace renamed and computed columns in a SQL query."""
    try:
        trees = [tree for tree in sqlglot.parse(query, dialect=dialect) if tree is not None]
    except Exception as error:
        raise LineageError("the query could not be parsed") from error

    lineage = Lineage()
    for tree in trees:
        if tree.find(exp.Pivot):
            raise LineageError("PIVOT and UNPIVOT are not supported while masking is on")
        for function in tree.find_all(exp.Func):
            if _function_names(function) & _ROWS_FROM_FIELDS:
                raise LineageError("functions that turn fields into rows are not supported while masking is on")

        tables = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            tables.update({table.name.lower(), table.alias_or_name.lower()})
            lineage.person_context = lineage.person_context or is_person_container(table.name)
        tables.update(subquery.alias.lower() for subquery in tree.find_all(exp.Subquery) if subquery.alias)
        tables.discard("")

        _until_stable(lineage, lambda tree=tree, tables=tables: _sql_pass(tree, lineage, tables))

        for select in tree.find_all(exp.Select):
            if select.find_ancestor(exp.Alias, exp.Where):
                continue  # Part of an expression that is traced as a whole, or never returned.
            for projection in select.expressions:
                unnamed = not isinstance(projection, exp.Alias | exp.Column | exp.Star)
                if unnamed and _sql_uses_identifier(projection, lineage, tables):
                    raise LineageError("give every computed column an alias, for example UPPER(x) AS label")
    return lineage
