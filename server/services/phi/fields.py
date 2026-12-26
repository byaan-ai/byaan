"""Decide from a field name whether its value identifies a person."""

from __future__ import annotations

import re
from functools import lru_cache

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NON_WORD = re.compile(r"[^A-Za-z0-9]+")

# Word sequences that name an identifier. "phone number" also matches inside "alternate phone number".
_SENSITIVE_SEQUENCES: tuple[tuple[str, ...], ...] = tuple(
    tuple(phrase.split())
    for phrase in (
        "first name|last name|middle name|full name|maiden name|preferred name|nick name|legal name|patient name|"
        "member name|contact name|physician name|provider name|surgeon name|doctor name|clinician name|therapist name|"
        "caregiver name|sender name|recipient name|to name|from name|by name|caller name|guarantor name|subscriber name|display name|given name|family name|"
        "firstname|lastname|middlename|fullname|nickname|surname|forename|given|family|initials|"
        "dob|birthday|birthdate|birth date|date of birth|"
        "phone|phones|phone number|telephone|mobile|cell|cellphone|fax|"
        "email|emails|e mail|"
        "address|addresses|address1|address2|address line|street|street name|street number|zip|zipcode|"
        "postal code|postcode|city|"
        "ssn|social security|mrn|mrns|medical record number|mbi|hicn|medicare number|medicare id|medicaid id|"
        "member id|subscriber id|policy number|drivers license|driver license|passport"
    ).split("|")
)

# "phoneNumberVerified" or "address_id" describe the identifier; they are not the identifier.
_DESCRIPTIVE_SUFFIXES = {
    "id", "ids", "type", "status", "count", "total", "valid", "invalid", "validation", "verified", "verification",
    "sent", "at", "enabled", "disabled", "required", "source", "format", "opt", "sms", "preference", "missing",
    "exists", "present", "match", "matched", "template", "flag",
}  # fmt: skip
_ID_SEQUENCES = {("member", "id"), ("subscriber", "id"), ("medicare", "id"), ("medicaid", "id")}

_PERSON_CONTAINERS = {
    "patient", "patients", "person", "persons", "people", "user", "users", "member", "members", "contact", "contacts",
    "physician", "physicians", "provider", "providers", "clinician", "clinicians", "doctor", "doctors", "caregiver",
    "caregivers", "guarantor", "subscriber", "beneficiary", "beneficiaries", "customer", "customers", "employee",
    "employees", "candidate", "candidates", "vcard", "vcards", "recipient", "recipients",
}  # fmt: skip

# "patient_info" and "patientDetails" describe a patient too.
_CONTAINER_SUFFIXES = {"info", "information", "details", "detail", "data", "demographics", "profile", "record"}

_CATEGORICAL_WORDS = {
    "status", "type", "kind", "category", "channel", "role", "source", "code", "codes", "unit", "units", "currency",
    "language", "timezone", "version", "stage", "phase", "priority", "severity", "outcome", "operation", "platform",
    "gender", "sex", "state", "side", "laterality", "model", "engine", "event",
}  # fmt: skip


@lru_cache(maxsize=8192)
def words(name: str) -> tuple[str, ...]:
    """Split camelCase, snake_case and dotted names into lowercase words."""
    return tuple(w.lower() for part in _NON_WORD.split(name) for w in _CAMEL.split(part) if w)


@lru_cache(maxsize=8192)
def is_sensitive_field(name: str) -> bool:
    """True when the field's own name says it holds a personal identifier."""
    parts = words(name)
    for sequence in _SENSITIVE_SEQUENCES:
        size = len(sequence)
        for start in range(len(parts) - size + 1):
            if parts[start : start + size] != sequence:
                continue
            rest = parts[start + size :]
            if sequence in _ID_SEQUENCES and not rest:
                return True
            if not _DESCRIPTIVE_SUFFIXES.intersection(rest):
                return True
    return False


@lru_cache(maxsize=4096)
def is_person_container(name: str) -> bool:
    """True for tables, collections or objects that describe one person per record."""
    parts = words(name)
    while len(parts) > 1 and parts[-1] in _CONTAINER_SUFFIXES:
        parts = parts[:-1]
    return bool(parts) and parts[-1] in _PERSON_CONTAINERS


@lru_cache(maxsize=8192)
def is_categorical_field(name: str) -> bool:
    """True for fields that hold a label from a fixed set, such as ``status``."""
    parts = words(name)
    return bool(parts) and parts[-1] in _CATEGORICAL_WORDS


def is_sensitive_child(parent: str, child: str) -> bool:
    """FHIR keeps record numbers in ``identifier.value`` and full names in ``name.text``."""
    return (parent.lower(), child.lower()) in {("identifier", "value"), ("identifiers", "value"), ("name", "text")}


def has_sensitive_pair(keys: list[str]) -> bool:
    """True when an expression uses both halves of such a path, or reads a whole ``identifier`` object."""
    names = [key for key in keys if key and not key.isdigit()]
    if names and names[-1].lower() in {"identifier", "identifiers"}:
        return True
    return any(is_sensitive_child(parent, child) for parent in names for child in names)


def is_sensitive_path(path: str, person_context: bool = False) -> bool:
    """True when any segment of a dotted path is sensitive."""
    segments = [segment for segment in path.split(".") if not segment.isdigit()]
    for index, segment in enumerate(segments):
        if is_sensitive_field(segment):
            return True
        if index > 0 and is_sensitive_child(segments[index - 1], segment):
            return True
        if segment.lower() == "name":
            parent_is_person = index > 0 and is_person_container(segments[index - 1])
            if parent_is_person or (person_context and index == 0):
                return True
    return False
