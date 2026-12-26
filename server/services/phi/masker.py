"""Mask personal identifiers in decoded query results."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Awaitable, Callable
from typing import Any

from server.services.phi import detector
from server.services.phi.detector import DetectorUnavailable
from server.services.phi.fields import is_sensitive_field, words
from server.services.phi.lineage import Lineage
from server.services.phi.text import (
    HIDDEN,
    Span,
    apply_spans,
    is_clinical_term,
    known_value_spans,
    pattern_spans,
    refine_name,
)

Detect = Callable[[list[str]], Awaitable[list[list[Span]]]]

_ID = re.compile(r"[0-9a-f]{24}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
_CODE = re.compile(r"(?=.*[\d_:/])[\w:/.\-]+", re.ASCII)
_LABEL = re.compile(r"[A-Za-z][\w\-]*", re.ASCII)
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`|(?<==)\s*\([^)]*\)|(?<=contains )\(.*\)", re.S)
# Keys written by people rather than by a schema, such as {"Jane Doe": 3} or {"Jane": 3}
_WRITTEN_KEY = re.compile(r"[A-Z][a-z'’-]+|.*[\s@].*|.*[^\x00-\x7f].*", re.S)


# A US phone number stored as a number: area code and exchange never start with 0 or 1.
_PHONE_DIGITS = re.compile(r"1?[2-9]\d{2}[2-9]\d{6}")
_NOT_PHONE_WORDS = {
    "id", "ids", "count", "total", "sum", "amount", "size", "bytes", "duration", "timestamp", "time", "at", "ms", "version",
}  # fmt: skip


def _is_phone_number(value: Any, key: str) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if not math.isfinite(value) or value != int(value):
        return False
    return bool(_PHONE_DIGITS.fullmatch(str(int(value)))) and not _NOT_PHONE_WORDS.intersection(words(key))


class Masker:
    """Masks one tool result. ``strict`` hides all free text; otherwise only identifiers are removed from it."""

    def __init__(
        self,
        strict: bool,
        lineage: Lineage | None = None,
        keep_terms: frozenset[str] = frozenset(),
        detect: Detect | None = None,
        query: str = "",
    ) -> None:
        self.strict = strict
        self.lineage = lineage or Lineage()
        self.query = query
        self.keep_terms = keep_terms
        self.detect = detect or detector.detect
        self.detector_failed = False
        self._known: set[str] = set()
        self._pending: dict[tuple[str, str], str] = {}

    async def mask(self, value: Any) -> Any:
        """Return a masked copy of ``value``."""
        self._collect_names(value, "", self.lineage.person_context)
        self._walk(value, "", self.lineage.person_context)
        await self._resolve_pending()
        return self._walk(value, "", self.lineage.person_context)

    async def mask_message(self, message: str) -> str:
        """Mask an error message, which databases sometimes fill with row values."""

        def hide_unless_in_query(match: re.Match[str]) -> str:
            # Column names the model wrote itself keep the error useful. Anything else may be a stored value.
            quoted = match[0]
            return quoted if quoted[0] in "'\"`" and quoted[1:-1] and quoted[1:-1] in self.query else HIDDEN

        text = _QUOTED.sub(hide_unless_in_query, message)
        if not self.strict:
            try:
                return apply_spans(text, await self._text_spans("error", text))
            except DetectorUnavailable:
                self.detector_failed = True
        return apply_spans(text, pattern_spans(text))

    def mask_schema(self, schema: Any, depth: int = 0) -> Any:
        """Mask field names that came from the data in an inferred schema.

        Handles JSON Schema (``{"properties": {...}}``) and the plain ``{"field": "type"}`` form.
        """
        if isinstance(schema, list):
            return [self.mask_schema(item, depth) for item in schema]
        if not isinstance(schema, dict):
            return schema
        if isinstance(schema.get("properties"), dict):
            kept = {key: self.mask_schema(value, depth) for key, value in schema.items() if key != "properties"}
            return kept | {"properties": self._mask_schema_fields(schema["properties"], depth)}
        return self._mask_schema_fields(schema, depth)

    def _mask_schema_fields(self, fields: dict[str, Any], depth: int) -> dict[str, Any]:
        result = {}
        for name, value in fields.items():
            # A hidden object must not reveal its keys.
            hidden = isinstance(value, dict | list) and self._is_sensitive(name, False)
            result[self._mask_key(name, depth > 0)] = {} if hidden else self.mask_schema(value, depth + 1)
        return result

    # -- structure --

    def _is_sensitive(self, key: str, in_person: bool) -> bool:
        lowered = key.lower()
        if lowered in self.lineage.derived or is_sensitive_field(key):
            return True
        return lowered == "name" and in_person

    def _mask_key(self, name: str, nested: bool) -> str:
        """Mask a field name that is itself data, such as ``{"Jane Doe": 3}``."""
        masked = apply_spans(name, pattern_spans(name) + known_value_spans(name, self._known))
        if masked != name or not nested or not _WRITTEN_KEY.fullmatch(name):
            return masked
        if self.strict or self.detector_failed:
            return HIDDEN
        return self._pending.setdefault(("", name), HIDDEN)

    def _walk(self, value: Any, key: str, in_person: bool, depth: int = 0) -> Any:
        if self.lineage.all_values and not isinstance(value, list | tuple | dict):
            return value if value is None or value == "" else HIDDEN
        if isinstance(value, dict):
            in_person = in_person or self.lineage.is_person(key)
            pair_name = value.get("k") if "v" in value else None
            result: dict[str, Any] = {}
            for child_key, child in value.items():
                name = str(child_key)
                effective = pair_name if name == "v" and isinstance(pair_name, str) else name
                safe_name = self._mask_key(name, depth > 0)
                while safe_name in result:
                    safe_name += "+"
                if (
                    self.lineage.is_sensitive_child(key, name)
                    and child not in (None, "")
                    and not isinstance(child, bool)
                ):
                    result[safe_name] = HIDDEN
                else:
                    result[safe_name] = self._hide_or_walk(child, effective, in_person, depth)
            return result
        if isinstance(value, list | tuple):
            return [self._walk(item, key, in_person, depth) for item in value]
        if value is None or isinstance(value, bool | int | float):
            # A name chosen by the query, as in "contactNo AS total", says nothing about the value.
            name = "" if key.lower() in self.lineage.categorical else key
            return "[PHONE]" if _is_phone_number(value, name) else value
        return self._mask_string(key, str(value))

    def _hide_or_walk(self, value: Any, key: str, in_person: bool, depth: int) -> Any:
        if not self._is_sensitive(key, in_person):
            return self._walk(value, key, False, depth + 1)
        # Hidden as a whole: keys, lengths and numbers computed from an identifier can reveal it too.
        is_flag = isinstance(value, bool) and key.lower() not in self.lineage.derived
        return value if value is None or value == "" or is_flag else HIDDEN

    def _mask_string(self, key: str, text: str) -> str:
        stripped = text.strip()
        if not stripped or _ID.fullmatch(stripped) or _TIMESTAMP.fullmatch(stripped):
            return text
        if stripped[0] in "{[":
            try:
                decoded = json.loads(stripped)
            except ValueError:
                decoded = None
            if isinstance(decoded, dict | list):
                self._collect_names(decoded, key, False)
                return json.dumps(self._walk(decoded, key, False, 1), ensure_ascii=False)
        if self.lineage.is_categorical(key) and _LABEL.fullmatch(stripped):
            return text
        if self.strict or self.detector_failed:
            return HIDDEN
        if not re.search(r"[^\W\d_]", stripped) or _CODE.fullmatch(stripped):
            return apply_spans(text, self._spans(text, []))
        return self._pending.setdefault((key, text), HIDDEN)

    # -- free text --

    def _collect_names(self, value: Any, key: str, in_person: bool) -> None:
        """Remember names held in structured fields so they can be removed from notes in the same result."""
        if isinstance(value, dict):
            in_person = in_person or self.lineage.is_person(key)
            for child_key, child in value.items():
                name = str(child_key)
                full_name = name.lower() == "text" and self.lineage.is_sensitive_child(key, name)
                texts = child if isinstance(child, list | tuple) else [child]
                if (full_name or self._is_name_field(name, in_person)) and all(isinstance(t, str) for t in texts):
                    for part in re.split(r"[\s,]+", " ".join(texts)):
                        cleaned = part.strip(".'\"()")
                        if len(cleaned) >= 3 and not cleaned.isdigit():
                            self._known.add(cleaned)
                else:
                    self._collect_names(child, name, False)
        elif isinstance(value, list | tuple):
            for item in value:
                self._collect_names(item, key, in_person)

    @staticmethod
    def _is_name_field(key: str, in_person: bool) -> bool:
        if key.lower() == "name":
            return in_person
        parts = words(key)
        is_name = bool({"name", "firstname", "lastname", "fullname", "surname", "given", "family"}.intersection(parts))
        return is_name and is_sensitive_field(key)

    def _spans(self, text: str, found: list[Span], offset: int = 0) -> list[Span]:
        spans = pattern_spans(text) + known_value_spans(text, self._known)
        for span in found:
            start, end = max(0, span.start - offset), span.end - offset
            if end <= start:
                continue
            if span.label in {"NAME", "ADDRESS"} and is_clinical_term(text, start, end, self.keep_terms):
                continue
            if span.label in {"PHONE", "DOB"} and not re.search(r"\d", text[start:end]):
                continue
            if span.label == "NAME":
                start, end = refine_name(text, start, end)
            spans.append(Span(start, end, span.label))
        return spans

    async def _text_spans(self, key: str, text: str) -> list[Span]:
        return self._spans(text, (await self.detect([text]))[0])

    async def _resolve_pending(self) -> None:
        if not self._pending:
            return
        entries = list(self._pending)
        # A short value has no sentence around it, so its field name is given to the detector as context.
        prefixes = [f"{' '.join(words(key))}: " if key and len(text.split()) <= 3 else "" for key, text in entries]
        try:
            found = await self.detect([prefix + text for prefix, (_, text) in zip(prefixes, entries, strict=True)])
        except DetectorUnavailable:
            self.detector_failed = True
            return
        for entry, prefix, spans in zip(entries, prefixes, found, strict=True):
            self._pending[entry] = apply_spans(entry[1], self._spans(entry[1], spans, len(prefix)))
