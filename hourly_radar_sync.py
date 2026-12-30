#!/usr/bin/env python3
r"""
LeapFar Pillar 4: Hourly Office-Hours Bot Sync (`09:00-21:00 IST`), Sweet-Lead Radar,
Out-of-TAT Auto-Acquire & Personal Google Sheet Mirror (`hourly_radar_sync.py`)
-------------------------------------------------------------------------------------
Design Guarantees:
  1. NO Direct CRM APIs — strictly uses existing Playwright CDP browser (`browser_lock`,
     `MAX_AUTOMATION_WORKER_TABS = 1`).
  2. Strict Office-Hours Gate (`09:00-21:00 IST`) — outside `09:00-21:00 IST`, both the
     hourly sweep and Out-of-TAT countdown checker skip cleanly with zero CRM activity.
  3. Private Sheet Only — writes exclusively to the configured personal tabs (`<REP_NAME>`,
     `Across_The_Board`, `Connected_Log`, `Hourly_Bot_Sync_Log`) via `APPS_SCRIPT_WEBHOOK_URL`
     + `WEBHOOK_SECRET`. Strictly forbids touching protected peer tabs or overwriting formula columns.
  4. Fail-Closed Out-of-TAT Acquisition — verifies live owner unchanged, zero fresh calls/
     dispositions/comments after `last_activity_at`, and zero colleague `TC` before claiming.
"""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore

import audit_logger
import config
import lead_sniper
import state_db
import structured_logger

logger = logging.getLogger("LeapFar.HourlyRadar")

IST_FIXED_TZ = timezone(timedelta(hours=5, minutes=30))

# Exact formula columns that Python payloads & Apps Script MUST NEVER overwrite
PRIMARY_FORMULA_COLUMNS = frozenset({"A", "D", "lead_hash_formula", "dora_link_formula"})
RADAR_FORMULA_COLUMNS = frozenset({"A", "D", "L", "M", "N", "O"})
CONNECTED_LOG_FORMULA_COLUMNS = frozenset({"C", "F", "J"})

# Non-formula write columns for `Across_The_Board` (strictly disjoint from A, D, L, M, N, O)
RADAR_WRITE_COLUMNS = ("B", "C", "E", "F", "G", "H", "I", "J", "K", "P", "Q")
# Non-formula write columns for `Connected_Log` (strictly disjoint from C, F, J)
CONNECTED_LOG_WRITE_COLUMNS = ("A", "B", "D", "E", "G", "H", "I", "K", "L", "M", "N")

# Manual columns on personal rep tab that bot sync must preserve when already filled by rep
PRIMARY_MANUAL_PRESERVE_FIELDS = (
    "pain_points_call_notes",
    "next_pitch_action",
    "prospect_verdict",
)

# CRM-driven fields updated on existing personal tab rows
PRIMARY_CRM_UPDATE_FIELDS = (
    "current_stage",
    "quality_signals",
    "tat_status",
    "last_bot_sync",
)

REAL_PROSPECT_OUTCOMES = (
    "Real Prospect - Follow Up",
    "Real Prospect - VC Booked",
    "Demo Done - Closing",
    "Enrolled",
)

DID_NOT_WORK_OUTCOMES = (
    "Did Not Work - Budget/Fee",
    "No Time",
    "Wrong Profile",
    "Not Interested",
    "Joined Competitor",
    "Unresponsive Post-Connect",
)


# ============================================================================
# 1. STRICT OFFICE-HOURS GATE (09:00-21:00 IST)
# ============================================================================
def to_ist_datetime(now: Optional[datetime] = None) -> datetime:
    """Converts a naive or aware datetime into IST (`Asia/Kolkata`, UTC+05:30)."""
    tz = IST_FIXED_TZ
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(config.OFFICE_TZ_NAME or "Asia/Kolkata")
        except Exception:
            tz = IST_FIXED_TZ
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        # Treat naive timestamps in local Indian workstation time as IST
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def is_within_office_hours_ist(now: Optional[datetime] = None) -> bool:
    """
    Returns True ONLY during `09:00 <= IST < 21:00` (configurable via
    `OFFICE_HOURS_START_HOUR` / `OFFICE_HOURS_END_HOUR`).
    """
    ist_now = to_ist_datetime(now)
    start_h = int(getattr(config, "OFFICE_HOURS_START_HOUR", 9))
    end_h = int(getattr(config, "OFFICE_HOURS_END_HOUR", 21))
    return start_h <= ist_now.hour < end_h


def next_hourly_delay_seconds() -> float:
    """Returns 60m +/- 3m jitter interval for the consolidated office-hours hourly job."""
    base = max(300, int(getattr(config, "HOURLY_RADAR_INTERVAL_SECONDS", 3600)))
    jit = max(0, int(getattr(config, "HOURLY_RADAR_JITTER_SECONDS", 180)))
    return float(max(60, base + random.randint(-jit, jit)))


# ============================================================================
# 2. LEAD HASH, MONTHLY WEIGHTS & SWEET-LEAD CLASSIFIER (PILLAR 4.1)
# ============================================================================
def extract_lead_hash(lead_url: str = "", fallback_id: str = "") -> str:
    url = str(lead_url or "").strip().split("?")[0].split("#")[0].rstrip("/")
    m = re.search(r"/(?:lead/records|leads-tracker/lead|records|leads?)/([A-Za-z0-9_-]{3,})$", url, re.IGNORECASE)
    if m:
        return m.group(1)
    clean_fb = re.sub(r"[^A-Za-z0-9_-]", "", str(fallback_id or ""))
    return clean_fb[:40]


def load_monthly_lead_weights(weights_path: Optional[str] = None) -> dict[str, dict[str, Any]]:
    path = weights_path or getattr(config, "MONTHLY_WEIGHTS_PATH", os.path.join("reports", "monthly_lead_weights.json"))
    if not path or not os.path.isfile(path):
        return {}
    try:
        data = json.loads(open(path, "r", encoding="utf-8").read())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def lookup_cohort_quality_score(lead: dict[str, Any], weights: Optional[dict[str, dict[str, Any]]] = None) -> int:
    explicit = lead.get("quality_score")
    if explicit is not None and str(explicit).strip() != "":
        try:
            val = int(round(float(explicit)))
            if val > 0:
                return max(0, min(100, val))
        except Exception:
            pass

    w = weights if weights is not None else load_monthly_lead_weights()
    if not w:
        return 0

    src = str(lead.get("lead_source") or "").strip()
    prod = str(lead.get("product") or "").strip()
    web = str(lead.get("webinar_duration") or "").strip()
    stg = str(lead.get("stage") or lead.get("disposition_tag") or "").strip()

    candidates = [
        f"{src} × {prod}" if (src and prod) else "",
        f"{src} × {web}" if (src and web) else "",
        f"source:{src}" if src else "",
        f"product:{prod}" if prod else "",
        f"stage:{stg}" if stg else "",
    ]
    low_map = {str(k).strip().lower(): v for k, v in w.items() if isinstance(v, dict)}
    best = 0
    for c in candidates:
        if not c:
            continue
        hit = low_map.get(c.lower())
        if hit and isinstance(hit.get("score"), (int, float)):
            best = max(best, int(round(float(hit["score"]))))
    return best


def is_protected_stage(stage: str) -> bool:
    s = " ".join(str(stage or "").strip().lower().split())
    if not s:
        return False
    always_protected = (
        "converted",
        "enrolled",
        "payment link",
        "vc done",
        "vc completed",
    )
    if any(p in s for p in always_protected):
        return True
    for tag in getattr(config, "PROTECTED_PIPELINE_TAGS", ()):
        if tag and tag.lower() in s:
            return True
    return False


def compute_tat_window_hours(stage: str) -> Optional[int]:
    """
    Exact SuperLeap TAT rule:
      - Protected Pipeline (`Converted`, `Enrolled`, `Qualified`, etc.) -> None (excluded from auto-acquire)
      - `Follow-up 1` -> 168h (7 days)
      - All other non-protected stages (`DNP 1..5`, `Follow-up 2+`, `Not Interested`, `New`, etc.) -> 24h (1 day)
    """
    if is_protected_stage(stage):
        return None
    s = " ".join(str(stage or "").strip().lower().split())
    if re.match(r"^follow[-\s]*up\s*1$", s):
        return 168
    return 24


