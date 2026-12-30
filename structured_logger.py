r"""
Rotating Structured JSONL Event Logger (`structured_logger.py`)
---------------------------------------------------------------
Writes machine-auditable JSONL records to `logs/events.jsonl` with automatic rotation.

Every record guarantees the exact schema required by `scripts/audit_logs.py`:
  {
    "ts_iso": "2026-11-28T08:52:10.123+05:30",
    "level": "INFO" | "WARN" | "ERROR" | "CRITICAL",
    "event_type": "STATE_TRANSITION" | "TAB_OPENED" | "TAB_REUSED" | "TELEGRAM_SENT" | ...,
    "lead_id": "lead_gdxdqizy" | "-",
    "lead_name_redacted": "N*** R**" | "-",
    "tab_id": "tab_1" | "-",
    "state_from": "LEAD_VIEWED" | "-",
    "state_to": "PII_ACCESSED" | "-",
    "details": {...}
  }
"""

from datetime import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import threading
from typing import Any, Optional

import config

_LOCK = threading.Lock()
_JSONL_LOGGER: Optional[logging.Logger] = None


def redact_lead_name(name: str) -> str:
    """Masks full customer names to initials (`Naga Raj` -> `N*** R**`) for zero-PII JSONL logs."""
    clean = " ".join((name or "").strip().split())
    if not clean or clean in ("-", "unknown", "Lead", "SYSTEM"):
        return "-"
    parts = clean.split(" ")
    masked = []
    for p in parts[:3]:
        if len(p) <= 1:
            masked.append("*")
        else:
            masked.append(p[0] + ("*" * min(4, len(p) - 1)))
    return " ".join(masked)


def redact_pii_text(text: str) -> str:
    """Strips emails, phone numbers, and bot tokens from free-text details."""
    if not text:
        return ""
    s = str(text)
    s = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL_REDACTED]", s)
    s = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", s)
    s = re.sub(r"\b\d{10,13}\b", "[NUM_REDACTED]", s)
    s = re.sub(r"bot\d{6,12}:[A-Za-z0-9_-]{20,}", "bot[REDACTED]", s)
    return s


def _sanitize_details(details: Any) -> Any:
    if details is None:
        return {}
    if isinstance(details, str):
        return {"message": redact_pii_text(details)}
    if isinstance(details, dict):
        out = {}
        for k, v in details.items():
            if isinstance(v, str):
                out[str(k)] = redact_pii_text(v)
            elif isinstance(v, (int, float, bool)) or v is None:
                out[str(k)] = v
            else:
                out[str(k)] = redact_pii_text(str(v))
        return out
    return {"value": redact_pii_text(str(details))}


def _get_jsonl_logger(custom_path: Optional[str] = None) -> logging.Logger:
    global _JSONL_LOGGER
    target_path = os.path.abspath(custom_path or getattr(config, "STRUCTURED_LOG_PATH", "logs/events.jsonl"))
    os.makedirs(os.path.dirname(target_path), exist_ok=True)

    if custom_path:
        temp_logger = logging.getLogger(f"LeapFar.JSONL.{ hash(target_path) }")
        temp_logger.propagate = False
        temp_logger.setLevel(logging.INFO)
        if not temp_logger.handlers:
            h = RotatingFileHandler(target_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(message)s"))
            temp_logger.addHandler(h)
        return temp_logger

    with _LOCK:
        if _JSONL_LOGGER is None:
            lg = logging.getLogger("LeapFar.StructuredEventsJSONL")
            lg.propagate = False
            lg.setLevel(logging.INFO)
            if not lg.handlers:
                h = RotatingFileHandler(target_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
                h.setFormatter(logging.Formatter("%(message)s"))
                lg.addHandler(h)
            _JSONL_LOGGER = lg
        return _JSONL_LOGGER


def log_event(
    event_type: str,
    level: str = "INFO",
    lead_id: str = "-",
    lead_name: str = "-",
    tab_id: str = "-",
    state_from: str = "-",
    state_to: str = "-",
    details: Any = None,
    ts_override: Optional[datetime] = None,
    log_path: Optional[str] = None,
) -> dict[str, Any]:
    """Appends a single structured JSONL event line to `logs/events.jsonl`."""
    now_dt = (ts_override or datetime.now().astimezone())
    if now_dt.tzinfo is None:
        now_dt = now_dt.astimezone()

    record = {
        "ts_iso": now_dt.isoformat(timespec="milliseconds"),
        "level": (level or "INFO").upper(),
        "event_type": (event_type or "EVENT").upper(),
        "lead_id": redact_pii_text(lead_id or "-") or "-",
        "lead_name_redacted": redact_lead_name(lead_name),
        "tab_id": str(tab_id or "-"),
        "state_from": str(state_from or "-"),
        "state_to": str(state_to or "-"),
        "details": _sanitize_details(details),
    }

    lg = _get_jsonl_logger(custom_path=log_path)
    lg.info(json.dumps(record, ensure_ascii=False))
    return record
