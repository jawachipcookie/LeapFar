"""
Persistent SQLite State Engine, Uptime Tracker & Action Logbook (`state_db.py`)
-------------------------------------------------------------------------------
Tracks leads seen across 5-minute Reactivated filter sweeps and active calls so the bot:
1. Never spams duplicate alerts when the same names stay in the Reactivated filter.
2. Immediately detects when someone else captures/steals a lead that belonged to you (`STOLEN_FROM_ME`).
3. Tracks `TC` protection comments on your own reactivated leads so they aren't spammed repeatedly.
4. Logs every bot action & double-check verification into `action_logbook` + daily Markdown summary.
5. Tracks continuous and cumulative daily uptime in `daemon_uptime_sessions`.
"""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Optional
import config
import structured_logger


@contextlib.contextmanager
def db_session():
    """Context manager that enables WAL mode, commits transactions, AND closes the SQLite handle."""
    conn = sqlite3.connect(config.STATE_DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.STATE_DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db_session() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tracked_leads (
                lead_key TEXT PRIMARY KEY,
                short_id TEXT DEFAULT '',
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
                last_notified_event TEXT,
                personal_notes TEXT DEFAULT '',
                next_followup_at TEXT DEFAULT '',
                reminder_sent INTEGER DEFAULT 1,
                is_target INTEGER DEFAULT 0,
                last_dnp_checked_visit TEXT DEFAULT '',
                last_tc_marked_at TEXT DEFAULT ''
            )
            """
        )
        for col_def in (
            "short_id TEXT DEFAULT ''",
            "daily_code TEXT DEFAULT ''",
            "daily_code_date TEXT DEFAULT ''",
            "personal_notes TEXT DEFAULT ''",
            "next_followup_at TEXT DEFAULT ''",
            "reminder_sent INTEGER DEFAULT 1",
            "is_target INTEGER DEFAULT 0",
            "last_dnp_checked_visit TEXT DEFAULT ''",
            "last_tc_marked_at TEXT DEFAULT ''",
            "product TEXT DEFAULT ''",
        ):
            try:
                conn.execute(f"ALTER TABLE tracked_leads ADD COLUMN {col_def}")
            except sqlite3.OperationalError:
                pass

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

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS action_logbook (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                date_str TEXT,
                loop_source TEXT,
                action_type TEXT,
                lead_name TEXT,
                lead_url TEXT,
                lead_phone TEXT,
                summary TEXT,
                run_mode TEXT,
                verified_status TEXT,
                verification_proof TEXT,
                sheets_status TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daemon_uptime_sessions (
                session_id TEXT PRIMARY KEY,
                date_str TEXT,
                started_at TEXT,
                last_heartbeat_at TEXT,
                active_seconds INTEGER DEFAULT 0,
                dnp_sweeps INTEGER DEFAULT 0,
                sniper_sweeps INTEGER DEFAULT 0,
                actions_performed INTEGER DEFAULT 0,
                sleep_lock_active INTEGER DEFAULT 0
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_preferences (
                event_key TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                description TEXT DEFAULT '',
                delivery_mode TEXT DEFAULT 'INSTANT',
                priority TEXT DEFAULT 'NORMAL',
                include_screenshot INTEGER DEFAULT 1,
                updated_at TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_global_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                quiet_hours_enabled INTEGER DEFAULT 0,
                quiet_hours_start TEXT DEFAULT '23:30',
                quiet_hours_end TEXT DEFAULT '08:00',
                allow_critical_in_quiet_hours INTEGER DEFAULT 1,
                digest_interval_minutes INTEGER DEFAULT 30,
                updated_at TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reactive_exclusions (
                lead_key TEXT NOT NULL,
                date_str TEXT NOT NULL,
                updated_at_sig TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                excluded_at TEXT DEFAULT '',
                PRIMARY KEY (lead_key, date_str)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_control_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                aborted INTEGER DEFAULT 0,
                abort_reason TEXT DEFAULT '',
                aborted_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO bot_control_state (id, aborted, abort_reason, aborted_at) VALUES (1, 0, '', '')"
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_control (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                reactive_enabled INTEGER DEFAULT 0,
                reactive_interval_sec INTEGER DEFAULT 60,
                disp_bot_enabled INTEGER DEFAULT 0,
                disp_bot_toggled_at TEXT DEFAULT '',
                disp_bot_last_call_seen_at TEXT DEFAULT '',
                last_reactive_poll_at TEXT DEFAULT '',
                last_disp_poll_at TEXT DEFAULT '',
                quiet_notice_date TEXT DEFAULT '',
                manual_off_date TEXT DEFAULT ''
            )
            """
        )
        try:
            conn.execute("ALTER TABLE bot_control ADD COLUMN manual_off_date TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            INSERT OR IGNORE INTO bot_control (
                id, reactive_enabled, reactive_interval_sec, disp_bot_enabled,
                disp_bot_toggled_at, disp_bot_last_call_seen_at, last_reactive_poll_at, last_disp_poll_at, quiet_notice_date, manual_off_date
            ) VALUES (1, 0, ?, 0, '', '', '', '', '', '')
            """,
            (int(getattr(config, "REACTIVE_INTERVAL_SECONDS", 60)),),
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dnp_health_daily (
                date_str TEXT PRIMARY KEY,
                telephony_calls_parsed INTEGER DEFAULT 0,
                dnps_skipped INTEGER DEFAULT 0,
                skip_reasons_json TEXT DEFAULT '{}',
                last_error TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dora_notifications (
                notif_hash TEXT PRIMARY KEY,
                rep_name TEXT NOT NULL,
                ts_iso TEXT DEFAULT '',
                category TEXT NOT NULL,
                action_required INTEGER DEFAULT 0,
                lead_id TEXT DEFAULT '',
                lead_name TEXT DEFAULT '',
                lead_url TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                marked_read INTEGER DEFAULT 0,
                synced_to_sheet INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dora_notif_rep ON dora_notifications(rep_name, created_at)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dora_sweep_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rep_name TEXT NOT NULL,
                run_ts TEXT NOT NULL,
                unread_before INTEGER DEFAULT 0,
                parsed_count INTEGER DEFAULT 0,
                actionable_followups_extracted INTEGER DEFAULT 0,
                marked_read_count INTEGER DEFAULT 0,
                unread_after INTEGER DEFAULT 0,
                verified_zero_unread INTEGER DEFAULT 0,
                duration_ms INTEGER DEFAULT 0,
                status TEXT DEFAULT 'OK',
                details_json TEXT DEFAULT '{}'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lead_cohort_snapshots (
                lead_hash TEXT NOT NULL,
                captured_month TEXT NOT NULL,
                lead_source TEXT DEFAULT 'Unknown',
                product TEXT DEFAULT 'Unknown',
                webinar_duration TEXT DEFAULT 'None',
                stage TEXT DEFAULT 'New',
                lead_age_days INTEGER DEFAULT 0,
                connected_flag INTEGER DEFAULT 0,
                vc_booked_flag INTEGER DEFAULT 0,
                converted_flag INTEGER DEFAULT 0,
                captured_at TEXT NOT NULL,
                PRIMARY KEY (lead_hash, captured_month)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cohort_month ON lead_cohort_snapshots(captured_month, captured_at)")

        # Pillar 4: Hourly Sweet-Lead Radar, Connected Outcomes & Hourly Sync Audit
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS radar_leads (
                lead_hash TEXT PRIMARY KEY,
                lead_name TEXT DEFAULT '',
                lead_url TEXT DEFAULT '',
                product TEXT DEFAULT '',
                stage TEXT DEFAULT '',
                current_owner TEXT DEFAULT '',
                last_activity_at TEXT DEFAULT '',
                sweetness_signals TEXT DEFAULT '',
                reactivation_count INTEGER DEFAULT 0,
                quality_score INTEGER DEFAULT 0,
                tat_window_hours INTEGER DEFAULT 24,
                tat_expires_at TEXT DEFAULT '',
                auto_acquire_status TEXT DEFAULT 'WATCHING',
                acquire_note TEXT DEFAULT '',
                first_seen_at TEXT DEFAULT '',
                last_hourly_check TEXT DEFAULT '',
                synced_to_sheet INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS connected_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                logged_at TEXT NOT NULL,
                date_str TEXT NOT NULL,
                rep_name TEXT DEFAULT 'PrimaryRep',
                lead_hash TEXT NOT NULL,
                lead_name TEXT DEFAULT '',
                lead_url TEXT DEFAULT '',
                product TEXT DEFAULT '',
                call_duration_sec INTEGER DEFAULT 0,
                call_type TEXT DEFAULT 'Connected',
                conversation_outcome TEXT DEFAULT '',
                verdict_bucket TEXT DEFAULT '',
                background_pain_points TEXT DEFAULT '',
                why_worked TEXT DEFAULT '',
                next_followup_at TEXT DEFAULT '',
                followup_status TEXT DEFAULT 'OPEN',
                source TEXT DEFAULT 'BOT',
                synced_to_sheet INTEGER DEFAULT 0,
                UNIQUE (lead_hash, date_str)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hourly_sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_at TEXT NOT NULL,
                status TEXT NOT NULL,
                personal_leads INTEGER DEFAULT 0,
                radar_scanned INTEGER DEFAULT 0,
                radar_matched INTEGER DEFAULT 0,
                acquired INTEGER DEFAULT 0,
                skipped_owner_active INTEGER DEFAULT 0,
                connected_logged INTEGER DEFAULT 0,
                sheet_status TEXT DEFAULT '',
                duration_ms INTEGER DEFAULT 0,
                note TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                loop TEXT NOT NULL,
                level TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL,
                duration_ms INTEGER
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_ts ON audit_events(ts)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS call_stage_dedup (
                lead_key TEXT NOT NULL,
                date_str TEXT NOT NULL,
                call_sig TEXT NOT NULL,
                staged_at TEXT NOT NULL,
                PRIMARY KEY (lead_key, date_str, call_sig)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lead_states (
                lead_id TEXT PRIMARY KEY,
                lead_url TEXT DEFAULT '',
                state TEXT NOT NULL,
                session_id TEXT NOT NULL,
                call_connected_in_session INTEGER DEFAULT 0,
                last_browser_activity_at TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_alerts (
                alert_key TEXT PRIMARY KEY,
                lead_id TEXT,
                session_id TEXT,
                alert_type TEXT,
                attempt_count INT,
                last_sent_at TEXT
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS canonical_leads (
                canonical_key TEXT PRIMARY KEY,
                lead_id TEXT DEFAULT '',
                name TEXT DEFAULT '',
                phone_masked TEXT DEFAULT '',
                role_background TEXT DEFAULT '',
                target_program TEXT DEFAULT '',
                superleap_json TEXT DEFAULT '[]',
                dora_json TEXT DEFAULT '[]',
                updated_at TEXT DEFAULT ''
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_summary_cache (
                canonical_key TEXT NOT NULL,
                activity_hash TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (canonical_key, activity_hash)
            )
            """
        )

        default_events = [
            (
                "stolen_lead_alert",
                "Anti-Theft Alert (Lead Reassigned)",
                "Fires when a lead previously owned by you changes to another rep on the Reactive board.",
                "INSTANT",
                "CRITICAL",
                0,
            ),
            (
                "system_health",
                "Browser / Session Health Alerts",
                "Single non-spammy alert if Chrome port 9222 disconnects or CRM session needs sign-in.",
                "INSTANT",
                "CRITICAL",
                0,
            ),
            (
                "lead_sniped",
                "Out-of-TAT Reactive Lead Sniped",
                "Receipt when the 5-min sniper transfers an eligible out-of-TAT reactive lead to you and posts TC.",
                "INSTANT",
                "HIGH",
                1,
            ),
            (
                "own_reactive_tc",
                "Own Reactive Lead Protected (TC)",
                "Receipt when one of your own leads enters Reactive and the bot posts TC protection.",
                "INSTANT",
                "NORMAL",
                1,
            ),
            (
                "telephony_connected_stage",
                "Telephony Connected Call Ready (<3m / >=3m)",
                "Card sent when an undisposed connected call is staged with 1-tap override buttons.",
                "INSTANT",
                "HIGH",
                1,
            ),
            (
                "auto_dnp_stage",
                "Outbound Not Connected (Auto-DNP)",
                "Card sent when an unconnected 0s call is staged/logged as DNP 1..5.",
                "INSTANT",
                "NORMAL",
                1,
            ),
            (
                "manual_voice_stage",
                "Voice / Text Disposition Receipt",
                "Confirmation card sent in response to your direct Telegram voice/text notes.",
                "INSTANT",
                "HIGH",
                1,
            ),
            (
                "followup_reminder",
                "Scheduled Follow-Up Due Reminder",
                "1-time ping when a lead's scheduled callback timestamp arrives.",
                "INSTANT",
                "HIGH",
                0,
            ),
        ]
        now_seed = datetime.now().isoformat()
        for ek, lbl, desc, d_mode, prio, inc_shot in default_events:
            conn.execute(
                """
                INSERT OR IGNORE INTO notification_preferences (
                    event_key, label, description, delivery_mode, priority, include_screenshot, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ek, lbl, desc, d_mode, prio, inc_shot, now_seed),
            )

        conn.execute(
            """
            INSERT OR IGNORE INTO notification_global_config (
                id, quiet_hours_enabled, quiet_hours_start, quiet_hours_end,
                allow_critical_in_quiet_hours, digest_interval_minutes, updated_at
            ) VALUES (1, ?, ?, ?, 1, 30, ?)
            """,
            (
                1 if getattr(config, "QUIET_HOURS_ENABLED", True) else 0,
                getattr(config, "QUIET_HOURS_START", "21:00"),
                getattr(config, "QUIET_HOURS_END", "09:00"),
                now_seed,
            ),
        )


def make_short_id(lead_key: str) -> str:
    """Generates a 10-char deterministic hex ID safe for Telegram 64-byte callback_data."""
    return hashlib.sha1((lead_key or "").encode("utf-8")).hexdigest()[:10]


def mask_phone_tail(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return f"••{digits[-4:]}" if len(digits) >= 4 else "••--"


def assign_or_get_daily_code(lead_key: str) -> str:
    """
    Assigns a clean, human-friendly daily variable (`#1`, `#2`, `#3`...) to each lead
    touched today so voice/text notes can reference `#2` unambiguously with zero PII!
    """
    if not lead_key:
        return ""
    init_db()
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        row = conn.execute(
            "SELECT daily_code, daily_code_date FROM tracked_leads WHERE lead_key = ?",
            (lead_key,),
        ).fetchone()
        if row and row["daily_code"] and row["daily_code_date"] == today_str:
            return row["daily_code"]

        existing_codes = conn.execute(
            "SELECT daily_code FROM tracked_leads WHERE daily_code_date = ? AND daily_code != ''",
            (today_str,),
        ).fetchall()
        max_num = 0
        for r in existing_codes:
            c_txt = (r["daily_code"] or "").lstrip("#L")
            if c_txt.isdigit():
                max_num = max(max_num, int(c_txt))
        new_code = f"#{max_num + 1}"
        if row:
            conn.execute(
                "UPDATE tracked_leads SET daily_code = ?, daily_code_date = ? WHERE lead_key = ?",
                (new_code, today_str, lead_key),
            )
        return new_code


def get_my_candidate_leads_today(limit: int = 20) -> list[dict]:
    """Returns today's active/visited leads with `#1..#N` codes for `/calls` & voice disambiguation."""
    init_db()
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tracked_leads
            WHERE lead_url != ''
              AND (last_seen_at LIKE ? OR daily_code_date = ? OR ever_owned_by_me = 1)
            ORDER BY last_seen_at DESC
            LIMIT ?
            """,
            (f"{today_str}%", today_str, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if not d.get("daily_code") or d.get("daily_code_date") != today_str:
            d["daily_code"] = assign_or_get_daily_code(d["lead_key"])
        d["masked_phone"] = mask_phone_tail(d.get("lead_phone") or "")
        out.append(d)
    return out


def resolve_lead_reference_from_note(raw_note: str, open_lead_tabs: Optional[list[dict]] = None) -> dict:
    """
    Determines WHICH lead a voice/text note is talking about so notes NEVER land on the wrong lead!
    Supports:
      1. Short Code at start or anywhere: `#2 ...`, `lead #2 ...`, `L2 ...`
      2. Last-4 Phone Digits: `0102 ...` or `ending 0102`
      3. Lead Name prefix or mention: `For Rohan, ...`, `Rohan Kulkarni: ...`, `Aarav connected ...`
    Returns:
      - `status`: "EXACT" | "AMBIGUOUS" | "UNSPECIFIED"
      - `lead`: matched lead dict (if EXACT)
      - `candidates`: list of candidate lead dicts (if AMBIGUOUS)
      - `cleaned_note`: `raw_note` with the `#2` / `For <Name>:` addressing prefix stripped out
    """
    import re as _re

    text = (raw_note or "").strip()
    open_lead_tabs = open_lead_tabs or []

    # Merge open tabs + today's DB leads into unified candidate pool keyed by normalized lead_key
    pool_by_key: dict[str, dict] = {}
    for tab in open_lead_tabs:
        lk = normalize_lead_key(tab.get("lead_url", ""), tab.get("lead_phone", ""), tab.get("lead_name", ""))
        code = assign_or_get_daily_code(lk)
        pool_by_key[lk] = {
            "lead_key": lk,
            "short_id": make_short_id(lk),
            "daily_code": code,
            "lead_name": tab.get("lead_name") or "Open Lead",
            "lead_phone": tab.get("lead_phone") or "",
            "masked_phone": mask_phone_tail(tab.get("lead_phone") or ""),
            "lead_url": tab.get("lead_url") or "",
            "is_open_tab": True,
        }

    for db_ld in get_my_candidate_leads_today(limit=30):
        lk = db_ld["lead_key"]
        if lk not in pool_by_key:
            pool_by_key[lk] = {
                "lead_key": lk,
                "short_id": db_ld.get("short_id") or make_short_id(lk),
                "daily_code": db_ld.get("daily_code") or assign_or_get_daily_code(lk),
                "lead_name": db_ld.get("lead_name") or "Lead",
                "lead_phone": db_ld.get("lead_phone") or "",
                "masked_phone": mask_phone_tail(db_ld.get("lead_phone") or ""),
                "lead_url": db_ld.get("lead_url") or "",
                "is_open_tab": False,
            }
        else:
            if not pool_by_key[lk]["lead_phone"] and db_ld.get("lead_phone"):
                pool_by_key[lk]["lead_phone"] = db_ld["lead_phone"]
                pool_by_key[lk]["masked_phone"] = mask_phone_tail(db_ld["lead_phone"])

    candidates = list(pool_by_key.values())
    if not text:
        return {"status": "UNSPECIFIED", "lead": None, "candidates": candidates, "cleaned_note": text}

    # 1. Check explicit `#N` or `lead #N` or `L<N>` code!
    m_code = _re.match(
        r"^\s*(?:for\s+)?(?:lead\s*)?(?:#|L)(\d{1,3})\b[\s,:\-]*", text, flags=_re.IGNORECASE
    )
    if not m_code:
        m_code = _re.search(r"(?:^|\s)#(\d{1,3})\b", text)
    if m_code:
        wanted_code = f"#{int(m_code.group(1))}"
        cleaned = _re.sub(
            r"^\s*(?:for\s+)?(?:lead\s*)?(?:#|L)\d{1,3}\b[\s,:\-]*", "", text, flags=_re.IGNORECASE
        ).strip()
        cleaned = _re.sub(rf"\b#{int(m_code.group(1))}\b", "", cleaned).strip()
        for c in candidates:
            if c.get("daily_code") == wanted_code:
                return {"status": "EXACT", "lead": c, "candidates": [c], "cleaned_note": cleaned or text}

    # 2. Check 4-digit phone tail at start or "ending 1234"
    m_tail = _re.match(r"^\s*(?:lead\s+|ending\s+)?(\d{4})\b[\s,:\-]+(.*)$", text, flags=_re.IGNORECASE | _re.DOTALL)
    if m_tail:
        tail4 = m_tail.group(1)
        rest = m_tail.group(2).strip()
        tail_matches = [
            c for c in candidates
            if "".join(ch for ch in (c.get("lead_phone") or "") if ch.isdigit()).endswith(tail4)
        ]
        if len(tail_matches) == 1:
            return {"status": "EXACT", "lead": tail_matches[0], "candidates": tail_matches, "cleaned_note": rest or text}
        if len(tail_matches) > 1:
            return {"status": "AMBIGUOUS", "lead": None, "candidates": tail_matches, "cleaned_note": rest or text}

    # 3. Check Lead Name mention (explicit "for <Name>," / "<Name>:" OR matching known candidate names!)
    lower_txt = text.lower()
    full_matches = []
    first_name_matches = []

    stop_names = {
        "lead", "unknown", "visited", "targeted", "current", "active", "sample",
        "connected", "qualified", "pipeline", "tomorrow", "today", "pocket", "follow",
    }

    for c in candidates:
        cname = (c.get("lead_name") or "").strip()
        cname_low = cname.lower()
        if not cname_low or cname_low in ("unknown lead", "visited lead", "targeted lead", "lead"):
            continue
        if len(cname_low) >= 3 and _re.search(rf"\b{_re.escape(cname_low)}\b", lower_txt):
            full_matches.append((len(cname_low), c, cname))
            continue
        parts = [p for p in _re.split(r"\s+", cname) if len(p) >= 3 and p.lower() not in stop_names]
        if parts:
            first_tok = parts[0]
            # Match first name if it appears in the first 50 chars or after "for " / "with "
            head_slice = lower_txt[:60]
            if _re.search(rf"\b{_re.escape(first_tok.lower())}\b", head_slice):
                first_name_matches.append((len(first_tok), c, first_tok))

    def _strip_leading_name(raw_s: str, matched_label: str) -> str:
        pat = rf"^\s*(?:for|with|lead|about)?\s*{_re.escape(matched_label)}\s*[,:\-\|]+\s*"
        s2 = _re.sub(pat, "", raw_s, flags=_re.IGNORECASE).strip()
        if s2 != raw_s:
            return s2
        pat2 = rf"^\s*(?:for|lead)\s+{_re.escape(matched_label)}\b\s*"
        return _re.sub(pat2, "", raw_s, flags=_re.IGNORECASE).strip() or raw_s

    if full_matches:
        full_matches.sort(key=lambda x: x[0], reverse=True)
        unique_c = list({m[1]["lead_key"]: m for m in full_matches}.values())
        if len(unique_c) == 1:
            _, chosen, lbl = unique_c[0]
            return {"status": "EXACT", "lead": chosen, "candidates": [chosen], "cleaned_note": _strip_leading_name(text, lbl)}
        return {
            "status": "AMBIGUOUS",
            "lead": None,
            "candidates": [m[1] for m in unique_c],
            "cleaned_note": text,
        }

    if first_name_matches:
        unique_fn = list({m[1]["lead_key"]: m for m in first_name_matches}.values())
        if len(unique_fn) == 1:
            _, chosen, lbl = unique_fn[0]
            return {"status": "EXACT", "lead": chosen, "candidates": [chosen], "cleaned_note": _strip_leading_name(text, lbl)}
        return {
            "status": "AMBIGUOUS",
            "lead": None,
            "candidates": [m[1] for m in unique_fn],
            "cleaned_note": text,
        }

    return {"status": "UNSPECIFIED", "lead": None, "candidates": candidates, "cleaned_note": text}


def is_me(owner_name: Optional[str]) -> bool:
    """
    Strictly verifies whether `owner_name` is YOU (`config.CRM_OWNER_NAME` / `config.CRM_OWNER_EMAIL`).
    Never matches other reps, single-letter initials, or partial substrings inside your name.
    """
    if not owner_name or not config.CRM_OWNER_NAME:
        return False
    import re as _re

    my_name = " ".join(config.CRM_OWNER_NAME.strip().lower().split())
    if not my_name or "your_crm_owner" in my_name:
        return False
    my_email = (config.CRM_OWNER_EMAIL or "").strip().lower()

    raw_cand = " ".join(owner_name.strip().split())
    # Strip SuperLeap single-letter avatar prefix (e.g. "V First Last" -> "First Last")
    raw_cand = _re.sub(r"^[A-Za-z]\s+(?=[A-Za-z]{2,})", "", raw_cand)
    has_ellipsis = raw_cand.endswith("...") or raw_cand.endswith("…")
    cand = raw_cand.rstrip(".…").strip().lower()
    if not cand:
        return False

    if cand == my_name:
        return True
    if my_email and (cand == my_email or my_email in cand):
        return True
    if len(my_name) >= 5 and _re.search(rf"\b{_re.escape(my_name)}\b", cand):
        return True
    # Handle SuperLeap Smartboard cell truncation ONLY when ellipsis is present and includes first name + last initial
    if has_ellipsis and len(cand) >= 6 and my_name.startswith(cand) and " " in cand:
        return True
    return False


def normalize_lead_key(lead_url: str = "", lead_phone: str = "", lead_name: str = "") -> str:
    """Builds a stable unique key for a lead across filter scans (strips #hash and ?query)."""
    if lead_url:
        clean_url = lead_url.split("#")[0].split("?")[0].rstrip("/").lower()
        if clean_url and not clean_url.endswith("/leads"):
            return f"url:{clean_url}"
    if lead_phone:
        digits = "".join(ch for ch in lead_phone if ch.isdigit())[-10:]
        if len(digits) >= 8:
            return f"phone:{digits}"
    clean_name = " ".join((lead_name or "unknown").lower().split())
    return f"name:{clean_name}"


def get_lead_by_short_id(short_id: str) -> Optional[dict]:
    init_db()
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM tracked_leads WHERE short_id = ? LIMIT 1", (short_id,)
        ).fetchone()
        if row:
            return dict(row)
        # Fallback scan if rows predated short_id column
        all_rows = conn.execute("SELECT * FROM tracked_leads").fetchall()
        for r in all_rows:
            if make_short_id(r["lead_key"]) == short_id:
                conn.execute(
                    "UPDATE tracked_leads SET short_id = ? WHERE lead_key = ?",
                    (short_id, r["lead_key"]),
                )
                return dict(r)
    return None


def should_mark_tc_on_own_lead(lead_key: str, cooldown_hours: float = 12.0) -> bool:
    """Returns True if we haven't marked `TC` on this own reactivated lead within `cooldown_hours`."""
    init_db()
    with db_session() as conn:
        row = conn.execute(
            "SELECT last_tc_marked_at FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()
        if not row or not row["last_tc_marked_at"]:
            return True
        try:
            last_dt = datetime.fromisoformat(row["last_tc_marked_at"])
            return (datetime.now() - last_dt).total_seconds() >= cooldown_hours * 3600.0
        except Exception:
            return True


def mark_own_lead_tc_done(lead_key: str) -> None:
    init_db()
    now_iso = datetime.now().isoformat()
    with db_session() as conn:
        conn.execute(
            "UPDATE tracked_leads SET last_tc_marked_at = ?, last_seen_at = ? WHERE lead_key = ?",
            (now_iso, now_iso, lead_key),
        )


def record_my_active_lead(
    lead_name: str,
    lead_url: str = "",
    lead_phone: str = "",
    disposition: str = "",
    personal_notes: str = "",
    next_followup_at: str = "",
    actual_owner: str = "",
) -> str:
    """
    Called whenever you disposition a lead via voice/text/button.
    CRITICAL IDENTITY GUARD: Marks `ever_owned_by_me = 1` ONLY if `actual_owner` is empty or `is_me(actual_owner)`!
    Stores only masked last-4 phone digits (`••1234`) at rest for DPDP data minimization.
    """
    init_db()
    lead_key = normalize_lead_key(lead_url, lead_phone, lead_name)
    safe_phone = mask_phone_tail(lead_phone) if lead_phone else ""
    short_id = make_short_id(lead_key)
    now = datetime.now().isoformat()
    truly_mine = is_me(actual_owner) if actual_owner.strip() else True
    eff_owner = (config.CRM_OWNER_NAME or "Me") if truly_mine else actual_owner.strip()
    ever_flag = 1 if truly_mine else 0
    reminder_flag = 0 if (next_followup_at and truly_mine) else 1

    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()

        if existing:
            conn.execute(
                """
                UPDATE tracked_leads
                SET short_id = ?,
                    lead_name = COALESCE(NULLIF(?, ''), lead_name),
                    lead_phone = COALESCE(NULLIF(?, ''), lead_phone),
                    lead_url = COALESCE(NULLIF(?, ''), lead_url),
                    previous_owner = current_owner,
                    current_owner = ?,
                    ever_owned_by_me = ?,
                    disposition_tag = COALESCE(NULLIF(?, ''), disposition_tag),
                    personal_notes = COALESCE(NULLIF(?, ''), personal_notes),
                    next_followup_at = ?,
                    reminder_sent = ?,
                    last_seen_at = ?
                WHERE lead_key = ?
                """,
                (
                    short_id,
                    lead_name,
                    safe_phone,
                    lead_url,
                    eff_owner,
                    ever_flag,
                    disposition,
                    personal_notes,
                    next_followup_at if truly_mine else "",
                    reminder_flag,
                    now,
                    lead_key,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, short_id, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event,
                    personal_notes, next_followup_at, reminder_sent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Just now', 0.0, ?, ?, '', ?, ?, ?)
                """,
                (
                    lead_key,
                    short_id,
                    lead_name,
                    safe_phone,
                    lead_url,
                    eff_owner,
                    eff_owner,
                    ever_flag,
                    disposition,
                    now,
                    now,
                    personal_notes,
                    next_followup_at if truly_mine else "",
                    reminder_flag,
                ),
            )
    assign_or_get_daily_code(lead_key)
    return lead_key


def get_due_followup_reminders() -> list[dict]:
    """Returns leads whose scheduled follow-up time has arrived and haven't been reminded yet."""
    init_db()
    now_iso = datetime.now().isoformat()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tracked_leads
            WHERE ever_owned_by_me = 1
              AND reminder_sent = 0
              AND next_followup_at != ''
              AND next_followup_at <= ?
            """,
            (now_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_reminder_sent(lead_key: str) -> None:
    init_db()
    with db_session() as conn:
        conn.execute(
            "UPDATE tracked_leads SET reminder_sent = 1 WHERE lead_key = ?",
            (lead_key,),
        )


def was_history_visit_already_checked(lead_url: str, visit_iso: str) -> bool:
    """Returns True if we already inspected this lead URL at or after `visit_iso`."""
    init_db()
    lead_key = normalize_lead_key(lead_url=lead_url)
    with db_session() as conn:
        row = conn.execute(
            "SELECT last_dnp_checked_visit FROM tracked_leads WHERE lead_key = ?",
            (lead_key,),
        ).fetchone()
        if not row or not row["last_dnp_checked_visit"]:
            return False
        return row["last_dnp_checked_visit"] >= visit_iso


def mark_history_visit_checked(
    lead_url: str,
    visit_iso: str,
    lead_name: str = "",
    lead_phone: str = "",
    current_owner: str = "",
) -> None:
    """
    Marks a visited lead URL as checked for pending DNP disposition.
    NEVER auto-targets another rep's lead (`is_target = 0`) and NEVER marks another rep's lead as yours!
    """
    init_db()
    lead_key = normalize_lead_key(lead_url=lead_url, lead_phone=lead_phone, lead_name=lead_name)
    safe_phone = mask_phone_tail(lead_phone) if lead_phone else ""
    short_id = make_short_id(lead_key)
    now = datetime.now().isoformat()
    owned_by_me = 1 if is_me(current_owner) else 0

    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()
        if existing:
            new_ever_mine = (
                1 if owned_by_me else (0 if current_owner.strip() else int(existing["ever_owned_by_me"] or 0))
            )
            conn.execute(
                """
                UPDATE tracked_leads
                SET short_id = ?,
                    lead_name = COALESCE(NULLIF(?, ''), lead_name),
                    lead_phone = COALESCE(NULLIF(?, ''), lead_phone),
                    lead_url = COALESCE(NULLIF(?, ''), lead_url),
                    current_owner = COALESCE(NULLIF(?, ''), current_owner),
                    ever_owned_by_me = ?,
                    last_dnp_checked_visit = ?,
                    last_seen_at = ?
                WHERE lead_key = ?
                """,
                (short_id, lead_name, safe_phone, lead_url, current_owner, new_ever_mine, visit_iso, now, lead_key),
            )
        else:
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, short_id, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event,
                    is_target, last_dnp_checked_visit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', 0.0, ?, ?, '', 0, ?)
                """,
                (
                    lead_key,
                    short_id,
                    lead_name or "Visited Lead",
                    safe_phone,
                    lead_url,
                    current_owner,
                    current_owner,
                    owned_by_me,
                    now,
                    now,
                    visit_iso,
                ),
            )
    if owned_by_me or not current_owner.strip():
        assign_or_get_daily_code(lead_key)


def add_targeted_lead(lead_url: str, lead_name: str = "Targeted Lead", notes: str = "") -> str:
    """Adds a specific SuperLeap lead URL to the Target Watchlist for out-of-TAT acquisition."""
    init_db()
    clean_url = lead_url.split("?")[0].rstrip("/")
    lead_key = normalize_lead_key(lead_url=clean_url, lead_name=lead_name)
    short_id = make_short_id(lead_key)
    now = datetime.now().isoformat()

    with db_session() as conn:
        existing = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE tracked_leads
                SET short_id = ?,
                    is_target = 1,
                    lead_url = ?,
                    personal_notes = COALESCE(NULLIF(?, ''), personal_notes),
                    last_seen_at = ?
                WHERE lead_key = ?
                """,
                (short_id, clean_url, notes, now, lead_key),
            )
        else:
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, short_id, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event,
                    personal_notes, is_target
                ) VALUES (?, ?, ?, '', ?, '', '', 0, 'Targeted', '', 0.0, ?, ?, '', ?, 1)
                """,
                (lead_key, short_id, lead_name, clean_url, now, now, notes),
            )
    return lead_key


def get_targeted_and_reassigned_leads() -> list[dict]:
    """
    Returns all leads that should be directly checked by the 5-minute Lead Acquirer:
      1. Leads explicitly targeted (`is_target = 1`) and not yet owned by you
      2. Leads that used to be yours (`ever_owned_by_me = 1`) but were reassigned to someone else
    """
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tracked_leads
            WHERE lead_url != ''
              AND (is_target = 1 OR ever_owned_by_me = 1)
            ORDER BY last_seen_at DESC
            LIMIT 40
            """
        ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            if not is_me(d.get("current_owner")):
                results.append(d)
        return results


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
      - `transition`: None | "STOLEN_FROM_ME" | "CAPTURED_BY_ME" | "NEW_MY_REACTIVATED" | "MY_REACTIVATED"
    """
    init_db()
    lead_key = normalize_lead_key(lead_url, lead_phone, lead_name)
    short_id = make_short_id(lead_key)
    now = datetime.now().isoformat()
    owned_by_me_now = is_me(current_owner)

    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)
        ).fetchone()

        if not row:
            ever_mine = 1 if owned_by_me_now else 0
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, short_id, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, last_activity_raw, idle_hours,
                    first_seen_at, last_seen_at, last_notified_event
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    lead_key,
                    short_id,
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
            return {
                "lead_key": lead_key,
                "short_id": short_id,
                "is_new": True,
                "owned_by_me_now": owned_by_me_now,
                "ever_owned_by_me": bool(ever_mine),
                "previous_owner": current_owner,
                "transition": "NEW_MY_REACTIVATED" if owned_by_me_now else None,
                "last_notified_event": "",
            }

        prev_owner = row["current_owner"] or ""
        # STRICT IDENTITY RULE: Only alert STOLEN_FROM_ME when `prev_owner` was ACTUALLY YOU (`CRM_OWNER_NAME`)
        # and `current_owner` changed to someone else! Never treat another rep's lead as yours!
        was_currently_mine = is_me(prev_owner)
        ever_mine = 1 if owned_by_me_now else (1 if (was_currently_mine and not current_owner) else 0)
        last_notified = row["last_notified_event"] or ""
        safe_phone = mask_phone_tail(lead_phone) if lead_phone else ""

        transition = None
        if was_currently_mine and not owned_by_me_now and current_owner:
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
                    (now, lead_key, lead_name, lead_url, config.CRM_OWNER_NAME or prev_owner, current_owner, disposition_tag),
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
        elif owned_by_me_now:
            transition = "MY_REACTIVATED"

        conn.execute(
            """
            UPDATE tracked_leads
            SET short_id = ?,
                lead_name = COALESCE(NULLIF(?, ''), lead_name),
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
                short_id,
                lead_name,
                safe_phone,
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

        return {
            "lead_key": lead_key,
            "short_id": short_id,
            "is_new": False,
            "owned_by_me_now": owned_by_me_now,
            "ever_owned_by_me": bool(ever_mine),
            "previous_owner": prev_owner,
            "transition": transition,
            "last_notified_event": last_notified,
        }


def mark_notified(lead_key: str, event_signature: str) -> None:
    init_db()
    with db_session() as conn:
        conn.execute(
            "UPDATE tracked_leads SET last_notified_event = ? WHERE lead_key = ?",
            (event_signature, lead_key),
        )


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
    with db_session() as conn:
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
                is_target = 0,
                last_tc_marked_at = ?,
                last_notified_event = ?,
                last_seen_at = ?
            WHERE lead_key = ?
            """,
            (to_owner, now, event_sig, now, lead_key),
        )


