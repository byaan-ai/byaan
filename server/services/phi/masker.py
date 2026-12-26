"""Mask personal identifiers in decoded query results."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from server.services.phi import detector
from server.services.phi.detector import DetectorUnavailable
from server.services.phi.fields import is_categorical_field, is_person_container, is_sensitive_field, words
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
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"|=\s*\([^)]*\)")

SMALL_NUMBER = 100_000


class Masker:
    """Masks one tool result. ``strict`` hides all free text; otherwise only identifiers are removed from it."""

    def __init__(
        self,
        strict: bool,
        lineage: Lineage | None = None,
        keep_terms: frozenset[str] = frozenset(),
        detect: Detect | None = None,
    ) -> None:
        self.strict = strict
        self.lineage = lineage or Lineage()
        self.derived = {name.lower() for name in self.lineage.derived}
        self.keep_terms = keep_terms
        self.detect = detect or detector.detect
        self.detector_failed = False
        self._known: set[str] = set()
        self._pending: dict[tuple[str, str], str] = {}

    async def mask(self, value: Any) -> Any:
        """Return a masked copy of ``value``."""
        self._collect_names(value, "", self.lineage.person_context)
        self._walk(value, "", self.lineage.person_context, False)
        await self._resolve_pending()
        return self._walk(value, "", self.lineage.person_context, False)

    async def mask_message(self, message: str) -> str:
        """Mask an error message, which databases sometimes fill with row values."""
        text = apply_spans(message, pattern_spans(message))
        if not self.strict:
            try:
                return apply_spans(message, await self._text_spans("error", message))
            except DetectorUnavailable:
                self.detector_failed = True
        return _QUOTED.sub(HIDDEN, text)

    # -- structure --

    def _is_sensitive(self, key: str, in_person: bool) -> bool:
        lowered = key.lower()
        if lowered in self.derived or is_sensitive_field(key):
            return True
        return lowered == "name" and in_person

    def _walk(self, value: Any, key: str, in_person: bool, hide: bool) -> Any:
        if isinstance(value, dict):
            in_person = in_person or is_person_container(key)
            pair_name = value.get("k") if "v" in value else None
            result = {}
            for child_key, child in value.items():
                name = str(child_key)
                effective = str(pair_name) if child_key == "v" and isinstance(pair_name, str) else name
                child_hidden = hide or self._is_sensitive(effective, in_person)
                safe_name = apply_spans(name, pattern_spans(name))
                result[safe_name] = self._walk(child, effective, False, child_hidden)
            return result
        if isinstance(value, list | tuple):
            return [self._walk(item, key, in_person, hide) for item in value]
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int | float):
            derived_small = key.lower() in self.derived and not is_sensitive_field(key) and abs(value) < SMALL_NUMBER
            return value if (not hide and not self.lineage.all_values) or derived_small else HIDDEN
        text = str(value)
        if hide or self.lineage.all_values:
            return HIDDEN if text else text
        return self._mask_string(key, text)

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
                return json.dumps(self._walk(decoded, key, False, False), ensure_ascii=False)
        if is_categorical_field(key) and _LABEL.fullmatch(stripped):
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
            in_person = in_person or is_person_container(key)
            for child_key, child in value.items():
                name = str(child_key)
                if isinstance(child, str) and self._is_name_field(name, in_person):
                    for part in re.split(r"[\s,]+", child):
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
