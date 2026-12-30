#!/usr/bin/env python3
r"""
1-Command Follow-Up Google Sheet Webhook Verifier (`scripts/test_sheet_sync.py`)
--------------------------------------------------------------------------------
Verifies `.env` + Google Apps Script Web App (`Execute as: Me`) connectivity and
human CRM comment -> personal tab / `Connected_Log` mapping (strictly blocking automated tags & protected peer tabs).

Usage:
  .\.venv\Scripts\python.exe scripts\test_sheet_sync.py
  .\.venv\Scripts\python.exe scripts\test_sheet_sync.py --self-test
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import config
import hourly_radar_sync
import structured_logger


def verify_schema_and_comment_filter() -> dict:
    """Offline schema + automated-tag exclusion + protected peer tab block verification."""
    assert hourly_radar_sync.clean_human_crm_comment("J") == ""
    assert hourly_radar_sync.clean_human_crm_comment("TC") == ""
    assert hourly_radar_sync.clean_human_crm_comment("Press ctrl + enter to post from anywhere in the editor.") == ""
    human = hourly_radar_sync.clean_human_crm_comment("Spoke 6m: working professional, wants Weekend AI/ML EMI plan")
    assert "Weekend AI/ML EMI plan" in human

    primary_p = hourly_radar_sync.build_upsert_primary_leads_payload(
        [
            {
                "lead_url": f"{config.CRM_BASE_URL}/lead/records/WN5qOX_Test01",
                "lead_name": "Sample Prospect",
                "product": "AI & ML",
                "current_stage": "Qualified",
                "personal_notes": "J | Press ctrl + enter to post from anywhere in the editor. | Wants Weekend AI/ML EMI plan",
                "next_followup_at": "Tomorrow 6 PM",
            }
        ]
    )
    row = primary_p["rows"][0]
    assert row["lead_hash"] == "WN5qOX_Test01"
    assert row["dora_link_derived"].endswith("/leads-tracker/lead/WN5qOX_Test01")
    assert row["pain_points_call_notes"] == "Wants Weekend AI/ML EMI plan"

    blocked_peer = False
    try:
        hourly_radar_sync.build_upsert_primary_leads_payload([], target_tab=config.SECONDARY_REP_NAME)
    except ValueError:
        blocked_peer = True
    assert blocked_peer, "Protected peer tab guard failed!"
    return {"schema_verified": True, "sample_row": row}


def run_live_or_diagnostic_check(self_test_only: bool = False) -> int:
    schema_res = verify_schema_and_comment_filter()
    if self_test_only:
        print("SCHEMA_AND_HUMAN_COMMENT_FILTER_VERIFIED: OK")
        return 0

    url = (config.FOLLOW_UPS_SHEET_WEBHOOK_URL or config.APPS_SCRIPT_WEBHOOK_URL or "").strip()
    secret_set = bool(config.WEBHOOK_SECRET and "CHANGE_ME" not in config.WEBHOOK_SECRET.upper())
    sheet_id_set = bool(config.FOLLOW_UPS_SHEET_ID)

    if not url or "YOUR_APPS_SCRIPT" in url.upper() or not url.startswith("https://"):
        msg = (
            "MISSING .env KEY: FOLLOW_UPS_SHEET_WEBHOOK_URL (currently placeholder/empty).\n"
            "Exact 3-Step Fix:\n"
            "  1. Open your office 'Follow Ups' Google Sheet -> Extensions -> Apps Script -> paste google_apps_script.js.\n"
            "  2. In Apps Script Project Settings -> Script Properties, set:\n"
            "       - FOLLOW_UPS_SHEET_ID = <spreadsheet ID from the Follow Ups Sheet URL>\n"
            "       - WEBHOOK_SECRET      = <same WEBHOOK_SECRET value from your .env>\n"
            "  3. Click Deploy -> New deployment -> Web app (Execute as: Me, Access: Anyone) -> copy the /exec URL into .env:\n"
            "       FOLLOW_UPS_SHEET_WEBHOOK_URL=https://script.google.com/macros/s/.../exec"
        )
        structured_logger.log_event(
            "SHEET_SYNC_DIAGNOSTIC",
            level="WARN",
            details={"configured": False, "secret_set": secret_set, "sheet_id_set": sheet_id_set},
        )
        print(msg)
        return 2

    if not secret_set:
        print("MISSING .env KEY: WEBHOOK_SECRET is empty or placeholder in .env.")
        return 2

    payload = hourly_radar_sync.build_append_sync_log_payload(
        {
            "status": "DIAGNOSTIC_PING",
            "personal_leads": 0,
            "radar_scanned": 0,
            "radar_matched": 0,
            "connected_logged": 0,
            "duration_ms": 1,
            "note": "test_sheet_sync.py connectivity verification",
        }
    )
    res = hourly_radar_sync.post_sheet_payload(payload, webhook_url=url)
    if res.get("ok"):
        print(f"HTTP {res.get('http_code', 200)} VERIFIED — Follow-Up Google Sheet sync is live! ({json.dumps(res.get('response', {}))})")
        return 0

    print(f"SHEET SYNC FAILED (HTTP {res.get('http_code')}): {json.dumps(res)}")
    return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Verify Follow-Up Google Sheet Apps Script Webhook connectivity")
    ap.add_argument("--self-test", action="store_true", help="Run offline payload schema & human-comment filter self-test")
    args = ap.parse_args()
    raise SystemExit(run_live_or_diagnostic_check(self_test_only=args.self_test))