# ============================================================================
# UPTIME TRACKER & DAILY ACTION LOGBOOK ENGINE
# ============================================================================
def format_duration_hms(total_seconds: float) -> str:
    secs = max(0, int(total_seconds))
    hrs, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {s}s"
    if mins > 0:
        return f"{mins}m {s}s"
    return f"{s}s"


def start_uptime_session(session_id: str, sleep_lock_active: bool = True) -> None:
    init_db()
    now = datetime.now()
    with db_session() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO daemon_uptime_sessions (
                session_id, date_str, started_at, last_heartbeat_at,
                active_seconds, dnp_sweeps, sniper_sweeps, actions_performed, sleep_lock_active
            ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, ?)
            """,
            (
                session_id,
                now.strftime("%Y-%m-%d"),
                now.isoformat(),
                now.isoformat(),
                1 if sleep_lock_active else 0,
            ),
        )


def record_heartbeat(
    session_id: str,
    started_at: datetime,
    dnp_sweep_inc: int = 0,
    sniper_sweep_inc: int = 0,
    actions_inc: int = 0,
    sleep_lock_active: bool = True,
) -> None:
    init_db()
    now = datetime.now()
    elapsed = max(0, int((now - started_at).total_seconds()))
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM daemon_uptime_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            start_uptime_session(session_id, sleep_lock_active)
        conn.execute(
            """
            UPDATE daemon_uptime_sessions
            SET last_heartbeat_at = ?,
                active_seconds = ?,
                dnp_sweeps = dnp_sweeps + ?,
                sniper_sweeps = sniper_sweeps + ?,
                actions_performed = actions_performed + ?,
                sleep_lock_active = ?
            WHERE session_id = ?
            """,
            (
                now.isoformat(),
                elapsed,
                dnp_sweep_inc,
                sniper_sweep_inc,
                actions_inc,
                1 if sleep_lock_active else 0,
                session_id,
            ),
        )


def get_uptime_report(session_id: str, started_at: datetime) -> dict:
    init_db()
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    current_secs = max(0, int((now - started_at).total_seconds()))

    with db_session() as conn:
        # Ensure current session row reflects latest second count
        conn.execute(
            """
            UPDATE daemon_uptime_sessions
            SET last_heartbeat_at = ?, active_seconds = ?
            WHERE session_id = ?
            """,
            (now.isoformat(), current_secs, session_id),
        )
        rows_today = conn.execute(
            "SELECT * FROM daemon_uptime_sessions WHERE date_str = ?", (today_str,)
        ).fetchall()

    total_today_secs = sum(int(r["active_seconds"] or 0) for r in rows_today)
    if not rows_today:
        total_today_secs = current_secs

    dnp_sweeps_today = sum(int(r["dnp_sweeps"] or 0) for r in rows_today)
    sniper_sweeps_today = sum(int(r["sniper_sweeps"] or 0) for r in rows_today)
    actions_today = sum(int(r["actions_performed"] or 0) for r in rows_today)
    sleep_lock = any(bool(r["sleep_lock_active"]) for r in rows_today)

    return {
        "date_str": today_str,
        "started_at_iso": started_at.strftime("%I:%M:%S %p"),
        "current_session_seconds": current_secs,
        "current_session_human": format_duration_hms(current_secs),
        "cumulative_today_seconds": max(total_today_secs, current_secs),
        "cumulative_today_human": format_duration_hms(max(total_today_secs, current_secs)),
        "sessions_count_today": max(1, len(rows_today)),
        "dnp_sweeps_today": dnp_sweeps_today,
        "sniper_sweeps_today": sniper_sweeps_today,
        "actions_today": actions_today,
        "sleep_lock_active": sleep_lock,
    }


def log_bot_action(
    loop_source: str,
    action_type: str,
    lead_name: str,
    lead_url: str = "",
    lead_phone: str = "",
    summary: str = "",
    run_mode: str = "",
    verified_status: str = "VERIFIED",
    verification_proof: str = "",
    sheets_status: str = "",
) -> int:
    """
    Records a structured bot action in SQLite `action_logbook` AND updates today's
    human-readable Markdown logbook in `training_vault/logbooks/YYYY-MM-DD.md` (gitignored).
    """
    init_db()
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    run_mode = run_mode or config.RUN_MODE
    safe_phone = mask_phone_tail(lead_phone) if lead_phone else ""

    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO action_logbook (
                timestamp, date_str, loop_source, action_type,
                lead_name, lead_url, lead_phone, summary,
                run_mode, verified_status, verification_proof, sheets_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now.isoformat(),
                date_str,
                loop_source,
                action_type,
                lead_name,
                lead_url,
                safe_phone,
                summary,
                run_mode,
                verified_status,
                verification_proof,
                sheets_status,
            ),
        )
        entry_id = int(cur.lastrowid or 0)

    try:
        export_daily_markdown_logbook(date_str)
    except Exception:
        pass
    return entry_id


def get_daily_logbook_summary(date_str: Optional[str] = None) -> dict:
    """Builds a full executive summary of everything the bot performed & verified on `date_str`."""
    init_db()
    target_date = date_str or datetime.now().strftime("%Y-%m-%d")

    with db_session() as conn:
        entries = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM action_logbook WHERE date_str = ? ORDER BY id ASC",
                (target_date,),
            ).fetchall()
        ]
        stolen_today = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM ownership_events WHERE event_type = 'STOLEN_FROM_ME' AND timestamp LIKE ?",
                (f"{target_date}%",),
            ).fetchall()
        ]

    counts = {
        "total_actions": len(entries),
        "verified_count": sum(1 for e in entries if e["verified_status"] == "VERIFIED"),
        "staged_count": sum(1 for e in entries if e["verified_status"] in ("STAGED", "BLOCKED_DRYRUN")),
        "mismatch_count": sum(1 for e in entries if e["verified_status"] in ("MISMATCH", "FAILED")),
        "sniped_leads": sum(1 for e in entries if e["action_type"] == "LEAD_SNIPED"),
        "own_tc_protected": sum(1 for e in entries if e["action_type"] == "OWN_REACTIVATED_TC"),
        "auto_dnps": sum(1 for e in entries if e["action_type"] in ("AUTO_DNP", "DNP_OVERRIDE")),
        "connected_disps": sum(1 for e in entries if e["action_type"] == "CONNECTED_DISP"),
        "reminders_sent": sum(1 for e in entries if e["action_type"] == "FOLLOWUP_REMINDER"),
        "stolen_alerts": len(stolen_today),
    }

    return {
        "date_str": target_date,
        "counts": counts,
        "entries": entries,
        "stolen_today": stolen_today,
    }


def export_daily_markdown_logbook(date_str: Optional[str] = None) -> str:
    """Writes a clean daily executive summary Markdown file inside gitignored `training_vault/logbooks/`."""
    data = get_daily_logbook_summary(date_str)
    target_date = data["date_str"]
    c = data["counts"]

    log_dir = os.path.join(os.path.abspath(config.TRAINING_VAULT_DIR), "logbooks")
    os.makedirs(log_dir, exist_ok=True)
    md_path = os.path.join(log_dir, f"logbook_{target_date}.md")

    lines = [
        f"# LeapFar Daily Operations Logbook — {target_date}",
        "",
        "## Executive Scorecard",
        f"- **Total Actions Executed/Staged:** {c['total_actions']}",
        f"- **Double-Checked & Verified Live:** {c['verified_count']}",
        f"- **Staged / Dry-Run:** {c['staged_count']}",
        f"- **Verification Mismatches / Failures:** {c['mismatch_count']}",
        f"- **Out-of-TAT Leads Sniped (Owner + TC):** {c['sniped_leads']}",
        f"- **Own Reactive Leads Protected (TC):** {c['own_tc_protected']}",
        f"- **Auto-DNP Dispositions:** {c['auto_dnps']}",
        f"- **Connected Call Dispositions:** {c['connected_disps']}",
        f"- **Follow-Up Reminders Fired:** {c['reminders_sent']}",
        f"- **Anti-Theft Alerts:** {c['stolen_alerts']}",
        "",
        "## Chronological Action & Verification Ledger",
        "| Time | Action | Lead | Mode | Double-Check Status | Verification Proof |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for e in data["entries"]:
        t_short = e["timestamp"][11:19] if len(e["timestamp"]) >= 19 else e["timestamp"]
        lead_disp = f"[{e['lead_name']}]({e['lead_url']})" if e.get("lead_url") else e["lead_name"]
        proof = (e.get("verification_proof") or e.get("summary") or "").replace("|", "/")
        lines.append(
            f"| {t_short} | `{e['action_type']}` | {lead_disp} | `{e['run_mode']}` | **{e['verified_status']}** | {proof} |"
        )

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return md_path


def get_stats_summary() -> dict:
    init_db()
    with db_session() as conn:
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


# ============================================================================
# NOTIFICATION ROUTING & DASHBOARD SNAPSHOT ENGINE
# ============================================================================
VALID_DELIVERY_MODES = ("INSTANT", "DIGEST_BATCH", "SILENT_LOG_ONLY")


def get_notification_settings() -> dict:
    """Returns persisted global quiet-hours settings + per-event delivery rules."""
    init_db()
    with db_session() as conn:
        g_row = conn.execute("SELECT * FROM notification_global_config WHERE id = 1").fetchone()
        ev_rows = conn.execute(
            "SELECT * FROM notification_preferences ORDER BY rowid ASC"
        ).fetchall()

    g_dict = dict(g_row) if g_row else {
        "quiet_hours_enabled": 0,
        "quiet_hours_start": "23:30",
        "quiet_hours_end": "08:00",
        "allow_critical_in_quiet_hours": 1,
        "digest_interval_minutes": 30,
    }
    g_dict["quiet_hours_enabled"] = bool(g_dict.get("quiet_hours_enabled"))
    g_dict["allow_critical_in_quiet_hours"] = bool(g_dict.get("allow_critical_in_quiet_hours"))

    events = []
    for r in ev_rows:
        d = dict(r)
        d["include_screenshot"] = bool(d.get("include_screenshot"))
        events.append(d)

    return {"global": g_dict, "events": events}


def update_notification_settings(payload: dict) -> dict:
    """Updates global quiet-hours/digest config and/or individual event delivery modes."""
    init_db()
    now_iso = datetime.now().isoformat()
    g_in = payload.get("global") or {}
    events_in = payload.get("events") or []

    with db_session() as conn:
        if g_in:
            q_en = 1 if g_in.get("quiet_hours_enabled") else 0
            q_start = str(g_in.get("quiet_hours_start") or "23:30").strip()[:5]
            q_end = str(g_in.get("quiet_hours_end") or "08:00").strip()[:5]
            allow_crit = 1 if g_in.get("allow_critical_in_quiet_hours", True) else 0
            dig_min = max(5, min(240, int(g_in.get("digest_interval_minutes") or 30)))
            conn.execute(
                """
                UPDATE notification_global_config
                SET quiet_hours_enabled = ?,
                    quiet_hours_start = ?,
                    quiet_hours_end = ?,
                    allow_critical_in_quiet_hours = ?,
                    digest_interval_minutes = ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (q_en, q_start, q_end, allow_crit, dig_min, now_iso),
            )

        for ev in events_in:
            ek = str(ev.get("event_key") or "").strip()
            mode = str(ev.get("delivery_mode") or "INSTANT").strip().upper()
            if not ek or mode not in VALID_DELIVERY_MODES:
                continue
            inc_shot = 1 if ev.get("include_screenshot", True) else 0
            conn.execute(
                """
                UPDATE notification_preferences
                SET delivery_mode = ?, include_screenshot = ?, updated_at = ?
                WHERE event_key = ?
                """,
                (mode, inc_shot, now_iso, ek),
            )

    return get_notification_settings()


