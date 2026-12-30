r"""
Unified Multi-Source Google Sheet Sync Engine (`sheets_sync.py`)
----------------------------------------------------------------
Merges intelligence from Dora + SuperLeap + LeapFar Bot (`state_db.py`) and
maintains isolated rep-specific tabs inside the shared office `Follow Ups`
Google Sheet via Google Apps Script (`Execute as: Me`, protected by `WEBHOOK_SECRET`):

  1. Rep Follow-Up Tab (Primary layout row 5 headers | Secondary layout row 1 headers) —
     deduplicated by normalized Lead CRM Link / Lead ID, preserving all manual rows.
  2. Priority Call Queue (`<PrimaryRep>_Queue` | `<SecondaryRep>_Queue`) —
     P1 Overdue/Due Follow-Ups, P2 Fresh Acquired/Reactive ASAP, P3 Warm, P4 Eligible DNPs.
  3. Team Calling Stats (`Team_Calling_Stats`) —
     daily roll-up row per `(Date, Rep)` with zero cross-rep collision.
  4. Auditable Action Log (`Audit_Action_Log`) —
     append-only log of every actionable lead & Dora notification read/cleared.

Includes 3-failure 5xx circuit breaker with structured `events.jsonl` logging.
"""

import argparse
import json
import logging
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Optional

import audit_logger
import config
import hourly_radar_sync
import state_db
import structured_logger

logger = logging.getLogger("LeapFar.SheetsSync")

# Circuit breaker for repeated Apps Script 5xx failures
_SHEETS_5XX_STREAK = 0
_SHEETS_BREAKER_OPEN = False


def normalize_lead_dedup_key(lead_url: str = "", lead_id: str = "", lead_name: str = "") -> str:
    """Produces a canonical dedup key from SuperLeap/Dora link, lead ID, or name."""
    url_clean = (lead_url or "").strip().lower().split("?")[0].split("#")[0].rstrip("/")
    if url_clean:
        m = re.search(r"/(?:records|leads?)/([a-z0-9_-]{4,})$", url_clean, re.IGNORECASE)
        if m:
            return f"id:{m.group(1).lower()}"
        return f"url:{url_clean}"
    lid = (lead_id or "").strip().lower()
    if lid:
        return f"id:{lid}"
    nm = " ".join((lead_name or "").strip().lower().split())
    return f"name:{nm}" if nm else ""


