"""A local log that shows Remove PII working. It holds counts only: no values, field names or query text."""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.utils.custom_logger import get_logger

logger = get_logger(__name__)

_PLACEHOLDER = re.compile(r"\[(HIDDEN|NAME|PHONE|EMAIL|DOB|SSN|ID|ADDRESS|PATIENT SEGMENT)\]")


def log_path() -> Path:
    if configured := os.getenv("BYAAN_REMOVE_PII_LOG"):
        return Path(configured)
    if getattr(sys, "frozen", False):
        from server.config.storage import DEFAULT_DATA_DIR

        return Path(DEFAULT_DATA_DIR) / "remove-pii.log"
    return Path(__file__).resolve().parents[2] / ".data" / "remove-pii.log"


def count_removed(output: str) -> dict[str, int]:
    return dict(sorted(Counter(_PLACEHOLDER.findall(output)).items()))


def record(tool: str, source_id: str | None, mode: str, status: str, **details: Any) -> None:
    """Append one line. A log that cannot be written must not affect the query."""
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": tool,
        "source": source_id,
        "mode": mode,
        "status": status,
        **details,
    }
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # One short append per call, so lines from several Byaan processes do not mix.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(descriptor, (json.dumps(entry) + "\n").encode())
        finally:
            os.close(descriptor)
    except OSError as error:
        logger.warning("Remove PII activity could not be logged: %s", type(error).__name__)