def _is_within_quiet_hours(now_hm: str, start_hm: str, end_hm: str) -> bool:
    if not start_hm or not end_hm or start_hm == end_hm:
        return False
    if start_hm < end_hm:
        return start_hm <= now_hm < end_hm
    # Crosses midnight (e.g. 23:30 -> 08:00)
    return now_hm >= start_hm or now_hm < end_hm


def should_deliver_notification(event_key: str, now: Optional[datetime] = None) -> dict:
    """
    Evaluates whether a Telegram message for `event_key` should be sent right now
    or logged silently / held during quiet hours.
    """
    settings = get_notification_settings()
    g = settings["global"]
    ev_map = {e["event_key"]: e for e in settings["events"]}
    ev = ev_map.get(
        event_key,
        {"delivery_mode": "INSTANT", "priority": "NORMAL", "include_screenshot": True},
    )

    mode = ev["delivery_mode"]
    if mode == "SILENT_LOG_ONLY":
        return {"send_now": False, "mode": mode, "include_screenshot": False, "reason": "Muted to Silent Log"}

    now = now or datetime.now()
    # Explicit Quiet-Hours Exemption: 24/7 Reactive Watcher events ALWAYS deliver overnight!
    reactive_exempt_keys = {"lead_sniped", "own_reactive_tc", "stolen_lead_alert", "reactive_pick"}
    if g.get("quiet_hours_enabled") and event_key not in reactive_exempt_keys:
        now_hm = now.strftime("%H:%M")
        if _is_within_quiet_hours(now_hm, g["quiet_hours_start"], g["quiet_hours_end"]):
            is_crit = ev.get("priority") == "CRITICAL" and g.get("allow_critical_in_quiet_hours")
            if not is_crit:
                return {
                    "send_now": False,
                    "mode": mode,
                    "include_screenshot": bool(ev.get("include_screenshot", True)),
                    "reason": f"Suppressed during Quiet Hours ({g['quiet_hours_start']}–{g['quiet_hours_end']})",
                }

    allow_cloud_shot = bool(
        config.UPLOAD_CRM_SCREENSHOTS_TO_TELEGRAM and ev.get("include_screenshot", False)
    )
    return {
        "send_now": mode == "INSTANT",
        "mode": mode,
        "include_screenshot": allow_cloud_shot,
        "reason": "Allowed",
    }


def was_call_stage_sent_today(lead_url: str, call_sig: str = "default") -> bool:
    """
    Guarantees the bot NEVER sends duplicate staged cards for the same lead + call
    across 15-minute sweeps overnight, even if the user leaves the card unclicked while sleeping.
    """
    if not lead_url:
        return False
    init_db()
    lk = normalize_lead_key(lead_url=lead_url)
    today_str = datetime.now().strftime("%Y-%m-%d")
    sig = (call_sig or "default").strip()[:80]
    with db_session() as conn:
        row = conn.execute(
            "SELECT 1 FROM call_stage_dedup WHERE lead_key = ? AND date_str = ? AND call_sig = ? LIMIT 1",
            (lk, today_str, sig),
        ).fetchone()
    return row is not None


def mark_call_stage_sent_today(lead_url: str, call_sig: str = "default") -> None:
    if not lead_url:
        return
    init_db()
    lk = normalize_lead_key(lead_url=lead_url)
    today_str = datetime.now().strftime("%Y-%m-%d")
    sig = (call_sig or "default").strip()[:80]
    with db_session() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO call_stage_dedup (lead_key, date_str, call_sig, staged_at)
            VALUES (?, ?, ?, ?)
            """,
            (lk, today_str, sig, datetime.now().isoformat()),
        )


def was_dnp_logged_today(lead_url: str) -> bool:
    """
    Returns True if an Auto-DNP was ALREADY logged for `lead_url` on today's calendar date.
    Enforces max 1 DNP stage increment per calendar day (e.g. calling twice on the same day
    keeps the lead at DNP 1; it only advances to DNP 2 on a subsequent day).
    """
    if not lead_url:
        return False
    init_db()
    clean_url = lead_url.split("#")[0].split("?")[0].rstrip("/")
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT id FROM action_logbook
            WHERE date_str = ?
              AND action_type = 'AUTO_DNP'
              AND lead_url = ?
              AND verified_status NOT IN ('FAILED', 'BLOCKED_DRYRUN')
            LIMIT 1
            """,
            (today_str, clean_url),
        ).fetchone()
    return row is not None


def is_reactive_lead_excluded_today(lead_url: str, updated_at_sig: str = "") -> Optional[str]:
    """
    Returns the exclusion reason if `lead_url` was ALREADY checked today and found
    ineligible (taken by another rep, TC already posted, within TAT, or Converted).
    Automatically invalidates if `updated_at_sig` changes (a brand-new reactivation).
    """
    if not lead_url:
        return None
    init_db()
    lk = normalize_lead_key(lead_url=lead_url)
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        row = conn.execute(
            "SELECT updated_at_sig, reason FROM reactive_exclusions WHERE lead_key = ? AND date_str = ?",
            (lk, today_str),
        ).fetchone()
    if not row:
        return None
    if updated_at_sig and row["updated_at_sig"] and row["updated_at_sig"] != updated_at_sig:
        return None
    return row["reason"] or "Excluded today"


def exclude_reactive_lead_today(lead_url: str, reason: str, updated_at_sig: str = "") -> None:
    """Marks a lead as excluded from further Reactive Sniper scrutiny for the rest of today."""
    if not lead_url:
        return
    init_db()
    lk = normalize_lead_key(lead_url=lead_url)
    today_str = datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO reactive_exclusions (lead_key, date_str, updated_at_sig, reason, excluded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (lk, today_str, updated_at_sig or "", reason, datetime.now().isoformat()),
        )


