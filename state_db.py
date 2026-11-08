"""
Persistent SQLite State Engine (`state_db.py`)
----------------------------------------------
Tracks leads seen across hourly Reactivated filter sweeps and active calls so the bot:
1. Never spams duplicate alerts when the same names stay in the Reactivated filter hour after hour.
2. Immediately detects when someone else captures/steals a lead that belonged to you (`STOLEN_FROM_ME`).
3. Logs whenever you (or the auto-sniper) capture someone else's out-of-TAT reactivated lead (`CAPTURED_BY_ME`).
"""

import sqlite3
from datetime import datetime
from typing import Optional
import config


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.STATE_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tracked_leads (
                lead_key TEXT PRIMARY KEY,
                lead_name TEXT,
                lead_phone TEXT,
                lead_url TEXT,
                current_owner TEXT,
                previous_owner TEXT,
                ever_owned_by_me INTEGER DEFAULT 0,
                disposition_tag TEXT,
                last_activity_raw TEXT,
                idle_hours REAL,
                first_seen_at TEXT,
                last_seen_at TEXT,
                last_notified_event TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ownership_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                event_type TEXT,
                lead_key TEXT,
                lead_name TEXT,
                lead_url TEXT,
                from_owner TEXT,
                to_owner TEXT,
                disposition_tag TEXT,
                reason TEXT
            )
            """
        )
        conn.commit()


def is_me(owner_name: Optional[str]) -> bool:
    if not owner_name or not config.CRM_OWNER_NAME:
        return False
    my_name = config.CRM_OWNER_NAME.strip().lower()
    candidate = owner_name.strip().lower()
    if my_name == "your_crm_owner_name_here":
        return False
    return my_name in candidate or candidate in my_name


def normalize_lead_key(lead_url: str = "", lead_phone: str = "", lead_name: str = "") -> str:
    """Builds a stable unique key for a lead across filter scans."""
    if lead_url:
        clean_url = lead_url.split("?")[0].rstrip("/").lower()
        if clean_url and not clean_url.endswith("/leads"):
            return f"url:{clean_url}"
    if lead_phone:
        digits = "".join(ch for ch in lead_phone if ch.isdigit())[-10:]
        if len(digits) >= 8:
            return f"phone:{digits}"
    clean_name = " ".join((lead_name or "unknown").lower().split())
    return f"name:{clean_name}"


def record_my_active_lead(lead_name: str, lead_url: str = "", lead_phone: str = "", disposition: str = "") -> None:
    """
    Called whenever you disposition a lead via voice/text so it is permanently marked
    as yours (`ever_owned_by_me = 1`) for anti-theft monitoring.
    """
    init_db()
    lead_key = normalize_lead_key(lead_url, lead_phone, lead_name)
    now = datetime.now().isoformat()
    my_owner = config.CRM_OWNER_NAME or "Me"

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()

        if existing:
            conn.execute(
                """
                UPDATE tracked_leads
                SET lead_name = COALESCE(NULLIF(?, ''), lead_name),
                    lead_phone = COALESCE(NULLIF(?, ''), lead_phone),
                    lead_url = COALESCE(NULLIF(?, ''), lead_url),
                    previous_owner = current_owner,
                    current_owner = ?,
                    ever_owned_by_me = 1,
                    disposition_tag = COALESCE(NULLIF(?, ''), disposition_tag),
                    last_seen_at = ?
                WHERE lead_key = ?
                """,
                (lead_name, lead_phone, lead_url, my_owner, disposition, now, lead_key),
            )
        else:
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'Just now', 0.0, ?, ?, '')
                """,
                (lead_key, lead_name, lead_phone, lead_url, my_owner, my_owner, disposition, now, now),
            )
        conn.commit()