def build_rep_sync_payload(
    rep_name: str,
    *,
    sweep_metrics: Optional[dict[str, Any]] = None,
    extra_followups: Optional[list[dict[str, Any]]] = None,
    extra_audit_rows: Optional[list[dict[str, Any]]] = None,
    date_str: Optional[str] = None,
) -> dict[str, Any]:
    """
    Builds the strict, rep-isolated payload for `google_apps_script.js` (`action="sync_rep_bundle"`).
    Guarantees:
      - Primary rep routes strictly to `<REP_NAME>` (header_row=5) & `<REP_NAME>_Queue`.
      - Secondary rep routes strictly to `<SECONDARY_REP_NAME>` (header_row=1) & `<SECONDARY_REP_NAME>_Queue`.
      - Deduplicates follow-up rows by normalized lead key and queue rows by `(rep_name, lead_key, bucket)`.
    """
    prof = config.get_rep_profile(rep_name)
    rep = prof["rep_name"]
    is_primary_layout = int(prof.get("header_row") or 1) == 5 or rep.lower() == (config.REP_NAME or "PrimaryRep").strip().lower()
    now_iso = datetime.now().isoformat(timespec="seconds")

    unsynced_dora = state_db.get_unsynced_dora_notifications(rep, limit=250)
    synced_hashes: list[str] = [r["notif_hash"] for r in unsynced_dora]

    # 1. Deduplicated Follow-Up rows for rep's tab (exact column order per layout)
    followups: list[dict[str, Any]] = []
    seen_fu_keys: set[str] = set()

    def _add_followup(
        *,
        lead_name: str,
        lead_url: str,
        lead_id: str = "",
        contact_number: str = "",
        product: str = "",
        notes: str = "",
        next_step: str = "",
        status: str = "Follow-Up Due",
    ) -> None:
        key = normalize_lead_dedup_key(lead_url=lead_url, lead_id=lead_id, lead_name=lead_name)
        if not key or key in seen_fu_keys:
            return
        seen_fu_keys.add(key)
        if is_primary_layout:
            followups.append(
                {
                    "dedup_key": key,
                    "lead_name": lead_name or "Lead",
                    "contact_number": contact_number or "",
                    "lead_url": lead_url or "",
                    "product": product or "",
                    "pain_points_notes": notes[:240],
                    "pitch_points": "",
                    "next_step": next_step or "Call Follow-Up",
                    "status": status or "Follow-Up Due",
                }
            )
        else:
            followups.append(
                {
                    "dedup_key": key,
                    "lead_url": lead_url or "",
                    "lead_name": lead_name or "Lead",
                    "contact_number": contact_number or "",
                    "comments": notes[:240],
                    "next_step": next_step or "Call Follow-Up",
                }
            )

    for r in unsynced_dora:
        if int(r.get("action_required") or 0) == 1:
            cat = r.get("category") or "FOLLOW_UP_DUE"
            next_step = "Call ASAP (Fresh/Reactive)" if cat == "FRESH_OR_REACTIVE_LEAD" else "Complete Follow-Up"
            _add_followup(
                lead_name=r.get("lead_name") or "Dora Lead",
                lead_url=r.get("lead_url") or "",
                lead_id=r.get("lead_id") or "",
                notes=f"[Dora {cat}] {r.get('summary') or ''}",
                next_step=next_step,
                status="Fresh ASAP" if cat == "FRESH_OR_REACTIVE_LEAD" else "Follow-Up Due",
            )

    if is_primary_layout:
        # Also include human-written CRM conversation notes from active/connected leads (strictly ignoring legacy tags)
        for co in state_db.list_unsynced_connected_outcomes(limit=120):
            clean_cmt = hourly_radar_sync.clean_human_crm_comment(
                f"{co.get('background_pain_points') or ''} | {co.get('why_worked') or ''}"
            )
            if not clean_cmt:
                continue
            h_co = co.get("lead_hash") or hourly_radar_sync.extract_lead_hash(co.get("lead_url", ""))
            dora_u = hourly_radar_sync.derive_dora_link_from_hash(h_co)
            _add_followup(
                lead_name=co.get("lead_name") or "Lead",
                lead_url=co.get("lead_url") or f"{config.CRM_BASE_URL}/lead/records/{h_co}",
                lead_id=h_co,
                product=co.get("product") or "",
                notes=f"{clean_cmt} [Dora: {dora_u}]" if dora_u else clean_cmt,
                next_step=co.get("next_followup_at") or "Follow-Up",
                status=co.get("conversation_outcome") or "Connected",
            )

    for ex in extra_followups or []:
        _add_followup(
            lead_name=ex.get("lead_name") or "",
            lead_url=ex.get("lead_url") or "",
            lead_id=ex.get("lead_id") or "",
            contact_number=ex.get("contact_number") or "",
            product=ex.get("product") or "",
            notes=ex.get("notes") or ex.get("comments") or "",
            next_step=ex.get("next_step") or "",
            status=ex.get("status") or "Follow-Up Due",
        )

    # 2. Priority Queue (`<Rep>_Queue`) deduplicated by `(rep_name, lead_key, bucket)`
    raw_queue = state_db.build_priority_queue_for_rep(rep, limit=120)
    queue_rows: list[dict[str, Any]] = []
    seen_q_keys: set[tuple[str, str, str]] = set()
    for q in raw_queue:
        lk = normalize_lead_dedup_key(q.get("lead_url", ""), q.get("lead_id", ""), q.get("lead_name", ""))
        bkt = str(q.get("bucket") or "Warm")
        q_sig = (rep.lower(), lk, bkt.lower())
        if q_sig in seen_q_keys:
            continue
        seen_q_keys.add(q_sig)
        queue_rows.append(q)

    # 3. Daily Calling Stats (`Team_Calling_Stats`)
    calling_stats = state_db.get_daily_calling_stats_for_rep(rep, date_str=date_str)

    # 4. Auditable Action Log (`Audit_Action_Log`)
    audit_rows: list[dict[str, Any]] = []
    for r in unsynced_dora:
        audit_rows.append(
            {
                "timestamp": r.get("ts_iso") or r.get("created_at") or now_iso,
                "rep": rep,
                "source": "Dora",
                "event_type": r.get("category") or "INFO_ONLY",
                "lead_name": r.get("lead_name") or "-",
                "lead_link_or_id": r.get("lead_url") or r.get("lead_id") or "-",
                "summary": (r.get("summary") or "")[:240],
                "action_needed": "YES" if int(r.get("action_required") or 0) else "NO",
                "verification_status": "VERIFIED" if int(r.get("marked_read") or 0) else "PARSED_DRY_RUN",
            }
        )

    if sweep_metrics:
        audit_rows.append(
            {
                "timestamp": sweep_metrics.get("run_ts") or now_iso,
                "rep": rep,
                "source": "Bot",
                "event_type": "DORA_SWEEP_SUMMARY",
                "lead_name": "-",
                "lead_link_or_id": config.DORA_NOTIFICATIONS_URL,
                "summary": (
                    f"before={sweep_metrics.get('unread_before', 0)}, "
                    f"parsed={sweep_metrics.get('parsed_count', 0)}, "
                    f"actionable={sweep_metrics.get('actionable_followups_extracted', 0)}, "
                    f"marked={sweep_metrics.get('marked_read_count', 0)}, "
                    f"after={sweep_metrics.get('unread_after', 0)}"
                ),
                "action_needed": "YES" if int(sweep_metrics.get("actionable_followups_extracted") or 0) > 0 else "NO",
                "verification_status": "VERIFIED" if sweep_metrics.get("verified_zero_unread") else str(sweep_metrics.get("status") or "CHECK"),
            }
        )

    for extra_a in extra_audit_rows or []:
        audit_rows.append({"rep": rep, **extra_a})

    return {
        "action": "sync_rep_bundle",
        "secret": config.WEBHOOK_SECRET,
        "sheet_id": config.FOLLOW_UPS_SHEET_ID,
        "rep_name": rep,
        "followup_tab": prof["followup_tab"],
        "queue_tab": prof["queue_tab"],
        "header_row": prof["header_row"],
        "followups": followups,
        "queue_rows": queue_rows,
        "calling_stats": calling_stats,
        "audit_rows": audit_rows,
        "_synced_notif_hashes": synced_hashes,
    }