def set_mission_abort(aborted: bool, reason: str = "") -> dict:
    """Persists the `/abort` kill-switch + feedback note in SQLite and `training_vault/abort_feedback_log.md`."""
    init_db()
    now_iso = datetime.now().isoformat()
    with db_session() as conn:
        conn.execute(
            "UPDATE bot_control_state SET aborted = ?, abort_reason = ?, aborted_at = ? WHERE id = 1",
            (1 if aborted else 0, reason.strip(), now_iso if aborted else ""),
        )
    if aborted:
        try:
            fb_dir = os.path.abspath(config.TRAINING_VAULT_DIR)
            os.makedirs(fb_dir, exist_ok=True)
            fb_path = os.path.join(fb_dir, "abort_feedback_log.md")
            with open(fb_path, "a", encoding="utf-8") as f:
                f.write(f"- **{now_iso}** — `MISSION ABORTED`: {reason.strip() or 'No reason specified'}\n")
        except Exception:
            pass
    return get_mission_abort_state()


def get_mission_abort_state() -> dict:
    init_db()
    with db_session() as conn:
        row = conn.execute("SELECT aborted, abort_reason, aborted_at FROM bot_control_state WHERE id = 1").fetchone()
    if not row:
        return {"aborted": False, "reason": "", "aborted_at": ""}
    return {
        "aborted": bool(row["aborted"]),
        "reason": row["abort_reason"] or "",
        "aborted_at": row["aborted_at"] or "",
    }


def is_mission_aborted() -> bool:
    return bool(get_mission_abort_state().get("aborted"))


def insert_audit_event(
    ts: str,
    loop: str,
    level: str,
    lead_id: str,
    action: str,
    detail: str,
    duration_ms: Optional[int] = None,
) -> int:
    init_db()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO audit_events (ts, loop, level, lead_id, action, detail, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, loop, level, lead_id, action, detail, duration_ms),
        )
        return int(cur.lastrowid or 0)


def get_recent_audit_events(limit: int = 300) -> list[dict]:
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, ts, loop, level, lead_id, action, detail, duration_ms
            FROM audit_events
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(2000, int(limit))),),
        ).fetchall()
    return [dict(r) for r in rows]


def prune_audit_events(max_days: int = 7, max_rows: int = 25000) -> int:
    init_db()
    cutoff = (datetime.now() - timedelta(days=max_days)).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as conn:
        cur1 = conn.execute("DELETE FROM audit_events WHERE ts < ?", (cutoff,))
        deleted = int(cur1.rowcount or 0)
        total = conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        if total > max_rows:
            excess = total - max_rows
            cur2 = conn.execute(
                "DELETE FROM audit_events WHERE id IN (SELECT id FROM audit_events ORDER BY id ASC LIMIT ?)",
                (excess,),
            )
            deleted += int(cur2.rowcount or 0)
    return deleted