def evaluate_and_update_lead_state(
    lead_name: str,
    lead_url: str,
    lead_phone: str,
    current_owner: str,
    disposition_tag: str,
    last_activity_raw: str,
    idle_hours: Optional[float],
) -> dict:
    """
    Compares a scraped lead row from the Reactivated filter against our SQLite memory.
    Returns a dict describing any ownership transition:
      - `transition`: None | "STOLEN_FROM_ME" | "CAPTURED_BY_ME" | "NEW_MY_REACTIVATED"
      - `previous_owner`: str
      - `already_notified_key`: str (for deduplicating hourly alerts)
    """
    init_db()
    lead_key = normalize_lead_key(lead_url, lead_phone, lead_name)
    now = datetime.now().isoformat()
    owned_by_me_now = is_me(current_owner)

    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()

        if not row:
            ever_mine = 1 if owned_by_me_now else 0
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    lead_key,
                    lead_name,
                    lead_phone,
                    lead_url,
                    current_owner,
                    current_owner,
                    ever_mine,
                    disposition_tag,
                    last_activity_raw,
                    idle_hours,
                    now,
                    now,
                ),
            )
            conn.commit()
            return {
                "lead_key": lead_key,
                "is_new": True,
                "owned_by_me_now": owned_by_me_now,
                "ever_owned_by_me": bool(ever_mine),
                "previous_owner": current_owner,
                "transition": "NEW_MY_REACTIVATED" if owned_by_me_now else None,
                "last_notified_event": "",
            }

        prev_owner = row["current_owner"] or ""
        was_owned_by_me = bool(row["ever_owned_by_me"]) or is_me(prev_owner)
        ever_mine = 1 if (was_owned_by_me or owned_by_me_now) else 0
        last_notified = row["last_notified_event"] or ""

        transition = None
        if was_owned_by_me and not owned_by_me_now and current_owner:
            event_sig = f"stolen_by:{current_owner.lower()}"
            if last_notified != event_sig:
                transition = "STOLEN_FROM_ME"
                last_notified = event_sig
                conn.execute(
                    """
                    INSERT INTO ownership_events (
                        timestamp, event_type, lead_key, lead_name, lead_url,
                        from_owner, to_owner, disposition_tag, reason
                    ) VALUES (?, 'STOLEN_FROM_ME', ?, ?, ?, ?, ?, ?, 'Detected owner change on Reactivated list')
                    """,
                    (now, lead_key, lead_name, lead_url, prev_owner, current_owner, disposition_tag),
                )
        elif not is_me(prev_owner) and prev_owner and owned_by_me_now:
            event_sig = f"captured_from:{prev_owner.lower()}"
            if last_notified != event_sig:
                transition = "CAPTURED_BY_ME"
                last_notified = event_sig
                conn.execute(
                    """
                    INSERT INTO ownership_events (
                        timestamp, event_type, lead_key, lead_name, lead_url,
                        from_owner, to_owner, disposition_tag, reason
                    ) VALUES (?, 'CAPTURED_BY_ME', ?, ?, ?, ?, ?, ?, 'Ownership moved to you')
                    """,
                    (now, lead_key, lead_name, lead_url, prev_owner, current_owner, disposition_tag),
                )

        conn.execute(
            """
            UPDATE tracked_leads
            SET lead_name = COALESCE(NULLIF(?, ''), lead_name),
                lead_phone = COALESCE(NULLIF(?, ''), lead_phone),
                lead_url = COALESCE(NULLIF(?, ''), lead_url),
                previous_owner = ?,
                current_owner = ?,
                ever_owned_by_me = ?,
                disposition_tag = ?,
                last_activity_raw = ?,
                idle_hours = ?,
                last_seen_at = ?,
                last_notified_event = ?
            WHERE lead_key = ?
            """,
            (
                lead_name,
                lead_phone,
                lead_url,
                prev_owner,
                current_owner,
                ever_mine,
                disposition_tag,
                last_activity_raw,
                idle_hours,
                now,
                last_notified,
                lead_key,
            ),
        )
        conn.commit()

        return {
            "lead_key": lead_key,
            "is_new": False,
            "owned_by_me_now": owned_by_me_now,
            "ever_owned_by_me": bool(ever_mine),
            "previous_owner": prev_owner,
            "transition": transition,
            "last_notified_event": last_notified,
        }


def mark_notified(lead_key: str, event_signature: str) -> None:
    init_db()
    with get_conn() as conn:
        conn.execute(
            "UPDATE tracked_leads SET last_notified_event = ? WHERE lead_key = ?",
            (event_signature, lead_key),
        )
        conn.commit()


def log_capture_event(
    lead_key: str,
    lead_name: str,
    lead_url: str,
    from_owner: str,
    to_owner: str,
    disposition_tag: str,
    reason: str,
) -> None:
    init_db()
    now = datetime.now().isoformat()
    event_sig = f"captured_from:{(from_owner or 'unknown').lower()}"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ownership_events (
                timestamp, event_type, lead_key, lead_name, lead_url,
                from_owner, to_owner, disposition_tag, reason
            ) VALUES (?, 'CAPTURED_BY_ME', ?, ?, ?, ?, ?, ?, ?)
            """,
            (now, lead_key, lead_name, lead_url, from_owner, to_owner, disposition_tag, reason),
        )
        conn.execute(
            """
            UPDATE tracked_leads
            SET previous_owner = current_owner,
                current_owner = ?,
                ever_owned_by_me = 1,
                last_notified_event = ?,
                last_seen_at = ?
            WHERE lead_key = ?
            """,
            (to_owner, event_sig, now, lead_key),
        )
        conn.commit()


def get_stats_summary() -> dict:
    init_db()
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM tracked_leads").fetchone()[0]
        mine = conn.execute("SELECT COUNT(*) FROM tracked_leads WHERE ever_owned_by_me = 1").fetchone()[0]
        captured = conn.execute(
            "SELECT COUNT(*) FROM ownership_events WHERE event_type = 'CAPTURED_BY_ME'"
        ).fetchone()[0]
        stolen = conn.execute(
            "SELECT COUNT(*) FROM ownership_events WHERE event_type = 'STOLEN_FROM_ME'"
        ).fetchone()[0]
        recent_events = conn.execute(
            "SELECT * FROM ownership_events ORDER BY id DESC LIMIT 5"
        ).fetchall()
        my_active_leads = conn.execute(
            "SELECT * FROM tracked_leads WHERE ever_owned_by_me = 1 ORDER BY last_seen_at DESC LIMIT 15"
        ).fetchall()
        return {
            "total_tracked": total,
            "my_leads": mine,
            "captured_count": captured,
            "stolen_count": stolen,
            "recent_events": [dict(r) for r in recent_events],
            "my_active_leads": [dict(r) for r in my_active_leads],
        }

