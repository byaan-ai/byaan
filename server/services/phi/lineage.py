"""Find output columns that carry identifiers under another name.

``SELECT first_name AS x`` and ``{$project: {x: "$firstName"}}`` return an identifier in a field called ``x``.
Field-name rules alone would miss it, so the query is inspected and ``x`` is reported as derived.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from server.services.phi.fields import is_person_container, is_sensitive_path


class LineageError(ValueError):
    """The query cannot be checked, so its result must not be returned."""


@dataclass
class Lineage:
    derived: set[str] = field(default_factory=set)
    all_values: bool = False
    person_context: bool = False


# --- MongoDB -----------------------------------------------------------------------------------------------------

_PASS_THROUGH_OPERATORS = {"$push", "$addToSet", "$first", "$last", "$firstN", "$lastN", "$mergeObjects"}


def _mongo_reference(value: str, lineage: Lineage) -> bool:
    if not value.startswith("$"):
        return False
    path = value.lstrip("$")
    if value.startswith("$$") and path.split(".")[0] in {"ROOT", "CURRENT"}:
        path = path.partition(".")[2]
    if not path:
        return False
    return is_sensitive_path(path, lineage.person_context) or any(p in lineage.derived for p in path.split("."))


def _mongo_uses_identifier(node: Any, lineage: Lineage) -> bool:
    if isinstance(node, str):
        return _mongo_reference(node, lineage)
    if isinstance(node, list):
        return any(_mongo_uses_identifier(item, lineage) for item in node)
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$getField":
                name = value.get("field") if isinstance(value, dict) else value
                if not isinstance(name, str) or is_sensitive_path(name, lineage.person_context):
                    return True
            if _mongo_uses_identifier(value, lineage):
                return True
    return False


def _mongo_assign(name: str, node: Any, lineage: Lineage) -> None:
    if isinstance(node, dict):
        operators = [key for key in node if key.startswith("$")]
        if not operators:
            for key, value in node.items():
                _mongo_assign(key, value, lineage)
            return
        if len(node) == 1 and operators[0] in _PASS_THROUGH_OPERATORS and isinstance(node[operators[0]], dict):
            _mongo_assign(name, node[operators[0]], lineage)
            return
    if _mongo_uses_identifier(node, lineage):
        lineage.derived.add(name.split(".")[-1])


def _mongo_walk(node: Any, lineage: Lineage) -> None:
    if isinstance(node, list):
        for item in node:
            _mongo_walk(item, lineage)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in {"$sortByCount", "groupBy"}:
                _mongo_assign("_id", value, lineage)
            elif not key.startswith("$"):
                _mongo_assign(key, value, lineage)
            _mongo_walk(value, lineage)


def mongo_lineage(parsed: dict[str, Any]) -> Lineage:
    """Trace a query already parsed by ``MongoConnector._parse_query``."""
    lineage = Lineage(person_context=is_person_container(str(parsed.get("collection") or "")))
    args = parsed.get("args") or []
    if parsed.get("operation") == "distinct":
        lineage.all_values = not args or is_sensitive_path(str(args[0]), lineage.person_context)
        return lineage
    _until_stable(lineage, lambda: _mongo_walk(args, lineage))
    return lineage


# --- SQL ---------------------------------------------------------------------------------------------------------

_JSON_FUNCTIONS = {"row_to_json", "to_json", "to_jsonb", "json_agg", "jsonb_agg"}


def _sql_uses_identifier(node: exp.Expression, lineage: Lineage, table_names: set[str]) -> bool:
    for column in node.find_all(exp.Column):
        name = column.name
        if not name:
            continue
        if name.lower() in lineage.derived or is_sensitive_path(name, lineage.person_context):
            return True
        if name.lower() in table_names and not column.table:
            # A whole row used as a value. As JSON it keeps its field names, which are checked later.
            function = column.find_ancestor(exp.Func)
            if function is None or function.sql_name().lower() not in _JSON_FUNCTIONS:
                if not (isinstance(function, exp.Anonymous) and function.name.lower() in _JSON_FUNCTIONS):
                    return True
    # JSON paths such as payload->>'firstName'
    for literal in node.find_all(exp.Literal, exp.JSONPathKey):
        text = str(literal.this)
        is_path = isinstance(literal, exp.JSONPathKey) or isinstance(literal.parent, exp.Binary | exp.Func)
        if is_path and " " not in text and is_sensitive_path(text.lstrip("$.")):
            return True
    return False


def _projections(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Subquery):
        node = node.this
    if isinstance(node, exp.SetOperation):
        return _projections(node.this)
    return list(node.expressions) if isinstance(node, exp.Select) else []


def _sql_pass(tree: exp.Expression, lineage: Lineage, tables: set[str]) -> None:
    def tainted(node: exp.Expression) -> bool:
        return _sql_uses_identifier(node, lineage, tables)

    for alias in tree.find_all(exp.Alias):
        if tainted(alias.this):
            lineage.derived.add(alias.alias.lower())

    for table_alias in tree.find_all(exp.TableAlias):
        columns = table_alias.args.get("columns") or []
        source = table_alias.parent.this if table_alias.parent is not None else None
        if columns and isinstance(source, exp.Expression):
            projections = _projections(source)
            if not projections or any(p.is_star or tainted(p) for p in projections):
                lineage.derived.update(column.name.lower() for column in columns)

    for operation in tree.find_all(exp.SetOperation):
        left, right = _projections(operation.this), _projections(operation.expression)
        if any(p.is_star for p in left) != any(p.is_star for p in right):
            raise LineageError("list the columns explicitly on both sides of the UNION")
        for left_column, right_column in zip(left, right, strict=False):
            if not left_column.is_star and tainted(right_column):
                lineage.derived.add(left_column.alias_or_name.lower())


def sql_lineage(query: str, dialect: str | None) -> Lineage:
    """Trace renamed and computed columns in a SQL query."""
    try:
        trees = [tree for tree in sqlglot.parse(query, dialect=dialect) if tree is not None]
    except Exception as error:
        raise LineageError("the query could not be parsed") from error

    lineage = Lineage()
    for tree in trees:
        ctes = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
        tables = set(ctes)
        for table in tree.find_all(exp.Table):
            tables.update({table.name.lower(), table.alias_or_name.lower()})
            lineage.person_context = lineage.person_context or is_person_container(table.name)
        for subquery in tree.find_all(exp.Subquery):
            if subquery.alias:
                tables.add(subquery.alias.lower())

        _until_stable(lineage, lambda tree=tree, tables=tables: _sql_pass(tree, lineage, tables))

        for select in tree.find_all(exp.Select):
            for projection in select.expressions:
                unnamed = not isinstance(projection, exp.Alias | exp.Column | exp.Star)
                if unnamed and _sql_uses_identifier(projection, lineage, tables):
                    raise LineageError("give every computed column an alias, for example UPPER(x) AS label")
    return lineage


def _until_stable(lineage: Lineage, step: Callable[[], None]) -> None:
    """Repeat until renames of renames have been followed."""
    for _ in range(50):
        before = len(lineage.derived)
        step()
        if len(lineage.derived) == before:
            return
    raise LineageError("the query renames columns too many times to check")
