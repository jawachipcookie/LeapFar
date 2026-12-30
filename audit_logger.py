r"""
Second-by-Second Structured Audit Logger & Live SSE Event Bus (`audit_logger.py`)
---------------------------------------------------------------------------------
DPDP Zero-PII Compliant | WAL-Mode SQLite Persistence | Async SSE Pub/Sub

Every operational step across `superleap_daemon.py`, `lead_sniper.py`,
`chrome_history_watcher.py`, and `telephony_harvester.py` emits a structured event:
  {
    "ts": "2026-11-27 08:45:12",
    "loop": "LOOP_C_SNIPER",
    "level": "ABORT",
    "lead_id": "lead_wn5qox_abc",
    "action": "ABORT_TC_EXISTS",
    "detail": "Other rep posted TC 42s after reactivation; skipped",
    "duration_ms": 312
  }
"""

import asyncio
from collections import deque
from datetime import datetime
import hashlib
import logging
import re
import threading
from typing import Any, Optional

import state_db

logger = logging.getLogger("LeapFar.Audit")

VALID_LOOPS = ("SYSTEM", "LOOP_A_DNP", "LOOP_B_DISP", "LOOP_C_SNIPER", "HARVESTER", "SHEETS")
VALID_LEVELS = ("INFO", "ACTION", "SKIP", "ABORT", "WARN", "ERROR")


def scrub_pii(text: str) -> str:
    """Strips emails, Indian/international phone numbers, and secret tokens before any log write."""
    if not text:
        return ""
    cleaned = str(text)
    cleaned = re.sub(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL_REDACTED]", cleaned
    )
    cleaned = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", cleaned)
    cleaned = re.sub(r"\b\d{10,13}\b", "[NUM_REDACTED]", cleaned)
    cleaned = re.sub(r"bot\d{6,12}:[A-Za-z0-9_-]{20,}", "bot[REDACTED]", cleaned)
    return " ".join(cleaned.split())


def normalize_lead_id(lead_url: str = "", lead_key: str = "") -> str:
    """
    Produces a stable, zero-PII normalized Lead ID (e.g. `lead_my7x2t3b` or `lead_a1b2c3d4`).
    Never returns raw customer names, emails, or phone numbers.
    """
    src = (lead_url or "").strip()
    if src:
        clean = src.split("#")[0].split("?")[0].rstrip("/")
        m = re.search(r"/leads?/(?:records/)?([A-Za-z0-9_-]{3,40})$", clean, re.IGNORECASE)
        if m:
            slug = m.group(1)
            if slug.lower().startswith("lead_"):
                return slug.lower()
            tail = slug.split("_")[-1] if "_" in slug else slug
            return f"lead_{tail.lower()}"
    if lead_key:
        h = hashlib.sha1(lead_key.encode("utf-8")).hexdigest()[:8]
        return f"lead_{h}"
    return "-"


class AuditLogger:
    def __init__(self, maxlen: int = 2000) -> None:
        self._lock = threading.Lock()
        self._ring: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._emit_counter = 0
        self._active_loop: str = "IDLE"
        self._active_detail: str = "Waiting for next scheduled sweep"
        self._booted_from_db = False

    def _ensure_loaded_from_db(self) -> None:
        if self._booted_from_db:
            return
        self._booted_from_db = True
        try:
            recent = state_db.get_recent_audit_events(limit=300)
            with self._lock:
                for ev in reversed(recent):
                    self._ring.append(ev)
        except Exception:
            pass

    def set_activity_state(self, active_loop: str, detail: str = "") -> None:
        with self._lock:
            self._active_loop = active_loop or "IDLE"
            self._active_detail = scrub_pii(detail)[:160]

    def get_activity_state(self) -> dict[str, str]:
        with self._lock:
            return {
                "active_loop": self._active_loop,
                "active_detail": self._active_detail,
            }

    def emit(
        self,
        loop: str,
        level: str,
        lead_id: str = "-",
        action: str = "EVENT",
        detail: str = "",
        duration_ms: Optional[int] = None,
    ) -> dict[str, Any]:
        """Records a sanitized structured audit event into memory ring, WAL SQLite, and live SSE streams."""
        self._ensure_loaded_from_db()
        norm_loop = loop if loop in VALID_LOOPS else "SYSTEM"
        norm_level = level if level in VALID_LEVELS else "INFO"
        safe_lead = scrub_pii(lead_id or "-")[:48] or "-"
        safe_action = re.sub(r"[^A-Za-z0-9_:-]", "_", (action or "EVENT").strip().upper())[:48]
        safe_detail = scrub_pii(detail)[:320]
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        dur_val = int(duration_ms) if duration_ms is not None else None

        ev: dict[str, Any] = {
            "ts": ts,
            "loop": norm_loop,
            "level": norm_level,
            "lead_id": safe_lead,
            "action": safe_action,
            "detail": safe_detail,
            "duration_ms": dur_val,
        }

        with self._lock:
            self._ring.append(ev)
            self._emit_counter += 1
            should_prune = (self._emit_counter % 200) == 0
            subs = list(self._subscribers)

        try:
            ev_id = state_db.insert_audit_event(
                ts=ts,
                loop=norm_loop,
                level=norm_level,
                lead_id=safe_lead,
                action=safe_action,
                detail=safe_detail,
                duration_ms=dur_val,
            )
            ev["id"] = ev_id
            if should_prune:
                state_db.prune_audit_events(max_days=7, max_rows=25000)
        except Exception as e:
            logger.debug(f"Audit SQLite persist note: {e}")

        for ev_loop, q in subs:
            try:
                if not ev_loop.is_closed():
                    ev_loop.call_soon_threadsafe(self._push_queue_nowait, q, ev)
            except Exception:
                pass

        return ev

    @staticmethod
    def _push_queue_nowait(q: asyncio.Queue, item: dict[str, Any]) -> None:
        try:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(item)
        except Exception:
            pass

    def get_recent(
        self,
        limit: int = 250,
        loop_filter: str = "",
        level_filter: str = "",
        query: str = "",
    ) -> list[dict[str, Any]]:
        self._ensure_loaded_from_db()
        with self._lock:
            items = list(self._ring)

        lf = (loop_filter or "").strip().upper()
        lv = (level_filter or "").strip().upper()
        q = (query or "").strip().lower()

        filtered = []
        for ev in items:
            if lf and lf != "ALL" and lf not in ev["loop"]:
                continue
            if lv and lv != "ALL":
                if lv == "ABORT_SKIP":
                    if ev["level"] not in ("ABORT", "SKIP"):
                        continue
                elif ev["level"] != lv:
                    continue
            if q:
                hay = f"{ev['ts']} {ev['loop']} {ev['level']} {ev['lead_id']} {ev['action']} {ev['detail']}".lower()
                if q not in hay:
                    continue
            filtered.append(ev)

        return filtered[-max(1, min(2000, limit)) :]

    def subscribe(self) -> asyncio.Queue:
        ev_loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=250)
        with self._lock:
            self._subscribers.add((ev_loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers = {pair for pair in self._subscribers if pair[1] is not q}


audit_log = AuditLogger(maxlen=2000)


def emit(
    loop: str,
    level: str,
    lead_id: str = "-",
    action: str = "EVENT",
    detail: str = "",
    duration_ms: Optional[int] = None,
) -> dict[str, Any]:
    return audit_log.emit(
        loop=loop,
        level=level,
        lead_id=lead_id,
        action=action,
        detail=detail,
        duration_ms=duration_ms,
    )