def get_sanitized_tracked_leads(limit: int = 100) -> list[dict]:
    """Returns read-only sanitized tracked_leads rows for the Local App Watchlist tab (zero raw PII)."""
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT lead_key, short_id, daily_code, lead_url, current_owner,
                   disposition_tag, is_target, ever_owned_by_me, last_seen_at
            FROM tracked_leads
            ORDER BY last_seen_at DESC
            LIMIT ?
            """,
            (max(1, min(300, int(limit))),),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        url = d.get("lead_url") or ""
        slug = url.split("#")[0].split("?")[0].rstrip("/").split("/")[-1] if url else (d.get("short_id") or "")
        tail = slug.split("_")[-1] if "_" in slug else slug
        out.append(
            {
                "lead_id": f"lead_{tail.lower()}" if tail else f"lead_{d.get('short_id') or 'unk'}",
                "daily_code": d.get("daily_code") or "-",
                "status": d.get("disposition_tag") or "Tracked",
                "owner": d.get("current_owner") or "Unknown",
                "is_target": bool(d.get("is_target")),
                "owned_by_me": bool(d.get("ever_owned_by_me")) or is_me(d.get("current_owner")),
                "last_seen_at": (d.get("last_seen_at") or "").replace("T", " ")[:19],
                "lead_url": url,
            }
        )
    return out


def get_dashboard_snapshot(date_str: Optional[str] = None, limit_actions: int = 150) -> dict:
    """
    Single read-only aggregation query powering the local Operations Dashboard (`dashboard_server.py`).
    Safe to call concurrently while `superleap_daemon.py` runs.
    """
    init_db()
    today_str = datetime.now().strftime("%Y-%m-%d")
    target_date = date_str or today_str
    logbook = get_daily_logbook_summary(target_date)

    with db_session() as conn:
        date_rows = conn.execute(
            """
            SELECT DISTINCT date_str FROM action_logbook WHERE date_str != ''
            UNION
            SELECT DISTINCT date_str FROM daemon_uptime_sessions WHERE date_str != ''
            ORDER BY date_str DESC LIMIT 30
            """
        ).fetchall()
        available_dates = [r[0] for r in date_rows if r[0]]
        if today_str not in available_dates:
            available_dates.insert(0, today_str)

        latest_sess_row = conn.execute(
            "SELECT * FROM daemon_uptime_sessions ORDER BY last_heartbeat_at DESC LIMIT 1"
        ).fetchone()
        today_sess_rows = conn.execute(
            "SELECT * FROM daemon_uptime_sessions WHERE date_str = ?", (target_date,)
        ).fetchall()

        ownership_rows = conn.execute(
            "SELECT * FROM ownership_events ORDER BY id DESC LIMIT 25"
        ).fetchall()

        upcoming_rows = conn.execute(
            """
            SELECT lead_key, daily_code, lead_name, lead_phone, lead_url, disposition_tag, next_followup_at, personal_notes
            FROM tracked_leads
            WHERE ever_owned_by_me = 1 AND reminder_sent = 0 AND next_followup_at != ''
            ORDER BY next_followup_at ASC LIMIT 20
            """
        ).fetchall()

    latest_sess = dict(latest_sess_row) if latest_sess_row else {}
    heartbeat_age_sec: Optional[int] = None
    daemon_online = False
    if latest_sess.get("last_heartbeat_at"):
        try:
            hb_dt = datetime.fromisoformat(latest_sess["last_heartbeat_at"])
            heartbeat_age_sec = max(0, int((datetime.now() - hb_dt).total_seconds()))
            daemon_online = heartbeat_age_sec <= 150
        except Exception:
            pass

    cum_secs = sum(int(r["active_seconds"] or 0) for r in today_sess_rows)
    sniper_sweeps = sum(int(r["sniper_sweeps"] or 0) for r in today_sess_rows)
    dnp_sweeps = sum(int(r["dnp_sweeps"] or 0) for r in today_sess_rows)
    sleep_lock = bool(latest_sess.get("sleep_lock_active")) if latest_sess else False

    entries_desc = list(reversed(logbook["entries"]))[:limit_actions]
    for e in entries_desc:
        e["masked_phone"] = mask_phone_tail(e.get("lead_phone") or "")

    upcoming_list = []
    for r in upcoming_rows:
        d = dict(r)
        d["masked_phone"] = mask_phone_tail(d.get("lead_phone") or "")
        upcoming_list.append(d)

    return {
        "generated_at": datetime.now().isoformat(),
        "selected_date": target_date,
        "today_date": today_str,
        "available_dates": available_dates,
        "daemon_health": {
            "online": daemon_online,
            "heartbeat_age_seconds": heartbeat_age_sec,
            "last_heartbeat_at": latest_sess.get("last_heartbeat_at", ""),
            "session_id": latest_sess.get("session_id", ""),
            "current_session_human": format_duration_hms(int(latest_sess.get("active_seconds") or 0)),
            "cumulative_day_human": format_duration_hms(cum_secs),
            "sniper_sweeps_day": sniper_sweeps,
            "dnp_sweeps_day": dnp_sweeps,
            "sleep_lock_active": sleep_lock,
        },
        "scorecard": logbook["counts"],
        "actions": entries_desc,
        "ownership_events": [dict(r) for r in ownership_rows],
        "today_queue": get_my_candidate_leads_today(limit=25),
        "upcoming_reminders": upcoming_list,
        "lead_totals": get_stats_summary(),
        "notifications": get_notification_settings(),
    }


# ============================================================================
# PRIORITY 1 RELIABILITY: LEAD STATE MACHINE, IDEMPOTENCY, QUIET HOURS & BREAKER
# ============================================================================
VALID_LEAD_STATES = (
    "LEAD_VIEWED",
    "PII_ACCESSED",
    "CALL_INITIATED",
    "CALL_CONNECTED",
    "CALL_ENDED",
    "DISPOSITION_PENDING",
    "DISPOSITION_SAVED",
    "CLAIMED_BY_OTHER_TC",
)


def is_my_bda_name(author_name: Optional[str]) -> bool:
    """Checks whether `author_name` matches `'You'`, `CRM_OWNER_NAME`, `CRM_OWNER_EMAIL`, or any alias in `MY_BDA_NAMES`."""
    if not author_name:
        return False
    if is_me(author_name):
        return True
    raw_cand = re.sub(r"^[A-Za-z]\s+(?=[A-Za-z]{2,})", "", " ".join(author_name.strip().split()))
    cand_low = raw_cand.rstrip(".…").strip().lower()
    if not cand_low:
        return False
    if cand_low == "you":
        return True
    for alias in config.get_my_bda_names():
        al_low = " ".join(alias.lower().split())
        if al_low and (cand_low == al_low or (len(al_low) >= 4 and re.search(rf"\b{re.escape(al_low)}\b", cand_low))):
            return True
    return False


def get_bot_control() -> dict[str, Any]:
    """Reads DispBot state & retired Reactive Sniper state from `bot_control`."""
    init_db()
    rx_default = 1 if getattr(config, "REACTIVE_WATCHER_ENABLED", False) else 0
    with db_session() as conn:
        row = conn.execute("SELECT * FROM bot_control WHERE id = 1").fetchone()
    if not row:
        return {
            "reactive_enabled": rx_default,
            "reactive_interval_sec": int(getattr(config, "REACTIVE_INTERVAL_SECONDS", 60)),
            "disp_bot_enabled": 0,
            "disp_bot_toggled_at": "",
            "disp_bot_last_call_seen_at": "",
            "last_reactive_poll_at": "",
            "last_disp_poll_at": "",
            "quiet_notice_date": "",
        }
    out = dict(row)
    if not getattr(config, "REACTIVE_WATCHER_ENABLED", False):
        out["reactive_enabled"] = 0
    return out


def reset_disp_bot_on_boot(now: Optional[datetime] = None, log_path: Optional[str] = None) -> dict[str, Any]:
    """
    Initializes `bot_control` on startup:
      - `reactive_enabled = 0` (Reactive Sniper retired per v2 policy).
      - During daytime working hours (`09:00`–`21:00`), if `DISP_BOT_AUTO_ON_WORK_HOURS` is enabled (default True)
        and the user has not manually turned `/off` today, `disp_bot_enabled` activates automatically (`1`).
      - During quiet hours (`21:00`–`09:00`) or when `DISP_BOT_AUTO_ON_WORK_HOURS` is False, starts `OFF` (`0`).
    """
    init_db()
    ref = now or datetime.now()
    now_iso = ref.isoformat()
    today_str = ref.strftime("%Y-%m-%d")
    interval_sec = int(getattr(config, "REACTIVE_INTERVAL_SECONDS", 60))
    rx_on = 1 if getattr(config, "REACTIVE_WATCHER_ENABLED", False) else 0
    ctrl_prev = get_bot_control()
    auto_work = bool(getattr(config, "DISP_BOT_AUTO_ON_WORK_HOURS", True))
    in_qh = is_in_disp_bot_quiet_hours(ref)
    manually_off_today = (ctrl_prev.get("manual_off_date") or "") == today_str
    boot_disp_on = 1 if (auto_work and not in_qh and not manually_off_today) else 0

    with db_session() as conn:
        conn.execute(
            """
            UPDATE bot_control
            SET reactive_enabled = ?,
                reactive_interval_sec = ?,
                disp_bot_enabled = ?,
                disp_bot_toggled_at = ?,
                disp_bot_last_call_seen_at = CASE WHEN ? = 1 THEN ? ELSE disp_bot_last_call_seen_at END
            WHERE id = 1
            """,
            (rx_on, interval_sec, boot_disp_on, now_iso, boot_disp_on, now_iso),
        )
    structured_logger.log_event(
        event_type="DISPBOT_ON" if boot_disp_on else "DISPBOT_OFF",
        level="INFO",
        details={
            "reason": "work_hours_boot_auto_on" if boot_disp_on else "cold_boot_default_off",
            "disp_bot_enabled": bool(boot_disp_on),
            "reactive_enabled": bool(rx_on),
            "reactive_interval_sec": interval_sec,
        },
        ts_override=ref,
        log_path=log_path,
    )
    return get_bot_control()


def is_in_disp_bot_quiet_hours(now: Optional[datetime] = None) -> bool:
    """Checks `DISP_BOT_QUIET_START_HOUR` (21) to `DISP_BOT_QUIET_END_HOUR` (9) local time."""
    ref = now or datetime.now()
    start_h = int(getattr(config, "DISP_BOT_QUIET_START_HOUR", 21))
    end_h = int(getattr(config, "DISP_BOT_QUIET_END_HOUR", 9))
    start_hm = f"{start_h:02d}:00"
    end_hm = f"{end_h:02d}:00"
    return _is_within_quiet_hours(ref.strftime("%H:%M"), start_hm, end_hm)


def set_disp_bot_enabled(
    enabled: bool,
    reason: str = "manual",
    now: Optional[datetime] = None,
    log_path: Optional[str] = None,
) -> dict[str, Any]:
    """Toggles `disp_bot_enabled` in `bot_control` and suppresses pending reminders immediately when turned OFF."""
    init_db()
    ref = now or datetime.now()
    now_iso = ref.isoformat()
    today_str = ref.strftime("%Y-%m-%d")
    is_auto_off = reason.startswith("DISPBOT_AUTO_OFF") or reason == "cold_boot_default_off"
    with db_session() as conn:
        if enabled:
            conn.execute(
                """
                UPDATE bot_control
                SET disp_bot_enabled = 1,
                    disp_bot_toggled_at = ?,
                    disp_bot_last_call_seen_at = ?,
                    manual_off_date = ''
                WHERE id = 1
                """,
                (now_iso, now_iso),
            )
        else:
            conn.execute(
                """
                UPDATE bot_control
                SET disp_bot_enabled = 0,
                    disp_bot_toggled_at = ?,
                    manual_off_date = CASE WHEN ? = 1 THEN manual_off_date ELSE ? END
                WHERE id = 1
                """,
                (now_iso, 1 if is_auto_off else 0, today_str),
            )
            # Suppress pending disposition / follow-up reminders immediately on /off
            conn.execute("UPDATE tracked_leads SET reminder_sent = 1 WHERE reminder_sent = 0")
            conn.execute(
                "UPDATE lead_states SET state = 'LEAD_VIEWED', call_connected_in_session = 0 WHERE state = 'DISPOSITION_PENDING'"
            )

    ev_name = "DISPBOT_ON" if enabled else (
        reason if reason.startswith("DISPBOT_AUTO_OFF") else "DISPBOT_OFF"
    )
    structured_logger.log_event(
        event_type=ev_name,
        level="INFO",
        details={"disp_bot_enabled": bool(enabled), "reason": reason},
        ts_override=ref,
        log_path=log_path,
    )
    return get_bot_control()


def record_disp_bot_verified_call_seen(now: Optional[datetime] = None) -> None:
    init_db()
    now_iso = (now or datetime.now()).isoformat()
    with db_session() as conn:
        conn.execute(
            "UPDATE bot_control SET disp_bot_last_call_seen_at = ? WHERE id = 1",
            (now_iso,),
        )


def record_poll_timestamp(which: str, now: Optional[datetime] = None, log_path: Optional[str] = None) -> None:
    init_db()
    ref = now or datetime.now()
    now_iso = ref.isoformat()
    col = "last_reactive_poll_at" if which == "reactive" else "last_disp_poll_at"
    with db_session() as conn:
        conn.execute(f"UPDATE bot_control SET {col} = ? WHERE id = 1", (now_iso,))
    if which == "reactive":
        structured_logger.log_event(
            event_type="REACTIVE_POLL",
            level="INFO",
            details={"interval_sec": int(getattr(config, "REACTIVE_INTERVAL_SECONDS", 60))},
            ts_override=ref,
            log_path=log_path,
        )
    else:
        ctrl = get_bot_control()
        structured_logger.log_event(
            event_type="DISPBOT_POLL",
            level="INFO",
            details={"disp_bot_enabled": bool(ctrl.get("disp_bot_enabled"))},
            ts_override=ref,
            log_path=log_path,
        )


def evaluate_disp_bot_auto_off(now: Optional[datetime] = None, log_path: Optional[str] = None) -> dict[str, Any]:
    """
    Enforces End-of-Day Hard Shutdown Rules for `dispBOT`:
      1. Quiet-Hours Auto-Off (`21:00`–`09:00`): Flips `disp_bot_enabled = 0`, logs `DISPBOT_AUTO_OFF_QUIET_HOURS`,
         and returns at most ONE plain-text notice per quiet-hours cycle.
      2. Inactivity Auto-Off (`DISP_BOT_INACTIVITY_AUTO_OFF_MIN`, default 120m): If `disp_bot_enabled == 1` and
         no verified call has been seen for >= threshold minutes, flips `disp_bot_enabled = 0`, logs
         `DISPBOT_AUTO_OFF_INACTIVITY`, and returns ONE plain-text notice.
    """
    ctrl = get_bot_control()
    ref = now or datetime.now()
    currently_on = bool(ctrl.get("disp_bot_enabled"))

    # 1. Quiet-Hours Auto-Off Check (21:00 -> 09:00)
    if is_in_disp_bot_quiet_hours(ref):
        # Cycle key groups 21:00..23:59 of Day D with 00:00..08:59 of Day D+1
        anchor_day = (ref - timedelta(days=1)).strftime("%Y-%m-%d") if ref.hour < int(getattr(config, "DISP_BOT_QUIET_END_HOUR", 9)) else ref.strftime("%Y-%m-%d")
        cycle_key = f"qh_{anchor_day}"
        if currently_on:
            set_disp_bot_enabled(False, reason="DISPBOT_AUTO_OFF_QUIET_HOURS", now=ref, log_path=log_path)
            send_notice = ctrl.get("quiet_notice_date") != cycle_key
            with db_session() as conn:
                conn.execute("UPDATE bot_control SET quiet_notice_date = ? WHERE id = 1", (cycle_key,))
            return {
                "disp_bot_enabled": False,
                "auto_turned_off": True,
                "reason": "quiet_hours",
                "notice_text": "dispBOT turned OFF for quiet hours; Reactive Sniper: RETIRED" if send_notice else "",
            }
        return {"disp_bot_enabled": False, "auto_turned_off": False, "reason": "quiet_hours", "notice_text": ""}

    if not currently_on:
        auto_work = bool(getattr(config, "DISP_BOT_AUTO_ON_WORK_HOURS", True))
        if auto_work and (ctrl.get("manual_off_date") or "") != ref.strftime("%Y-%m-%d"):
            set_disp_bot_enabled(True, reason="work_hours_auto_on", now=ref, log_path=log_path)
            return {"disp_bot_enabled": True, "auto_turned_on": True, "auto_turned_off": False, "reason": "work_hours_auto_on", "notice_text": ""}
        return {"disp_bot_enabled": False, "auto_turned_off": False, "reason": "manual_off", "notice_text": ""}

    # 2. Inactivity Auto-Off Check (only in manual session-only mode; during auto-work-hours 09:00-21:00 stay ready all day!)
    if bool(getattr(config, "DISP_BOT_AUTO_ON_WORK_HOURS", True)):
        return {"disp_bot_enabled": True, "auto_turned_off": False, "reason": "active_work_hours", "notice_text": ""}

    # 2. Inactivity Auto-Off Check
    inact_limit_min = float(getattr(config, "DISP_BOT_INACTIVITY_AUTO_OFF_MIN", 120))
    last_ref_iso = ctrl.get("disp_bot_last_call_seen_at") or ctrl.get("disp_bot_toggled_at") or ""
    if last_ref_iso:
        try:
            last_dt = datetime.fromisoformat(last_ref_iso)
            if last_dt.tzinfo is not None and ref.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=None)
            idle_min = (ref - last_dt).total_seconds() / 60.0
            if idle_min >= inact_limit_min:
                set_disp_bot_enabled(False, reason="DISPBOT_AUTO_OFF_INACTIVITY", now=ref, log_path=log_path)
                return {
                    "disp_bot_enabled": False,
                    "auto_turned_off": True,
                    "reason": "inactivity",
                    "notice_text": f"dispBOT turned OFF after {int(inact_limit_min)}m of call inactivity; Reactive Sniper: RETIRED",
                }
        except Exception:
            pass

    return {"disp_bot_enabled": True, "auto_turned_off": False, "reason": "active", "notice_text": ""}

_CB_TAB_OPEN_TIMESTAMPS: list[datetime] = []
_CB_ALERT_SEND_TIMESTAMPS: list[datetime] = []
_CB_TRIPPED: bool = False
_CB_TRIPPED_AT: Optional[datetime] = None
_CB_TRIPPED_MONO: float = 0.0
_CB_TRIP_REASON: str = ""
_CB_WARNING_EMITTED: bool = False


def reset_circuit_breaker() -> None:
    """Resets in-memory rolling 10-minute circuit breaker counters (used on clean resume / tests)."""
    global _CB_TRIPPED, _CB_TRIPPED_AT, _CB_TRIPPED_MONO, _CB_TRIP_REASON, _CB_WARNING_EMITTED
    _CB_TAB_OPEN_TIMESTAMPS.clear()
    _CB_ALERT_SEND_TIMESTAMPS.clear()
    _CB_TRIPPED = False
    _CB_TRIPPED_AT = None
    _CB_TRIPPED_MONO = 0.0
    _CB_TRIP_REASON = ""
    _CB_WARNING_EMITTED = False


def is_circuit_breaker_tripped(now: Optional[datetime] = None) -> bool:
    global _CB_TRIPPED, _CB_TRIPPED_AT, _CB_TRIPPED_MONO, _CB_TRIP_REASON, _CB_WARNING_EMITTED
    if get_mission_abort_state().get("aborted"):
        return True
    if not _CB_TRIPPED:
        return False
    win = float(getattr(config, "CIRCUIT_BREAKER_WINDOW_SECONDS", 600))
    import time as _time_mod
    elapsed = (
        (now - _CB_TRIPPED_AT).total_seconds()
        if (now is not None and _CB_TRIPPED_AT is not None)
        else (_time_mod.monotonic() - _CB_TRIPPED_MONO)
    )
    if elapsed >= win:
        # Auto-recover cleanly after 10-minute cooldown so a transient burst never bricks the daemon all day!
        _CB_TRIPPED = False
        _CB_TRIPPED_AT = None
        _CB_TRIPPED_MONO = 0.0
        _CB_TRIP_REASON = ""
        _CB_WARNING_EMITTED = False
        return False
    return True


def get_circuit_breaker_status(now: Optional[datetime] = None) -> dict[str, Any]:
    ref = now or datetime.now()
    active_trip = is_circuit_breaker_tripped(now)
    win = float(getattr(config, "CIRCUIT_BREAKER_WINDOW_SECONDS", 600))
    recent_tabs = [t for t in _CB_TAB_OPEN_TIMESTAMPS if 0 <= (ref - t).total_seconds() <= win]
    recent_alerts = [t for t in _CB_ALERT_SEND_TIMESTAMPS if 0 <= (ref - t).total_seconds() <= win]
    return {
        "tripped": active_trip,
        "reason": _CB_TRIP_REASON if active_trip else "",
        "warning_emitted": _CB_WARNING_EMITTED,
        "recent_tabs_10m": len(recent_tabs),
        "recent_alerts_10m": len(recent_alerts),
    }


def _trip_circuit_breaker(reason: str, now: Optional[datetime] = None, log_path: Optional[str] = None) -> dict[str, Any]:
    global _CB_TRIPPED, _CB_TRIPPED_AT, _CB_TRIPPED_MONO, _CB_TRIP_REASON, _CB_WARNING_EMITTED
    import time as _time_mod
    ref = now or datetime.now()
    was_already_tripped = is_circuit_breaker_tripped(now)
    _CB_TRIPPED = True
    _CB_TRIPPED_AT = ref
    _CB_TRIPPED_MONO = _time_mod.monotonic()
    _CB_TRIP_REASON = reason
    send_warning = not _CB_WARNING_EMITTED
    _CB_WARNING_EMITTED = True
    if not was_already_tripped:
        structured_logger.log_event(
            event_type="CIRCUIT_BREAKER_TRIPPED",
            level="CRITICAL",
            lead_id="-",
            lead_name="-",
            details={"reason": reason, "send_single_system_warning": send_warning},
            ts_override=ref,
            log_path=log_path,
        )
    return {
        "tripped": True,
        "tripped_now": not was_already_tripped,
        "send_single_system_warning": send_warning,
        "reason": reason,
    }


def record_tab_open_event(
    lead_id: str = "-",
    lead_name: str = "-",
    tab_id: str = "-",
    now: Optional[datetime] = None,
    log_path: Optional[str] = None,
) -> dict[str, Any]:
    """
    Records a new tab creation in the rolling 10-minute window.
    Trips the Circuit Breaker if `> CIRCUIT_BREAKER_MAX_TABS_10M` (default 3) tabs open in 10 minutes.
    """
    ref = now or datetime.now()
    win = float(getattr(config, "CIRCUIT_BREAKER_WINDOW_SECONDS", 600))
    max_tabs = int(getattr(config, "CIRCUIT_BREAKER_MAX_TABS_10M", 3))

    if _CB_TRIPPED:
        return {
            "allowed": False,
            "tripped": True,
            "tripped_now": False,
            "send_single_system_warning": False,
            "reason": _CB_TRIP_REASON or "Circuit breaker already tripped",
        }

    _CB_TAB_OPEN_TIMESTAMPS[:] = [t for t in _CB_TAB_OPEN_TIMESTAMPS if 0 <= (ref - t).total_seconds() <= win]
    _CB_TAB_OPEN_TIMESTAMPS.append(ref)

    structured_logger.log_event(
        event_type="TAB_OPENED",
        level="INFO",
        lead_id=lead_id,
        lead_name=lead_name,
        tab_id=tab_id,
        details={"tabs_opened_10m": len(_CB_TAB_OPEN_TIMESTAMPS), "cap_10m": max_tabs},
        ts_override=ref,
        log_path=log_path,
    )

    if len(_CB_TAB_OPEN_TIMESTAMPS) > max_tabs:
        trip = _trip_circuit_breaker(
            f"Exceeded {max_tabs} new tab opens in rolling 10m window ({len(_CB_TAB_OPEN_TIMESTAMPS)} opens)",
            now=ref,
            log_path=log_path,
        )
        return {"allowed": False, **trip}

    return {
        "allowed": True,
        "tripped": False,
        "tripped_now": False,
        "send_single_system_warning": False,
        "tabs_opened_10m": len(_CB_TAB_OPEN_TIMESTAMPS),
    }


def get_lead_state(lead_id: str) -> Optional[dict[str, Any]]:
    if not lead_id:
        return None
    init_db()
    with db_session() as conn:
        row = conn.execute("SELECT * FROM lead_states WHERE lead_id = ?", (lead_id,)).fetchone()
    return dict(row) if row else None


def transition_lead_state(
    lead_id: str,
    new_state: str,
    session_id: str = "default",
    lead_url: str = "",
    lead_name: str = "-",
    verified_telephony: bool = False,
    call_duration_sec: Optional[int] = None,
    auto_pending_on_end: bool = True,
    now: Optional[datetime] = None,
    log_path: Optional[str] = None,
) -> dict[str, Any]:
    """
    Persists explicit Lead State Machine transitions in SQLite (`lead_states`):
      - `LEAD_VIEWED` & `PII_ACCESSED`: NEVER start timers or alerts!
      - `CALL_INITIATED` / `CALL_CONNECTED`: Requires `verified_telephony=True` or `(call_duration_sec or 0) > 10`.
      - `DISPOSITION_PENDING`: Entered ONLY when `CALL_CONNECTED` transitions to `CALL_ENDED` without saved disposition.
      - `DISPOSITION_SAVED`: Clears pending state & resets pending alerts for the session.
    """
    target = (new_state or "").strip().upper()
    if target not in VALID_LEAD_STATES:
        raise ValueError(f"Invalid lead state: {new_state}")

    init_db()
    ref = now or datetime.now()
    now_iso = ref.isoformat()
    prev_row = get_lead_state(lead_id)
    prev_state = prev_row["state"] if prev_row else "-"
    prev_sess = (prev_row["session_id"] if prev_row else "") or session_id
    prev_conn = bool(prev_row["call_connected_in_session"]) if (prev_row and prev_sess == session_id) else False

    has_telephony_proof = bool(verified_telephony or (call_duration_sec is not None and call_duration_sec > 10))

    # Guard 1: Passive actions (`LEAD_VIEWED`, `PII_ACCESSED`) NEVER trigger timers or alerts
    if target in ("LEAD_VIEWED", "PII_ACCESSED"):
        # Preserve active `CALL_CONNECTED` / `DISPOSITION_PENDING` if rep checks PII mid/post-call,
        # otherwise record the passive state with `call_connected_in_session = 0`.
        keep_active = prev_conn and prev_state in ("CALL_CONNECTED", "CALL_ENDED", "DISPOSITION_PENDING")
        final_state = prev_state if keep_active else target
        conn_flag = 1 if keep_active else 0
        with db_session() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lead_states (
                    lead_id, lead_url, state, session_id, call_connected_in_session, last_browser_activity_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (lead_id, lead_url, final_state, session_id, conn_flag, now_iso, now_iso),
            )
        structured_logger.log_event(
            event_type="PII_ACCESSED" if target == "PII_ACCESSED" else "STATE_TRANSITION",
            level="INFO",
            lead_id=lead_id,
            lead_name=lead_name,
            state_from=prev_state,
            state_to=final_state,
            details={"requested": target, "timer_started": False, "alert_eligible": False},
            ts_override=ref,
            log_path=log_path,
        )
        return {
            "allowed": True,
            "state": final_state,
            "timer_eligible": False,
            "alert_eligible": False,
            "reason": f"{target} is passive — timers and alerts strictly suppressed",
        }

    # Guard 2: `CALL_INITIATED` / `CALL_CONNECTED` require verified telephony state or duration > 10s
    if target in ("CALL_INITIATED", "CALL_CONNECTED"):
        if not has_telephony_proof:
            return {
                "allowed": False,
                "state": prev_state if prev_state != "-" else "LEAD_VIEWED",
                "timer_eligible": False,
                "alert_eligible": False,
                "reason": f"{target} rejected — requires verified telephony event or call duration > 10s",
            }
        conn_flag = 1 if target == "CALL_CONNECTED" else (1 if prev_conn else 0)
        with db_session() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lead_states (
                    lead_id, lead_url, state, session_id, call_connected_in_session, last_browser_activity_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (lead_id, lead_url, target, session_id, conn_flag, now_iso, now_iso),
            )
        structured_logger.log_event(
            event_type="CALL_CONNECTED" if target == "CALL_CONNECTED" else "STATE_TRANSITION",
            level="INFO",
            lead_id=lead_id,
            lead_name=lead_name,
            state_from=prev_state,
            state_to=target,
            details={"duration_sec": call_duration_sec, "verified_telephony": verified_telephony},
            ts_override=ref,
            log_path=log_path,
        )
        return {
            "allowed": True,
            "state": target,
            "timer_eligible": False,
            "alert_eligible": False,
            "reason": "Active telephony state recorded",
        }

    # Guard 3: `CALL_ENDED` & `DISPOSITION_PENDING` ONLY allowed after `CALL_CONNECTED`!
    if target in ("CALL_ENDED", "DISPOSITION_PENDING"):
        if not (prev_conn and prev_state in ("CALL_CONNECTED", "CALL_ENDED", "DISPOSITION_PENDING")):
            return {
                "allowed": False,
                "state": prev_state if prev_state != "-" else "LEAD_VIEWED",
                "timer_eligible": False,
                "alert_eligible": False,
                "reason": f"{target} blocked — lead has no prior CALL_CONNECTED in session '{session_id}'",
            }
        final_state = "DISPOSITION_PENDING" if (target == "DISPOSITION_PENDING" or auto_pending_on_end) else "CALL_ENDED"
        with db_session() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lead_states (
                    lead_id, lead_url, state, session_id, call_connected_in_session, last_browser_activity_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (lead_id, lead_url, final_state, session_id, now_iso, now_iso),
            )
        structured_logger.log_event(
            event_type="STATE_TRANSITION",
            level="INFO",
            lead_id=lead_id,
            lead_name=lead_name,
            state_from=prev_state,
            state_to=final_state,
            details={"session_id": session_id, "wrap_up_timer_eligible": True},
            ts_override=ref,
            log_path=log_path,
        )
        return {
            "allowed": True,
            "state": final_state,
            "timer_eligible": final_state == "DISPOSITION_PENDING",
            "alert_eligible": final_state == "DISPOSITION_PENDING",
            "reason": "Call ended without saved disposition -> DISPOSITION_PENDING",
        }

    # Guard 3b: `CLAIMED_BY_OTHER_TC` immediately locks out marking/dispositioning on colleague-claimed leads
    if target == "CLAIMED_BY_OTHER_TC":
        with db_session() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lead_states (
                    lead_id, lead_url, state, session_id, call_connected_in_session, last_browser_activity_at, updated_at
                ) VALUES (?, ?, 'CLAIMED_BY_OTHER_TC', ?, 0, ?, ?)
                """,
                (lead_id, lead_url, session_id, now_iso, now_iso),
            )
        structured_logger.log_event(
            event_type="STATE_TRANSITION",
            level="WARN",
            lead_id=lead_id,
            lead_name=lead_name,
            state_from=prev_state,
            state_to="CLAIMED_BY_OTHER_TC",
            details={"session_id": session_id, "blocked": True},
            ts_override=ref,
            log_path=log_path,
        )
        return {
            "allowed": True,
            "state": "CLAIMED_BY_OTHER_TC",
            "timer_eligible": False,
            "alert_eligible": False,
            "reason": "Lead claimed by colleague TC — aborted marking/disposition",
        }

    # Guard 4: `DISPOSITION_SAVED` clears pending flags & timers
    with db_session() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO lead_states (
                lead_id, lead_url, state, session_id, call_connected_in_session, last_browser_activity_at, updated_at
            ) VALUES (?, ?, 'DISPOSITION_SAVED', ?, 0, ?, ?)
            """,
            (lead_id, lead_url, session_id, now_iso, now_iso),
        )
    structured_logger.log_event(
        event_type="STATE_TRANSITION",
        level="INFO",
        lead_id=lead_id,
        lead_name=lead_name,
        state_from=prev_state,
        state_to="DISPOSITION_SAVED",
        details={"session_id": session_id, "cleared": True},
        ts_override=ref,
        log_path=log_path,
    )
    return {
        "allowed": True,
        "state": "DISPOSITION_SAVED",
        "timer_eligible": False,
        "alert_eligible": False,
        "reason": "Disposition confirmed and cleared",
    }


def is_in_configured_quiet_hours(now: Optional[datetime] = None) -> bool:
    """Checks configurable quiet hours (default 21:00 to 09:00 local time from `.env` / `config.py`)."""
    if not getattr(config, "QUIET_HOURS_ENABLED", True):
        return False
    ref = now or datetime.now()
    start_hm = getattr(config, "QUIET_HOURS_START", "21:00")
    end_hm = getattr(config, "QUIET_HOURS_END", "09:00")
    return _is_within_quiet_hours(ref.strftime("%H:%M"), start_hm, end_hm)


def evaluate_and_record_alert_send(
    lead_id: str,
    session_id: str,
    alert_type: str,
    now: Optional[datetime] = None,
    is_critical: bool = False,
    allow_reminders: bool = True,
    last_browser_activity_iso: Optional[str] = None,
    lead_name: str = "-",
    require_disp_bot_on: bool = False,
    log_path: Optional[str] = None,
) -> dict[str, Any]:
    """
    Enforces ALL Priority 1.3 + Delta Task Telegram Notification Guardrails:
      1. `REACTIVE` 24/7 Quiet-Hours Exemption: `alert_type == "REACTIVE"` (and reactive pick alerts)
         NEVER get suppressed by quiet hours or `disp_bot_enabled == 0`, while strictly deduplicating
         per `(lead_id, reactive_event_hash)` (`max_total_attempts = 1`).
      2. `DISPBOT` Session Gate: Blocked when `disp_bot_enabled == 0` (when `require_disp_bot_on=True`
         or `alert_type == "DISPBOT"`) or when lead is `CLAIMED_BY_OTHER_TC`.
      3. Lead State Machine Immunity: `LEAD_VIEWED` / `PII_ACCESSED` without `CALL_CONNECTED` NEVER alert.
      4. Quiet Hours (`21:00` to `09:00` default): Suppresses non-critical `DISPBOT` notifications.
      5. Stale Browser Inactivity Expiry (`30` minutes default) + `sent_alerts` Retry Cap + 10m Circuit Breaker.
    """
    init_db()
    ref = now or datetime.now()
    now_iso = ref.isoformat()
    clean_lead = (lead_id or "-").strip()
    clean_sess = (session_id or "default").strip()
    clean_type = (alert_type or "disposition_pending").strip()
    is_reactive_alert = clean_type.upper().startswith("REACTIVE") or clean_type in (
        "reactive_pick",
        "lead_sniped",
        "own_reactive_tc",
        "stolen_lead_alert",
    )
    canonical_type = "REACTIVE" if clean_type.upper() == "REACTIVE" else clean_type
    alert_key = f"{clean_lead}:{clean_sess}:{canonical_type}"

    if _CB_TRIPPED:
        return {
            "allowed": False,
            "alert_key": alert_key,
            "reason": "circuit_breaker_open",
            "tripped_now": False,
            "send_single_system_warning": False,
        }

    # Check DispBot switch when required (`DISPBOT` alerts & Loop A runtime)
    ctrl_now = get_bot_control()
    if not is_reactive_alert and (require_disp_bot_on or clean_type.upper() == "DISPBOT"):
        auto_chk = evaluate_disp_bot_auto_off(now=ref, log_path=log_path)
        if not auto_chk["disp_bot_enabled"]:
            return {
                "allowed": False,
                "alert_key": alert_key,
                "reason": f"disp_bot_disabled ({auto_chk['reason']})",
                "auto_off_notice": auto_chk.get("notice_text") or "",
                "tripped_now": False,
                "send_single_system_warning": False,
            }

    # 1. Lead State Machine passive-action & colleague-TC immunity check
    st_row = get_lead_state(clean_lead)
    if st_row and not is_reactive_alert:
        if st_row["state"] == "CLAIMED_BY_OTHER_TC":
            return {
                "allowed": False,
                "alert_key": alert_key,
                "reason": "claimed_by_other_tc_blocked",
                "tripped_now": False,
                "send_single_system_warning": False,
            }
        if clean_type in ("disposition_pending", "connected_stage", "auto_dnp_stage", "DISPBOT"):
            if st_row["state"] in ("LEAD_VIEWED", "PII_ACCESSED", "DISPOSITION_SAVED") and not st_row.get("call_connected_in_session"):
                return {
                    "allowed": False,
                    "alert_key": alert_key,
                    "reason": f"passive_state_blocked:{st_row['state']}",
                    "tripped_now": False,
                    "send_single_system_warning": False,
                }

    # 2. Quiet Hours (`21:00–09:00` default) — EXPLICITLY EXEMPTING `REACTIVE` 24/7 ALERTS!
    if not is_reactive_alert and not is_critical and (is_in_configured_quiet_hours(ref) or is_in_disp_bot_quiet_hours(ref)):
        return {
            "allowed": False,
            "alert_key": alert_key,
            "reason": f"quiet_hours_suppressed ({config.QUIET_HOURS_START}-{config.QUIET_HOURS_END})",
            "tripped_now": False,
            "send_single_system_warning": False,
        }

    # 3. 30-Minute Browser Inactivity Stale Alert Expiry (DispBot only; Reactive is 24/7)
    act_iso = last_browser_activity_iso or (st_row.get("last_browser_activity_at") if st_row else "")
    if act_iso and not is_critical and not is_reactive_alert:
        try:
            act_dt = datetime.fromisoformat(act_iso)
            if act_dt.tzinfo is not None and ref.tzinfo is None:
                act_dt = act_dt.replace(tzinfo=None)
            idle_min = (ref - act_dt).total_seconds() / 60.0
            if idle_min > float(getattr(config, "STALE_ALERT_EXPIRY_MINUTES", 30)):
                return {
                    "allowed": False,
                    "alert_key": alert_key,
                    "reason": f"stale_alert_expired ({idle_min:.1f}m > {config.STALE_ALERT_EXPIRY_MINUTES}m)",
                    "tripped_now": False,
                    "send_single_system_warning": False,
                }
        except Exception:
            pass

    # 4. SQLite `sent_alerts` Idempotency (`REACTIVE` strictly 1 send per event hash; `DISPBOT` max 2 reminders)
    eff_allow_reminders = False if is_reactive_alert else allow_reminders
    max_reminders = int(getattr(config, "MAX_REMINDERS_PER_SESSION", 2))
    max_total_attempts = 1 + (max_reminders if eff_allow_reminders else 0)

    with db_session() as conn:
        existing = conn.execute(
            "SELECT attempt_count, last_sent_at FROM sent_alerts WHERE alert_key = ?",
            (alert_key,),
        ).fetchone()

        if existing:
            prev_attempts = int(existing["attempt_count"] or 0)
            if prev_attempts >= max_total_attempts:
                return {
                    "allowed": False,
                    "alert_key": alert_key,
                    "attempt_count": prev_attempts,
                    "reason": f"retry_cap_reached ({prev_attempts}/{max_total_attempts})",
                    "tripped_now": False,
                    "send_single_system_warning": False,
                }
            # Enforce minimum reminder spacing: +5 min for reminder #1, +10 min more (+15m total) for reminder #2
            required_gap_sec = 300.0 if prev_attempts == 1 else 600.0
            try:
                last_dt = datetime.fromisoformat(existing["last_sent_at"])
                if last_dt.tzinfo is not None and ref.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=None)
                elapsed_sec = (ref - last_dt).total_seconds()
                if elapsed_sec < required_gap_sec:
                    return {
                        "allowed": False,
                        "alert_key": alert_key,
                        "attempt_count": prev_attempts,
                        "reason": f"duplicate_within_cooldown ({int(elapsed_sec)}s < {int(required_gap_sec)}s)",
                        "tripped_now": False,
                        "send_single_system_warning": False,
                    }
            except Exception:
                pass
            new_attempts = prev_attempts + 1
        else:
            new_attempts = 1

        # 5. Rolling 10-Minute Circuit Breaker Check:
        #    - For non-reactive (`dispBOT`) alerts: > 5 sends in 10m trips the breaker to stop spam loops.
        #    - For 24/7 `REACTIVE` alerts: morning batches legitimately drop 6-20 distinct leads at once
        #      (each already deduplicated 1x per `alert_key` in `sent_alerts`), so only count repeated
        #      reactive sends on the SAME `lead_id` (> 2 in 10m) as runaway spam!
        win = float(getattr(config, "CIRCUIT_BREAKER_WINDOW_SECONDS", 600))
        max_alerts = int(getattr(config, "CIRCUIT_BREAKER_MAX_ALERTS_10M", 5))
        _CB_ALERT_SEND_TIMESTAMPS[:] = [
            t for t in _CB_ALERT_SEND_TIMESTAMPS if 0 <= (ref - t).total_seconds() <= win
        ]
        if not is_reactive_alert:
            if len(_CB_ALERT_SEND_TIMESTAMPS) + 1 > max_alerts:
                _CB_ALERT_SEND_TIMESTAMPS.append(ref)
                trip = _trip_circuit_breaker(
                    f"Exceeded {max_alerts} Telegram alerts in rolling 10m window ({len(_CB_ALERT_SEND_TIMESTAMPS)} attempts)",
                    now=ref,
                    log_path=log_path,
                )
                return {
                    "allowed": False,
                    "alert_key": alert_key,
                    "attempt_count": new_attempts - 1,
                    **trip,
                }
            _CB_ALERT_SEND_TIMESTAMPS.append(ref)
        else:
            cutoff_iso = (ref - timedelta(seconds=win)).isoformat()
            same_lead_rx = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sent_alerts WHERE lead_id = ? AND alert_type = 'REACTIVE' AND last_sent_at >= ?",
                    (clean_lead, cutoff_iso),
                ).fetchone()[0]
                or 0
            )
            if same_lead_rx >= 3:
                trip = _trip_circuit_breaker(
                    f"Exceeded 3 REACTIVE alerts for same lead ({clean_lead}) in rolling 10m window",
                    now=ref,
                    log_path=log_path,
                )
                return {
                    "allowed": False,
                    "alert_key": alert_key,
                    "attempt_count": new_attempts - 1,
                    **trip,
                }
        conn.execute(
            """
            INSERT OR REPLACE INTO sent_alerts (
                alert_key, lead_id, session_id, alert_type, attempt_count, last_sent_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (alert_key, clean_lead, clean_sess, clean_type, new_attempts, now_iso),
        )

    structured_logger.log_event(
        event_type="TELEGRAM_SENT",
        level="INFO",
        lead_id=clean_lead,
        lead_name=lead_name,
        details={
            "alert_key": alert_key,
            "session_id": clean_sess,
            "alert_type": canonical_type,
            "attempt_count": new_attempts,
            "disp_bot_enabled": bool(ctrl_now.get("disp_bot_enabled")) if not require_disp_bot_on else True,
        },
        ts_override=ref,
        log_path=log_path,
    )
    return {
        "allowed": True,
        "alert_key": alert_key,
        "attempt_count": new_attempts,
        "reason": "ok",
        "tripped_now": False,
        "send_single_system_warning": False,
    }