def _default_http_post_json(url: str, body_dict: dict[str, Any], timeout_sec: float = 15.0) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(body_dict).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            code = int(resp.getcode() or 200)
            txt = resp.read().decode("utf-8", errors="replace")
            try:
                return code, json.loads(txt)
            except Exception:
                return code, {"status": "ok" if 200 <= code < 300 else "error", "raw": txt[:200]}
    except urllib.error.HTTPError as he:
        return int(he.code or 500), {"status": "error", "message": str(he)}


def sync_rep_to_follow_ups_sheet(
    rep_name: str = "",
    *,
    sweep_metrics: Optional[dict[str, Any]] = None,
    extra_followups: Optional[list[dict[str, Any]]] = None,
    extra_audit_rows: Optional[list[dict[str, Any]]] = None,
    webhook_url: Optional[str] = None,
    post_fn: Optional[Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """
    Syncs the rep's isolated Follow Ups bundle to Google Sheets via Apps Script Web App.
    Marks synced `dora_notifications` rows as `synced_to_sheet=1` upon HTTP 200 `status="ok"`.
    """
    global _SHEETS_5XX_STREAK, _SHEETS_BREAKER_OPEN

    prof = config.get_rep_profile(rep_name)
    rep = prof["rep_name"]

    if _SHEETS_BREAKER_OPEN:
        return {"ok": False, "skipped": True, "reason": "Sheets 5xx circuit breaker open", "rep_name": rep}

    url = (webhook_url if webhook_url is not None else config.FOLLOW_UPS_SHEET_WEBHOOK_URL) or ""
    if not url or "YOUR_APPS_SCRIPT" in url.upper():
        reason = "FOLLOW_UPS_SHEET_WEBHOOK_URL not configured in .env"
        structured_logger.log_event(
            "SHEETS_SYNC_SKIPPED",
            level="WARN",
            details={"rep_name": rep, "reason": reason},
        )
        audit_logger.emit("SHEETS", "WARN", f"sheets_{rep.lower()}", "SHEET_WEBHOOK_UNCONFIGURED", reason)
        return {"ok": False, "skipped": True, "reason": reason, "rep_name": rep}

    payload = build_rep_sync_payload(
        rep,
        sweep_metrics=sweep_metrics,
        extra_followups=extra_followups,
        extra_audit_rows=extra_audit_rows,
    )
    notif_hashes = payload.pop("_synced_notif_hashes", [])

    sender = post_fn or _default_http_post_json
    try:
        http_code, resp_json = sender(url, payload)
    except Exception as exc:
        http_code, resp_json = 500, {"status": "error", "message": str(exc)}

    if http_code >= 500:
        _SHEETS_5XX_STREAK += 1
        if _SHEETS_5XX_STREAK >= 3:
            _SHEETS_BREAKER_OPEN = True
            audit_logger.emit("SHEETS_SYNC", "ERROR", f"sheets_{rep.lower()}", "SHEETS_CIRCUIT_TRIPPED", f"3 consecutive Apps Script 5xx errors: {resp_json}")
        return {"ok": False, "http_code": http_code, "error": resp_json, "circuit_tripped": _SHEETS_BREAKER_OPEN, "rep_name": rep}

    if 200 <= http_code < 300 and resp_json.get("status") == "ok":
        _SHEETS_5XX_STREAK = 0
        if notif_hashes:
            state_db.mark_dora_notifications_synced(notif_hashes)
        structured_logger.log_event(
            "SHEETS_SYNC_HTTP",
            level="INFO",
            details={"rep_name": rep, "http_code": http_code, "followups": len(payload["followups"])},
        )
        audit_logger.emit(
            "SHEETS_SYNC",
            "ACTION",
            f"sheets_{rep.lower()}",
            "FOLLOW_UPS_SYNCED",
            f"[{rep}] tab={prof['followup_tab']} fu={len(payload['followups'])} queue={len(payload['queue_rows'])} audit={len(payload['audit_rows'])}",
        )
        return {
            "ok": True,
            "rep_name": rep,
            "followup_tab": prof["followup_tab"],
            "queue_tab": prof["queue_tab"],
            "followups_sent": len(payload["followups"]),
            "queue_sent": len(payload["queue_rows"]),
            "audit_sent": len(payload["audit_rows"]),
            "response": resp_json,
        }

    structured_logger.log_event(
        "SHEETS_SYNC_HTTP",
        level="WARN",
        details={"rep_name": rep, "http_code": http_code, "error": str(resp_json)[:180]},
    )
    return {"ok": False, "http_code": http_code, "error": resp_json, "rep_name": rep}


def reset_sheets_circuit_breaker() -> None:
    global _SHEETS_5XX_STREAK, _SHEETS_BREAKER_OPEN
    _SHEETS_5XX_STREAK = 0
    _SHEETS_BREAKER_OPEN = False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync Dora + SuperLeap + Bot pipeline to Follow Ups Google Sheet")
    parser.add_argument("--rep", default=config.REP_NAME, help="Rep profile name (configured in .env)")
    parser.add_argument("--test-sheet-sync", action="store_true", help="Run 1-command sheet webhook diagnostic check")
    args = parser.parse_args()
    if args.test_sheet_sync:
        import subprocess
        import sys
        import os

        script_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "test_sheet_sync.py")
        raise SystemExit(subprocess.call([sys.executable, script_p]))
    res = sync_rep_to_follow_ups_sheet(args.rep)
    print(json.dumps(res, indent=2, ensure_ascii=False))
