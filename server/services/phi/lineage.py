"""Find output columns that carry identifiers under another name.

``SELECT first_name AS x`` and ``{$project: {x: "$firstName"}}`` return an identifier in a field called ``x``.
Field-name rules alone would miss it, so the query is inspected and ``x`` is reported as derived. An output name is
never proof that its content is safe: ``SELECT nickname AS status`` does not make a nickname a status.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from server.services.phi.fields import (
    is_categorical_field,
    is_person_container,
    is_sensitive_child,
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
    # Lowercase output names, and the source fields they were read from. ``{n: "$resource.name"}`` gives n -> name,
    # so that ``n.text`` is still known to be a person's name.
    origins: dict[str, set[str]] = field(default_factory=dict)
    all_values: bool = False
    person_context: bool = False

    def add_derived(self, name: str) -> None:
        self.derived.add(name.lower())

    def add_source(self, name: str, is_categorical: bool) -> None:
        name = name.lower()
        self.categorical[name] = is_categorical and self.categorical.get(name, True)

    def add_origins(self, name: str, sources: Iterable[str]) -> None:
        found = {origin for source in sources for origin in self.names_for(source)} - {name.lower()}
        if found:
            self.origins.setdefault(name.lower(), set()).update(found)

    def names_for(self, name: str) -> set[str]:
        return {name, *self.origins.get(name.lower(), ())}

    def is_person(self, name: str) -> bool:
        return any(is_person_container(known) for known in self.names_for(name))

    def is_sensitive_child(self, parent: str, child: str) -> bool:
        if child.lower() == "name" and self.is_person(parent):
            return True
        return any(is_sensitive_child(known, child) for known in self.names_for(parent))

    def reads_identifier(self, keys: list[str]) -> bool:
        """Check all fields an expression reads together, because it can split a path into separate parts."""
        names = [key for key in keys if key and not key.isdigit()]
        if any(known.lower() in {"identifier", "identifiers"} for name in names for known in self.names_for(name)):
            return True
        return any(self.is_sensitive_child(parent, child) for parent in names for child in names)

    def is_categorical(self, name: str) -> bool:
        assigned = self.categorical.get(name.lower())
        return is_categorical_field(name) if assigned is None else assigned


def _size(lineage: Lineage) -> tuple[int, dict[str, bool], int]:
    return len(lineage.derived), dict(lineage.categorical), sum(map(len, lineage.origins.values()))


def _until_stable(lineage: Lineage, step: Callable[[], None]) -> None:
    """Repeat until renames of renames have been followed."""
    for _ in range(50):
        before = _size(lineage)
        step()
        if _size(lineage) == before:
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
    skipped = _ONLY_COUNTS | {"$literal"}
    keys = [key for operator, value in node.items() if operator not in skipped for key in _mongo_keys(value)]
    return [*keys, field] if isinstance(field, str) else keys


def _mongo_reads_identifier(node: Any, lineage: Lineage) -> bool:
    if _mongo_uses_identifier(node, lineage):
        return True
    keys = _mongo_keys(node)
    if isinstance(node, str):  # One path: compare neighbours only, so identifier.system stays visible.
        parts = [key for key in keys if not key.isdigit()]
        if parts and lineage.reads_identifier(parts[-1:]):
            return True
        return any(lineage.is_sensitive_child(*pair) for pair in zip(parts, parts[1:], strict=False))
    return lineage.reads_identifier(keys)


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
    if _mongo_reads_identifier(node, lineage):
        lineage.add_derived(name)
    lineage.add_origins(name, _mongo_keys(node)[-1:] if isinstance(node, str) else _mongo_keys(node))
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
            if key in {"$lookup", "$graphLookup"} and isinstance(value, dict):
                lineage.add_origins(str(value.get("as", "")).split(".")[-1], [str(value.get("from", ""))])
            if key == "$unionWith":
                source = value.get("coll") if isinstance(value, dict) else value
                lineage.person_context = lineage.person_context or is_person_container(str(source))
            if key in {"$sortByCount", "groupBy"}:
                _mongo_assign("_id", value, lineage)
            elif not key.startswith("$"):
                _mongo_assign(key, value, lineage)
            if key == "$lookup" and isinstance(value, dict) and is_person_container(str(value.get("from", ""))):
                outer, lineage.person_context = lineage.person_context, True
                _mongo_walk(value, lineage)
                lineage.person_context = outer
                continue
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
    elif not isinstance(node, str) or _mongo_reads_identifier(node, lineage):
        raise LineageError("the document is replaced by a computed value")
    else:
        source = _mongo_path(node).split(".")[-1]
        if any(known.lower() == "name" for known in lineage.names_for(source)):
            raise LineageError("the document is replaced by a name")
        lineage.person_context = lineage.person_context or lineage.is_person(source)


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


_ROWS_FROM_LISTS = {
    "json_array_elements", "jsonb_array_elements", "json_array_elements_text", "jsonb_array_elements_text", "unnest",
    "explode", "flatten",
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


_JSON_ACCESS = (exp.JSONExtract, exp.JSONExtractScalar, exp.JSONBExtract, exp.JSONBExtractScalar, exp.Bracket)
_SHOWS_TEXT = (exp.Predicate, exp.If, exp.Case, exp.DPipe, exp.Concat, exp.Coalesce, exp.Alias)


def _is_ordinary_text(literal: exp.Expression) -> bool:
    """True for text that is compared or shown. Any other text may name a field, so it is checked as one."""
    parent = literal.parent
    while isinstance(parent, exp.Paren | exp.Cast | exp.Tuple):
        parent = parent.parent
    return isinstance(parent, _SHOWS_TEXT) and not isinstance(parent, _JSON_ACCESS)


def _field_names(literal: exp.Expression) -> list[list[str]]:
    """The field names a piece of text may hold, read as whole keys and as single words.

    JSON paths have many spellings: ``$.a.b``, ``/a/b``, ``{a,b}``, ``$."Date of Birth"``, ``$.a ? (@.b > 1).c``.
    """
    text = str(literal.this)
    if not isinstance(literal, exp.JSONPathKey) and (not literal.is_string or _is_ordinary_text(literal)):
        return []
    keys = [key.strip() for key in re.split(r"[.,$/:\[\]{}()\"']+", text)]
    readings = [[text], keys, re.split(r"[^\w-]+", text)]
    return [[key for key in reading if key and not key.isdigit()] for reading in readings]


_JSON_READERS = re.compile(r"(json|variant).*(extract|query|value|path|get|object$)|^get_(path|json_object)|^get$")
_JSON_BUILDERS = re.compile(r"(build|agg|to_json|array_length)|^(json|jsonb)_object$")
# Wildcards return fields without naming them, and escapes can spell a name in another way.
_UNNAMED_FIELDS = re.compile(r"\.\s*\*|\*\*|\.\.|keyvalue|\\")


def _reads_json(node: exp.Expression) -> bool:
    if isinstance(node, _JSON_ACCESS):
        return True
    names = _function_names(node)
    return any(_JSON_READERS.search(name) for name in names) and not any(_JSON_BUILDERS.search(n) for n in names)


def _is_constant_key(key: Any) -> bool:
    while isinstance(key, exp.Paren | exp.Cast | exp.Neg):
        key = key.this
    if isinstance(key, exp.Slice):
        return all(_is_constant_key(part) for part in (key.this, key.expression) if part is not None)
    if isinstance(key, exp.JSONPath):
        # "[*]" lists array items and is fine. ".*" lists fields.
        lists_fields = any(
            not isinstance(part.parent, exp.JSONPathSubscript) for part in key.find_all(exp.JSONPathWildcard)
        )
        return not lists_fields and not key.find(exp.JSONPathRecursive, exp.JSONPathScript, exp.JSONPathFilter)
    return isinstance(key, exp.Literal) and not (key.is_string and _UNNAMED_FIELDS.search(str(key.this)))


def _has_computed_key(node: exp.Expression) -> bool:
    """True unless every JSON key is a plain constant, so that the field it reads can be checked."""
    for access in node.find_all(exp.Bracket, exp.Func):
        if not _reads_json(access):
            continue
        arguments = [
            part
            for value in access.args.values()
            for part in (value if isinstance(value, list) else [value])
            if isinstance(part, exp.Expression)
        ]
        # The first argument is the document. Typed and unknown functions both keep it first.
        if not all(_is_constant_key(key) for key in arguments[1:] if not isinstance(key, exp.Identifier | exp.Var)):
            return True
    return False


def _sql_keys(node: exp.Expression) -> list[str]:
    """Every column and JSON key an expression reads."""
    columns = [column for column in node.find_all(exp.Column) if not column.find_ancestor(exp.Count)]
    keys = [part for column in columns for part in (column.table, column.name) if part]
    for literal in node.find_all(exp.Literal, exp.JSONPathKey):
        keys.extend(key for reading in _field_names(literal) for key in reading)
    return keys


def _sql_uses_identifier(node: exp.Expression, lineage: Lineage, tables: set[str]) -> bool:
    for column in node.find_all(exp.Column):
        name = column.name
        if not name or column.find_ancestor(exp.Count):
            continue
        if name.lower() in lineage.derived or is_sensitive_path(name, lineage.person_context):
            return True
        if name.lower() in tables and not column.table and not _keeps_row_field_names(column):
            return True
    if _has_computed_key(node):
        return True
    for literal in node.find_all(exp.Literal, exp.JSONPathKey):
        for keys in _field_names(literal):
            if is_sensitive_path(".".join(keys), lineage.person_context) or any(map(is_sensitive_path, keys)):
                return True
    return lineage.reads_identifier(_sql_keys(node))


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
            lineage.add_origins(alias.alias, _sql_keys(source))
            lineage.add_source(alias.alias, _is_categorical_column(source, lineage))
            if not isinstance(source, exp.Column):
                # Text in the expression may become a field name, as in json_object('status', nickname).
                for literal in source.find_all(exp.Literal):
                    if literal.is_string:
                        lineage.add_source(str(literal.this), False)

    for function in tree.find_all(exp.Func):
        if _function_names(function) & _ROWS_FROM_LISTS:
            # Without an alias the output column is called "value" or takes the function's name.
            table = function.find_ancestor(exp.Table, exp.Lateral, exp.Unnest)
            names = {"value", *_function_names(function), table.alias if table is not None else ""}
            for name in names - {""}:
                lineage.add_origins(name, _sql_keys(function))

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