# ============================================================================
# UNIFIED SUPERLEAP + DORA CANONICAL MERGER & AI SUMMARY CACHE
# ============================================================================
def _canonical_key_from_identifiers(phone: str = "", email: str = "", lead_id: str = "") -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10 and digits[0] in "6789":
        e164 = f"+91{digits}"
    elif len(digits) == 12 and digits.startswith("91"):
        e164 = f"+{digits}"
    elif len(digits) >= 11:
        e164 = f"+{digits}"
    else:
        e164 = ""
    if e164:
        return f"ph_{hashlib.sha256(e164.encode('utf-8')).hexdigest()[:16]}"
    em = (email or "").strip().lower()
    if em and "@" in em:
        return f"em_{hashlib.sha256(em.encode('utf-8')).hexdigest()[:16]}"
    clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", (lead_id or "unknown")).lower()
    return f"id_{clean_id[:32]}"


def upsert_canonical_lead_payload(source: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Merges read-only SuperLeap or Dora lead/activity payloads under a canonical E.164 key."""
    init_db()
    lead_id = str(payload.get("lead_id") or payload.get("id") or "")
    phone = str(payload.get("phone") or payload.get("mobile") or "")
    email = str(payload.get("email") or "")
    name = str(payload.get("name") or payload.get("lead_name") or "")
    role_bg = str(payload.get("role_background") or payload.get("background") or "")
    program = str(payload.get("target_program") or payload.get("course") or payload.get("product") or "")
    activities = payload.get("activities") or payload.get("notes") or []
    if not isinstance(activities, list):
        activities = []

    ckey = _canonical_key_from_identifiers(phone=phone, email=email, lead_id=lead_id)
    now_iso = datetime.now().isoformat()
    src_low = (source or "superleap").strip().lower()

    with db_session() as conn:
        row = conn.execute("SELECT * FROM canonical_leads WHERE canonical_key = ?", (ckey,)).fetchone()
        sl_list = json.loads(row["superleap_json"] or "[]") if row else []
        dora_list = json.loads(row["dora_json"] or "[]") if row else []

        target_list = dora_list if "dora" in src_low else sl_list
        existing_texts = {str(x.get("text") or "").strip().lower() for x in target_list if isinstance(x, dict)}
        for act in activities:
            if isinstance(act, dict) and str(act.get("text") or "").strip():
                t_low = str(act["text"]).strip().lower()
                if t_low not in existing_texts:
                    target_list.append(
                        {
                            "date": str(act.get("date") or "Today"),
                            "source": str(act.get("source") or ("Dora" if "dora" in src_low else "SL Note")),
                            "text": str(act["text"]).strip()[:400],
                        }
                    )
                    existing_texts.add(t_low)

        conn.execute(
            """
            INSERT OR REPLACE INTO canonical_leads (
                canonical_key, lead_id, name, phone_masked, role_background, target_program,
                superleap_json, dora_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ckey,
                lead_id or (row["lead_id"] if row else ""),
                name or (row["name"] if row else ""),
                mask_phone_tail(phone) if phone else (row["phone_masked"] if row else ""),
                role_bg or (row["role_background"] if row else ""),
                program or (row["target_program"] if row else ""),
                json.dumps(sl_list[-12:], ensure_ascii=False),
                json.dumps(dora_list[-12:], ensure_ascii=False),
                now_iso,
            ),
        )
    return {"canonical_key": ckey, "superleap_count": len(sl_list), "dora_count": len(dora_list)}


def get_merged_canonical_lead(
    lead_id: str = "", phone: str = "", email: str = "", name: str = ""
) -> dict[str, Any]:
    init_db()
    ckey = _canonical_key_from_identifiers(phone=phone, email=email, lead_id=lead_id)
    with db_session() as conn:
        row = conn.execute("SELECT * FROM canonical_leads WHERE canonical_key = ?", (ckey,)).fetchone()
        if not row and lead_id:
            row = conn.execute("SELECT * FROM canonical_leads WHERE lead_id = ? LIMIT 1", (lead_id,)).fetchone()
    if not row:
        return {
            "lead_id": lead_id or "lead_demo",
            "phone": phone,
            "email": email,
            "name": name or "Prospective Learner",
            "superleap_activities": [],
            "dora_activities": [],
        }
    return {
        "lead_id": row["lead_id"] or lead_id,
        "phone": phone,
        "email": email,
        "name": row["name"] or name or "Prospective Learner",
        "role_background": row["role_background"] or "",
        "target_program": row["target_program"] or "",
        "superleap_activities": json.loads(row["superleap_json"] or "[]"),
        "dora_activities": json.loads(row["dora_json"] or "[]"),
    }


def get_cached_ai_summary(canonical_key: str, activity_hash: str) -> Optional[dict[str, Any]]:
    if not canonical_key or not activity_hash:
        return None
    init_db()
    with db_session() as conn:
        row = conn.execute(
            "SELECT summary_json FROM ai_summary_cache WHERE canonical_key = ? AND activity_hash = ?",
            (canonical_key, activity_hash),
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["summary_json"])
    except Exception:
        return None


def save_cached_ai_summary(canonical_key: str, activity_hash: str, digest: dict[str, Any]) -> None:
    if not canonical_key or not activity_hash:
        return
    init_db()
    with db_session() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO ai_summary_cache (canonical_key, activity_hash, summary_json, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (canonical_key, activity_hash, json.dumps(digest, ensure_ascii=False), datetime.now().isoformat()),
        )


def _extract_normalized_lead_id(lead_url: str = "", fallback_name: str = "") -> str:
    if lead_url:
        clean = lead_url.split("#")[0].split("?")[0].rstrip("/")
        slug = clean.split("/")[-1] if "/" in clean else clean
        tail = slug.split("_")[-1] if "_" in slug else slug
        if tail:
            return f"lead_{tail.lower()[:16]}"
    red = structured_logger.redact_lead_name(fallback_name)
    return red if red != "-" else "lead_record"