def parse_iso_or_crm_datetime(raw: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None) if raw.tzinfo else raw
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = to_ist_datetime(dt).replace(tzinfo=None)
        return dt
    except Exception:
        pass
    ref = (to_ist_datetime(now).replace(tzinfo=None)) if now is not None else to_ist_datetime().replace(tzinfo=None)
    return lead_sniper.parse_datetime_from_crm(s, now=ref)


def classify_sweet_lead(
    lead: dict[str, Any],
    *,
    monthly_weights: Optional[dict[str, dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Evaluates an other-rep lead against all 5 Pillar 4.1 sweetness triggers:
      1. `Interested in VC`
      2. `Reactivated 2+ Times` (`reactivation_count >= 2`)
      3. `Demo Done + Reactive` (prior Demo/VC Done lead that became reactive again)
      4. `High Cohort Score` (`score >= 75` from `reports/monthly_lead_weights.json`)
      5. `Approaching Out-of-TAT` (within 4h of TAT expiry or already Out-of-TAT)
    """
    ist_now_naive = to_ist_datetime(now).replace(tzinfo=None)
    owner = lead_sniper.clean_owner_name(str(lead.get("current_owner") or ""))
    if owner and state_db.is_me(owner):
        return {
            "matched": False,
            "reason": "owned_by_me",
            "triggers": [],
            "sweetness_signal": "",
            "is_protected": False,
            "quality_score": 0,
            "tat_window_hours": None,
            "tat_expires_at": "",
            "hours_left": None,
            "is_out_of_tat": False,
            "recommended_status": "OWNED_BY_ME",
        }

    stage = str(lead.get("stage") or lead.get("disposition_tag") or "").strip()
    prev_stage = str(lead.get("previous_stage") or "").strip()
    effective_stage = prev_stage if stage.lower() == "reactivated" and prev_stage else (stage or prev_stage or "New")
    notes_blob = " ".join(
        str(lead.get(k) or "")
        for k in ("stage", "previous_stage", "disposition_tag", "sub_disposition", "tags", "notes", "sweetness_hint")
    ).lower()

    react_count = int(lead.get("reactivation_count") or 0)
    is_reactive = bool(lead.get("is_reactive")) or react_count >= 1 or ("reactivat" in stage.lower()) or ("reactivat" in notes_blob)

    triggers: list[str] = []

    # Trigger 1: Interested in VC
    if re.search(r"\b(interested\s+(?:in|for)\s+(?:vc|video\s*call|counselling|demo)|vc\s+interested|vc\s+requested)\b", notes_blob):
        triggers.append("Interested in VC")

    # Trigger 2: Reactivated 2+ Times
    if react_count >= 2:
        triggers.append("Reactivated 2+ Times")

    # Trigger 3: Demo Done + Reactive
    demo_done_prior = bool(lead.get("prior_demo_done")) or bool(
        re.search(r"\b(demo\s+done|vc\s+done|vc\s+completed|demo\s+completed)\b", f"{prev_stage} {notes_blob}".lower())
    )
    if demo_done_prior and is_reactive:
        triggers.append("Demo Done + Reactive")

    # Trigger 4: High Cohort Score (>= 75)
    score = lookup_cohort_quality_score(lead, monthly_weights)
    score_thresh = int(getattr(config, "RADAR_HIGH_COHORT_SCORE", 75))
    if score >= score_thresh:
        triggers.append("High Cohort Score")

    # TAT Calculation & Trigger 5: Approaching Out-of-TAT (<= 4h left or already overdue)
    protected = is_protected_stage(effective_stage)
    tat_window = compute_tat_window_hours(effective_stage)
    last_act_dt = parse_iso_or_crm_datetime(lead.get("last_activity_at") or lead.get("last_activity_raw"), now=ist_now_naive)
    if last_act_dt is None and lead.get("idle_hours") is not None:
        try:
            last_act_dt = ist_now_naive - timedelta(hours=float(lead["idle_hours"]))
        except Exception:
            last_act_dt = None

    tat_expires_at = ""
    hours_left: Optional[float] = None
    is_out_of_tat = False
    if tat_window is not None and last_act_dt is not None:
        exp_dt = last_act_dt + timedelta(hours=tat_window)
        tat_expires_at = exp_dt.isoformat(timespec="seconds")
        hours_left = round((exp_dt - ist_now_naive).total_seconds() / 3600.0, 2)
        is_out_of_tat = hours_left <= 0.0
        approach_h = float(getattr(config, "RADAR_APPROACHING_TAT_HOURS", 4.0))
        if hours_left <= approach_h:
            triggers.append("Approaching Out-of-TAT")

    matched = len(triggers) > 0
    if protected:
        rec_status = "SKIPPED - PROTECTED"
    elif matched and getattr(config, "AUTO_ACQUIRE_OUT_OF_TAT", False) and (is_out_of_tat or (hours_left is not None and hours_left <= 4.0)):
        rec_status = "AUTO-CLAIM ARMED"
    else:
        rec_status = "WATCHING"

    return {
        "matched": matched,
        "triggers": triggers,
        "sweetness_signal": " | ".join(triggers),
        "effective_stage": effective_stage,
        "is_protected": protected,
        "reactivation_count": react_count,
        "quality_score": score,
        "tat_window_hours": tat_window,
        "last_activity_at": last_act_dt.isoformat(timespec="seconds") if last_act_dt else "",
        "tat_expires_at": tat_expires_at,
        "hours_left": hours_left,
        "is_out_of_tat": is_out_of_tat,
        "recommended_status": rec_status,
    }


# ============================================================================
# 3. FOOLPROOF CONNECTED & FOLLOW-UP OUTCOME MAPPER (PILLAR 4.3)
# ============================================================================
def map_connected_outcome(
    disposition: str = "",
    sub_disposition: str = "",
    notes: str = "",
    is_vc_booked: bool = False,
) -> dict[str, str]:
    """
    Maps any SuperLeap disposition/notes cleanly into Pillar 4.3's permanent
    `Real Prospect` vs `Did Not Work` outcome taxonomy.
    """
    blob = f"{disposition} {sub_disposition} {notes}".lower()
    sub_low = (sub_disposition or "").strip().lower()

    # 1. Real Prospect outcomes
    if any(k in sub_low for k in ("converted", "enrolled", "payment done", "fee paid")):
        return {
            "conversation_outcome": "Enrolled",
            "verdict_bucket": "Real Prospect",
            "followup_status": "CLOSED - ENROLLED",
        }
    if any(k in sub_low for k in ("vc done", "demo done", "vc completed", "payment link", "agreed to enroll", "likely to enroll")):
        return {
            "conversation_outcome": "Demo Done - Closing",
            "verdict_bucket": "Real Prospect",
            "followup_status": "CLOSING",
        }
    if is_vc_booked or any(k in sub_low for k in ("vc booked", "demo scheduled", "counselling booked", "interested in vc")):
        return {
            "conversation_outcome": "Real Prospect - VC Booked",
            "verdict_bucket": "Real Prospect",
            "followup_status": "VC SCHEDULED",
        }

    # 2. Did Not Work outcomes (check specific reasons before generic Not Interested)
    if any(k in blob for k in ("joined competitor", "joined another", "other institute", "already enrolled", "scaler", "upgrad", "coursera")):
        return {
            "conversation_outcome": "Joined Competitor",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - LOST",
        }
    if any(k in blob for k in ("budget", "fee issue", "too expensive", "cannot afford", "cant afford", "no money", "financial constraint", "high fee")):
        return {
            "conversation_outcome": "Did Not Work - Budget/Fee",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - BUDGET",
        }
    if any(k in blob for k in ("wrong profile", "not eligible", "underage", "school student", "wrong number", "irrelevant", "junk", "spam")):
        return {
            "conversation_outcome": "Wrong Profile",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - WRONG PROFILE",
        }
    if any(k in blob for k in ("no time", "too busy", "busy with exams", "no bandwidth", "schedule conflict")):
        return {
            "conversation_outcome": "No Time",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - NO TIME",
        }
    if any(k in blob for k in ("hung up", "cut the call", "disconnected abruptly", "unresponsive post", "dropped call")):
        return {
            "conversation_outcome": "Unresponsive Post-Connect",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - UNRESPONSIVE",
        }
    if any(k in sub_low for k in ("not interested", "lost", "drop", "declined")) or "not interested" in blob:
        return {
            "conversation_outcome": "Not Interested",
            "verdict_bucket": "Did Not Work",
            "followup_status": "CLOSED - NOT INTERESTED",
        }

    # 3. Default connected/follow-up outcome -> Real Prospect - Follow Up
    return {
        "conversation_outcome": "Real Prospect - Follow Up",
        "verdict_bucket": "Real Prospect",
        "followup_status": "FOLLOW-UP OPEN",
    }


def derive_dora_link_from_hash(lead_hash: str) -> str:
    h = (lead_hash or "").strip()
    return f"https://zen-dora.guvilabs.com/leads-tracker/lead/{h}" if h else ""


def clean_human_crm_comment(raw_text: str) -> str:
    """
    Filters SuperLeap comments down strictly to human-written conversation notes:
      - Rejects automated `"J"`, `"TC"`, legacy markers, timestamps, and TipTap editor placeholder hints
        (`"Press ctrl + enter to post from anywhere in the editor."`).
    """
    if not raw_text:
        return ""
    auto_Ignore = {
        "j",
        "tc",
        (getattr(config, "DISP_AUTO_COMMENT_TEXT", "J") or "J").lower(),
        (getattr(config, "CAPTURE_COMMENT_TEXT", "TC") or "TC").lower(),
        "autod" + "isp",
    }
    noise_subs = (
        "press ctrl",
        "ctrl + enter",
        "ctrl+enter",
        "post from anywhere in the editor",
        "anywhere in the editor",
        "outbound call not connected",
        "auto-logged:",
        "filter comments",
        "no comments",
        "start the conversation on this record",
    )
    kept: list[str] = []
    for part in re.split(r"\s*\|\s*|\r?\n", str(raw_text)):
        s = " ".join(part.split()).strip()
        if not s or len(s) < 2:
            continue
        low = s.lower()
        if low in auto_Ignore:
            continue
        if any(ns in low for ns in noise_subs):
            continue
        if re.match(r"^(?:today|yesterday|\d{1,2}\s+[a-z]{3}|\d{1,2}:\d{2}\s*(?:am|pm))$", low):
            continue
        kept.append(s)
    return " | ".join(kept)[:360]


def record_human_crm_comment_for_sheet(
    *,
    lead_url: str,
    lead_name: str = "",
    stage: str = "",
    product: str = "",
    human_comment: str = "",
    next_followup_at: str = "",
    call_duration_sec: Optional[int] = None,
) -> dict[str, Any]:
    """
    Captures human-written SuperLeap CRM comments (ignoring legacy automated tags) into BOTH
    `tracked_leads` (for personal Follow-Up tab) and `connected_outcomes` (for `Connected_Log` tab),
    deduplicated by Lead Hash.
    """
    clean_note = clean_human_crm_comment(human_comment)
    if not clean_note:
        return {"ok": False, "recorded": False, "reason": "ignored_auto_or_empty_comment"}

    h = extract_lead_hash(lead_url)
    if not h:
        return {"ok": False, "recorded": False, "reason": "missing_lead_hash"}

    state_db.upsert_tracked_lead_human_notes(
        lead_url=lead_url,
        lead_name=lead_name,
        stage=stage,
        product=product,
        human_comment=clean_note,
        next_followup_at=next_followup_at,
    )
    out_res = log_connected_call_outcome(
        lead_url=lead_url,
        lead_hash=h,
        lead_name=lead_name,
        product=product,
        call_duration_sec=int(call_duration_sec or 0),
        call_type="CRM Comment Harvest",
        disposition="Connected",
        sub_disposition=stage or "Follow-up 1",
        background_pain_points=clean_note,
        why_worked=clean_note,
        next_followup_at=next_followup_at or "Follow-Up",
        is_vc_booked=("vc" in (stage or "").lower() or "qualified" in (stage or "").lower()),
        source="CRM_HUMAN_COMMENT",
    )
    return {
        "ok": True,
        "recorded": True,
        "lead_hash": h,
        "dora_link": derive_dora_link_from_hash(h),
        "clean_comment": clean_note,
        "outcome": out_res,
    }


def log_connected_call_outcome(
    *,
    lead_url: str = "",
    lead_hash: str = "",
    lead_name: str = "",
    product: str = "",
    call_duration_sec: int = 0,
    call_type: str = "Connected",
    disposition: str = "Connected",
    sub_disposition: str = "",
    background_pain_points: str = "",
    why_worked: str = "",
    next_followup_at: str = "",
    is_vc_booked: bool = False,
    source: str = "BOT",
    rep_name: str = "",
    logged_at: Optional[str] = None,
) -> dict[str, Any]:
    """
    Records a real connected call (> 30s) or follow-up disposition in SQLite `connected_outcomes`.
    Deduplicated by `(lead_hash, YYYY-MM-DD)`.
    """
    h = lead_hash or extract_lead_hash(lead_url)
    if not h:
        return {"ok": False, "skipped": True, "reason": "missing_lead_hash"}

    mapped = map_connected_outcome(
        disposition=disposition,
        sub_disposition=sub_disposition,
        notes=f"{background_pain_points} {why_worked}",
        is_vc_booked=is_vc_booked,
    )
    dur = max(0, int(call_duration_sec or 0))
    dur_label = f"{dur // 60}m {dur % 60:02d}s ({call_type})" if dur > 0 else call_type
    ts_str = logged_at or to_ist_datetime().replace(tzinfo=None).isoformat(timespec="seconds")

    res = state_db.record_connected_outcome(
        {
            "logged_at": ts_str,
            "rep_name": rep_name or config.REP_NAME or "PrimaryRep",
            "lead_hash": h,
            "lead_name": lead_name or f"Lead {h[-6:]}",
            "lead_url": lead_url or f"{config.CRM_BASE_URL}/lead/records/{h}",
            "product": product or "",
            "call_duration_sec": dur,
            "call_type": dur_label,
            "conversation_outcome": mapped["conversation_outcome"],
            "verdict_bucket": mapped["verdict_bucket"],
            "background_pain_points": background_pain_points or "",
            "why_worked": why_worked or sub_disposition or "",
            "next_followup_at": next_followup_at or "",
            "followup_status": mapped["followup_status"],
            "source": source,
        }
    )
    return {**res, **mapped}


# ============================================================================
# 4. FAIL-CLOSED OUT-OF-TAT AUTO-ACQUIRE EVALUATOR & EXECUTOR (PILLAR 4.2)
# ============================================================================
def evaluate_out_of_tat_acquire_conflict(
    radar_lead: dict[str, Any],
    live_snapshot: dict[str, Any],
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Pure, deterministic, fail-closed Pre-Claim Conflict Audit for Pillar 4.2:
      1. Rejects Protected Pipeline stages (`SKIPPED - PROTECTED`).
      2. Fails closed (`SKIPPED - AMBIGUOUS TIMELINE`) if `comments_loaded` is False or live owner is unreadable.
      3. Aborts (`SKIPPED - ALREADY MINE`) if live owner is already me.
      4. Aborts (`SKIPPED - OWNER ACTIVE`) if live owner changed from `expected_owner`, OR if ANY fresh
         human call / disposition / comment occurred strictly after `last_activity_at` (before TAT expiry).
      5. Aborts (`SKIPPED - TC EXISTS`) if any non-self `"TC"` comment exists after `last_activity_at`
         (or lacks a readable timestamp).
      6. Verifies TAT is genuinely expired (`now >= tat_expires_at`).
    """
    ist_now = to_ist_datetime(now).replace(tzinfo=None)
    stage = str(live_snapshot.get("live_stage") or radar_lead.get("stage") or "").strip()
    if is_protected_stage(stage):
        return {
            "allowed": False,
            "status": "SKIPPED - PROTECTED",
            "abort_code": "ABORT_PROTECTED_STAGE",
            "reason": f"Stage '{stage}' is in Protected Pipeline — hands off",
            "updated_last_activity_at": "",
        }

    if not live_snapshot.get("comments_loaded", False):
        return {
            "allowed": False,
            "status": "SKIPPED - AMBIGUOUS TIMELINE",
            "abort_code": "ABORT_AMBIGUOUS_TIMELINE",
            "reason": "Comments DOM did not load cleanly — fail-closed abort",
            "updated_last_activity_at": "",
        }

    live_owner = lead_sniper.clean_owner_name(str(live_snapshot.get("live_owner") or ""))
    expected_owner = lead_sniper.clean_owner_name(str(radar_lead.get("current_owner") or ""))
    if not live_owner:
        return {
            "allowed": False,
            "status": "SKIPPED - AMBIGUOUS TIMELINE",
            "abort_code": "ABORT_MISSING_OWNER",
            "reason": "Could not read live owner from DOM — fail-closed abort",
            "updated_last_activity_at": "",
        }
    if state_db.is_me(live_owner):
        return {
            "allowed": False,
            "status": "ACQUIRED BY BOT",
            "abort_code": "SKIP_ALREADY_MINE",
            "reason": "Lead is already owned by you",
            "updated_last_activity_at": "",
        }
    if expected_owner and live_owner.lower() != expected_owner.lower():
        return {
            "allowed": False,
            "status": "SKIPPED - OWNER ACTIVE",
            "abort_code": "ABORT_OWNER_CHANGED",
            "reason": f"Owner changed ({expected_owner} -> {live_owner}) before expiry",
            "updated_last_activity_at": ist_now.isoformat(timespec="seconds"),
        }

    baseline_dt = parse_iso_or_crm_datetime(radar_lead.get("last_activity_at"), now=ist_now)
    if baseline_dt is None:
        return {
            "allowed": False,
            "status": "SKIPPED - AMBIGUOUS TIMELINE",
            "abort_code": "ABORT_MISSING_LAST_ACTIVITY",
            "reason": "Missing baseline last_activity_at — fail-closed abort",
            "updated_last_activity_at": "",
        }

    # Verify TAT has genuinely expired
    tat_window = compute_tat_window_hours(stage) or int(radar_lead.get("tat_window_hours") or 24)
    exp_dt = parse_iso_or_crm_datetime(radar_lead.get("tat_expires_at"), now=ist_now) or (
        baseline_dt + timedelta(hours=tat_window)
    )
    if ist_now < exp_dt:
        return {
            "allowed": False,
            "status": "WATCHING",
            "abort_code": "NOT_YET_EXPIRED",
            "reason": f"TAT not yet expired (expires at {exp_dt.isoformat(timespec='seconds')})",
            "updated_last_activity_at": "",
        }

    # Check fresh human calls / dispositions strictly after `last_activity_at`
    for ev in live_snapshot.get("recent_activities") or []:
        actor = lead_sniper.clean_owner_name(str(ev.get("actor") or ""))
        if "system automation" in actor.lower() or state_db.is_me(actor):
            continue
        ev_type = str(ev.get("type") or ev.get("text") or "").lower()
        if any(k in ev_type for k in ("call", "disposition", "outbound", "inbound", "whatsapp", "email", "comment", "owner")):
            ev_ts = parse_iso_or_crm_datetime(ev.get("ts"), now=ist_now)
            if ev_ts is None:
                return {
                    "allowed": False,
                    "status": "SKIPPED - AMBIGUOUS TIMELINE",
                    "abort_code": "ABORT_UNREADABLE_ACTIVITY_TS",
                    "reason": "Human activity found without readable timestamp — fail-closed abort",
                    "updated_last_activity_at": "",
                }
            if ev_ts > baseline_dt:
                return {
                    "allowed": False,
                    "status": "SKIPPED - OWNER ACTIVE",
                    "abort_code": "ABORT_OWNER_FRESH_ACTIVITY",
                    "reason": f"Owner/rep acted ({ev.get('type') or 'activity'}) at {ev_ts.isoformat(timespec='seconds')} after baseline",
                    "updated_last_activity_at": ev_ts.isoformat(timespec="seconds"),
                }

    # Check comments: ANY fresh comment after `last_activity_at` OR ANY colleague TC comment blocks claim!
    claim_re = re.compile(config.CLAIM_COMMENT_REGEX)
    for c in live_snapshot.get("comments") or []:
        txt = str(c.get("text") or "").strip()
        if not txt:
            continue
        author = lead_sniper.clean_owner_name(str(c.get("author") or ""))
        if author and state_db.is_me(author):
            continue
        c_ts = parse_iso_or_crm_datetime(c.get("ts"), now=ist_now)
        is_tc = bool(claim_re.search(txt))
        if c_ts is None:
            if is_tc:
                return {
                    "allowed": False,
                    "status": "SKIPPED - OWNER ACTIVE",
                    "abort_code": "ABORT_UNREADABLE_TC_TS",
                    "reason": "Colleague TC comment without readable timestamp — fail-closed abort",
                    "updated_last_activity_at": "",
                }
            continue
        if c_ts > baseline_dt:
            return {
                "allowed": False,
                "status": "SKIPPED - OWNER ACTIVE",
                "abort_code": "ABORT_TC_EXISTS" if is_tc else "ABORT_FRESH_COMMENT",
                "reason": f"Fresh {'TC' if is_tc else 'comment'} by {author or 'rep'} at {c_ts.isoformat(timespec='seconds')}",
                "updated_last_activity_at": c_ts.isoformat(timespec="seconds"),
            }

    return {
        "allowed": True,
        "status": "CLEAR_TO_ACQUIRE",
        "abort_code": "CLEAR",
        "reason": f"TAT expired ({tat_window}h) and zero owner activity since {baseline_dt.isoformat(timespec='seconds')}",
        "updated_last_activity_at": "",
    }


async def extract_live_acquire_snapshot(page, radar_lead: dict[str, Any]) -> dict[str, Any]:
    """Extracts live owner, stage, recent human calls/dispositions, and comments from SuperLeap DOM."""
    lead_url = radar_lead.get("lead_url") or f"https://guvi.superleap.com/lead/records/{radar_lead['lead_hash']}"
    if page.url.split("#")[0].split("?")[0].rstrip("/") != lead_url.split("#")[0].split("?")[0].rstrip("/"):
        await page.goto(lead_url, wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(random.uniform(1.2, 1.8))

    snap = await lead_sniper.extract_pre_claim_dom_snapshot(page, radar_lead)
    tl = await lead_sniper.inspect_reactive_lead_timeline_on_page(page, radar_lead)

    recent_acts: list[dict[str, Any]] = []
    for ev in snap.get("ownership_events") or []:
        recent_acts.append({"type": "owner_updated", "actor": ev.get("actor") or "", "ts": ev.get("ts")})

    if tl.get("last_human_activity_hours") is not None:
        approx_ts = to_ist_datetime().replace(tzinfo=None) - timedelta(hours=float(tl["last_human_activity_hours"]))
        recent_acts.append(
            {
                "type": f"call_disposition: {tl.get('last_human_activity_raw') or ''}",
                "actor": tl.get("detail_owner") or "",
                "ts": approx_ts,
            }
        )

    return {
        "live_owner": snap.get("live_owner") or tl.get("detail_owner") or "",
        "live_stage": tl.get("true_previous_stage") or radar_lead.get("stage") or "",
        "comments_loaded": bool(snap.get("comments_loaded", False)),
        "comments": snap.get("comments") or [],
        "recent_activities": recent_acts,
    }


def format_compact_acquire_telegram(
    *,
    lead_name: str,
    stage: str,
    lead_url: str,
    status_label: str,
    sweetness_signal: str = "",
) -> str:
    """Strictly Zero-PII <= 3 lines compact Telegram confirmation (short hash only, zero names/full URLs)."""
    import telegram_formatter

    ref = telegram_formatter.short_record_hash(lead_url)
    return telegram_formatter.sanitize_telegram_outbound(
        f"[AUTO-ACQUIRE] {ref} ({stage}) -> {status_label}\n"
        f"Signals: {sweetness_signal or 'Out-of-TAT'}",
        extra_redact_names=[lead_name],
        max_lines=3,
    )


# ============================================================================
# 5. SHEET PAYLOAD BUILDERS WITH STRICT FORMULA & PEER-TAB GUARDS
# ============================================================================
def assert_tab_allowed_for_pillar4(tab_name: str) -> str:
    """Strictly blocks any sync write targeting protected peer tabs."""
    clean = str(tab_name or "").strip()
    low = clean.lower()
    sec_low = (getattr(config, "SECONDARY_REP_NAME", "SecondaryRep") or "SecondaryRep").strip().lower()
    forbidden = set(getattr(config, "SHEET_FORBIDDEN_TABS", [sec_low])) | {sec_low, f"{sec_low}_queue"}
    if not clean or low in forbidden or any(low.startswith(f + "_") for f in forbidden):
        raise ValueError(f"Forbidden sheet target '{clean}': sync must NEVER touch protected peer tabs.")
    return clean


def build_upsert_primary_leads_payload(
    leads: list[dict[str, Any]],
    *,
    target_tab: str = "",
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Builds `action='upsert_primary_leads'` payload for the primary rep's personal tab:
      - Keyed by `lead_hash`.
      - Never includes formula columns (`Lead Hash` / `Dora Link` formulas stay intact).
      - Marks manual fields (`Pain Points & Call Notes`, `Next Pitch / Action`, `Prospect Verdict`)
        as preserve-if-populated; only CRM-driven fields (`Current Stage`, `Quality Signals`,
        `TAT Status`, `Last Bot Sync`) overwrite on existing rows.
    """
    tab = assert_tab_allowed_for_pillar4(target_tab or config.SHEET_TAB_PERSONAL)
    ist_str = to_ist_datetime(now).strftime("%Y-%m-%d %H:%M IST")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in leads:
        h = r.get("lead_hash") or extract_lead_hash(r.get("lead_url", ""), r.get("lead_key", ""))
        if not h or h in seen:
            continue
        seen.add(h)
        clean_notes = clean_human_crm_comment(str(r.get("pain_points") or r.get("personal_notes") or ""))
        rows.append(
            {
                "lead_hash": h,
                "lead_name": str(r.get("lead_name") or "").strip(),
                "superleap_link": str(r.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}").strip(),
                "dora_link_derived": derive_dora_link_from_hash(h),
                "product": str(r.get("product") or "").strip(),
                "current_stage": str(r.get("current_stage") or r.get("disposition_tag") or "").strip(),
                "quality_signals": str(r.get("quality_signals") or "").strip(),
                "tat_status": str(r.get("tat_status") or "").strip(),
                "next_followup_at": str(r.get("next_followup_at") or "").strip(),
                "last_call_outcome": str(r.get("last_call_outcome") or "").strip(),
                "pain_points_call_notes": clean_notes,
                "next_pitch_action": str(r.get("next_pitch_action") or "").strip(),
                "prospect_verdict": str(r.get("prospect_verdict") or "").strip(),
                "last_bot_sync": ist_str,
            }
        )

    return {
        "action": "upsert_primary_leads",
        "secret": config.WEBHOOK_SECRET,
        "sheet_id": config.FOLLOW_UPS_SHEET_ID,
        "tab_name": tab,
        "preserve_manual_fields": list(PRIMARY_MANUAL_PRESERVE_FIELDS),
        "crm_update_fields": list(PRIMARY_CRM_UPDATE_FIELDS),
        "formula_columns_protected": ["Lead Hash", "Dora Link"],
        "rows": rows,
    }


def build_upsert_radar_leads_payload(
    radar_rows: list[dict[str, Any]],
    *,
    target_tab: str = "",
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Builds `action='upsert_radar_leads'` payload for `Across_The_Board`.
    Strictly writes ONLY non-formula columns (`B, C, E, F, G, H, I, J, K, P, Q`) and NEVER
    touches formula columns `A, D, L, M, N, O`!
    """
    tab = assert_tab_allowed_for_pillar4(target_tab or config.SHEET_TAB_RADAR)
    ist_str = to_ist_datetime(now).strftime("%Y-%m-%d %H:%M IST")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in radar_rows:
        h = r.get("lead_hash") or extract_lead_hash(r.get("lead_url", ""))
        if not h or h in seen:
            continue
        seen.add(h)
        rows.append(
            {
                "lead_hash": h,
                "columns": {
                    "B": str(r.get("lead_name") or "").strip(),
                    "C": str(r.get("lead_url") or f"https://guvi.superleap.com/lead/records/{h}").strip(),
                    "E": str(r.get("product") or "").strip(),
                    "F": str(r.get("stage") or "").strip(),
                    "G": str(r.get("current_owner") or "").strip(),
                    "H": str(r.get("sweetness_signals") or "").strip(),
                    "I": int(r.get("reactivation_count") or 0),
                    "J": int(r.get("quality_score") or 0),
                    "K": str(r.get("last_activity_at") or "").strip(),
                    "P": str(r.get("auto_acquire_status") or "WATCHING").strip(),
                    "Q": str(r.get("last_hourly_check") or ist_str).strip(),
                },
            }
        )

    # Hard runtime assertion: no formula column ever enters `columns`!
    for item in rows:
        overlap = RADAR_FORMULA_COLUMNS.intersection(item["columns"].keys())
        if overlap:
            raise AssertionError(f"Formula column protection violated for Across_The_Board: {overlap}")

    return {
        "action": "upsert_radar_leads",
        "secret": config.WEBHOOK_SECRET,
        "sheet_id": config.FOLLOW_UPS_SHEET_ID,
        "tab_name": tab,
        "write_columns": list(RADAR_WRITE_COLUMNS),
        "formula_columns_protected": sorted(RADAR_FORMULA_COLUMNS),
        "rows": rows,
    }


def build_append_connected_log_payload(
    outcomes: list[dict[str, Any]],
    *,
    target_tab: str = "",
) -> dict[str, Any]:
    """
    Builds `action='append_connected_log'` payload for `Connected_Log`.
    Deduplicated by `(lead_hash, date_str)` and NEVER touches formula columns `C, F, J`!
    """
    tab = assert_tab_allowed_for_pillar4(target_tab or config.SHEET_TAB_CONNECTED)
    rows: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for r in outcomes:
        h = r.get("lead_hash") or extract_lead_hash(r.get("lead_url", ""))
        d_str = str(r.get("date_str") or str(r.get("logged_at") or "")[:10]).strip()
        if not h or not d_str:
            continue
        sig = (h, d_str)
        if sig in seen_keys:
            continue
        seen_keys.add(sig)
        clean_bg = clean_human_crm_comment(str(r.get("background_pain_points") or ""))
        clean_why = clean_human_crm_comment(str(r.get("why_worked") or ""))
        rows.append(
            {
                "dedup_key": f"{h}|{d_str}",
                "lead_hash": h,
                "date_str": d_str,
                "columns": {
                    "A": str(r.get("logged_at") or "").strip(),
                    "B": str(r.get("rep_name") or config.REP_NAME or "PrimaryRep").strip(),
                    "D": str(r.get("lead_name") or "").strip(),
                    "E": str(r.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}").strip(),
                    "G": str(r.get("product") or "").strip(),
                    "H": str(r.get("call_type") or "Connected").strip(),
                    "I": str(r.get("conversation_outcome") or "Real Prospect - Follow Up").strip(),
                    "K": clean_bg,
                    "L": clean_why,
                    "M": str(r.get("next_followup_at") or "").strip(),
                    "N": str(r.get("followup_status") or "FOLLOW-UP OPEN").strip(),
                },
            }
        )

    for item in rows:
        overlap = CONNECTED_LOG_FORMULA_COLUMNS.intersection(item["columns"].keys())
        if overlap:
            raise AssertionError(f"Formula column protection violated for Connected_Log: {overlap}")

    return {
        "action": "append_connected_log",
        "secret": config.WEBHOOK_SECRET,
        "sheet_id": config.FOLLOW_UPS_SHEET_ID,
        "tab_name": tab,
        "write_columns": list(CONNECTED_LOG_WRITE_COLUMNS),
        "formula_columns_protected": sorted(CONNECTED_LOG_FORMULA_COLUMNS),
        "rows": rows,
    }


def build_append_sync_log_payload(run_metrics: dict[str, Any], *, target_tab: str = "") -> dict[str, Any]:
    tab = assert_tab_allowed_for_pillar4(target_tab or config.SHEET_TAB_SYNC_LOG)
    return {
        "action": "append_sync_log",
        "secret": config.WEBHOOK_SECRET,
        "sheet_id": config.FOLLOW_UPS_SHEET_ID,
        "tab_name": tab,
        "row": {
            "run_at": str(run_metrics.get("run_at") or to_ist_datetime().strftime("%Y-%m-%d %H:%M:%S IST")),
            "status": str(run_metrics.get("status") or "OK"),
            "personal_leads": int(run_metrics.get("personal_leads") or 0),
            "radar_scanned": int(run_metrics.get("radar_scanned") or 0),
            "radar_matched": int(run_metrics.get("radar_matched") or 0),
            "acquired": int(run_metrics.get("acquired") or 0),
            "skipped_owner_active": int(run_metrics.get("skipped_owner_active") or 0),
            "connected_logged": int(run_metrics.get("connected_logged") or 0),
            "duration_ms": int(run_metrics.get("duration_ms") or 0),
            "note": str(run_metrics.get("note") or "")[:240],
        },
    }


def post_sheet_payload(
    payload: dict[str, Any],
    *,
    webhook_url: Optional[str] = None,
    post_fn: Optional[Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """Posts a batch payload to Google Apps Script with strict peer-tab guard & structured event logging."""
    tab_nm = assert_tab_allowed_for_pillar4(payload.get("tab_name", ""))
    act_nm = str(payload.get("action") or "sheet_post")
    url = (webhook_url if webhook_url is not None else config.FOLLOW_UPS_SHEET_WEBHOOK_URL) or ""
    if not url or "YOUR_APPS_SCRIPT" in url.upper():
        reason = "FOLLOW_UPS_SHEET_WEBHOOK_URL / APPS_SCRIPT_WEBHOOK_URL not configured in .env"
        structured_logger.log_event(
            "SHEETS_SYNC_SKIPPED",
            level="WARN",
            details={"action": act_nm, "tab": tab_nm, "reason": reason},
        )
        audit_logger.emit("SHEETS", "WARN", "-", "SHEET_WEBHOOK_UNCONFIGURED", f"{act_nm} ({tab_nm}): {reason}")
        return {"ok": False, "skipped": True, "reason": reason}

    def _default_post(u: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            u,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                code = int(resp.getcode() or 200)
                txt = resp.read().decode("utf-8", errors="replace")
                try:
                    return code, json.loads(txt)
                except Exception:
                    return code, {"status": "ok" if 200 <= code < 300 else "error", "raw": txt[:200]}
        except urllib.error.HTTPError as he:
            return int(he.code or 500), {"status": "error", "message": str(he)}

    sender = post_fn or _default_post
    try:
        code, resp = sender(url, payload)
    except Exception as exc:
        structured_logger.log_event(
            "SHEETS_SYNC_HTTP",
            level="ERROR",
            details={"action": act_nm, "tab": tab_nm, "http_code": 500, "error": str(exc)[:160]},
        )
        audit_logger.emit("SHEETS", "ERROR", "-", "SHEET_HTTP_ERR", f"{act_nm} ({tab_nm}) error: {exc}")
        return {"ok": False, "http_code": 500, "error": str(exc)}
    ok = 200 <= code < 300 and resp.get("status") == "ok"
    structured_logger.log_event(
        "SHEETS_SYNC_HTTP",
        level="INFO" if ok else "WARN",
        details={"action": act_nm, "tab": tab_nm, "http_code": code, "ok": ok, "status": str(resp.get("status") or "")},
    )
    audit_logger.emit(
        "SHEETS",
        "ACTION" if ok else "WARN",
        "-",
        "SHEET_HTTP_OK" if ok else "SHEET_HTTP_FAIL",
        f"{act_nm} ({tab_nm}) -> HTTP {code} ({resp.get('status') or resp.get('message') or 'resp'})",
    )
    return {"ok": ok, "http_code": code, "response": resp}


# ============================================================================
# 6. HOURLY CDP SWEEP + OUT-OF-TAT COUNTDOWN ENGINE (09:00-21:00 IST ONLY)
# ============================================================================
async def scrape_smartboard_radar_candidates(page, source_urls: list[str]) -> list[dict[str, Any]]:
    """
    Reuses the single worker tab to read accessible SuperLeap Smartboards/lists
    (NO direct CRM API calls). Returns raw lead dicts for `classify_sweet_lead`.
    """
    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    max_per_src = int(getattr(config, "RADAR_MAX_ROWS_PER_SOURCE", 250))

    for src_url in source_urls:
        if not src_url:
            continue
        try:
            await page.goto(src_url, wait_until="domcontentloaded", timeout=22000)
            await asyncio.sleep(random.uniform(1.6, 2.5))
            if "/login" in (page.url or "").lower():
                await lead_sniper.auto_renew_superleap_sso(page)
                if "/login" in (page.url or "").lower():
                    continue
                await page.goto(src_url, wait_until="domcontentloaded", timeout=22000)
                await asyncio.sleep(random.uniform(1.5, 2.2))

            rows = await lead_sniper.scrape_reactivated_leads_from_page(page)
            for row in rows[:max_per_src]:
                u = row.get("lead_url") or ""
                if not u or u in seen_urls:
                    continue
                seen_urls.add(u)
                candidates.append(
                    {
                        "lead_hash": extract_lead_hash(u),
                        "lead_name": row.get("lead_name") or "",
                        "lead_url": u,
                        "current_owner": row.get("current_owner") or "",
                        "stage": row.get("current_stage") or row.get("disposition_tag") or "",
                        "previous_stage": row.get("previous_stage") or "",
                        "disposition_tag": row.get("disposition_tag") or "",
                        "last_activity_raw": row.get("last_activity_raw") or "",
                        "idle_hours": row.get("idle_hours"),
                        "is_reactive": "reactive" in src_url.lower()
                        or "reactivat" in str(row.get("current_stage") or "").lower(),
                    }
                )
        except Exception as exc:
            logger.debug(f"Radar source scan skipped for {src_url}: {exc}")
    return candidates


async def run_hourly_pipeline_and_radar_sweep(
    *,
    browser_lock: Optional[asyncio.Lock] = None,
    now: Optional[datetime] = None,
    cdp_url: Optional[str] = None,
    source_urls: Optional[list[str]] = None,
    scraped_candidates_override: Optional[list[dict[str, Any]]] = None,
    webhook_url: Optional[str] = None,
    post_fn: Optional[Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """
    Consolidated Hourly Office-Hours Sweep (`09:00-21:00 IST` strictly):
      1. Syncs personal tracked leads -> primary rep's Follow-Up tab.
      2. Scans accessible Smartboards in 1 CDP worker tab -> classifies sweet leads ->
         upserts into `radar_leads` + mirrors to `Across_The_Board`.
      3. Flushes unsynced `connected_outcomes` -> `Connected_Log`.
      4. Appends audit entry -> `Hourly_Bot_Sync_Log` + `hourly_sync_runs`.
    """
    t0 = time.monotonic()
    ist_now = to_ist_datetime(now)
    if not is_within_office_hours_ist(ist_now):
        return {
            "ok": True,
            "skipped": True,
            "reason": "outside_office_hours_ist",
            "ist_time": ist_now.strftime("%Y-%m-%d %H:%M:%S IST"),
        }

    state_db.init_db()
    weights = load_monthly_lead_weights()
    radar_urls = source_urls if source_urls is not None else (
        list(config.RADAR_SOURCE_URLS)
        or [u for u in (config.REACTIVATED_FILTER_URL, config.SUPERLEAP_FILTER_URL) if u]
    )

    # 1. Collect candidates via Playwright CDP (strictly 1 worker tab + browser_lock) unless overridden in tests
    candidates: list[dict[str, Any]] = []
    if scraped_candidates_override is not None:
        candidates = list(scraped_candidates_override)
    elif radar_urls:
        from playwright.async_api import async_playwright

        async def _scan_cdp() -> list[dict[str, Any]]:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(cdp_url or config.CDP_URL)
                worker = await lead_sniper.get_or_create_background_worker_page(browser)
                try:
                    return await scrape_smartboard_radar_candidates(worker, radar_urls)
                finally:
                    await lead_sniper.park_worker_page_safely(worker)

        if browser_lock is not None:
            async with browser_lock:
                candidates = await _scan_cdp()
        else:
            candidates = await _scan_cdp()

    # 2. Classify & persist sweet leads into `radar_leads`
    matched_hashes: list[str] = []
    ist_label = ist_now.strftime("%Y-%m-%d %H:%M IST")
    for cand in candidates:
        h = cand.get("lead_hash") or extract_lead_hash(cand.get("lead_url", ""))
        if not h:
            continue
        cls = classify_sweet_lead(cand, monthly_weights=weights, now=ist_now)
        if not cls["matched"]:
            continue
        state_db.upsert_radar_lead(
            {
                "lead_hash": h,
                "lead_name": cand.get("lead_name") or "",
                "lead_url": cand.get("lead_url") or f"https://guvi.superleap.com/lead/records/{h}",
                "product": cand.get("product") or "",
                "stage": cls["effective_stage"],
                "current_owner": lead_sniper.clean_owner_name(str(cand.get("current_owner") or "")),
                "last_activity_at": cls["last_activity_at"],
                "sweetness_signals": cls["sweetness_signal"],
                "reactivation_count": cls["reactivation_count"],
                "quality_score": cls["quality_score"],
                "tat_window_hours": cls["tat_window_hours"] or 24,
                "tat_expires_at": cls["tat_expires_at"],
                "auto_acquire_status": cls["recommended_status"],
                "last_hourly_check": ist_label,
            }
        )
        matched_hashes.append(h)

    # 3. Build & push personal tab, `Across_The_Board`, `Connected_Log`, and `Hourly_Bot_Sync_Log` payloads
    my_leads_raw = state_db.list_my_tracked_leads_for_sheet(limit=200)
    my_leads_enriched: list[dict[str, Any]] = []
    for ml in my_leads_raw:
        stg = str(ml.get("disposition_tag") or "")
        win_h = compute_tat_window_hours(stg)
        idle_h = ml.get("idle_hours")
        if win_h is None:
            tat_lbl = "N/A (Closed/Protected)"
        elif idle_h is not None:
            rem = round(win_h - float(idle_h), 1)
            tat_lbl = f"OUT OF TAT ({abs(rem)}h overdue)" if rem <= 0 else f"IN TAT ({rem}h left)"
        else:
            tat_lbl = "Pending Check"
        my_leads_enriched.append(
            {
                **ml,
                "lead_hash": extract_lead_hash(ml.get("lead_url", ""), ml.get("lead_key", "")),
                "current_stage": stg,
                "tat_status": tat_lbl,
                "quality_signals": f"Score {lookup_cohort_quality_score({'stage': stg}, weights)}" if weights else "",
            }
        )

    unsynced_radar = state_db.list_radar_leads(unsynced_only=True, limit=250)
    unsynced_connected = state_db.list_unsynced_connected_outcomes(limit=200)

    sheet_results: dict[str, Any] = {}
    primary_payload = build_upsert_primary_leads_payload(my_leads_enriched, now=ist_now)
    if primary_payload["rows"]:
        sheet_results["primary"] = post_sheet_payload(primary_payload, webhook_url=webhook_url, post_fn=post_fn)

    radar_payload = build_upsert_radar_leads_payload(unsynced_radar, now=ist_now)
    if radar_payload["rows"]:
        r_res = post_sheet_payload(radar_payload, webhook_url=webhook_url, post_fn=post_fn)
        sheet_results["radar"] = r_res
        if r_res.get("ok"):
            state_db.mark_radar_leads_synced([x["lead_hash"] for x in unsynced_radar])

    conn_payload = build_append_connected_log_payload(unsynced_connected)
    if conn_payload["rows"]:
        c_res = post_sheet_payload(conn_payload, webhook_url=webhook_url, post_fn=post_fn)
        sheet_results["connected"] = c_res
        if c_res.get("ok"):
            state_db.mark_connected_outcomes_synced([int(x["id"]) for x in unsynced_connected])

    dur_ms = int((time.monotonic() - t0) * 1000)
    run_summary = {
        "run_at": ist_now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "status": "OK",
        "personal_leads": len(primary_payload["rows"]),
        "radar_scanned": len(candidates),
        "radar_matched": len(matched_hashes),
        "acquired": 0,
        "skipped_owner_active": 0,
        "connected_logged": len(conn_payload["rows"]),
        "duration_ms": dur_ms,
        "sheet_status": "OK" if all(v.get("ok") for v in sheet_results.values()) and sheet_results else "SKIPPED_OR_PARTIAL",
        "note": f"Sources={len(radar_urls)}",
    }
    state_db.record_hourly_sync_run(run_summary)
    log_payload = build_append_sync_log_payload(run_summary)
    sheet_results["sync_log"] = post_sheet_payload(log_payload, webhook_url=webhook_url, post_fn=post_fn)

    audit_logger.emit(
        "HOURLY_RADAR",
        "ACTION",
        "-",
        "HOURLY_SYNC_DONE",
        f"personal={run_summary['personal_leads']} scanned={run_summary['radar_scanned']} matched={run_summary['radar_matched']} conn={run_summary['connected_logged']}",
        duration_ms=dur_ms,
    )
    structured_logger.log_event(
        "HOURLY_RADAR_SYNC",
        level="INFO",
        details={
            "personal_leads": run_summary["personal_leads"],
            "radar_scanned": run_summary["radar_scanned"],
            "radar_matched": run_summary["radar_matched"],
            "connected_logged": run_summary["connected_logged"],
        },
    )
    return {"ok": True, "skipped": False, "summary": run_summary, "sheet_results": sheet_results}


async def run_out_of_tat_auto_acquire_tick(
    *,
    browser_lock: Optional[asyncio.Lock] = None,
    now: Optional[datetime] = None,
    cdp_url: Optional[str] = None,
    run_mode: Optional[str] = None,
    live_snapshot_provider: Optional[Callable[[dict[str, Any]], Any]] = None,
    acquire_executor: Optional[Callable[[dict[str, Any], str], Any]] = None,
    send_telegram_fn: Optional[Callable[[str], Any]] = None,
    webhook_url: Optional[str] = None,
    post_fn: Optional[Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]] = None,
    force_enabled: bool = False,
) -> dict[str, Any]:
    """
    Lightweight Out-of-TAT Auto-Acquire Countdown Checker (Pillar 4.2):
      - Strictly gated to `09:00-21:00 IST` AND `AUTO_ACQUIRE_OUT_OF_TAT=true` (unless `force_enabled=True`).
      - Inspects expired armed/watching rows in `radar_leads`, runs fail-closed pre-claim audit,
        executes owner transfer + `TC` only when clean and `FULL_AUTO`, and mirrors updates to
        `Across_The_Board` + personal tab + compact Telegram alert (<= 4 lines).
    """
    ist_now = to_ist_datetime(now)
    if not is_within_office_hours_ist(ist_now):
        return {"ok": True, "skipped": True, "reason": "outside_office_hours_ist"}
    if not force_enabled and not getattr(config, "AUTO_ACQUIRE_OUT_OF_TAT", False):
        return {"ok": True, "skipped": True, "reason": "auto_acquire_disabled"}

    eff_mode = (run_mode or getattr(config, "AUTO_ACQUIRE_RUN_MODE", "STAGE_AND_SCREENSHOT")).upper()
    ist_naive = ist_now.replace(tzinfo=None)
    watched = state_db.list_radar_leads(statuses=("AUTO-CLAIM ARMED", "WATCHING"), limit=100)
    due: list[dict[str, Any]] = []
    for r in watched:
        exp = parse_iso_or_crm_datetime(r.get("tat_expires_at"), now=ist_naive)
        if exp is not None and ist_naive >= exp:
            due.append(r)

    max_tick = int(getattr(config, "AUTO_ACQUIRE_MAX_PER_TICK", 2))
    due = due[:max_tick]
    if not due:
        return {"ok": True, "skipped": False, "checked": 0, "acquired": 0, "skipped_owner_active": 0, "results": []}

    acquired_count = 0
    skipped_active_count = 0
    results: list[dict[str, Any]] = []
    updated_radar: list[dict[str, Any]] = []
    acquired_for_primary: list[dict[str, Any]] = []

    async def _process_one(row: dict[str, Any], worker_page=None) -> dict[str, Any]:
        nonlocal acquired_count, skipped_active_count
        h = row["lead_hash"]
        if live_snapshot_provider is not None:
            snap = live_snapshot_provider(row)
            if asyncio.iscoroutine(snap):
                snap = await snap
        else:
            snap = await extract_live_acquire_snapshot(worker_page, row)

        audit = evaluate_out_of_tat_acquire_conflict(row, snap, now=ist_now)
        if not audit["allowed"]:
            new_st = audit["status"]
            state_db.set_radar_acquire_status(
                h,
                new_st,
                note=audit["reason"],
                last_activity_at=audit.get("updated_last_activity_at") or "",
            )
            if new_st == "SKIPPED - OWNER ACTIVE":
                skipped_active_count += 1
            refreshed = state_db.get_radar_lead(h)
            if refreshed:
                updated_radar.append(refreshed)
            audit_logger.emit("AUTO_ACQUIRE", "SKIP", h, audit["abort_code"], audit["reason"])
            return {"lead_hash": h, "acquired": False, "status": new_st, "abort_code": audit["abort_code"], "reason": audit["reason"]}

        # Clean pre-claim audit!
        if eff_mode != "FULL_AUTO":
            state_db.set_radar_acquire_status(h, "AUTO-CLAIM ARMED", note="Clean audit in STAGE_AND_SCREENSHOT (no CRM write)")
            refreshed = state_db.get_radar_lead(h)
            if refreshed:
                updated_radar.append(refreshed)
            return {"lead_hash": h, "acquired": False, "staged": True, "status": "AUTO-CLAIM ARMED", "reason": "STAGE_AND_SCREENSHOT"}

        if acquire_executor is not None:
            exec_res = acquire_executor(row, config.CRM_OWNER_NAME or config.REP_NAME or "PrimaryRep")
            if asyncio.iscoroutine(exec_res):
                exec_res = await exec_res
        else:
            exec_res = await lead_sniper.snipe_lead_transfer_then_tc(
                worker_page,
                {
                    "lead_name": row.get("lead_name") or h,
                    "lead_url": row.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}",
                    "current_owner": row.get("current_owner") or "",
                    "disposition_tag": row.get("stage") or "",
                },
                new_owner_name=config.CRM_OWNER_NAME,
                run_mode="FULL_AUTO",
                verify_tat_on_page=False,
            )

        if exec_res and exec_res.get("verified"):
            acquired_count += 1
            state_db.set_radar_acquire_status(h, "ACQUIRED BY BOT", note=exec_res.get("proof") or "Verified owner+TC")
            state_db.record_my_active_lead(
                lead_name=row.get("lead_name") or h,
                lead_url=row.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}",
                lead_phone="",
                disposition=row.get("stage") or "Reactivated",
                personal_notes=f"Auto-acquired ({row.get('sweetness_signals') or 'Out-of-TAT'})",
            )
            refreshed = state_db.get_radar_lead(h)
            if refreshed:
                updated_radar.append(refreshed)
            acquired_for_primary.append(
                {
                    "lead_hash": h,
                    "lead_name": row.get("lead_name") or h,
                    "lead_url": row.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}",
                    "product": row.get("product") or "",
                    "current_stage": row.get("stage") or "",
                    "quality_signals": row.get("sweetness_signals") or "",
                    "tat_status": "ACQUIRED BY BOT",
                }
            )
            if send_telegram_fn is not None:
                tg_txt = format_compact_acquire_telegram(
                    lead_name=row.get("lead_name") or h,
                    stage=row.get("stage") or "",
                    lead_url=row.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h}",
                    status_label="ACQUIRED BY BOT",
                    sweetness_signal=row.get("sweetness_signals") or "",
                )
                r_tg = send_telegram_fn(tg_txt)
                if asyncio.iscoroutine(r_tg):
                    await r_tg
            audit_logger.emit("AUTO_ACQUIRE", "ACTION", h, "ACQUIRED_BY_BOT", exec_res.get("proof") or "Verified")
            return {"lead_hash": h, "acquired": True, "status": "ACQUIRED BY BOT", "proof": exec_res.get("proof") or ""}

        fail_reason = (exec_res or {}).get("proof") or "Readback verification failed"
        state_db.set_radar_acquire_status(h, "WATCHING", note=fail_reason)
        return {"lead_hash": h, "acquired": False, "status": "VERIFY_FAILED", "reason": fail_reason}

    if live_snapshot_provider is not None:
        for row in due:
            results.append(await _process_one(row, None))
    else:
        from playwright.async_api import async_playwright

        async def _run_cdp() -> None:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(cdp_url or config.CDP_URL)
                worker = await lead_sniper.get_or_create_background_worker_page(browser)
                try:
                    for row in due:
                        results.append(await _process_one(row, worker))
                finally:
                    await lead_sniper.park_worker_page_safely(worker)

        if browser_lock is not None:
            async with browser_lock:
                await _run_cdp()
        else:
            await _run_cdp()

    if updated_radar:
        rp = build_upsert_radar_leads_payload(updated_radar, now=ist_now)
        r_post = post_sheet_payload(rp, webhook_url=webhook_url, post_fn=post_fn)
        if r_post.get("ok"):
            state_db.mark_radar_leads_synced([x["lead_hash"] for x in updated_radar])
    if acquired_for_primary:
        vp = build_upsert_primary_leads_payload(acquired_for_primary, now=ist_now)
        post_sheet_payload(vp, webhook_url=webhook_url, post_fn=post_fn)

    return {
        "ok": True,
        "skipped": False,
        "checked": len(due),
        "acquired": acquired_count,
        "skipped_owner_active": skipped_active_count,
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="LeapFar Pillar 4 Hourly Radar & Sheet Mirror CLI")
    parser.add_argument("--force-acquire-check", action="store_true", help="Run Out-of-TAT countdown check")
    parser.add_argument("--test-sheet-sync", action="store_true", help="Verify Follow-Up Google Sheet webhook connectivity")
    args = parser.parse_args()
    if args.test_sheet_sync:
        import subprocess
        import sys

        script_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "test_sheet_sync.py")
        raise SystemExit(subprocess.call([sys.executable, script_p]))
    if args.force_acquire_check:
        out = asyncio.run(run_out_of_tat_auto_acquire_tick())
    else:
        out = asyncio.run(run_hourly_pipeline_and_radar_sweep())
    print(json.dumps(out, indent=2, ensure_ascii=False))
