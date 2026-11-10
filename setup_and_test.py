r"""
LeapFar — Pre-Flight Diagnostics & End-to-End Tester (`setup_and_test.py`)
--------------------------------------------------------------------------
Run via:
    .\.venv\Scripts\python setup_and_test.py
or double-click `run_diagnostics.bat`.

Verifies all 6 components before Monday morning:
  [1/6] Local `.env` Configuration & Privacy Check
  [2/6] SQLite Anti-Theft Database & TAT Rule Engine (24h DNP, 7d Follow-Up, Pipelined Protection)
  [3/6] Telegram Bot Token Verification (`getMe`)
  [4/6] Gemini 2.5 Flash Free-Tier Extraction Test (Sample Call -> Structured JSON)
  [5/6] Google Sheets Webhook & `WEBHOOK_SECRET` Health Check
  [6/6] Chrome CDP (`localhost:9222`) & Open SuperLeap Tab Check
"""

import asyncio
import json
import requests
from playwright.async_api import async_playwright

import config
import state_db
import lead_sniper
import chrome_history_watcher
import automate_crm


def banner(title: str):
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


async def run_diagnostics():
    banner("🚀 LEAPFAR — PRE-FLIGHT DIAGNOSTICS & SYSTEM CHECK")
    passed = 0
    total = 6

    # ------------------------------------------------------------------------
    # [1/6] .env Configuration Check
    # ------------------------------------------------------------------------
    print("\n[1/6] Checking `.env` Configuration...")
    missing_env = []
    if not config.TELEGRAM_BOT_TOKEN or "YOUR_TELEGRAM" in config.TELEGRAM_BOT_TOKEN:
        missing_env.append("TELEGRAM_BOT_TOKEN")
    if config.AI_PROVIDER == "gemini" and (not config.GEMINI_API_KEY or "YOUR_GEMINI" in config.GEMINI_API_KEY):
        missing_env.append("GEMINI_API_KEY")
    if not config.APPS_SCRIPT_WEBHOOK_URL or "YOUR_APPS_SCRIPT" in config.APPS_SCRIPT_WEBHOOK_URL:
        missing_env.append("APPS_SCRIPT_WEBHOOK_URL")
    if not config.CRM_OWNER_NAME or "YOUR_CRM_OWNER" in config.CRM_OWNER_NAME:
        missing_env.append("CRM_OWNER_NAME")

    if not missing_env:
        print("  ✅ All required `.env` variables are set!")
        print(f"     • CRM Owner Name : {config.CRM_OWNER_NAME}")
        print(f"     • Allowed User ID: {config.ALLOWED_USER_ID or '0 (Open for /id discovery)'}")
        print(f"     • Safety DRY_RUN : {config.DRY_RUN}")
        print(f"     • Sniper Enabled : {config.SNIPER_ENABLED} (Auto-Claim={config.SNIPER_AUTO_CLAIM})")
        passed += 1
    else:
        print(f"  ⚠️  Still need to fill in `.env`: {', '.join(missing_env)}")
        print(f"     • CRM Owner Name : {config.CRM_OWNER_NAME}")

    # ------------------------------------------------------------------------
    # [2/6] SQLite State DB & TAT Rule Engine Self-Test
    # ------------------------------------------------------------------------
    print("\n[2/6] Testing SQLite Watchdog & TAT Rule Engine (100% Local)...")
    try:
        state_db.init_db()
        # Verify DNP 24h rule & auto-incrementer
        assert automate_crm.compute_next_dnp("Last Disposition Details: DNP 1") == "DNP 2"
        assert automate_crm.compute_next_dnp("Last Disposition Details: DNP 4") == "DNP 5"
        assert automate_crm.compute_next_dnp("No previous disposition") == "DNP 1"
        dnp_ok = lead_sniper.evaluate_tat_eligibility("DNP 2", 25.5, "Other Rep")
        dnp_wait = lead_sniper.evaluate_tat_eligibility("DNP 1", 10.0, "Other Rep")
        # Verify Follow-up 7d (168h) rule
        fu_ok = lead_sniper.evaluate_tat_eligibility("Follow-up 1", 172.0, "Other Rep")
        fu_wait = lead_sniper.evaluate_tat_eligibility("Follow-up 2", 48.0, "Other Rep")
        # Verify Protected Pipeline rule
        pipe_prot = lead_sniper.evaluate_tat_eligibility("Qualified", 500.0, "Other Rep")

        assert dnp_ok["eligible"] is True, "DNP > 24h should be eligible"
        assert dnp_wait["eligible"] is False, "DNP < 24h should NOT be eligible"
        assert fu_ok["eligible"] is True, "Follow-up > 7d should be eligible"
        assert fu_wait["eligible"] is False, "Follow-up < 7d should NOT be eligible"
        assert pipe_prot["eligible"] is False and pipe_prot["category"] == "PROTECTED_PIPELINE"

        stats = state_db.get_stats_summary()
        hist_leads = chrome_history_watcher.read_local_chrome_history_sqlite(lookback_hours=48)
        print("  ✅ DNP Auto-Incrementer (`DNP 1 -> DNP 5`), TAT Engine & Chrome History Reader verified!")
        print(f"     • Chrome History   ➔ Discovered {len(hist_leads)} unique visited SuperLeap lead(s) in last 48h")
        print(f"     • DNP 2 (25.5h)    ➔ Eligible: {dnp_ok['eligible']} ({dnp_ok['reason']})")
        print(f"     • Follow-up 1 (7d+)➔ Eligible: {fu_ok['eligible']} ({fu_ok['reason']})")
        print(f"     • Qualified (500h) ➔ Eligible: {pipe_prot['eligible']} ({pipe_prot['reason']})")
        print(f"     • Tracked Leads DB ➔ {stats['total_tracked']} total, {stats['my_leads']} protected as yours")
        passed += 1
    except Exception as e:
        print(f"  ❌ TAT / SQLite check failed: {e}")

    # ------------------------------------------------------------------------
    # [3/6] Telegram Bot Token Check
    # ------------------------------------------------------------------------
    print("\n[3/6] Verifying Telegram Bot Token...")
    if "TELEGRAM_BOT_TOKEN" in missing_env:
        print("  ⏭️  Skipped (TELEGRAM_BOT_TOKEN not set in `.env` yet).")
    else:
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getMe", timeout=10
            ).json()
            if resp.get("ok"):
                bot_info = resp["result"]
                print(f"  ✅ Telegram Bot Valid: @{bot_info.get('username')} ({bot_info.get('first_name')})")
                print(f"     👉 Open https://t.me/{bot_info.get('username')} and send `/id` once `start_bot.bat` is running!")
                passed += 1
            else:
                print(f"  ❌ Telegram API rejected token: {resp}")
        except Exception as e:
            print(f"  ❌ Could not reach Telegram API: {e}")

    # ------------------------------------------------------------------------
    # [4/6] Call-to-JSON Extraction Check (Gemini or 100% Local Rule Engine)
    # ------------------------------------------------------------------------
    print("\n[4/6] Testing Call-to-JSON Extraction Engine...")
    sample_note = (
        "Connected with the lead, he is a final year B.Tech student exploring courses. "
        "VC booked Today at 7:00 PM. Follow up on the 14th."
    )
    try:
        outcome = automate_crm.parse_text_note(sample_note)
        engine_label = (
            "100% Local Zero-API Rule Engine"
            if ("GEMINI_API_KEY" in missing_env or config.AI_PROVIDER in ("local_rules", "none", "local"))
            else f"Gemini ({config.GEMINI_MODEL})"
        )
        print(f"  ✅ {engine_label} extraction succeeded!")
        print(f"     • Call Disp     : {outcome.call_disposition}")
        print(f"     • Sub Disp      : {outcome.connected_sub_disposition or outcome.not_connected_sub_disposition}")
        print(f"     • Follow-Up     : {outcome.follow_up_type} (Day: {outcome.follow_up_day_of_month})")
        print(f"     • Website Note  : {outcome.website_notes}")
        print(f"     • VC Booked?    : {outcome.is_vc_booked} (VC Time: {outcome.vc_time})")
        passed += 1
    except Exception as e:
        print(f"  ❌ Extraction test failed: {e}")

    # ------------------------------------------------------------------------
    # [5/6] Google Sheets Webhook Check
    # ------------------------------------------------------------------------
    print("\n[5/6] Testing Google Apps Script Webhook...")
    if "APPS_SCRIPT_WEBHOOK_URL" in missing_env:
        print("  ⏭️  Skipped (APPS_SCRIPT_WEBHOOK_URL not set in `.env` yet).")
    else:
        try:
            resp = requests.get(config.APPS_SCRIPT_WEBHOOK_URL, timeout=15)
            data = resp.json()
            if data.get("status") == "ok":
                print(f"  ✅ Google Sheets Webhook is LIVE: {data.get('message')}")
                passed += 1
            else:
                print(f"  ⚠️  Webhook responded with: {data}")
        except Exception as e:
            print(f"  ❌ Could not verify Google Sheets Webhook: {e}")

    # ------------------------------------------------------------------------
    # [6/6] Chrome CDP (Port 9222) & SuperLeap Tab Check
    # ------------------------------------------------------------------------
    print(f"\n[6/6] Checking Chrome CDP Connection at {config.CDP_URL}...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
            tabs = [page.url for ctx in browser.contexts for page in ctx.pages]
            sl_tabs = [u for u in tabs if config.SUPERLEAP_URL_MATCH in u.lower()]
            print(f"  ✅ Connected to Chrome! ({len(tabs)} open tab(s) found)")
            if sl_tabs:
                print(f"  ✅ Active SuperLeap tab detected: {sl_tabs[0]}")
                passed += 1
            else:
                print(f"  ⚠️  Chrome is open, but no tab matching '{config.SUPERLEAP_URL_MATCH}' is open yet.")
                print("     👉 Log into SuperLeap in that Chrome window and run `run_recon.bat`!")
    except Exception:
        print(f"  ⚠️  Chrome is not running on {config.CDP_URL} yet.")
        print("     👉 Double-click `launch_chrome.bat` to open your debug Chrome window.")

    banner(f"🏁 DIAGNOSTICS SUMMARY: {passed}/{total} CHECKS READY")


if __name__ == "__main__":
    asyncio.run(run_diagnostics())