def record_dnp_health_snapshot(
    telephony_calls_parsed: Optional[int] = None,
    skip_reasons_counts: Optional[dict[str, int]] = None,
    last_error: Optional[str] = None,
    date_str: Optional[str] = None,
    stage_changed_count: Optional[int] = None,
    followups_count: Optional[int] = None,
    connected_undisposed_count: Optional[int] = None,
) -> None:
    """Persists real daily Loop A (Telephony/DNP/Follow-Up) health counters for Telegram & Dashboard."""
    init_db()
    day = date_str or datetime.now().strftime("%Y-%m-%d")
    now_iso = datetime.now().isoformat()
    with db_session() as conn:
        for col_def in (
            "stage_changed_count INTEGER DEFAULT 0",
            "followups_count INTEGER DEFAULT 0",
            "connected_undisposed_count INTEGER DEFAULT 0",
        ):
            try:
                conn.execute(f"ALTER TABLE dnp_health_daily ADD COLUMN {col_def}")
            except Exception:
                pass

        row = conn.execute("SELECT * FROM dnp_health_daily WHERE date_str = ?", (day,)).fetchone()
        cur_calls = int(row["telephony_calls_parsed"] or 0) if row else 0
        cur_skips = int(row["dnps_skipped"] or 0) if row else 0
        cur_stage_changed = int(row["stage_changed_count"] or 0) if (row and "stage_changed_count" in row.keys()) else 0
        cur_followups = int(row["followups_count"] or 0) if (row and "followups_count" in row.keys()) else 0
        cur_conn_undisp = int(row["connected_undisposed_count"] or 0) if (row and "connected_undisposed_count" in row.keys()) else 0
        try:
            cur_reasons = json.loads(row["skip_reasons_json"] or "{}") if row else {}
        except Exception:
            cur_reasons = {}
        cur_err = (row["last_error"] or "") if row else ""

        if telephony_calls_parsed is not None:
            cur_calls = max(cur_calls, int(telephony_calls_parsed))
        if stage_changed_count is not None:
            cur_stage_changed = max(cur_stage_changed, int(stage_changed_count))
        if followups_count is not None:
            cur_followups = max(cur_followups, int(followups_count))
        if connected_undisposed_count is not None:
            cur_conn_undisp = int(connected_undisposed_count)
        if skip_reasons_counts:
            cur_reasons = {str(k): int(v) for k, v in skip_reasons_counts.items() if int(v) > 0}
            cur_skips = sum(cur_reasons.values())
        if last_error is not None:
            clean_err = structured_logger.redact_pii_text(str(last_error)).strip()[:140]
            if clean_err:
                cur_err = f"{datetime.now().strftime('%H:%M')} {clean_err}"
            else:
                cur_err = ""

        conn.execute(
            """
            INSERT OR REPLACE INTO dnp_health_daily (
                date_str, telephony_calls_parsed, dnps_skipped, skip_reasons_json, last_error, updated_at,
                stage_changed_count, followups_count, connected_undisposed_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                day,
                cur_calls,
                cur_skips,
                json.dumps(cur_reasons, ensure_ascii=False),
                cur_err,
                now_iso,
                cur_stage_changed,
                cur_followups,
                cur_conn_undisp,
            ),
        )


def get_real_health_today(date_str: Optional[str] = None) -> dict[str, Any]:
    """Computes live Real Health metrics for Today: Telephony Calls, DNPs Marked, Stage Changed, Follow-Ups, Skipped, Last Error."""
    init_db()
    day = date_str or datetime.now().strftime("%Y-%m-%d")
    with db_session() as conn:
        for col_def in (
            "stage_changed_count INTEGER DEFAULT 0",
            "followups_count INTEGER DEFAULT 0",
            "connected_undisposed_count INTEGER DEFAULT 0",
        ):
            try:
                conn.execute(f"ALTER TABLE dnp_health_daily ADD COLUMN {col_def}")
            except Exception:
                pass
        row = conn.execute("SELECT * FROM dnp_health_daily WHERE date_str = ?", (day,)).fetchone()
        dnps_today = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM action_logbook
                WHERE date_str = ?
                  AND action_type IN ('AUTO_DNP', 'DNP_OVERRIDE')
                  AND verified_status NOT IN ('FAILED', 'BLOCKED_DRYRUN')
                """,
                (day,),
            ).fetchone()[0]
            or 0
        )
        qualified_today = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM action_logbook
                WHERE date_str = ?
                  AND action_type = 'AUTO_QUALIFIED'
                  AND verified_status NOT IN ('FAILED', 'BLOCKED_DRYRUN')
                """,
                (day,),
            ).fetchone()[0]
            or 0
        )
        err_row = conn.execute(
            """
            SELECT ts, action, detail FROM audit_events
            WHERE ts LIKE ? AND level IN ('ERROR', 'CRITICAL')
            ORDER BY id DESC LIMIT 1
            """,
            (f"{day}%",),
        ).fetchone()

    calls_parsed = int(row["telephony_calls_parsed"] or 0) if row else 0
    dnps_skipped = int(row["dnps_skipped"] or 0) if row else 0
    stage_changed = int(row["stage_changed_count"] or 0) if (row and "stage_changed_count" in row.keys()) else 0
    followups_today = int(row["followups_count"] or 0) if (row and "followups_count" in row.keys()) else 0
    conn_undisp = int(row["connected_undisposed_count"] or 0) if (row and "connected_undisposed_count" in row.keys()) else 0
    top_reason = "None"
    if row and row["skip_reasons_json"]:
        try:
            rmap = json.loads(row["skip_reasons_json"] or "{}")
            if isinstance(rmap, dict) and rmap:
                top_k, top_v = max(rmap.items(), key=lambda kv: int(kv[1] or 0))
                top_reason = f"{top_k} ({top_v})"
        except Exception:
            pass

    last_err = (row["last_error"] or "") if row else ""
    if not last_err and err_row:
        t_short = (err_row["ts"] or "")[11:16]
        last_err = f"{t_short} {err_row['action']}: {structured_logger.redact_pii_text(err_row['detail'] or '')}"[:120]

    return {
        "date_str": day,
        "telephony_calls_parsed_today": calls_parsed,
        "dnps_auto_marked_today": dnps_today,
        "qualified_auto_marked_today": qualified_today,
        "stage_changed_today": stage_changed,
        "followups_today": followups_today,
        "connected_undisposed_today": conn_undisp,
        "dnps_skipped_today": dnps_skipped,
        "top_skip_reason": top_reason,
        "last_actual_error": last_err or "None",
    }


def get_extension_dashboard_payload(limit_actions: int = 80, limit_audit: int = 60) -> dict[str, Any]:
    """
    Aggregates live Personal-PC heavy-processing state, ROI KPIs, historical `action_logbook`
    entries, and second-by-second `audit_events` for the Chrome Extension Operations Dashboard.
    Strictly DPDP Zero-PII sanitized (normalized lead IDs + redacted initials, never raw phones/emails).
    """
    init_db()
    today_str = datetime.now().strftime("%Y-%m-%d")
    ctrl = get_bot_control()
    cb_st = get_circuit_breaker_status()
    abort_st = get_mission_abort_state()

    with db_session() as conn:
        total_all = int(conn.execute("SELECT COUNT(*) FROM action_logbook").fetchone()[0] or 0)
        sniped_all = int(
            conn.execute("SELECT COUNT(*) FROM action_logbook WHERE action_type = 'LEAD_SNIPED'").fetchone()[0] or 0
        )
        own_tc_all = int(
            conn.execute("SELECT COUNT(*) FROM action_logbook WHERE action_type = 'OWN_REACTIVATED_TC'").fetchone()[0]
            or 0
        )
        dnp_all = int(
            conn.execute(
                "SELECT COUNT(*) FROM action_logbook WHERE action_type IN ('AUTO_DNP', 'DNP_OVERRIDE')"
            ).fetchone()[0]
            or 0
        )
        conn_all = int(
            conn.execute("SELECT COUNT(*) FROM action_logbook WHERE action_type = 'CONNECTED_DISP'").fetchone()[0] or 0
        )
        verified_all = int(
            conn.execute(
                "SELECT COUNT(*) FROM action_logbook WHERE verified_status IN ('VERIFIED', 'STAGED')"
            ).fetchone()[0]
            or 0
        )
        actions_today = int(
            conn.execute("SELECT COUNT(*) FROM action_logbook WHERE date_str = ?", (today_str,)).fetchone()[0] or 0
        )
        reclaimed_all = int(
            conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'STOLEN_RECLAIMED'").fetchone()[0] or 0
        )
        tc_collisions_prevented = int(
            conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action IN ('TC_COLLISION_SKIPPED', 'ABORT_TC_EXISTS', 'ABORT_OWNER_CHANGED')"
            ).fetchone()[0]
            or 0
        )

        raw_actions = conn.execute(
            """
            SELECT id, timestamp, date_str, loop_source, action_type, lead_name, lead_url,
                   summary, run_mode, verified_status, verification_proof
            FROM action_logbook
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(200, int(limit_actions))),),
        ).fetchall()

        today_sess_rows = conn.execute(
            "SELECT active_seconds, sniper_sweeps, dnp_sweeps FROM daemon_uptime_sessions WHERE date_str = ?",
            (today_str,),
        ).fetchall()

    cum_secs = sum(int(r["active_seconds"] or 0) for r in today_sess_rows)
    sniper_sweeps_day = sum(int(r["sniper_sweeps"] or 0) for r in today_sess_rows)
    dnp_sweeps_day = sum(int(r["dnp_sweeps"] or 0) for r in today_sess_rows)

    previous_actions = []
    for r in raw_actions:
        lid = _extract_normalized_lead_id(r["lead_url"] or "", r["lead_name"] or "")
        red_name = structured_logger.redact_lead_name(r["lead_name"] or "")
        clean_summary = structured_logger.redact_pii_text(r["summary"] or "")
        # Scrub any full customer name from summary text if present
        if r["lead_name"] and len(r["lead_name"].strip()) >= 3:
            clean_summary = clean_summary.replace(r["lead_name"].strip(), red_name)
        previous_actions.append(
            {
                "id": f"pc_{r['id']}",
                "ts": (r["timestamp"] or "").replace("T", " ")[:19],
                "date_str": r["date_str"] or "",
                "source_node": "Personal PC Engine",
                "loop_source": r["loop_source"] or "DAEMON",
                "action_type": r["action_type"] or "ACTION",
                "lead_id": lid,
                "lead_label": f"{lid} ({red_name})" if red_name != "-" else lid,
                "summary": clean_summary[:140],
                "run_mode": r["run_mode"] or config.RUN_MODE,
                "verified_status": r["verified_status"] or "VERIFIED",
                "proof": structured_logger.redact_pii_text(r["verification_proof"] or "")[:120],
            }
        )

    est_minutes_saved = round(
        (sniped_all + reclaimed_all) * 3.5 + (conn_all + dnp_all) * 1.5 + own_tc_all * 1.0, 1
    )
    ver_rate = round((verified_all / total_all) * 100.0, 1) if total_all > 0 else 100.0

    engine_meta = {
        "reactive_enabled": bool(ctrl.get("reactive_enabled", 1)),
        "reactive_interval_sec": int(ctrl.get("reactive_interval_sec") or 60),
        "disp_bot_enabled": bool(ctrl.get("disp_bot_enabled", 0)),
        "last_reactive_poll_at": (ctrl.get("last_reactive_poll_at") or "").replace("T", " ")[:19],
        "last_disp_poll_at": (ctrl.get("last_disp_poll_at") or "").replace("T", " ")[:19],
        "cb_tripped": bool(cb_st.get("tripped")),
        "aborted": bool(abort_st.get("aborted")),
        "uptime_today": format_duration_hms(cum_secs),
        "sniper_sweeps_today": sniper_sweeps_day,
        "dnp_sweeps_today": dnp_sweeps_day,
    }

    kpis = {
        "total_actions_all_time": total_all,
        "actions_today": actions_today,
        "sniped_total": sniped_all,
        "reclaimed_total": reclaimed_all,
        "own_tc_total": own_tc_all,
        "auto_dnp_total": dnp_all,
        "connected_disp_total": conn_all,
        "tc_collisions_prevented": tc_collisions_prevented,
        "verified_rate_pct": ver_rate,
        "estimated_minutes_saved": est_minutes_saved,
    }

    live_events = get_recent_audit_events(limit=limit_audit)
    real_health = get_real_health_today(today_str)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "engine": engine_meta,
        "kpis": kpis,
        "real_health": real_health,
        "previous_actions": previous_actions,
        "live_events": live_events,
        "compact_sync_snapshot": {
            "synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "engine": engine_meta,
            "kpis": kpis,
            "real_health": real_health,
            "recent_actions": previous_actions[:15],
        },
    }


# ============================================================================
# 11. DORA NOTIFICATIONS PERSISTENCE, MULTI-REP PRIORITY QUEUE & CALLING STATS
# ============================================================================
def was_alert_already_sent(lead_id: str, session_id: str, alert_type: str) -> bool:
    """Checks `sent_alerts` for an existing `(lead_id, session_id, alert_type)` delivery."""
    init_db()
    key = f"{(lead_id or '-').strip()}:{(session_id or 'default').strip()}:{(alert_type or 'alert').strip()}"
    with db_session() as conn:
        row = conn.execute("SELECT attempt_count FROM sent_alerts WHERE alert_key = ?", (key,)).fetchone()
        return bool(row and int(row["attempt_count"] or 0) > 0)


def record_alert_sent(
    lead_id: str,
    session_id: str,
    alert_type: str,
    lead_name: str = "",
    message_preview: str = "",
) -> str:
    """Records an outbound alert in `sent_alerts` for strict deduplication."""
    init_db()
    clean_lead = (lead_id or "-").strip()
    clean_sess = (session_id or "default").strip()
    clean_type = (alert_type or "alert").strip()
    key = f"{clean_lead}:{clean_sess}:{clean_type}"
    now_iso = datetime.now().isoformat(timespec="seconds")
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO sent_alerts (alert_key, lead_id, session_id, alert_type, attempt_count, last_sent_at)
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(alert_key) DO UPDATE SET
                attempt_count = attempt_count + 1,
                last_sent_at = excluded.last_sent_at
            """,
            (key, clean_lead, clean_sess, clean_type, now_iso),
        )
    return key


def upsert_dora_notification(
    *,
    notif_hash: str,
    rep_name: str,
    ts_iso: str,
    category: str,
    action_required: int,
    lead_id: str = "",
    lead_name: str = "",
    lead_url: str = "",
    summary: str = "",
    marked_read: int = 0,
    synced_to_sheet: int = 0,
) -> bool:
    """
    Inserts a parsed Dora notification deduplicated by `notif_hash`.
    Returns True if newly inserted, False if it already existed (updates `marked_read` if promoted to 1).
    """
    init_db()
    now_iso = datetime.now().isoformat(timespec="seconds")
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO dora_notifications (
                notif_hash, rep_name, ts_iso, category, action_required,
                lead_id, lead_name, lead_url, summary, marked_read, synced_to_sheet, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                notif_hash,
                (rep_name or config.REP_NAME or "PrimaryRep").strip(),
                ts_iso or now_iso,
                category or "INFO_ONLY",
                int(bool(action_required)),
                lead_id or "",
                lead_name or "",
                lead_url or "",
                summary or "",
                int(bool(marked_read)),
                int(bool(synced_to_sheet)),
                now_iso,
            ),
        )
        inserted = cur.rowcount > 0
        if not inserted:
            conn.execute(
                """
                UPDATE dora_notifications
                SET lead_name = CASE WHEN ? != '' THEN ? ELSE lead_name END,
                    lead_url = CASE WHEN ? != '' THEN ? ELSE lead_url END,
                    lead_id = CASE WHEN ? != '' THEN ? ELSE lead_id END,
                    marked_read = CASE WHEN ? = 1 THEN 1 ELSE marked_read END
                WHERE notif_hash = ?
                """,
                (
                    lead_name or "",
                    lead_name or "",
                    lead_url or "",
                    lead_url or "",
                    lead_id or "",
                    lead_id or "",
                    int(bool(marked_read)),
                    notif_hash,
                ),
            )
        return inserted


def mark_dora_notifications_read(notif_hashes: list[str]) -> int:
    if not notif_hashes:
        return 0
    init_db()
    with db_session() as conn:
        cur = conn.executemany(
            "UPDATE dora_notifications SET marked_read = 1 WHERE notif_hash = ?",
            [(h,) for h in notif_hashes],
        )
        return cur.rowcount


def mark_dora_notifications_synced(notif_hashes: list[str]) -> int:
    if not notif_hashes:
        return 0
    init_db()
    with db_session() as conn:
        cur = conn.executemany(
            "UPDATE dora_notifications SET synced_to_sheet = 1 WHERE notif_hash = ?",
            [(h,) for h in notif_hashes],
        )
        return cur.rowcount


def get_unsynced_dora_notifications(rep_name: str, limit: int = 200) -> list[dict]:
    init_db()
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM dora_notifications
            WHERE lower(rep_name) = lower(?) AND synced_to_sheet = 0
            ORDER BY created_at ASC
            LIMIT ?
            """,
            ((rep_name or "PrimaryRep").strip(), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]


def record_dora_sweep_run(metrics: dict) -> int:
    init_db()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO dora_sweep_runs (
                rep_name, run_ts, unread_before, parsed_count,
                actionable_followups_extracted, marked_read_count,
                unread_after, verified_zero_unread, duration_ms, status, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(metrics.get("rep_name") or config.REP_NAME or "PrimaryRep"),
                str(metrics.get("run_ts") or datetime.now().isoformat(timespec="seconds")),
                int(metrics.get("unread_before") or 0),
                int(metrics.get("parsed_count") or 0),
                int(metrics.get("actionable_followups_extracted") or 0),
                int(metrics.get("marked_read_count") or 0),
                int(metrics.get("unread_after") or 0),
                int(bool(metrics.get("verified_zero_unread"))),
                int(metrics.get("duration_ms") or 0),
                str(metrics.get("status") or "OK"),
                json.dumps(metrics.get("details") or {}, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid or 0)


def build_priority_queue_for_rep(rep_name: str, limit: int = 100) -> list[dict]:
    """
    Merges Dora notifications + SuperLeap/LeapFar bot state into a strict 4-tier priority queue:
      - P1: Overdue / Due Follow-Ups (Dora FOLLOW_UP_DUE / ESCALATION_OR_ACTION + SuperLeap scheduled callbacks)
      - P2: Fresh Acquired / Reactive Leads (Call ASAP)
      - P3: Warm Connected Pipeline
      - P4: Eligible DNP Retries
    Deduplicated by `(lead_id or lead_url or lead_name)` keeping the highest priority bucket.
    """
    init_db()
    rep = (rep_name or config.REP_NAME or "PrimaryRep").strip()
    items: list[dict] = []
    seen_keys: set[str] = set()

    def _add(priority: str, bucket: str, lead_name: str, lead_url: str, lead_id: str, source: str, reason: str, due: str, outcome: str, status: str) -> None:
        key = (lead_id or lead_url or lead_name or reason[:40]).strip().lower()
        if not key or key in seen_keys:
            return
        seen_keys.add(key)
        items.append(
            {
                "priority": priority,
                "bucket": bucket,
                "lead_name": lead_name or "Lead",
                "lead_url": lead_url or "",
                "lead_id": lead_id or "",
                "source": source,
                "reason": reason[:220],
                "due_time": due or "-",
                "last_outcome": outcome or "-",
                "status": status or "OPEN",
            }
        )

    with db_session() as conn:
        # P1 & P2 from Dora actionable notifications
        dora_rows = conn.execute(
            """
            SELECT * FROM dora_notifications
            WHERE lower(rep_name) = lower(?) AND action_required = 1
            ORDER BY CASE category
                WHEN 'FOLLOW_UP_DUE' THEN 1
                WHEN 'ESCALATION_OR_ACTION' THEN 1
                WHEN 'FRESH_OR_REACTIVE_LEAD' THEN 2
                ELSE 3
            END, created_at DESC
            LIMIT ?
            """,
            (rep, int(limit)),
        ).fetchall()
        for r in dora_rows:
            cat = r["category"]
            if cat in ("FOLLOW_UP_DUE", "ESCALATION_OR_ACTION"):
                _add(
                    "P1",
                    "Follow-Up",
                    r["lead_name"],
                    r["lead_url"],
                    r["lead_id"],
                    "Dora",
                    r["summary"],
                    r["ts_iso"],
                    cat,
                    "ACTION REQUIRED",
                )
            elif cat == "FRESH_OR_REACTIVE_LEAD":
                _add(
                    "P2",
                    "Fresh ASAP",
                    r["lead_name"],
                    r["lead_url"],
                    r["lead_id"],
                    "Dora",
                    r["summary"],
                    r["ts_iso"],
                    "New / Reactive",
                    "CALL ASAP",
                )

        # SuperLeap / Bot data (only attributed to the active local rep when rep matches config.REP_NAME)
        if rep.lower() == (config.REP_NAME or "PrimaryRep").strip().lower():
            # P2: Newly sniped / own-TC reactive leads from today
            today_str = datetime.now().strftime("%Y-%m-%d")
            act_rows = conn.execute(
                """
                SELECT * FROM action_logbook
                WHERE date_str = ?
                ORDER BY id DESC
                LIMIT 120
                """,
                (today_str,),
            ).fetchall()
            for r in act_rows:
                at = (r["action_type"] or "").upper()
                if at in ("SNIPED_LEAD", "OWN_TC_MARKED", "RECLAIMED_LEAD"):
                    _add(
                        "P2",
                        "Fresh ASAP",
                        r["lead_name"],
                        r["lead_url"],
                        "",
                        "Bot",
                        r["summary"] or at,
                        r["ts_display"] or today_str,
                        at,
                        r["verified_status"] or "OPEN",
                    )
                elif at == "CONNECTED_DISP":
                    _add(
                        "P3",
                        "Warm",
                        r["lead_name"],
                        r["lead_url"],
                        "",
                        "SuperLeap",
                        r["summary"] or "Connected follow-up",
                        r["ts_display"] or today_str,
                        "Connected",
                        "NURTURE",
                    )
                elif at == "AUTO_DNP":
                    _add(
                        "P4",
                        "DNP",
                        r["lead_name"],
                        r["lead_url"],
                        "",
                        "SuperLeap",
                        r["summary"] or "Eligible DNP retry",
                        r["ts_display"] or today_str,
                        "Not Connected",
                        "RETRY",
                    )

    rank = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}
    items.sort(key=lambda x: rank.get(x["priority"], 9))
    return items[: int(limit)]


