"""Mask identifiers inside free text and leave the remaining words untouched."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

HIDDEN = "[HIDDEN]"

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE = rf"(?:\d{{1,4}}[/.-]\d{{1,2}}[/.-]\d{{1,4}}|{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}\s+{_MONTH}\s+\d{{4}})"
_STREET = (
    r"(?:street|st|avenue|ave|road|rd|drive|dr|lane|ln|court|ct|boulevard|blvd|way|place|pl|terrace|ter|circle|cir|"
    r"highway|hwy|parkway|pkwy)"
)

_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), 0),
    ("SSN", re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])"), 0),
    (
        "PHONE",
        re.compile(
            r"(?<![\w.-])(?:\+\d{10,15}|(?:\+?1[\s.-]?)?(?:\([2-9]\d{2}\)\s?|[2-9]\d{2}[\s.-])[2-9]\d{2}[\s.-]?\d{4}"
            r"|1?[2-9]\d{2}[2-9]\d{6})(?![\w-])"
        ),
        0,
    ),
    ("DOB", re.compile(rf"\b(?:dob|d\.o\.b\.?|date of birth|birth ?date|birthday|born)\b[^\d\n]{{0,12}}({_DATE})", re.I), 1),
    ("ID", re.compile(r"\b(?:mrn|medical record(?: number)?|member id|medicare(?: id| number)?)\b[\s:#]*([A-Z0-9-]*\d[A-Z0-9-]{3,})", re.I), 1),
    ("ID", re.compile(r"\b[1-9][AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d-?[AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d-?[AC-HJKMNP-RT-Y]{2}\d{2}\b"), 0),
    ("ADDRESS", re.compile(rf"\b\d{{1,6}}\s+(?:[A-Z][\w'.-]*\s+){{1,4}}{_STREET}\b\.?(?:,?\s*(?:apt|unit|suite|ste|#)\s*[\w-]+)?", re.I), 0),
    # HL7 v2 segments that hold patient, next-of-kin, guarantor and insurance details
    ("PATIENT SEGMENT", re.compile(r"(?m)\b(?:PID|NK1|GT1|IN1|IN2)\|[^\r\n]*"), 0),
)  # fmt: skip

# Words a name detector commonly mistakes for people in clinical notes.
_NEVER_NAMES = {
    "patient", "pt", "pts", "caller", "daughter", "son", "wife", "husband", "spouse", "mother", "father", "caregiver",
    "nurse", "doctor", "dr", "surgeon", "provider", "therapist", "he", "she", "they", "him", "her", "i", "you", "me",
    "we", "us", "it", "who", "someone", "everyone", "pain", "knee", "hip", "shoulder", "care team", "staff",
    "tylenol", "advil", "aleve", "motrin", "eliquis", "xarelto", "lovenox", "celebrex", "mobic", "gabapentin",
    "tramadol", "oxycodone", "percocet", "norco", "aspirin", "coumadin", "plavix", "ozempic", "metformin", "lyrica",
    "flexeril", "voltaren", "meloxicam", "ibuprofen", "acetaminophen", "naproxen", "warfarin", "lisinopril",
    "stryker", "zimmer", "zimmer biomet", "depuy", "smith & nephew", "arthrex", "medtronic",
    "kellgren-lawrence", "kellgren", "trendelenburg", "outerbridge", "koos", "koos jr", "hoos", "hoos jr", "womac",
    "oxford", "oxford knee", "promis", "apgar", "jr", "sf-12", "vr-12", "harris hip", "constant-murley", "phalen", "tinel",
    "lachman", "mcmurray", "homans", "finkelstein", "hawkins-kennedy", "salter-harris", "ober", "foley", "hemovac",
    "jackson-pratt", "steinmann", "kirschner", "hohmann", "donjoy", "breg", "ted", "ace", "theraband", "aquacel",
    "steri-strips", "mepilex", "dermabond", "humira", "enbrel", "prolia", "fosamax", "lipitor", "synthroid", "zofran",
    "colace", "senna", "miralax", "toradol", "dilaudid", "ultram", "norvasc", "lasix", "medicare", "medicaid",
}  # fmt: skip

# "Baker cyst" is a condition, "Mr. Baker" is a person: these count as medical only before one of these words.
_CLINICAL_NOUNS = (
    r"(?:test|sign|signs|disease|syndrome|cyst|score|scale|grade|index|maneuver|classification|criteria|phenomenon|"
    r"fracture|palsy|contracture|tendon|balance|pin|wire|catheter|drain|brace|splint|dressing|pad|gait|stage|oa|lesion|deformity|procedure|approach|exercise|exercises|"
    r"stretch|nodes?|line|angle|view|positive|negative|knee|implant)"
)
_FOLLOWED_BY_CLINICAL_NOUN = re.compile(rf"(?:'s|’s)?[\s-]+{_CLINICAL_NOUNS}\b", re.I)
_ENDS_WITH_CLINICAL_NOUN = re.compile(rf"\s{_CLINICAL_NOUNS}$", re.I)
_TITLES = re.compile(r"^(?:mr|mrs|ms|miss|dr|prof)\.?\s+", re.I)
_SURNAME_BEFORE = re.compile(r"(?<![\w,])[A-Z][\w'’-]+,\s*$")
_GIVEN_NAME_AFTER = re.compile(
    r"^,\s*(?!(?:RN|PT|OT|MD|DO|PA|NP|DPT|LPN|CNA|PhD|Jr|Sr)\b)[A-Z][\w'’-]+(?=\s*(?:[-–:;(\n]|$))"
)

# Names that are also everyday words are matched with their exact capitalisation only.
_COMMON_WORDS = {
    "will", "may", "april", "june", "august", "mark", "grace", "hope", "faith", "joy", "art", "bill", "rose", "dawn",
    "summer", "autumn", "young", "long", "short", "small", "white", "black", "brown", "green", "gray", "grey", "king",
    "price", "page", "hall", "hill", "wood", "woods", "banks", "rich", "drew", "grant", "chase", "pain", "walker",
    "weeks", "day", "love", "best", "strong", "wise", "early", "church", "field", "stone", "rice", "case",
}  # fmt: skip


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    label: str


def pattern_spans(text: str) -> list[Span]:
    """Identifiers with a recognisable shape: phone numbers, emails, SSNs, dates of birth and addresses."""
    return [Span(m.start(group), m.end(group), label) for label, rx, group in _PATTERNS for m in rx.finditer(text)]


def known_value_spans(text: str, known: Iterable[str]) -> list[Span]:
    """Occurrences of names already seen in the structured fields of the same result."""
    spans = []
    for value in known:
        flags = 0 if value.lower() in _COMMON_WORDS else re.IGNORECASE
        needle = value[:1].upper() + value[1:].lower() if flags == 0 else value
        spans += [
            Span(m.start(), m.end(), "NAME") for m in re.finditer(rf"(?<!\w){re.escape(needle)}(?!\w)", text, flags)
        ]
    return spans


def refine_name(text: str, start: int, end: int) -> tuple[int, int]:
    """Keep titles such as "Mrs." and cover both halves of "Surname, Given"."""
    title = _TITLES.match(text[start:end])
    if title:
        start += title.end()
    surname = _SURNAME_BEFORE.search(text, 0, start)
    if surname and (surname.start() == 0 or text[surname.start() - 1] == "\n"):
        start = surname.start()
    if "," not in text[start:end]:
        given = _GIVEN_NAME_AFTER.match(text[end:])
        if given:
            end += given.end()
    return start, end


def is_clinical_term(text: str, start: int, end: int, keep_terms: frozenset[str] = frozenset()) -> bool:
    """True when a detected "name" is a medical term, a role or a word the workspace chose to keep."""
    found = text[start:end].strip(" .,;:!?")
    lowered = found.lower()
    if lowered in _NEVER_NAMES or lowered in keep_terms:
        return True
    if _TITLES.match(text[max(0, start - 6) : end].lstrip()) or _TITLES.match(found):
        return False
    remaining = [w for w in re.split(r"\s+", lowered) if w not in _NEVER_NAMES and w not in keep_terms]
    if not any(re.search(r"[a-z]", w) and not re.fullmatch(_CLINICAL_NOUNS, w) for w in remaining):
        return True
    return bool(_FOLLOWED_BY_CLINICAL_NOUN.match(text, end) or _ENDS_WITH_CLINICAL_NOUN.search(found))


def apply_spans(text: str, spans: Iterable[Span]) -> str:
    """Replace spans with ``[LABEL]``, merging any that overlap."""
    merged: list[Span] = []
    for span in sorted(spans, key=lambda s: (s.start, -s.end)):
        if span.start >= span.end:
            continue
        if merged and span.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = Span(last.start, max(last.end, span.end), last.label)
        else:
            merged.append(span)
    for span in reversed(merged):
        text = f"{text[: span.start]}[{span.label}]{text[span.end :]}"
    return text