def get_daily_calling_stats_for_rep(rep_name: str, date_str: Optional[str] = None) -> dict:
    """Computes verifiable daily roll-up metrics for `Team_Calling_Stats` per `(Date, Rep)`."""
    init_db()
    day = date_str or datetime.now().strftime("%Y-%m-%d")
    rep = (rep_name or config.REP_NAME or "PrimaryRep").strip()
    is_local_rep = rep.lower() == (config.REP_NAME or "PrimaryRep").strip().lower()

    total_dials = 0
    connects_gt30 = 0
    auto_dnps = 0
    fresh_acquired = 0
    followups_completed = 0
    vcs_booked = 0
    uptime_str = "-"

    with db_session() as conn:
        if is_local_rep:
            dh = conn.execute(
                "SELECT telephony_calls_parsed FROM dnp_health_daily WHERE date_str = ?",
                (day,),
            ).fetchone()
            if dh:
                total_dials = int(dh["telephony_calls_parsed"] or 0)

            rows = conn.execute(
                "SELECT action_type, summary FROM action_logbook WHERE date_str = ?",
                (day,),
            ).fetchall()
            for r in rows:
                at = (r["action_type"] or "").upper()
                sm = (r["summary"] or "").lower()
                if at == "AUTO_DNP":
                    auto_dnps += 1
                elif at == "CONNECTED_DISP":
                    connects_gt30 += 1
                    followups_completed += 1
                    if "vc booked" in sm or "video call" in sm:
                        vcs_booked += 1
                elif at in ("SNIPED_LEAD", "OWN_TC_MARKED", "RECLAIMED_LEAD"):
                    fresh_acquired += 1

            try:
                up = conn.execute(
                    "SELECT SUM(duration_seconds) AS secs FROM daemon_uptime_sessions WHERE date_str = ?",
                    (day,),
                ).fetchone()
                if up and up["secs"]:
                    uptime_str = format_duration_hms(int(up["secs"]))
            except Exception:
                pass

        d_runs = conn.execute(
            """
            SELECT
                COALESCE(SUM(unread_before), 0) AS found_sum,
                COALESCE(SUM(marked_read_count), 0) AS read_sum,
                COALESCE(SUM(actionable_followups_extracted), 0) AS fu_sum,
                MAX(verified_zero_unread) AS last_zero
            FROM dora_sweep_runs
            WHERE lower(rep_name) = lower(?) AND run_ts LIKE ?
            """,
            (rep, f"{day}%"),
        ).fetchone()
        latest_run = conn.execute(
            """
            SELECT verified_zero_unread FROM dora_sweep_runs
            WHERE lower(rep_name) = lower(?) AND run_ts LIKE ?
            ORDER BY id DESC LIMIT 1
            """,
            (rep, f"{day}%"),
        ).fetchone()
        dora_fu_count = conn.execute(
            """
            SELECT COUNT(*) AS c FROM dora_notifications
            WHERE lower(rep_name) = lower(?) AND created_at LIKE ? AND category = 'FOLLOW_UP_DUE'
            """,
            (rep, f"{day}%"),
        ).fetchone()

    return {
        "date": day,
        "rep": rep,
        "total_dials": total_dials,
        "connects_gt30": connects_gt30,
        "auto_dnps_marked": auto_dnps,
        "fresh_leads_acquired": fresh_acquired,
        "followups_due": int((dora_fu_count["c"] if dora_fu_count else 0) or (d_runs["fu_sum"] if d_runs else 0)),
        "followups_completed": followups_completed,
        "vcs_booked": vcs_booked,
        "dora_notifs_found": int((d_runs["found_sum"] if d_runs else 0) or 0),
        "dora_notifs_marked_read": int((d_runs["read_sum"] if d_runs else 0) or 0),
        "dora_verified_zero_unread": bool(latest_run["verified_zero_unread"]) if latest_run else True,
        "bot_uptime_last_sync": f"{uptime_str} | {datetime.now().strftime('%H:%M:%S')}",
    }


# ============================================================================
# PILLAR 4: SWEET-LEAD RADAR (`radar_leads`), CONNECTED OUTCOMES & HOURLY SYNC AUDIT
# ============================================================================
def upsert_radar_lead(rec: dict) -> dict:
    """Upserts a sweet-lead radar row keyed by `lead_hash`. Never downgrades terminal acquire statuses."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    lead_hash = str(rec.get("lead_hash") or "").strip()
    if not lead_hash:
        return {"ok": False, "reason": "missing lead_hash"}
    with db_session() as conn:
        cur = conn.execute("SELECT auto_acquire_status, first_seen_at FROM radar_leads WHERE lead_hash = ?", (lead_hash,)).fetchone()
        terminal = ("ACQUIRED BY BOT", "SKIPPED - OWNER ACTIVE", "SKIPPED - PROTECTED", "DISARMED")
        new_status = str(rec.get("auto_acquire_status") or "WATCHING")
        if cur and str(cur["auto_acquire_status"] or "") in terminal and new_status not in terminal:
            new_status = str(cur["auto_acquire_status"])
        conn.execute(
            """
            INSERT INTO radar_leads (
                lead_hash, lead_name, lead_url, product, stage, current_owner, last_activity_at,
                sweetness_signals, reactivation_count, quality_score, tat_window_hours, tat_expires_at,
                auto_acquire_status, acquire_note, first_seen_at, last_hourly_check, synced_to_sheet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(lead_hash) DO UPDATE SET
                lead_name = excluded.lead_name,
                lead_url = excluded.lead_url,
                product = excluded.product,
                stage = excluded.stage,
                current_owner = excluded.current_owner,
                last_activity_at = excluded.last_activity_at,
                sweetness_signals = excluded.sweetness_signals,
                reactivation_count = excluded.reactivation_count,
                quality_score = excluded.quality_score,
                tat_window_hours = excluded.tat_window_hours,
                tat_expires_at = excluded.tat_expires_at,
                auto_acquire_status = excluded.auto_acquire_status,
                last_hourly_check = excluded.last_hourly_check,
                synced_to_sheet = 0
            """,
            (
                lead_hash,
                str(rec.get("lead_name") or "")[:80],
                str(rec.get("lead_url") or ""),
                str(rec.get("product") or "")[:60],
                str(rec.get("stage") or "")[:40],
                str(rec.get("current_owner") or "")[:60],
                str(rec.get("last_activity_at") or ""),
                str(rec.get("sweetness_signals") or "")[:200],
                int(rec.get("reactivation_count") or 0),
                int(rec.get("quality_score") or 0),
                int(rec.get("tat_window_hours") or 24),
                str(rec.get("tat_expires_at") or ""),
                new_status,
                str(rec.get("acquire_note") or "")[:200],
                (cur["first_seen_at"] if cur and cur["first_seen_at"] else now_iso),
                str(rec.get("last_hourly_check") or now_iso),
            ),
        )
    return {"ok": True, "lead_hash": lead_hash, "auto_acquire_status": new_status}


def get_radar_lead(lead_hash: str) -> Optional[dict]:
    with db_session() as conn:
        r = conn.execute("SELECT * FROM radar_leads WHERE lead_hash = ?", (lead_hash,)).fetchone()
    return dict(r) if r else None


def list_radar_leads(statuses: Optional[tuple] = None, unsynced_only: bool = False, limit: int = 300) -> list[dict]:
    q = "SELECT * FROM radar_leads WHERE 1=1"
    args: list = []
    if statuses:
        q += f" AND auto_acquire_status IN ({','.join('?' for _ in statuses)})"
        args.extend(statuses)
    if unsynced_only:
        q += " AND synced_to_sheet = 0"
    q += " ORDER BY tat_expires_at ASC LIMIT ?"
    args.append(int(limit))
    with db_session() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def set_radar_acquire_status(lead_hash: str, status: str, note: str = "", last_activity_at: str = "") -> None:
    with db_session() as conn:
        if last_activity_at:
            conn.execute(
                "UPDATE radar_leads SET auto_acquire_status = ?, acquire_note = ?, last_activity_at = ?, synced_to_sheet = 0, last_hourly_check = ? WHERE lead_hash = ?",
                (status, note[:200], last_activity_at, datetime.now().isoformat(timespec="seconds"), lead_hash),
            )
        else:
            conn.execute(
                "UPDATE radar_leads SET auto_acquire_status = ?, acquire_note = ?, synced_to_sheet = 0, last_hourly_check = ? WHERE lead_hash = ?",
                (status, note[:200], datetime.now().isoformat(timespec="seconds"), lead_hash),
            )


def mark_radar_leads_synced(lead_hashes: list[str]) -> None:
    if not lead_hashes:
        return
    with db_session() as conn:
        conn.executemany("UPDATE radar_leads SET synced_to_sheet = 1 WHERE lead_hash = ?", [(h,) for h in lead_hashes])


def record_connected_outcome(rec: dict) -> dict:
    """Persists a connected (>30s) or follow-up outcome, deduplicated by `(lead_hash, date_str)` (latest wins)."""
    now = datetime.now()
    logged_at = str(rec.get("logged_at") or now.isoformat(timespec="seconds"))
    date_str = logged_at[:10]
    lead_hash = str(rec.get("lead_hash") or "").strip()
    if not lead_hash:
        return {"ok": False, "reason": "missing lead_hash"}
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO connected_outcomes (
                logged_at, date_str, rep_name, lead_hash, lead_name, lead_url, product, call_duration_sec,
                call_type, conversation_outcome, verdict_bucket, background_pain_points, why_worked,
                next_followup_at, followup_status, source, synced_to_sheet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(lead_hash, date_str) DO UPDATE SET
                logged_at = excluded.logged_at,
                lead_name = excluded.lead_name,
                lead_url = excluded.lead_url,
                product = CASE WHEN excluded.product != '' THEN excluded.product ELSE connected_outcomes.product END,
                call_duration_sec = MAX(connected_outcomes.call_duration_sec, excluded.call_duration_sec),
                call_type = excluded.call_type,
                conversation_outcome = excluded.conversation_outcome,
                verdict_bucket = excluded.verdict_bucket,
                background_pain_points = CASE WHEN excluded.background_pain_points != '' THEN excluded.background_pain_points ELSE connected_outcomes.background_pain_points END,
                why_worked = CASE WHEN excluded.why_worked != '' THEN excluded.why_worked ELSE connected_outcomes.why_worked END,
                next_followup_at = excluded.next_followup_at,
                followup_status = excluded.followup_status,
                source = excluded.source,
                synced_to_sheet = 0
            """,
            (
                logged_at,
                date_str,
                str(rec.get("rep_name") or config.REP_NAME or "PrimaryRep"),
                lead_hash,
                str(rec.get("lead_name") or "")[:80],
                str(rec.get("lead_url") or ""),
                str(rec.get("product") or "")[:60],
                int(rec.get("call_duration_sec") or 0),
                str(rec.get("call_type") or "Connected")[:40],
                str(rec.get("conversation_outcome") or "")[:60],
                str(rec.get("verdict_bucket") or "")[:30],
                str(rec.get("background_pain_points") or "")[:400],
                str(rec.get("why_worked") or "")[:300],
                str(rec.get("next_followup_at") or ""),
                str(rec.get("followup_status") or "OPEN")[:30],
                str(rec.get("source") or "BOT")[:30],
            ),
        )
    return {"ok": True, "lead_hash": lead_hash, "date_str": date_str}


def list_unsynced_connected_outcomes(limit: int = 200) -> list[dict]:
    with db_session() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM connected_outcomes WHERE synced_to_sheet = 0 ORDER BY logged_at ASC LIMIT ?", (int(limit),)
            ).fetchall()
        ]


def mark_connected_outcomes_synced(row_ids: list[int]) -> None:
    if not row_ids:
        return
    with db_session() as conn:
        conn.executemany("UPDATE connected_outcomes SET synced_to_sheet = 1 WHERE id = ?", [(int(i),) for i in row_ids])


def record_hourly_sync_run(rec: dict) -> int:
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO hourly_sync_runs (
                run_at, status, personal_leads, radar_scanned, radar_matched, acquired,
                skipped_owner_active, connected_logged, sheet_status, duration_ms, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(rec.get("run_at") or datetime.now().isoformat(timespec="seconds")),
                str(rec.get("status") or "OK"),
                int(rec.get("personal_leads") or 0),
                int(rec.get("radar_scanned") or 0),
                int(rec.get("radar_matched") or 0),
                int(rec.get("acquired") or 0),
                int(rec.get("skipped_owner_active") or 0),
                int(rec.get("connected_logged") or 0),
                str(rec.get("sheet_status") or ""),
                int(rec.get("duration_ms") or 0),
                str(rec.get("note") or "")[:300],
            ),
        )
        return int(cur.lastrowid or 0)


def list_my_tracked_leads_for_sheet(limit: int = 200) -> list[dict]:
    """Returns my own tracked leads (owned by me or targeted) for the hourly personal tab mirror."""
    with db_session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tracked_leads ORDER BY COALESCE(next_followup_at, '') DESC, last_seen_at DESC LIMIT ?",
                (int(limit) * 3,),
            ).fetchall()
        ]
    out = []
    for r in rows:
        if is_me(r.get("current_owner") or "") or int(r.get("is_target") or 0) == 1 or (r.get("next_followup_at") or "").strip():
            out.append(r)
        if len(out) >= limit:
            break
    return out


def upsert_tracked_lead_human_notes(
    *,
    lead_url: str,
    lead_name: str = "",
    stage: str = "",
    product: str = "",
    human_comment: str = "",
    next_followup_at: str = "",
    current_owner: str = "",
) -> dict[str, Any]:
    """
    Upserts human-written CRM conversation notes into `tracked_leads` so the Follow-Up Google Sheet
    (personal tab) mirrors conversation summaries automatically without overwriting manual Sheet cells.
    """
    init_db()
    clean_url = (lead_url or "").split("#")[0].split("?")[0].rstrip("/")
    if not clean_url:
        return {"ok": False, "reason": "missing_lead_url"}
    lead_key = normalize_lead_key(lead_url=clean_url, lead_name=lead_name)
    short_id = make_short_id(lead_key)
    now_iso = datetime.now().isoformat()
    owner_val = current_owner or config.CRM_OWNER_NAME or config.REP_NAME or "PrimaryRep"
    note_clean = " ".join((human_comment or "").split()).strip()

    with db_session() as conn:
        existing = conn.execute("SELECT * FROM tracked_leads WHERE lead_key = ?", (lead_key,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE tracked_leads
                SET lead_name = COALESCE(NULLIF(?, ''), lead_name),
                    lead_url = COALESCE(NULLIF(?, ''), lead_url),
                    current_owner = COALESCE(NULLIF(?, ''), current_owner),
                    ever_owned_by_me = 1,
                    disposition_tag = COALESCE(NULLIF(?, ''), disposition_tag),
                    product = COALESCE(NULLIF(?, ''), product),
                    personal_notes = COALESCE(NULLIF(?, ''), personal_notes),
                    next_followup_at = COALESCE(NULLIF(?, ''), next_followup_at),
                    last_seen_at = ?
                WHERE lead_key = ?
                """,
                (
                    lead_name.strip(),
                    clean_url,
                    owner_val,
                    stage.strip(),
                    product.strip(),
                    note_clean,
                    next_followup_at.strip(),
                    now_iso,
                    lead_key,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO tracked_leads (
                    lead_key, short_id, lead_name, lead_phone, lead_url,
                    current_owner, previous_owner, ever_owned_by_me,
                    disposition_tag, product, personal_notes, next_followup_at,
                    first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, '', ?, ?, '', 1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead_key,
                    short_id,
                    lead_name.strip() or "Lead",
                    clean_url,
                    owner_val,
                    stage.strip(),
                    product.strip(),
                    note_clean,
                    next_followup_at.strip(),
                    now_iso,
                    now_iso,
                ),
            )
    return {"ok": True, "lead_key": lead_key}


def get_latest_sheet_sync_health() -> dict[str, Any]:
    """Returns current Follow-Up Google Sheet webhook configuration & last sync status for Dashboard."""
    init_db()
    url = (getattr(config, "FOLLOW_UPS_SHEET_WEBHOOK_URL", "") or getattr(config, "APPS_SCRIPT_WEBHOOK_URL", "") or "").strip()
    configured = bool(url and url.startswith("http") and "YOUR_APPS_SCRIPT" not in url.upper())
    with db_session() as conn:
        row = conn.execute(
            "SELECT run_at, status, sheet_status, personal_leads, connected_logged, note FROM hourly_sync_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not configured:
        return {
            "configured": False,
            "status": "UNCONFIGURED (.env)",
            "last_sync_at": dict(row)["run_at"] if row else "--",
            "detail": "Set FOLLOW_UPS_SHEET_WEBHOOK_URL in .env and run scripts/test_sheet_sync.py",
        }
    if not row:
        return {
            "configured": True,
            "status": "READY (Pending Sync)",
            "last_sync_at": "--",
            "detail": "Webhook URL configured; awaiting sync cycle",
        }
    d = dict(row)
    return {
        "configured": True,
        "status": d.get("sheet_status") or d.get("status") or "OK",
        "last_sync_at": d.get("run_at") or "--",
        "detail": f"personal={d.get('personal_leads', 0)} connected={d.get('connected_logged', 0)}",
    }
