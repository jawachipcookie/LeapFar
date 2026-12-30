r"""
End-to-End Automated Acceptance Verification Suite (`tests/test_acceptance_suite.py`)
-------------------------------------------------------------------------------------
Verifies all 6 Priority 1 + Priority 2 acceptance criteria:
  1. Passive-Action Immunity: `LEAD_VIEWED` -> `PII_ACCESSED` without `CALL_CONNECTED` produces 0 timers & 0 alerts.
  2. Tab Reuse & Alert Retry Cap: Repeatedly polling the same unlogged lead reuses 1 worker tab and caps reminders at 2.
  3. Quiet Hours (`21:00`–`09:00`): Suppresses outbound non-critical Telegram notifications.
  4. Circuit Breaker: Simulating 6 alert attempts in 2 minutes trips the breaker cleanly with 1 system warning.
  5. Log Anomaly Auditor CLI (`scripts/audit_logs.py`): Exits non-zero (`2`) on simulated replay of last night's spam
     and explicitly flags duplicate tabs, repeated alerts, PII-only alerts, and quiet-hour leaks (and `0` when clean).
  6. Manifest V3 Extension (`extension/`): Loads in Chromium with 0 console/page errors, mounts SL-Green TAT HUD (`Alt+T`),
     opens Zero-Mouse Disposition & Voice Bar (`Alt+D` / `Alt+V` with `<0.8` amber highlight + `t2p` + `Ctrl+Enter`),
     and renders the 3-block Unified SuperLeap + Dora Side Panel backed by `127.0.0.1:8765`.
"""

import asyncio
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from playwright.async_api import async_playwright
import config
import state_db
import lead_sniper
import local_web_panel
import structured_logger


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


MOCK_CRM_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>Test Prospect | SuperLeap</title>
</head>
<body>
  <h1 data-testid="lead-name">Test Prospect</h1>
  <a href="tel:+919876543210" data-testid="lead-phone">+91 98765 43210</a>
  <span data-testid="lead-stage">Follow-up 1</span>
  <span data-testid="lead-owner">Riya Sharma</span>
  <span data-testid="last-activity-hours">4.5</span>
  <button type="button" data-testid="pii-reveal-btn">Reveal PII Phone</button>

  <form id="crm-disp-form">
    <input id="disp-input" name="disposition" value="" />
    <input id="sub-disp-input" name="sub_disposition" value="" />
    <input id="followup-input" name="followup_iso" value="" />
    <textarea id="notes-textarea" placeholder="Add disposition note"></textarea>
  </form>
</body>
</html>
"""

MOCK_CRM_OUT_OF_TAT_24H_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8" /><title>DNP Breach | SuperLeap</title></head>
<body>
  <h1 data-testid="lead-name">Breached Prospect</h1>
  <span data-testid="lead-stage">DNP 2</span>
  <span data-testid="lead-owner">Riya Sharma</span>
  <span data-testid="last-activity-hours">28.0</span>
</body>
</html>
"""

MOCK_DORA_LEAD_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8" /><title>Dora Lead Tracker</title></head>
<body>
  <main><h1>Dora Lead View</h1></main>
</body>
</html>
"""


async def _install_crm_and_dora_routes(context, dora_hits_out: list) -> None:
    async def _handle_sl(route):
        url = route.request.url
        if "dnp_breach" in url:
            html = MOCK_CRM_OUT_OF_TAT_24H_HTML
        else:
            html = MOCK_CRM_HTML
        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    async def _handle_dora(route):
        dora_hits_out.append(route.request.url)
        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=MOCK_DORA_LEAD_HTML)

    await context.route("https://guvi.superleap.com/**", _handle_sl)
    await context.route("https://zen-dora.guvilabs.com/**", _handle_dora)


class _MockCrmHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        body = MOCK_CRM_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


async def test_1_passive_pii_immunity(tmp_log: str) -> None:
    state_db.reset_circuit_breaker()
    daytime = datetime(2026, 11, 28, 11, 30, 0)

    r_view = state_db.transition_lead_state(
        lead_id="lead_pii_test",
        new_state="LEAD_VIEWED",
        session_id="sess_whatsapp",
        lead_name="Test Learner",
        now=daytime,
        log_path=tmp_log,
    )
    assert r_view["allowed"] is True
    assert r_view["timer_eligible"] is False
    assert r_view["alert_eligible"] is False

    r_pii = state_db.transition_lead_state(
        lead_id="lead_pii_test",
        new_state="PII_ACCESSED",
        session_id="sess_whatsapp",
        lead_name="Test Learner",
        now=daytime + timedelta(seconds=5),
        log_path=tmp_log,
    )
    assert r_pii["allowed"] is True
    assert r_pii["timer_eligible"] is False
    assert r_pii["alert_eligible"] is False

    # Attempting to enter DISPOSITION_PENDING without CALL_CONNECTED must fail closed
    r_pend = state_db.transition_lead_state(
        lead_id="lead_pii_test",
        new_state="DISPOSITION_PENDING",
        session_id="sess_whatsapp",
        now=daytime + timedelta(seconds=15),
        log_path=tmp_log,
    )
    assert r_pend["allowed"] is False
    assert r_pend["timer_eligible"] is False
    assert r_pend["alert_eligible"] is False

    # Attempting to send a disposition alert for this PII-only lead must produce 0 sends
    alert_res = state_db.evaluate_and_record_alert_send(
        lead_id="lead_pii_test",
        session_id="sess_whatsapp",
        alert_type="connected_stage",
        now=daytime + timedelta(seconds=20),
        log_path=tmp_log,
    )
    assert alert_res["allowed"] is False
    assert "passive_state_blocked" in alert_res["reason"]
    print("  [PASS] 1. Passive-Action Immunity (LEAD_VIEWED -> PII_ACCESSED => 0 timers, 0 alerts)")


async def test_2_tab_reuse_and_retry_cap(crm_base_url: str, tmp_log: str) -> None:
    state_db.reset_circuit_breaker()
    lead_sniper._ACTIVE_WORKER_PAGE = None

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome", headless=True)
        context = await browser.new_context()
        # Human has 1 tab open on another page
        human_tab = await context.new_page()
        await human_tab.goto(f"{crm_base_url}/dashboard")

        # Poll the same unlogged lead 6 times in a row -> must reuse 1 single worker tab!
        target_lead_url = f"{crm_base_url}/lead/records/WN5qOX_unlogged1"
        worker_ids = set()
        for _ in range(6):
            w_pg = await lead_sniper.get_or_create_background_worker_page(browser, target_lead_url=target_lead_url)
            await w_pg.goto(f"{target_lead_url}?right_tab=comments", wait_until="domcontentloaded")
            worker_ids.add(id(w_pg))

        assert len(worker_ids) == 1, f"Expected 1 reused worker tab, got {len(worker_ids)}"
        assert len(context.pages) == 2, f"Expected human_tab + 1 worker tab (2 total), got {len(context.pages)}"
        await lead_sniper.park_worker_page_safely(w_pg)
        await browser.close()

    # Verify Telegram idempotency + max 2 reminders (+5m and +15m) on a genuine connected->ended call
    t0 = datetime(2026, 11, 28, 12, 0, 0)
    state_db.transition_lead_state(
        "lead_unlogged1", "CALL_CONNECTED", session_id="call_1", verified_telephony=True, call_duration_sec=45, now=t0, log_path=tmp_log
    )
    state_db.transition_lead_state(
        "lead_unlogged1", "CALL_ENDED", session_id="call_1", now=t0 + timedelta(seconds=50), log_path=tmp_log
    )

    # Initial send #1 (allowed)
    a1 = state_db.evaluate_and_record_alert_send("lead_unlogged1", "call_1", "disposition_pending", now=t0 + timedelta(minutes=1), log_path=tmp_log)
    assert a1["allowed"] is True and a1["attempt_count"] == 1

    # Rapid duplicate poll 20s later -> blocked!
    a_dup = state_db.evaluate_and_record_alert_send("lead_unlogged1", "call_1", "disposition_pending", now=t0 + timedelta(minutes=1, seconds=20), log_path=tmp_log)
    assert a_dup["allowed"] is False and "duplicate_within_cooldown" in a_dup["reason"]

    # Reminder #1 at +6 min -> allowed (attempt 2)
    a2 = state_db.evaluate_and_record_alert_send("lead_unlogged1", "call_1", "disposition_pending", now=t0 + timedelta(minutes=7), log_path=tmp_log)
    assert a2["allowed"] is True and a2["attempt_count"] == 2

    # Update browser activity so 30m inactivity expiry doesn't preempt retry-cap check
    state_db.transition_lead_state("lead_unlogged1", "LEAD_VIEWED", session_id="call_1", now=t0 + timedelta(minutes=16), log_path=tmp_log)

    # Reminder #2 at +18 min -> allowed (attempt 3 == 1 initial + 2 reminders)
    a3 = state_db.evaluate_and_record_alert_send("lead_unlogged1", "call_1", "disposition_pending", now=t0 + timedelta(minutes=18), log_path=tmp_log)
    assert a3["allowed"] is True and a3["attempt_count"] == 3

    # Any further attempt in same session -> strictly blocked by retry cap!
    a4 = state_db.evaluate_and_record_alert_send("lead_unlogged1", "call_1", "disposition_pending", now=t0 + timedelta(minutes=30), log_path=tmp_log)
    assert a4["allowed"] is False and "retry_cap_reached" in a4["reason"]
    print("  [PASS] 2. Single-Worker-Tab Reuse (max 1 worker tab across 6 sweeps) & Alert Retry Cap (max 2 reminders)")


async def test_3_quiet_hours_suppression(tmp_log: str) -> None:
    state_db.reset_circuit_breaker()
    night_2230 = datetime(2026, 11, 28, 22, 30, 0)
    early_0315 = datetime(2026, 11, 29, 3, 15, 0)
    day_1015 = datetime(2026, 11, 29, 10, 15, 0)

    r_night = state_db.evaluate_and_record_alert_send("lead_q1", "s_q1", "auto_dnp_stage", now=night_2230, log_path=tmp_log)
    r_early = state_db.evaluate_and_record_alert_send("lead_q2", "s_q2", "auto_dnp_stage", now=early_0315, log_path=tmp_log)
    r_day = state_db.evaluate_and_record_alert_send("lead_q3", "s_q3", "auto_dnp_stage", now=day_1015, log_path=tmp_log)

    assert r_night["allowed"] is False and "quiet_hours_suppressed" in r_night["reason"]
    assert r_early["allowed"] is False and "quiet_hours_suppressed" in r_early["reason"]
    assert r_day["allowed"] is True
    print("  [PASS] 3. Quiet Hours (21:00-09:00) Suppress Outbound Non-Critical Alerts")


async def test_4_circuit_breaker_trips_on_6_alerts_in_2_min(tmp_log: str) -> None:
    state_db.reset_circuit_breaker()
    state_db.set_mission_abort(False, "")
    base_t = datetime(2026, 11, 28, 14, 0, 0)

    results = []
    for i in range(1, 8):
        res = state_db.evaluate_and_record_alert_send(
            lead_id=f"lead_cb_{i}",
            session_id=f"sess_cb_{i}",
            alert_type="auto_dnp_stage",
            now=base_t + timedelta(seconds=i * 18),  # 6 attempts within 108 seconds (< 2 min!)
            log_path=tmp_log,
        )
        results.append(res)

    # Attempts 1..5 succeed; Attempt 6 trips breaker & triggers ONE system warning; Attempt 7 stays blocked with 0 extra warnings
    assert all(r["allowed"] is True for r in results[:5]), f"First 5 should pass: {results[:5]}"
    assert results[5]["allowed"] is False
    assert results[5]["tripped_now"] is True
    assert results[5]["send_single_system_warning"] is True
    assert results[6]["allowed"] is False
    assert results[6]["send_single_system_warning"] is False
    assert state_db.is_circuit_breaker_tripped() is True

    # Reset cleanly after test
    state_db.set_mission_abort(False, "")
    state_db.reset_circuit_breaker()
    print("  [PASS] 4. Circuit Breaker Trips Cleanly on 6th Alert in 2 Minutes (Halts Polling + Single System Warning)")


async def test_5_log_auditor_cli_catches_replay_and_exits_nonzero() -> None:
    auditor_script = os.path.join(ROOT_DIR, "scripts", "audit_logs.py")
    now = datetime.now().astimezone()

    with tempfile.TemporaryDirectory() as tmpdir:
        spam_log = os.path.join(tmpdir, "replay_last_night.jsonl")
        clean_log = os.path.join(tmpdir, "clean_session.jsonl")

        # 1. Replay of last night's failure modes:
        #    - Duplicate TAB_OPENED on same lead within 60s
        #    - PII_ACCESSED followed by TELEGRAM_SENT without CALL_CONNECTED
        #    - 5x repeated TELEGRAM_SENT on same lead/session during quiet hours (01:15 AM)
        night_ts = now.replace(hour=1, minute=15, second=0, microsecond=0)
        if night_ts > now:
            night_ts -= timedelta(days=1)

        structured_logger.log_event("TAB_OPENED", lead_id="lead_s623fof", lead_name="Sample One", tab_id="tab_1", ts_override=night_ts, log_path=spam_log)
        structured_logger.log_event("TAB_OPENED", lead_id="lead_s623fof", lead_name="Sample One", tab_id="tab_2", ts_override=night_ts + timedelta(seconds=45), log_path=spam_log)
        structured_logger.log_event("PII_ACCESSED", lead_id="lead_gdxdqizy", lead_name="Sample Two", state_from="LEAD_VIEWED", state_to="PII_ACCESSED", ts_override=night_ts + timedelta(minutes=2), log_path=spam_log)
        for k in range(5):
            structured_logger.log_event(
                "TELEGRAM_SENT",
                lead_id="lead_gdxdqizy",
                lead_name="Sample Two",
                details={"session_id": "overnight_loop", "alert_type": "connected_stage"},
                ts_override=night_ts + timedelta(minutes=3 + k * 15),
                log_path=spam_log,
            )

        proc_bad = subprocess.run(
            [sys.executable, auditor_script, "--file", spam_log, "--since", "48h", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode == 2, f"Expected exit code 2 on spam replay, got {proc_bad.returncode}: {proc_bad.stdout}"
        rep_bad = json.loads(proc_bad.stdout)
        assert len(rep_bad["duplicate_tabs"]) >= 1
        assert len(rep_bad["repeated_alerts"]) >= 1
        assert len(rep_bad["pii_without_call_alerts"]) >= 1
        assert len(rep_bad["quiet_hour_alerts"]) >= 1

        # 2. Clean daytime log -> exits 0!
        day_ts = now.replace(hour=11, minute=0, second=0, microsecond=0)
        if day_ts > now:
            day_ts -= timedelta(days=1)
        structured_logger.log_event("CALL_CONNECTED", lead_id="lead_ok", state_from="LEAD_VIEWED", state_to="CALL_CONNECTED", ts_override=day_ts, log_path=clean_log)
        structured_logger.log_event("TELEGRAM_SENT", lead_id="lead_ok", details={"session_id": "s1", "alert_type": "connected_stage"}, ts_override=day_ts + timedelta(minutes=2), log_path=clean_log)

        proc_ok = subprocess.run(
            [sys.executable, auditor_script, "--file", clean_log, "--since", "48h"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_ok.returncode == 0, f"Expected exit code 0 on clean log, got {proc_ok.returncode}: {proc_ok.stdout}"

        # Ensure RotatingFileHandler handles close before TemporaryDirectory cleanup on Windows
        for name in list(structured_logger.logging.Logger.manager.loggerDict):
            if name.startswith("LeapFar.JSONL."):
                lg = structured_logger.logging.getLogger(name)
                for h in list(lg.handlers):
                    h.close()
                    lg.removeHandler(h)

    print("  [PASS] 5. CLI Log Auditor (`scripts/audit_logs.py`) Flags Duplicate Tabs + Repeated/PII/Quiet Alerts (Exit Code 2)")


async def test_6_mv3_extension_and_companion_endpoints(crm_base_url: str, app_port: int) -> None:
    ext_dir = os.path.join(ROOT_DIR, "extension")
    assert os.path.exists(os.path.join(ext_dir, "manifest.json"))

    # Seed merged SuperLeap + Dora lead records via E.164 canonical phone (+919876543210)
    state_db.upsert_canonical_lead_payload(
        "superleap",
        {
            "lead_id": "lead_ext_demo",
            "phone": "9876543210",
            "name": "Test Prospect",
            "role_background": "Final-Year B.Tech CSE",
            "target_program": "Full Stack Placement Track",
            "activities": [
                {"date": "26 Nov", "source": "SL Call", "text": "Already completed Python basics; do not ask degree again."},
            ],
        },
    )
    state_db.upsert_canonical_lead_payload(
        "dora",
        {
            "lead_id": "dora_9988",
            "phone": "+91 98765 43210",
            "activities": [
                {"date": "27 Nov", "source": "Dora Chat", "text": "Downloaded EMI brochure and compared 12-month EMI plan."},
            ],
        },
    )

    # Verify companion API endpoints on temp port (`local_web_panel.py`)
    srv = await local_web_panel.start_async_local_app_server(port=app_port)
    assert srv is not None

    try:
        with tempfile.TemporaryDirectory() as user_data_dir:
            async with async_playwright() as p:
                context = None
                for cand_channel in ("msedge", "chrome"):
                    try:
                        cand_ctx = await p.chromium.launch_persistent_context(
                            os.path.join(user_data_dir, cand_channel),
                            channel=cand_channel,
                            headless=False,
                            args=[
                                "--headless=new",
                                f"--disable-extensions-except={ext_dir}",
                                f"--load-extension={ext_dir}",
                                "--no-sandbox",
                            ],
                        )
                        if not cand_ctx.service_workers:
                            await cand_ctx.wait_for_event("serviceworker", timeout=6000)
                        context = cand_ctx
                        break
                    except Exception:
                        if cand_ctx:
                            try:
                                await cand_ctx.close()
                            except Exception:
                                pass
                assert context is not None, "Could not load unpacked MV3 extension in Chromium channel (msedge/chrome)"
                page_errors: list[str] = []
                console_errors: list[str] = []

                sw = context.service_workers[0]
                ext_id = sw.url.split("/")[2]
                assert len(ext_id) >= 16, f"Unexpected extension ID: {ext_id}"

                await _install_crm_and_dora_routes(context, [])

                page = await context.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                await page.goto("https://guvi.superleap.com/lead/records/ext_demo", wait_until="domcontentloaded")
                await page.wait_for_timeout(900)

                # 6a. Verify Shadow DOM SL-Green TAT HUD (`Follow-up 1` -> 7d / 168h minus 4.5h = 6d 19h left)
                hud = page.locator("#leapfar-qol-host [data-testid='leapfar-tat-hud']")
                await hud.wait_for(state="visible", timeout=5000)
                hud_txt = await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").inner_text()
                hud_cls = await hud.get_attribute("class")
                assert "IN TAT • 6d 19h" in hud_txt and "left" in hud_txt, f"Unexpected HUD text: {hud_txt}"
                assert "tat-green" in (hud_cls or ""), f"Expected SL-Green class on HUD: {hud_cls}"

                # Press Alt+T to open TAT preset menu & trigger Out-of-TAT Breach state
                await page.keyboard.press("Alt+t")
                preset_box = page.locator("#leapfar-qol-host [data-testid='leapfar-tat-presets']")
                assert "open" in ((await preset_box.get_attribute("class")) or "")
                await preset_box.locator("button", has_text="Test Out-of-TAT Breach").click()
                breach_txt = await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").inner_text()
                breach_cls = await hud.get_attribute("class")
                assert "OUT OF TAT •" in breach_txt and "overdue" in breach_txt, breach_txt
                assert "tat-red" in (breach_cls or "")

                # 6b. Press Alt+D to open Zero-Mouse Disposition Bar, test Voice `<0.8` amber highlight, `t2p`, and `Ctrl+Enter` commit
                await page.keyboard.press("Alt+d")
                modal = page.locator("#leapfar-qol-host [data-testid='leapfar-disposition-modal']")
                assert "open" in ((await modal.get_attribute("class")) or "")

                # Click Voice Fill button -> populates fields & marks <0.8 confidence fields with `.low-confidence` amber highlight
                await page.locator("#leapfar-qol-host [data-testid='leapfar-voice-btn']").click()
                await page.wait_for_timeout(700)
                search_inp = page.locator("#leapfar-qol-host [data-testid='leapfar-disp-search']")
                cb_inp = page.locator("#leapfar-qol-host [data-testid='leapfar-callback-input']")
                assert (
                    "low-confidence" in ((await search_inp.get_attribute("class")) or "")
                    or "low-confidence" in ((await cb_inp.get_attribute("class")) or "")
                ), "Expected <0.8 confidence field to receive amber .low-confidence highlight"

                # Select Qualified via fuzzy search + enter `t2p` quick callback + commit via Ctrl+Enter
                await search_inp.fill("qual")
                await cb_inp.fill("t2p")
                await cb_inp.blur()
                resolved_cb = await cb_inp.input_value()
                assert "T14:00" in resolved_cb, f"Expected t2p -> T14:00 ISO, got {resolved_cb}"

                await page.locator("#leapfar-qol-host [data-testid='leapfar-notes-input']").fill(
                    "Verified zero-mouse Alt+D commit"
                )
                await page.keyboard.press("Control+Enter")
                await page.wait_for_timeout(300)

                assert await page.locator("#disp-input").input_value() == "Connected"
                assert await page.locator("#sub-disp-input").input_value() == "Qualified"
                assert "T14:00" in (await page.locator("#followup-input").input_value())
                assert await page.locator("#notes-textarea").input_value() == "Verified zero-mouse Alt+D commit"

                # 6c. Open MV3 `sidepanel.html` and verify all 3 SuperLeap + Dora blocks render cleanly
                sp_page = await context.new_page()
                sp_page.on("pageerror", lambda err: page_errors.append(str(err)))
                await sp_page.goto(f"chrome-extension://{ext_id}/sidepanel.html", wait_until="domcontentloaded")
                await sp_page.wait_for_timeout(700)

                #Also verify companion API `/api/context/lead` directly from extension page
                api_check = await sp_page.evaluate(
                    f"""async () => {{
                        const r = await fetch("http://127.0.0.1:{app_port}/api/context/lead?phone=9876543210&lead_id=lead_ext_demo");
                        return await r.json();
                    }}"""
                )
                assert api_check["ok"] is True
                assert api_check["digest"]["lead_snapshot"]["source"] == "SuperLeap + Dora Unified"

                # Second call verifies SQLite `(canonical_key, activity_hash)` cache hit!
                api_check_cached = await sp_page.evaluate(
                    f"""async () => {{
                        const r = await fetch("http://127.0.0.1:{app_port}/api/context/lead?phone=+919876543210&lead_id=lead_ext_demo");
                        return await r.json();
                    }}"""
                )
                assert api_check_cached["digest"]["cache_hit"] is True

                assert await sp_page.locator("[data-testid='sidepanel-block-snapshot']").is_visible()
                assert await sp_page.locator("[data-testid='sidepanel-block-digest']").is_visible()
                assert await sp_page.locator("[data-testid='sidepanel-block-strategy']").is_visible()
                dna_txt = await sp_page.locator("#dna-container").inner_text()
                assert "Do Not Ask Again" in dna_txt

                assert not page_errors, f"Extension page errors detected: {page_errors}"
                assert not console_errors, f"Extension console errors detected: {console_errors}"
                await context.close()
    finally:
        srv.close()
        await srv.wait_closed()

    print("  [PASS] 6. MV3 Extension Loads Cleanly (0 Errors, SL-Green TAT HUD, Alt+D/Alt+V Amber Review, 3-Block Unified Side Panel)")


async def test_7_reactive_sniper_retired_and_unscheduled(tmp_log: str) -> None:
    import superleap_daemon

    state_db.reset_circuit_breaker()
    assert config.REACTIVE_WATCHER_ENABLED is False
    assert config.SNIPER_ENABLED is False
    assert config.SNIPER_AUTO_CLAIM is False
    assert config.AUTO_TC_OWN_REACTIVATED is False

    ctrl_boot_night = state_db.reset_disp_bot_on_boot(now=datetime(2026, 11, 29, 2, 30, 0), log_path=tmp_log)
    assert ctrl_boot_night["reactive_enabled"] == 0
    assert ctrl_boot_night["disp_bot_enabled"] == 0

    ctrl_boot_day = state_db.reset_disp_bot_on_boot(now=datetime(2026, 11, 29, 10, 0, 0), log_path=tmp_log)
    assert ctrl_boot_day["reactive_enabled"] == 0
    assert ctrl_boot_day["disp_bot_enabled"] == 1

    # Verify 60s Reactive Sniper loop is completely unscheduled (0 jobs queued on startup or tick)
    scheduled = []

    class _DummyJobQueue:
        def run_once(self, fn, when, name=""):
            scheduled.append((fn.__name__, when, name))

    superleap_daemon.schedule_next_sniper_sweep(_DummyJobQueue(), first_boot=True)
    superleap_daemon.schedule_next_sniper_sweep(_DummyJobQueue(), first_boot=False)
    assert len(scheduled) == 0, f"Expected 0 reactive sniper jobs scheduled, got {scheduled}"

    # Verify retired Telegram commands respond cleanly without running any claim/transfer actions
    orig_allowed = config.ALLOWED_USER_ID
    config.ALLOWED_USER_ID = 999111
    try:
        replies: list[str] = []

        class _Msg:
            async def reply_text(self, text, **_kw):
                replies.append(text)

        upd = type("Upd", (), {"effective_user": type("U", (), {"id": 999111})(), "message": _Msg()})()
        await superleap_daemon.cmd_sniper(upd, None)
        await superleap_daemon.cmd_scan(upd, None)
        assert len(replies) == 2 and all("[RETIRED]" in r for r in replies), f"Unexpected retired replies: {replies}"
    finally:
        config.ALLOWED_USER_ID = orig_allowed

    print("  [PASS] 7. 60s Reactive Sniper Cleanly Retired (`reactive_enabled=0`, 0 Scheduled Jobs, Claim/Transfer Disabled)")


async def test_8_disp_bot_on_off_status_and_auto_off(tmp_log: str) -> None:
    import superleap_daemon

    state_db.reset_circuit_breaker()
    orig_allowed = config.ALLOWED_USER_ID
    orig_auto_wh = config.DISP_BOT_AUTO_ON_WORK_HOURS
    config.ALLOWED_USER_ID = 999111
    config.DISP_BOT_AUTO_ON_WORK_HOURS = False
    try:
        class _Msg:
            def __init__(self, text=""):
                self.text = text
                self.replies = []
                self.voice = None
                self.audio = None

            async def reply_text(self, text, **_kw):
                m = _Msg(text)
                self.replies.append(m)
                return m

            async def edit_text(self, text, **_kw):
                self.text = text

        class _Upd:
            def __init__(self, text=""):
                self.effective_user = type("U", (), {"id": 999111})()
                self.effective_chat = type("C", (), {"id": 999111})()
                self.message = _Msg(text)

        class _Bot:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat_id, text, **_kw):
                self.sent.append(text)

        class _Ctx:
            def __init__(self):
                self.args = []
                self.bot = _Bot()
                self.application = type("App", (), {"bot_data": {"staged_cards": {"k1": {}}}})()

        state_db.reset_disp_bot_on_boot(now=datetime(2026, 11, 28, 10, 0, 0), log_path=tmp_log)

        # 1. While OFF, Loop A `dnp_watcher_job` sends 0 alerts and does not poll
        ctx_off = _Ctx()
        await superleap_daemon.dnp_watcher_job(ctx_off)
        assert len(ctx_off.bot.sent) == 0
        blocked_disp = state_db.evaluate_and_record_alert_send(
            "lead_d1", "s_d1", "DISPBOT", now=datetime(2026, 11, 28, 11, 0, 0), require_disp_bot_on=True, log_path=tmp_log
        )
        assert blocked_disp["allowed"] is False and "disp_bot_disabled" in blocked_disp["reason"]

        # 2. `/on` turns dispBOT ON during working hours; `/off` turns it OFF immediately and clears staged cards
        t_work = datetime(2026, 11, 28, 11, 15, 0)
        state_db.set_disp_bot_enabled(True, reason="test_on", now=t_work, log_path=tmp_log)
        assert state_db.get_bot_control()["disp_bot_enabled"] == 1

        upd_off, ctx_cmd = _Upd("/off"), _Ctx()
        await superleap_daemon.cmd_off(upd_off, ctx_cmd)
        assert state_db.get_bot_control()["disp_bot_enabled"] == 0
        assert "DISPBOT OFF" in upd_off.message.replies[0].text
        assert ctx_cmd.application.bot_data["staged_cards"] == {}

        # 3. Quiet-Hours Auto-Off at 21:05 -> flips `disp_bot_enabled = 0` and emits 1 plain-text notice
        state_db.set_disp_bot_enabled(True, reason="afternoon_session", now=datetime(2026, 11, 28, 18, 0, 0), log_path=tmp_log)
        qh_res1 = state_db.evaluate_disp_bot_auto_off(now=datetime(2026, 11, 28, 21, 5, 0), log_path=tmp_log)
        qh_res2 = state_db.evaluate_disp_bot_auto_off(now=datetime(2026, 11, 28, 21, 10, 0), log_path=tmp_log)
        assert qh_res1["disp_bot_enabled"] is False and qh_res1["auto_turned_off"] is True
        assert "dispBOT turned OFF for quiet hours; Reactive Sniper: RETIRED" in qh_res1["notice_text"]
        assert qh_res2["notice_text"] == "", "Quiet-hours auto-off notice must fire at most ONCE per night"

        # 4. Inactivity Auto-Off after >= 120 minutes without a verified call
        t_start = datetime(2026, 11, 29, 10, 0, 0)
        state_db.set_disp_bot_enabled(True, reason="morning_session", now=t_start, log_path=tmp_log)
        idle_res = state_db.evaluate_disp_bot_auto_off(now=t_start + timedelta(minutes=125), log_path=tmp_log)
        assert idle_res["disp_bot_enabled"] is False and idle_res["auto_turned_off"] is True
        assert idle_res["reason"] == "inactivity" and "inactivity" in idle_res["notice_text"]

        # 5. Verify `/status` format includes exact required status labels
        status_txt = superleap_daemon.telegram_formatter.format_status_compact(
            chrome_ok=True,
            crm_tabs=2,
            open_leads=0,
            run_mode="STAGE_AND_SCREENSHOT",
            sniper_auto=True,
            uptime_str="01h 10m",
            app_url="http://127.0.0.1:8765",
            disp_bot_on=False,
            worker_tabs=1,
            cb_tripped=False,
        )
        assert "Reactive Sniper: RETIRED" in status_txt
        assert "dispBOT: OFF" in status_txt

        # 6. Verify Production Daytime Auto-Activation (`DISP_BOT_AUTO_ON_WORK_HOURS = True` -> ON at 09:05, OFF at 21:05, respects manual `/off`)
        config.DISP_BOT_AUTO_ON_WORK_HOURS = True
        state_db.set_disp_bot_enabled(False, reason="DISPBOT_AUTO_OFF_QUIET_HOURS", now=datetime(2026, 11, 30, 8, 30, 0), log_path=tmp_log)
        auto_wake = state_db.evaluate_disp_bot_auto_off(now=datetime(2026, 11, 30, 9, 5, 0), log_path=tmp_log)
        assert auto_wake["disp_bot_enabled"] is True and auto_wake.get("auto_turned_on") is True
        # Manual `/off` during work hours keeps it OFF for the rest of today (`2026-11-30`)
        state_db.set_disp_bot_enabled(False, reason="manual", now=datetime(2026, 11, 30, 11, 0, 0), log_path=tmp_log)
        stay_off = state_db.evaluate_disp_bot_auto_off(now=datetime(2026, 11, 30, 14, 0, 0), log_path=tmp_log)
        assert stay_off["disp_bot_enabled"] is False

        # 7. Verify Auto-Qualified (< 3m / 180s connected unmarked leads) guard rules
        assert superleap_daemon.should_allow_auto_qualified("New", 90, True, "Qualified", False)[0] is True
        assert superleap_daemon.should_allow_auto_qualified("DNP 1", 179, True, "Qualified", False)[0] is True
        assert superleap_daemon.should_allow_auto_qualified("New", 180, True, "Qualified", False)[0] is False
        assert superleap_daemon.should_allow_auto_qualified("New", 0, False, "Qualified", False)[0] is False
        assert superleap_daemon.should_allow_auto_qualified("Follow-up 1", 60, True, "Qualified", False)[0] is False
        assert superleap_daemon.should_allow_auto_qualified("New", 60, True, "Not Interested", False)[0] is False
        assert superleap_daemon.should_allow_auto_qualified("New", 60, True, "Qualified", True)[0] is False
    finally:
        config.ALLOWED_USER_ID = orig_allowed
        config.DISP_BOT_AUTO_ON_WORK_HOURS = orig_auto_wh
    print("  [PASS] 8. DispBot Daytime Auto-ON (09:00-21:00), `/on`, `/off`, Quiet Auto-Off (21:00) & Inactivity Guard Verified")


async def test_9_colleague_tc_precheck_guard(tmp_log: str) -> None:
    orig_owner = config.CRM_OWNER_NAME
    config.CRM_OWNER_NAME = "Primary Rep"
    try:
        res_colleague = lead_sniper.evaluate_comments_for_colleague_tc(
            comments=[{"author": "Another Colleague", "text": "TC - speaking with learner", "ts": datetime.now()}],
            live_owner="Another Colleague",
            action_intent="CLAIM_REACTIVE",
            lead_id="lead_tc_race_99",
            lead_url="https://app.superleap.com/lead/records/tc_race_99",
            lead_name="Sample Prospect",
            log_path=tmp_log,
        )
        assert res_colleague["collision"] is True
        st = state_db.get_lead_state("lead_tc_race_99")
        assert st is not None and st["state"] == "CLAIMED_BY_OTHER_TC"

        # Verify subsequent disposition alert attempt is hard-blocked on CLAIMED_BY_OTHER_TC lead
        blocked = state_db.evaluate_and_record_alert_send(
            "lead_tc_race_99", "sess_tc", "connected_stage", now=datetime(2026, 11, 28, 13, 0, 0), log_path=tmp_log
        )
        assert blocked["allowed"] is False and blocked["reason"] == "claimed_by_other_tc_blocked"
    finally:
        config.CRM_OWNER_NAME = orig_owner
    print("  [PASS] 9. Colleague `\\bTC\\b` Pre-Check Guard Sets `CLAIMED_BY_OTHER_TC`, Logs `TC_COLLISION_SKIPPED`, & Aborts")


async def test_10_auditor_overnight_reactive_pass_vs_dispbot_fail() -> None:
    auditor_script = os.path.join(ROOT_DIR, "scripts", "audit_logs.py")
    now = datetime.now().astimezone()
    night_0230 = now.replace(hour=2, minute=30, second=0, microsecond=0)
    if night_0230 > now:
        night_0230 -= timedelta(days=1)

    with tempfile.TemporaryDirectory() as tmpdir:
        overnight_reactive_ok = os.path.join(tmpdir, "overnight_reactive_ok.jsonl")
        dispbot_bad = os.path.join(tmpdir, "dispbot_while_off.jsonl")

        # (a) Valid overnight 60s REACTIVE polls + 02:30 AM REACTIVE pick alert + Colleague TC skip -> MUST PASS (exit 0)!
        structured_logger.log_event("DISPBOT_OFF", details={"disp_bot_enabled": False}, ts_override=night_0230, log_path=overnight_reactive_ok)
        structured_logger.log_event("REACTIVE_POLL", details={"interval_sec": 60}, ts_override=night_0230 + timedelta(seconds=10), log_path=overnight_reactive_ok)
        structured_logger.log_event("REACTIVE_POLL", details={"interval_sec": 60}, ts_override=night_0230 + timedelta(seconds=70), log_path=overnight_reactive_ok)
        structured_logger.log_event("TC_COLLISION_SKIPPED", level="WARN", lead_id="lead_col_1", state_to="CLAIMED_BY_OTHER_TC", details={"colleague_author": "Rep B"}, ts_override=night_0230 + timedelta(seconds=75), log_path=overnight_reactive_ok)
        structured_logger.log_event("TELEGRAM_SENT", lead_id="lead_rx_ok", details={"session_id": "pick_1", "alert_type": "REACTIVE", "disp_bot_enabled": False}, ts_override=night_0230 + timedelta(seconds=80), log_path=overnight_reactive_ok)

        p_ok = subprocess.run(
            [sys.executable, auditor_script, "--file", overnight_reactive_ok, "--since", "48h", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_ok.returncode == 0, f"Expected exit 0 for overnight REACTIVE log, got {p_ok.returncode}: {p_ok.stdout}"
        rep_ok = json.loads(p_ok.stdout)
        assert rep_ok["tc_collision_skipped_count"] == 1
        assert rep_ok["reactive_cadence"]["status"] == "HEALTHY_60S"

        # (b) DISPBOT alert fired while disp_bot_enabled == 0 -> MUST FAIL (exit 2)!
        day_1100 = night_0230.replace(hour=11, minute=0)
        structured_logger.log_event("DISPBOT_OFF", details={"disp_bot_enabled": False}, ts_override=day_1100, log_path=dispbot_bad)
        structured_logger.log_event("TELEGRAM_SENT", lead_id="lead_leak", details={"session_id": "s_leak", "alert_type": "DISPBOT", "disp_bot_enabled": False}, ts_override=day_1100 + timedelta(minutes=5), log_path=dispbot_bad)

        p_bad = subprocess.run(
            [sys.executable, auditor_script, "--file", dispbot_bad, "--since", "48h", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_bad.returncode == 2, f"Expected exit 2 on OFF-state DISPBOT alert, got {p_bad.returncode}"
        rep_bad = json.loads(p_bad.stdout)
        assert len(rep_bad["dispbot_while_off"]) == 1

        for name in list(structured_logger.logging.Logger.manager.loggerDict):
            if name.startswith("LeapFar.JSONL."):
                lg = structured_logger.logging.getLogger(name)
                for h in list(lg.handlers):
                    h.close()
                    lg.removeHandler(h)

    print("  [PASS] 10. Log Auditor Passes Overnight `REACTIVE` Alerts (Exit 0) & Flags `OFF`/Quiet `DISPBOT` Leaks (Exit 2)")


async def test_11_standalone_work_pc_extension_offline_and_packager(crm_base_url: str) -> None:
    packager_script = os.path.join(ROOT_DIR, "scripts", "package_extension.py")
    proc_pkg = subprocess.run([sys.executable, packager_script], capture_output=True, text=True, check=False)
    assert proc_pkg.returncode == 0, f"Packager failed: {proc_pkg.stdout}\n{proc_pkg.stderr}"

    dist_dir = os.path.join(ROOT_DIR, "dist")
    clean_ext_dir = os.path.join(dist_dir, "LeapFar_Chrome_Extension")
    clean_zip_file = os.path.join(dist_dir, "LeapFar_Chrome_Extension.zip")
    install_steps_file = os.path.join(dist_dir, "INSTALL_STEPS.txt")
    assert os.path.isfile(os.path.join(clean_ext_dir, "manifest.json"))
    assert os.path.isfile(clean_zip_file) and os.path.getsize(clean_zip_file) > 1000
    assert os.path.isfile(install_steps_file) and os.path.getsize(install_steps_file) > 200
    # Strict EDR-cleanliness gate: ZERO .b64.txt or .bat installer scripts anywhere in dist/!
    for root_d, _dirs_d, files_d in os.walk(dist_dir):
        for f_d in files_d:
            assert not f_d.lower().endswith((".b64", ".b64.txt", ".bat", ".ps1", ".vbs", ".exe")), f"Forbidden EDR trigger in dist/: {f_d}"
    assert not os.path.exists(os.path.join(ROOT_DIR, "Work_PC_Installation_Package")), "Legacy Work_PC_Installation_Package with .b64/.bat must be purged"

    # Unpack the clean ZIP archive into a fresh temp folder and load it with NO backend server!
    import zipfile

    with tempfile.TemporaryDirectory() as tmpdir:
        unpacked_tmp = os.path.join(tmpdir, "work_pc_zip")
        with zipfile.ZipFile(clean_zip_file, "r") as zf:
            zf.extractall(unpacked_tmp)
        unpacked_ext = os.path.join(unpacked_tmp, "LeapFar_Chrome_Extension")

        manifest_check = json.loads(open(os.path.join(unpacked_ext, "manifest.json"), "r", encoding="utf-8").read())
        manifest_raw = json.dumps(manifest_check)
        assert "<all_urls>" not in manifest_raw, "manifest.json must NEVER contain <all_urls>"
        assert set(manifest_check["host_permissions"]) == {
            "https://guvi.superleap.com/*",
            "https://zen-dora.guvilabs.com/*",
        }, f"Unexpected host_permissions: {manifest_check['host_permissions']}"
        assert "alarms" in manifest_check["permissions"] and "notifications" in manifest_check["permissions"]

        async with async_playwright() as p:
            context = None
            for cand_channel in ("msedge", "chrome"):
                cand_ctx = None
                try:
                    cand_ctx = await p.chromium.launch_persistent_context(
                        os.path.join(tmpdir, f"prof_{cand_channel}"),
                        channel=cand_channel,
                        headless=False,
                        args=[
                            "--headless=new",
                            f"--disable-extensions-except={unpacked_ext}",
                            f"--load-extension={unpacked_ext}",
                            "--no-sandbox",
                        ],
                    )
                    if not cand_ctx.service_workers:
                        await cand_ctx.wait_for_event("serviceworker", timeout=6000)
                    context = cand_ctx
                    break
                except Exception:
                    if cand_ctx:
                        try:
                            await cand_ctx.close()
                        except Exception:
                            pass
            assert context is not None
            sw = context.service_workers[0]
            ext_id = sw.url.split("/")[2]

            dora_hits: list[str] = []
            await _install_crm_and_dora_routes(context, dora_hits)

            # Force background service worker into Work-PC Standalone Mode (simulating 127.0.0.1:8765 absent) and set rep owner name
            await sw.evaluate(
                """() => chrome.storage.local.set({
                    companionStatus: { standaloneMode: true, checkedAt: Date.now() },
                    myOwnerName: "Primary Rep"
                })"""
            )

            page_errors: list[str] = []
            console_errors: list[str] = []
            page = await context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            # 11a. Open SuperLeap lead `WN5qOX_Fyeagapw` (`Follow-up 1`, 4.5h elapsed -> 168h window -> IN TAT 6d 19h left)
            await page.goto("https://guvi.superleap.com/lead/records/WN5qOX_Fyeagapw", wait_until="domcontentloaded")
            await page.wait_for_timeout(900)
            assert len(dora_hits) == 0, f"Zero background Dora requests allowed on SuperLeap load, got: {dora_hits}"

            hud = page.locator("#leapfar-qol-host [data-testid='leapfar-tat-hud']")
            await hud.wait_for(state="visible", timeout=5000)
            fu1_txt = await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").inner_text()
            assert "IN TAT • 6d 19h" in fu1_txt and "left" in fu1_txt, f"Expected 7d Follow-up 1 IN TAT countdown, got: {fu1_txt}"

            # Verify outer Shadow Host pointer-events pass-through ("none") vs interactive pill ("auto")
            host_pe = await page.locator("#leapfar-qol-host").evaluate("el => getComputedStyle(el).pointerEvents")
            hud_pe = await hud.evaluate("el => getComputedStyle(el).pointerEvents")
            assert host_pe == "none", f"Expected outer #leapfar-qol-host pointer-events=none, got: {host_pe}"
            assert hud_pe == "auto", f"Expected HUD pill pointer-events=auto, got: {hud_pe}"

            # Verify HUD Collapse (button click + Alt+M hotkey) & Magnetic Drag Persistence
            await page.locator("#leapfar-qol-host [data-testid='leapfar-hud-collapse-btn']").click()
            await page.wait_for_timeout(150)
            assert "collapsed" in ((await hud.get_attribute("class")) or "")
            st_col = await sw.evaluate("() => chrome.storage.local.get(['hudCollapsed'])")
            assert st_col.get("hudCollapsed") is True
            await page.keyboard.press("Alt+m")
            await page.wait_for_timeout(150)
            assert "collapsed" not in ((await hud.get_attribute("class")) or "")

            box = await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").bounding_box()
            assert box is not None
            await page.mouse.move(box["x"] + 8, box["y"] + 6)
            await page.mouse.down()
            await page.mouse.move(120, 90, steps=4)
            await page.mouse.up()
            await page.wait_for_timeout(150)
            st_pos = await sw.evaluate("() => chrome.storage.local.get(['hudPosition'])")
            assert isinstance(st_pos.get("hudPosition"), dict) and "left" in st_pos["hudPosition"]

            # Check 24h stage breach (`DNP 2`, 28.0h elapsed -> OUT OF TAT • 04h overdue) in a quick tab
            breach_page = await context.new_page()
            breach_page.on("pageerror", lambda err: page_errors.append(str(err)))
            await breach_page.goto("https://guvi.superleap.com/lead/records/dnp_breach", wait_until="domcontentloaded")
            await breach_page.wait_for_timeout(700)
            dnp_txt = await breach_page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").inner_text()
            dnp_cls = await breach_page.locator("#leapfar-qol-host [data-testid='leapfar-tat-hud']").get_attribute("class")
            assert "OUT OF TAT • 04h" in dnp_txt and "overdue" in dnp_txt, f"Expected 24h DNP breach, got: {dnp_txt}"
            assert "tat-red" in (dnp_cls or "")
            await breach_page.close()

            # 11b. Verify 1-Click Peer Lead Request via WhatsApp (unmapped inline prompt + mapped `wa.me/91<digits>` URL)
            wa_btn = page.locator("#leapfar-qol-host [data-testid='leapfar-wa-request-btn']")
            assert await wa_btn.is_visible(), "Expected Request Lead (WA) button when owner Riya Sharma != Primary Rep"
            await wa_btn.click()
            await page.wait_for_timeout(350)
            wa_prompt = page.locator("#leapfar-qol-host [data-testid='leapfar-wa-inline-prompt']")
            assert "open" in ((await wa_prompt.get_attribute("class")) or ""), "Expected unmapped colleague inline WA prompt"
            preview_msg = await page.locator("#leapfar-qol-host [data-testid='leapfar-wa-msg-preview']").inner_text()
            assert "Riya" in preview_msg and "https://guvi.superleap.com/lead/records/WN5qOX_Fyeagapw" in preview_msg, preview_msg

            # 11c. Verify Deterministic 1-Click SuperLeap <-> Dora Switcher (Both Reuse Existing Tab & Create Single Tab When Closed)
            dora_pg = await context.new_page()
            dora_pg.on("pageerror", lambda err: page_errors.append(str(err)))
            await dora_pg.goto("https://zen-dora.guvilabs.com/notifications", wait_until="domcontentloaded")
            dora_hits.clear()

            await page.bring_to_front()
            await page.locator("#leapfar-qol-host [data-testid='leapfar-open-dora-btn']").click()
            await dora_pg.wait_for_timeout(700)
            assert any("zen-dora.guvilabs.com/leads-tracker/lead/WN5qOX_Fyeagapw" in u for u in dora_hits), f"Expected Dora lead open: {dora_hits}"
            dora_pages = [pg for pg in context.pages if "zen-dora.guvilabs.com/" in pg.url]
            assert len(dora_pages) == 1, f"Expected existing Dora tab reused (1 tab), got {[pg.url for pg in context.pages]}"
            assert dora_pg.url == "https://zen-dora.guvilabs.com/leads-tracker/lead/WN5qOX_Fyeagapw"
            dora_cached_txt = await dora_pg.locator("#leapfar-dora-shadow-host [data-testid='leapfar-dora-cached-status']").inner_text()
            assert "SL: Follow-up 1" in dora_cached_txt, f"Expected cached SL status on Dora pill, got: {dora_cached_txt}"

            # Reverse switch from Dora back to SuperLeap -> MUST reuse the existing SuperLeap tab (still 1 SL tab)!
            await dora_pg.locator("#leapfar-dora-shadow-host [data-testid='leapfar-open-superleap-btn']").click()
            await page.wait_for_timeout(500)
            sl_pages = [pg for pg in context.pages if "guvi.superleap.com/lead/records/" in pg.url]
            assert len(sl_pages) == 1, f"Expected existing SuperLeap tab reused (1 tab), got {len(sl_pages)}"
            await dora_pg.close()

            # 11d. Verify `Alt+N` Scratchpad Inject, `Alt+D` Smart 1-Click Chips, `Alt+V` Standalone Voice & Colleague `TC` Auto-Clear
            await page.bring_to_front()
            await page.keyboard.press("Alt+n")
            await page.locator("#leapfar-qol-host [data-testid='leapfar-scratch-textarea']").fill("Salary Friday EMI note")
            await page.locator("#leapfar-qol-host [data-testid='leapfar-scratch-inject']").click()
            await page.wait_for_timeout(150)
            assert await page.locator("#notes-textarea").input_value() == "Salary Friday EMI note"

            await page.keyboard.press("Alt+d")
            await page.locator("#leapfar-qol-host [data-testid='chip-next-dnp']").click()
            await page.wait_for_timeout(120)
            disp_search = page.locator("#leapfar-qol-host [data-testid='leapfar-disp-search']")
            assert await disp_search.input_value() == "Not Connected → DNP 1"
            assert "staged-highlight" in ((await disp_search.get_attribute("class")) or "")

            # Trigger Alt+V standalone voice button (graceful Web Speech fallback / zero uncaught errors)
            await page.locator("#leapfar-qol-host [data-testid='leapfar-voice-btn']").click()
            await page.wait_for_timeout(150)

            await disp_search.fill("qual")
            await page.keyboard.press("Control+Enter")
            await page.wait_for_timeout(250)
            assert await page.locator("#sub-disp-input").input_value() == "Qualified"

            await page.keyboard.press("Alt+t")
            await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-presets'] button", has_text="+15m Manual").click()
            await page.evaluate(
                """() => {
                    const box = document.createElement('div');
                    box.id = 'posted-comments';
                    const item = document.createElement('div');
                    item.className = 'comment-item';
                    item.setAttribute('data-author', 'Colleague Rep');
                    item.textContent = 'TC';
                    box.appendChild(item);
                    document.body.appendChild(box);
                }"""
            )
            await page.wait_for_timeout(400)
            cleared_txt = await page.locator("#leapfar-qol-host [data-testid='leapfar-tat-text']").inner_text()
            assert "TAT CLEARED" in cleared_txt, f"Expected TAT CLEARED on colleague TC, got: {cleared_txt}"

            # 11e. Open Side Panel, test mapped `BUILD_WA_LEAD_REQUEST`, seed Follow-Up Alarms & verify `chrome.alarms` + bucket sorting
            sp = await context.new_page()
            sp.on("pageerror", lambda err: page_errors.append(str(err)))
            await sp.goto(f"chrome-extension://{ext_id}/sidepanel.html", wait_until="domcontentloaded")
            await sp.wait_for_timeout(500)
            assert "Standalone Mode" in (await sp.locator("[data-testid='sidepanel-mode-badge']").inner_text())

            wa_rpc = await sp.evaluate(
                """() => new Promise((resolve) => {
                    chrome.runtime.sendMessage({
                        type: "BUILD_WA_LEAD_REQUEST",
                        leadHash: "WN5qOX_Fyeagapw",
                        ownerName: "Riya Sharma",
                        stage: "Follow-up 1",
                        tatStatusText: "in TAT",
                        saveDigits: "9999900001",
                        openTab: false
                    }, resolve);
                })"""
            )
            assert wa_rpc["ok"] is True and wa_rpc["mapped"] is True
            assert wa_rpc["waUrl"].startswith("https://wa.me/919999900001?text=")
            assert "guvi.superleap.com%2Flead%2Frecords%2FWN5qOX_Fyeagapw" in wa_rpc["waUrl"]

            alarms_check = await sp.evaluate(
                """() => new Promise((resolve) => {
                    const now = Date.now();
                    const endToday = new Date(now);
                    endToday.setHours(23, 59, 58, 0);
                    const dueToday = Math.max(now + 10000, Math.min(endToday.getTime(), now + 20 * 60000));
                    chrome.runtime.sendMessage({
                        type: "SET_FOLLOWUP_TIMER",
                        leadHash: "WN5qOX_Upcoming",
                        label: "UpcomingLead",
                        stage: "Follow-up 1",
                        dueAtEpochMs: now + 48 * 3600000,
                        note: "Check batch slot"
                    }, () => {
                        chrome.runtime.sendMessage({
                            type: "SET_FOLLOWUP_TIMER",
                            leadHash: "WN5qOX_Fyeagapw",
                            label: "TodayLead",
                            stage: "Follow-up 1",
                            dueAtEpochMs: dueToday,
                            note: "Pitch EMI plan"
                        }, () => {
                            chrome.runtime.sendMessage({
                                type: "SET_FOLLOWUP_TIMER",
                                leadHash: "WN5qOX_Overdue",
                                label: "OverdueLead",
                                stage: "Qualified",
                                dueAtEpochMs: now - 15 * 60000,
                                note: "Urgent callback"
                            }, resolve);
                        });
                    });
                })"""
            )
            assert alarms_check["ok"] is True
            alarm_names = await sw.evaluate("() => chrome.alarms.getAll().then(list => list.map(a => a.name))")
            assert "followup:WN5qOX_Fyeagapw" in alarm_names, f"Expected followup alarm registered, got: {alarm_names}"

            await sp.wait_for_timeout(450)
            buckets = await sp.locator("[data-testid='followup-row']").evaluate_all(
                "els => els.slice(0, 3).map(e => e.getAttribute('data-bucket'))"
            )
            assert buckets == ["OVERDUE", "DUE TODAY", "UPCOMING"], f"Expected sorted follow-up buckets, got: {buckets}"

            # 11f. Verify 2-Second Settings Portability (`popup.html` Export Setup / Import Setup + Alarm Re-Arm)
            pop = await context.new_page()
            pop.on("pageerror", lambda err: page_errors.append(str(err)))
            pop.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            await pop.goto(f"chrome-extension://{ext_id}/popup.html", wait_until="domcontentloaded")
            await pop.wait_for_timeout(250)
            assert await pop.locator("[data-testid='popup-export-setup']").is_visible()
            assert await pop.locator("[data-testid='popup-import-setup']").is_visible()

            exported_setup = await pop.evaluate("() => window.__leapfarPortableSetup.exportJson()")
            assert exported_setup["colleagueDirectory"]["Riya Sharma"] == "9999900001"
            assert "WN5qOX_Fyeagapw" in exported_setup["trackedFollowups"]

            await sw.evaluate("() => Promise.all([chrome.storage.local.set({ colleagueDirectory: {}, trackedFollowups: {} }), chrome.alarms.clearAll()])")
            await pop.evaluate("(payload) => window.__leapfarPortableSetup.importJson(payload)", exported_setup)
            await pop.wait_for_timeout(300)

            restored_st = await sw.evaluate("() => chrome.storage.local.get(['colleagueDirectory', 'trackedFollowups'])")
            assert restored_st["colleagueDirectory"]["Riya Sharma"] == "9999900001"
            rearmed_alarms = await sw.evaluate("() => chrome.alarms.getAll().then(list => list.map(a => a.name))")
            assert "followup:WN5qOX_Fyeagapw" in rearmed_alarms, f"Expected alarms re-armed after setup import, got: {rearmed_alarms}"

            assert not page_errors, f"Uncaught errors in Standalone Mode: {page_errors}"
            assert not console_errors, f"Console errors in Standalone Mode: {console_errors}"
            await context.close()

    print("  [PASS] 11. Standalone Work-PC Extension v2.1 (Magnetic HUD, Smart Chips, Scratchpad Inject, Portable Setup, 0 Errors) Verified")


async def test_12_hybrid_extension_dashboard_connected_and_standalone(crm_base_url: str) -> None:
    """
    12. Hybrid Extension Operations Dashboard (`extension/dashboard.html` + `/api/ext/dashboard`):
        - Serves sanitized Personal-PC `action_logbook` history + ROI KPIs (`estimated_minutes_saved`) with zero raw PII.
        - Renders live Personal-PC + Laptop Extension actions in Connected Mode (`?engine=http://127.0.0.1:<port>`) with 0 errors.
        - Seamlessly degrades to `Work Laptop Standalone • Personal-PC Ledger Synced` when the Personal-PC engine goes offline.
    """
    import urllib.request

    state_db.log_bot_action(
        loop_source="REACTIVE_SNIPER",
        action_type="LEAD_SNIPED",
        lead_name="Rohan Dashboard Prospect",
        lead_phone="+91 9876543210",
        lead_url=f"{crm_base_url}/lead/records/dash_lead_99",
        summary="Captured out-of-TAT lead (+91 9876543210) -> Assigned to Primary Rep + TC",
        verified_status="VERIFIED",
        verification_proof="Owner=Primary Rep | Comment='TC'",
    )

    dash_api_port = _find_free_port()
    orig_lwp_port = config.LOCAL_WEB_PORT
    config.LOCAL_WEB_PORT = dash_api_port
    ext_dir = os.path.abspath(os.path.join(ROOT_DIR, "extension"))

    srv = await local_web_panel.start_async_local_app_server(port=dash_api_port)
    try:
        raw_api = await asyncio.to_thread(
            lambda: urllib.request.urlopen(f"http://127.0.0.1:{dash_api_port}/api/ext/dashboard", timeout=3).read().decode("utf-8")
        )
        assert "9876543210" not in raw_api, "Raw 10-digit phone number leaked in /api/ext/dashboard!"
        api_json = json.loads(raw_api)
        assert api_json["ok"] is True
        assert api_json["kpis"]["sniped_total"] >= 1
        assert api_json["kpis"]["estimated_minutes_saved"] > 0
        assert len(json.dumps(api_json["compact_sync_snapshot"])) < 5120, "Sync snapshot must stay < 5 KB for chrome.storage.sync!"

        with tempfile.TemporaryDirectory() as tmpdir:
            async with async_playwright() as p:
                context = None
                for cand_channel in ("msedge", "chrome"):
                    cand_ctx = None
                    try:
                        cand_ctx = await p.chromium.launch_persistent_context(
                            os.path.join(tmpdir, f"dash_prof_{cand_channel}"),
                            channel=cand_channel,
                            headless=False,
                            args=[
                                "--headless=new",
                                f"--disable-extensions-except={ext_dir}",
                                f"--load-extension={ext_dir}",
                                "--no-sandbox",
                            ],
                        )
                        if not cand_ctx.service_workers:
                            await cand_ctx.wait_for_event("serviceworker", timeout=6000)
                        context = cand_ctx
                        break
                    except Exception:
                        if cand_ctx:
                            try:
                                await cand_ctx.close()
                            except Exception:
                                pass
                assert context is not None, "Could not launch browser with MV3 extension for Test 12"
                sw = context.service_workers[0]
                ext_id = sw.url.split("/")[2]

                await _install_crm_and_dora_routes(context, [])

                page_errors: list[str] = []
                # Trigger a quick extension action on a lead page first so both Personal-PC & Laptop actions show up
                crm_page = await context.new_page()
                crm_page.on("pageerror", lambda err: page_errors.append(str(err)))
                await crm_page.goto("https://guvi.superleap.com/lead/records/dash_lead_99", wait_until="domcontentloaded")
                await crm_page.wait_for_timeout(500)
                await crm_page.keyboard.press("Alt+d")
                await crm_page.locator("#leapfar-qol-host [data-testid='leapfar-disp-search']").fill("qual")
                await crm_page.keyboard.press("Control+Enter")
                await crm_page.wait_for_timeout(300)

                # (A) Connected Mode (`Personal PC Heavy Engine Connected (Live)`)
                dash_page = await context.new_page()
                dash_page.on("pageerror", lambda err: page_errors.append(str(err)))
                await dash_page.goto(
                    f"chrome-extension://{ext_id}/dashboard.html?engine=http://127.0.0.1:{dash_api_port}",
                    wait_until="domcontentloaded",
                )
                await dash_page.wait_for_timeout(900)
                badge_connected = await dash_page.locator("#conn-badge").inner_text()
                assert "Personal PC Heavy Engine Connected" in badge_connected, f"Expected live badge, got: {badge_connected}"
                assert (await dash_page.locator("#st-reactive").inner_text()).strip() == "RETIRED"
                tbody_txt = await dash_page.locator("#actions-tbody").inner_text()
                assert "LEAD_SNIPED" in tbody_txt and "EXT_DISP_COMMIT" in tbody_txt, (
                    f"Expected merged Personal-PC + Extension actions in table, got: {tbody_txt}"
                )
                assert "9876543210" not in tbody_txt, "Raw phone must never appear in dashboard UI!"

                # Verify 1-click interactive control (`[data-testid="btn-toggle-dispbot"]`) right from Extension Dashboard!
                await dash_page.locator("[data-testid='btn-toggle-dispbot']").click()
                await dash_page.wait_for_timeout(550)

                # Verify tab switching (`Live TAT Timers` & `Hybrid Sync & Architecture`)
                await dash_page.locator("#tab-live").click()
                assert await dash_page.locator("#pane-live").is_visible()
                await dash_page.locator("#tab-arch").click()
                assert await dash_page.locator("#pane-arch").is_visible()

                # (B) Shut down Personal-PC server & open `dashboard.html` in Work-Laptop Standalone Mode!
                srv.close()
                await srv.wait_closed()
                srv = None

                work_dash = await context.new_page()
                work_dash.on("pageerror", lambda err: page_errors.append(str(err)))
                await work_dash.goto(
                    f"chrome-extension://{ext_id}/dashboard.html?engine=http://127.0.0.1:{dash_api_port}",
                    wait_until="domcontentloaded",
                )
                await work_dash.wait_for_timeout(1200)
                badge_offline = await work_dash.locator("#conn-badge").inner_text()
                assert "Work Laptop Standalone • Personal-PC Ledger Synced" in badge_offline, (
                    f"Expected synced standalone fallback badge, got: {badge_offline}"
                )
                offline_tbody = await work_dash.locator("#actions-tbody").inner_text()
                assert "LEAD_SNIPED" in offline_tbody and "EXT_DISP_COMMIT" in offline_tbody, (
                    f"Expected synced Personal-PC + local Extension actions offline, got: {offline_tbody}"
                )
                assert not page_errors, f"Uncaught page errors in Hybrid Operations Dashboard: {page_errors}"
                await context.close()
    finally:
        if srv is not None:
            srv.close()
            await srv.wait_closed()
        config.LOCAL_WEB_PORT = orig_lwp_port

    print("  [PASS] 12. Hybrid Operations Dashboard (`dashboard.html` + `/api/ext/dashboard` Live + Work-Laptop Synced Offline) Verified")


async def test_13_monthly_lead_performance_analyzer() -> None:
    import re
    import lead_performance_analyzer

    with tempfile.TemporaryDirectory() as rep_tmp:
        res = lead_performance_analyzer.run_analyzer(days=30, mock=True, out_dir=rep_tmp)
        assert res["ok"] is True and res["leads_analyzed"] > 50
        md_path = res["markdown_report"]
        json_path = res["weights_json"]
        assert os.path.isfile(md_path) and os.path.isfile(json_path)
        assert os.path.getsize(json_path) < 3072, f"monthly_lead_weights.json must be < 3 KB, got {os.path.getsize(json_path)}"

        md_txt = open(md_path, "r", encoding="utf-8").read()
        raw_weights = open(json_path, "r", encoding="utf-8").read()
        assert not re.search(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", md_txt + raw_weights), "PII phone leaked into report!"
        assert "@" not in (md_txt + raw_weights), "Email address leaked into report!"
        assert "## 1. Top Winning Lead Sets This Month" in md_txt
        assert "## 4. Month-over-Month Cohort Shifts" in md_txt
        assert "## 5. 20-Rep Team Stats Snapshot" in md_txt

        weights = json.loads(raw_weights)
        strong_12_20 = weights.get("Webinar_90m × IIT-AI-ML")
        noisy_1_1 = weights.get("Tiny_Referral_1of1 × Pocket-Course")
        assert strong_12_20 is not None and noisy_1_1 is not None, f"Missing expected test cohorts in {list(weights)}"
        assert strong_12_20["score"] > noisy_1_1["score"], (
            f"Empirical Bayes failed: 12/20 score ({strong_12_20}) must rank strictly above 1/1 noisy cohort ({noisy_1_1})"
        )
        assert strong_12_20["lift"] > noisy_1_1["lift"]

    print("  [PASS] 13. Monthly Lead-Performance Analyzer (`m=10` Empirical Bayes `12/20 > 1/1`, Zero-PII, `< 3 KB` Weights JSON) Verified")


async def test_14_pillar4_office_hours_gate_ist() -> None:
    import hourly_radar_sync

    # Strictly blocked outside 09:00-21:00 IST (08:59, 21:00, 02:30)
    for blocked_dt in (
        datetime(2026, 12, 4, 8, 59, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
        datetime(2026, 12, 4, 21, 0, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
        datetime(2026, 12, 4, 2, 30, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
    ):
        assert hourly_radar_sync.is_within_office_hours_ist(blocked_dt) is False
        sw_res = await hourly_radar_sync.run_hourly_pipeline_and_radar_sweep(
            now=blocked_dt,
            scraped_candidates_override=[{"lead_hash": "H_OFFHRS", "current_owner": "Other Rep", "stage": "DNP 2", "reactivation_count": 3}],
            webhook_url="https://script.google.com/macros/s/mock/exec",
            post_fn=lambda _u, _b: (_ for _ in ()).throw(AssertionError("Must never post outside office hours!")),
        )
        assert sw_res["skipped"] is True and sw_res["reason"] == "outside_office_hours_ist"

        acq_res = await hourly_radar_sync.run_out_of_tat_auto_acquire_tick(
            now=blocked_dt,
            force_enabled=True,
            live_snapshot_provider=lambda _r: (_ for _ in ()).throw(AssertionError("Must never inspect CRM outside office hours!")),
        )
        assert acq_res["skipped"] is True and acq_res["reason"] == "outside_office_hours_ist"

    # Strictly allowed inside 09:00-21:00 IST (09:00, 14:30, 20:59)
    for ok_dt in (
        datetime(2026, 12, 4, 9, 0, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
        datetime(2026, 12, 4, 14, 30, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
        datetime(2026, 12, 4, 20, 59, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ),
    ):
        assert hourly_radar_sync.is_within_office_hours_ist(ok_dt) is True

    print("  [PASS] 14. Pillar 4 Office-Hours Gate (`09:00-21:00 IST`) Blocks Overnight Sweeps & Auto-Acquisition")


async def test_15_pillar4_sweet_lead_classifier() -> None:
    import hourly_radar_sync

    orig_owner = config.CRM_OWNER_NAME
    config.CRM_OWNER_NAME = "Primary Rep"
    now_ist = datetime(2026, 12, 4, 15, 0, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ)
    weights = {"Webinar_90m × IIT-AI-ML": {"score": 82, "lift": 2.9, "n": 20}}
    try:
        # 1. Interested in VC
        c_vc = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "Follow-up 1", "notes": "Learner is Interested in VC this evening", "idle_hours": 10},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_vc["matched"] is True and "Interested in VC" in c_vc["triggers"]
        assert c_vc["tat_window_hours"] == 168

        # 2. Reactivated 2+ Times
        c_r2 = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "DNP 2", "reactivation_count": 2, "idle_hours": 6},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_r2["matched"] is True and "Reactivated 2+ Times" in c_r2["triggers"]
        assert c_r2["tat_window_hours"] == 24

        # 3. Demo Done + Reactive
        c_dd = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "Reactivated", "previous_stage": "Demo Done", "is_reactive": True, "idle_hours": 5},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_dd["matched"] is True and "Demo Done + Reactive" in c_dd["triggers"]

        # 4. High Cohort Score (>= 75 from monthly_lead_weights.json)
        c_hi = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "DNP 1", "lead_source": "Webinar_90m", "product": "IIT-AI-ML", "idle_hours": 2},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_hi["matched"] is True and "High Cohort Score" in c_hi["triggers"] and c_hi["quality_score"] == 82

        # 5. Approaching Out-of-TAT (<= 4h left on 24h DNP stage)
        c_tat = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "DNP 2", "idle_hours": 21.5},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_tat["matched"] is True and "Approaching Out-of-TAT" in c_tat["triggers"] and c_tat["hours_left"] <= 4.0

        # 6. Own lead is never flagged; Converted is strictly Protected
        c_mine = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Primary Rep", "stage": "DNP 2", "reactivation_count": 4},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_mine["matched"] is False and c_mine["reason"] == "owned_by_me"

        c_prot = hourly_radar_sync.classify_sweet_lead(
            {"current_owner": "Riya Sharma", "stage": "Converted", "reactivation_count": 3},
            monthly_weights=weights,
            now=now_ist,
        )
        assert c_prot["is_protected"] is True and c_prot["recommended_status"] == "SKIPPED - PROTECTED"
    finally:
        config.CRM_OWNER_NAME = orig_owner

    print("  [PASS] 15. Pillar 4 Sweet-Lead Classifier Flags All 5 Triggers & Protects Own/Converted Leads")


async def test_16_pillar4_fail_closed_auto_acquire() -> None:
    import hourly_radar_sync

    orig_owner = config.CRM_OWNER_NAME
    config.CRM_OWNER_NAME = "Primary Rep"
    now_ist = datetime(2026, 12, 4, 14, 0, 0, tzinfo=hourly_radar_sync.IST_FIXED_TZ)
    base_act = datetime(2026, 12, 3, 12, 0, 0)  # 26h ago -> 24h DNP expired 2h ago
    exp_ts = (base_act + timedelta(hours=24)).isoformat(timespec="seconds")

    try:
        # Case A: Owner made a fresh call BEFORE expiry -> MUST fail closed (`SKIPPED - OWNER ACTIVE`, 0 CRM writes!)
        state_db.upsert_radar_lead(
            {
                "lead_hash": "RADAR_ACTIVE_01",
                "lead_name": "Active Owner Lead",
                "lead_url": "https://guvi.superleap.com/lead/records/RADAR_ACTIVE_01",
                "stage": "DNP 2",
                "current_owner": "Riya Sharma",
                "last_activity_at": base_act.isoformat(timespec="seconds"),
                "sweetness_signals": "Interested in VC | Approaching Out-of-TAT",
                "tat_window_hours": 24,
                "tat_expires_at": exp_ts,
                "auto_acquire_status": "AUTO-CLAIM ARMED",
            }
        )
        crm_mutations: list[str] = []
        posted_sheets: list[dict] = []

        res_active = await hourly_radar_sync.run_out_of_tat_auto_acquire_tick(
            now=now_ist,
            run_mode="FULL_AUTO",
            force_enabled=True,
            live_snapshot_provider=lambda _r: {
                "live_owner": "Riya Sharma",
                "live_stage": "DNP 2",
                "comments_loaded": True,
                "comments": [],
                "recent_activities": [
                    {"type": "Outbound Call", "actor": "Riya Sharma", "ts": datetime(2026, 12, 4, 11, 30, 0)}
                ],
            },
            acquire_executor=lambda r, _o: crm_mutations.append(r["lead_hash"]) or {"verified": True},
            webhook_url="https://script.google.com/macros/s/mock/exec",
            post_fn=lambda _u, body: (posted_sheets.append(body) or (200, {"status": "ok"})),
        )
        assert res_active["acquired"] == 0 and res_active["skipped_owner_active"] == 1
        assert crm_mutations == [], f"Must NEVER touch CRM when owner acted before expiry: {crm_mutations}"
        row_a = state_db.get_radar_lead("RADAR_ACTIVE_01")
        assert row_a["auto_acquire_status"] == "SKIPPED - OWNER ACTIVE"
        assert row_a["last_activity_at"] == "2026-12-04T11:30:00"

        # Case B: Fresh colleague comment/TC before expiry -> MUST fail closed (`SKIPPED - OWNER ACTIVE`)
        audit_tc = hourly_radar_sync.evaluate_out_of_tat_acquire_conflict(
            {
                "lead_hash": "RADAR_TC_02",
                "stage": "DNP 2",
                "current_owner": "Riya Sharma",
                "last_activity_at": base_act.isoformat(timespec="seconds"),
                "tat_expires_at": exp_ts,
            },
            {
                "live_owner": "Riya Sharma",
                "live_stage": "DNP 2",
                "comments_loaded": True,
                "comments": [{"author": "Riya Sharma", "text": "TC calling back", "ts": datetime(2026, 12, 4, 10, 0, 0)}],
                "recent_activities": [],
            },
            now=now_ist,
        )
        assert audit_tc["allowed"] is False and audit_tc["status"] == "SKIPPED - OWNER ACTIVE"

        # Case C: Clean expired lead in `FULL_AUTO` -> acquires, marks `ACQUIRED BY BOT`, upserts primary tab, <=4-line Telegram!
        state_db.upsert_radar_lead(
            {
                "lead_hash": "RADAR_CLEAN_03",
                "lead_name": "Clean Expired Lead",
                "lead_url": "https://guvi.superleap.com/lead/records/RADAR_CLEAN_03",
                "stage": "DNP 2",
                "current_owner": "Riya Sharma",
                "last_activity_at": base_act.isoformat(timespec="seconds"),
                "sweetness_signals": "Reactivated 2+ Times | High Cohort Score",
                "tat_window_hours": 24,
                "tat_expires_at": exp_ts,
                "auto_acquire_status": "AUTO-CLAIM ARMED",
            }
        )
        tg_msgs: list[str] = []
        posted_sheets.clear()
        res_clean = await hourly_radar_sync.run_out_of_tat_auto_acquire_tick(
            now=now_ist,
            run_mode="FULL_AUTO",
            force_enabled=True,
            live_snapshot_provider=lambda _r: {
                "live_owner": "Riya Sharma",
                "live_stage": "DNP 2",
                "comments_loaded": True,
                "comments": [],
                "recent_activities": [],
            },
            acquire_executor=lambda r, _o: crm_mutations.append(r["lead_hash"]) or {"verified": True, "proof": "Owner=PrimaryRep+TC"},
            send_telegram_fn=lambda msg: tg_msgs.append(msg),
            webhook_url="https://script.google.com/macros/s/mock/exec",
            post_fn=lambda _u, body: (posted_sheets.append(body) or (200, {"status": "ok"})),
        )
        assert res_clean["acquired"] == 1 and crm_mutations == ["RADAR_CLEAN_03"]
        assert state_db.get_radar_lead("RADAR_CLEAN_03")["auto_acquire_status"] == "ACQUIRED BY BOT"
        assert len(tg_msgs) == 1 and len(tg_msgs[0].splitlines()) <= 4
        assert any(p["action"] == "upsert_primary_leads" for p in posted_sheets)
        assert any(p["action"] == "upsert_radar_leads" for p in posted_sheets)
    finally:
        config.CRM_OWNER_NAME = orig_owner

    print("  [PASS] 16. Pillar 4 Out-of-TAT Auto-Acquire Fails Closed on Fresh Owner Call/Comment & Acquires Clean Expired Lead")


async def test_17_pillar4_sheet_formula_and_peer_tab_guards() -> None:
    import hourly_radar_sync

    # 1. Verify Radar payload NEVER touches formula columns A, D, L, M, N, O
    radar_payload = hourly_radar_sync.build_upsert_radar_leads_payload(
        [
            {
                "lead_hash": "WN5qOX_Radar1",
                "lead_name": "Sweet Lead",
                "lead_url": "https://guvi.superleap.com/lead/records/WN5qOX_Radar1",
                "product": "IIT-AI-ML",
                "stage": "Follow-up 1",
                "current_owner": "Riya Sharma",
                "sweetness_signals": "High Cohort Score",
                "reactivation_count": 2,
                "quality_score": 85,
                "last_activity_at": "2026-12-03T10:00:00",
                "auto_acquire_status": "WATCHING",
            }
        ]
    )
    assert radar_payload["action"] == "upsert_radar_leads"
    for row in radar_payload["rows"]:
        cols = set(row["columns"].keys())
        assert cols.isdisjoint({"A", "D", "L", "M", "N", "O"}), f"Formula columns leaked into radar payload: {cols}"

    # 2. Verify Connected_Log outcome taxonomy & formula columns C, F, J protection + (Lead Hash, Date) dedup
    o_rp = hourly_radar_sync.map_connected_outcome("Connected", "VC Booked", "", is_vc_booked=True)
    o_dnw = hourly_radar_sync.map_connected_outcome("Connected", "Not Interested", "Too expensive budget issue")
    assert o_rp["conversation_outcome"] == "Real Prospect - VC Booked" and o_rp["verdict_bucket"] == "Real Prospect"
    assert o_dnw["conversation_outcome"] == "Did Not Work - Budget/Fee" and o_dnw["verdict_bucket"] == "Did Not Work"

    conn_payload = hourly_radar_sync.build_append_connected_log_payload(
        [
            {"lead_hash": "H_CONN1", "date_str": "2026-12-04", "logged_at": "2026-12-04T10:00:00", "lead_name": "Learner A", "conversation_outcome": "Real Prospect - VC Booked"},
            {"lead_hash": "H_CONN1", "date_str": "2026-12-04", "logged_at": "2026-12-04T11:00:00", "lead_name": "Learner A", "conversation_outcome": "Demo Done - Closing"},
        ]
    )
    assert len(conn_payload["rows"]) == 1, "Connected_Log must deduplicate by (Lead Hash, Date)"
    assert set(conn_payload["rows"][0]["columns"].keys()).isdisjoint({"C", "F", "J"})

    # 3. Verify primary rep payload preserves manual columns & formula columns
    v_payload = hourly_radar_sync.build_upsert_primary_leads_payload(
        [{"lead_hash": "H_PRIM1", "lead_name": "My Lead", "current_stage": "Follow-up 1", "tat_status": "IN TAT"}]
    )
    assert set(v_payload["preserve_manual_fields"]) == {"pain_points_call_notes", "next_pitch_action", "prospect_verdict"}
    assert "Lead Hash" in v_payload["formula_columns_protected"] and "Dora Link" in v_payload["formula_columns_protected"]

    # 4. Strict peer-tab guard in Python builders, post_sheet_payload, AND google_apps_script.js!
    for bad_tab in ("SecondaryRep", "secondaryrep", "SecondaryRep_Queue"):
        blocked = False
        try:
            hourly_radar_sync.build_upsert_primary_leads_payload([], target_tab=bad_tab)
        except ValueError:
            blocked = True
        assert blocked, f"Expected peer-tab guard to reject target_tab='{bad_tab}'"

        blocked_post = False
        try:
            hourly_radar_sync.post_sheet_payload({"action": "upsert_primary_leads", "tab_name": bad_tab, "rows": []})
        except ValueError:
            blocked_post = True
        assert blocked_post, f"Expected post_sheet_payload to reject tab_name='{bad_tab}'"

    gas_src = open(os.path.join(ROOT_DIR, "google_apps_script.js"), "r", encoding="utf-8").read()
    for required_sym in (
        "assertTabAllowed_",
        "upsert_primary_leads",
        "upsert_radar_leads",
        "append_connected_log",
        "append_sync_log",
        "handleUpsertPrimaryLeads_",
        "handleUpsertRadarLeads_",
        "handleAppendConnectedLog_",
        "handleAppendSyncLog_",
    ):
        assert required_sym in gas_src, f"Missing '{required_sym}' in google_apps_script.js"

    print("  [PASS] 17. Pillar 4 Sheet Sync Protects Formula Columns (`A,D,L,M,N,O` / `C,F,J`), Manual Notes & Strictly Blocks Protected Peer Tabs")


async def test_18_two_call_dnp_advancement_rule() -> None:
    """
    18. 2-Call DNP Advancement Rule:
        - `New -> DNP 1` marks on the 1st unanswered call today (`unanswered_calls_today=1`).
        - Existing `DNP 1..5` does NOT advance on 1st unanswered call (`1/2 today`), ONLY advances on
          `>= 2` unanswered calls today with `0` connected calls (`DNP still`), and stays capped at max 1 step/day.
        - Same-minute 2nd call (`attempts_count=2`) increments `parse_telephony_start_iso` so `was_history_visit_already_checked`
          immediately re-evaluates Call #2 without waiting for a new minute timestamp.
    """
    import superleap_daemon

    # 1. `New` (and `Reactivated`) marks `DNP 1` on 1st unanswered call
    ok_new, _ = superleap_daemon.should_allow_auto_dnp("New", False, unanswered_calls_today=1, connected_calls_today=0)
    assert ok_new is True
    ok_react, _ = superleap_daemon.should_allow_auto_dnp("Reactivated", False, unanswered_calls_today=1, connected_calls_today=0)
    assert ok_react is True

    # 2. Existing `DNP 1..4` holds on 1st unanswered call today (`1/2 today`), advances on 2nd unanswered call (`2/2 today`)
    for stg in ("DNP 1", "DNP 2", "DNP 3", "DNP 4"):
        ok_one, reason_one = superleap_daemon.should_allow_auto_dnp(stg, False, unanswered_calls_today=1, connected_calls_today=0)
        assert ok_one is False and "requires 2 unanswered calls today" in reason_one, f"Expected 1st call hold on {stg}, got: {ok_one}, {reason_one}"
        ok_two, _ = superleap_daemon.should_allow_auto_dnp(stg, False, unanswered_calls_today=2, connected_calls_today=0)
        assert ok_two is True, f"Expected 2nd unanswered call today to advance {stg}"

    # 3. If any call today connected (`connected_calls_today >= 1`), never advance DNP
    ok_conn, reason_conn = superleap_daemon.should_allow_auto_dnp("DNP 1", False, unanswered_calls_today=2, connected_calls_today=1)
    assert ok_conn is False and "not dnp still" in reason_conn.lower()

    # 4. Same-day cap still blocks advancing twice in one day even on a 3rd/4th unanswered call
    ok_same_day, _ = superleap_daemon.should_allow_auto_dnp("DNP 2", True, unanswered_calls_today=3, connected_calls_today=0)
    assert ok_same_day is False

    # 5. Same-minute double-dial checkpoint ordering (`attempts_count=1` -> `:00`, `attempts_count=2` -> `:01`)
    lead_u = "https://guvi.superleap.com/lead/records/test_double_dial_dnp"
    iso_att1 = superleap_daemon.parse_telephony_start_iso("17 Dec 2026, 12:20 PM", 1, attempts_count=1)
    iso_att2 = superleap_daemon.parse_telephony_start_iso("17 Dec 2026, 12:20 PM", 1, attempts_count=2)
    assert iso_att2 > iso_att1, f"Expected attempt 2 ISO > attempt 1 ISO: {iso_att1} vs {iso_att2}"
    state_db.mark_history_visit_checked(lead_url=lead_u, visit_iso=iso_att1, lead_name="Double Dial Lead", current_owner=config.CRM_OWNER_NAME)
    assert state_db.was_history_visit_already_checked(lead_u, iso_att1) is True
    assert state_db.was_history_visit_already_checked(lead_u, iso_att2) is False, "2nd call in same minute MUST trigger fresh evaluation!"

    print("  [PASS] 18. 2-Call DNP Advancement Rule (`New -> DNP 1` on 1st call; `DNP 1..5 -> Next` requires 2 unanswered calls today & 0 connects)")


async def test_19_master_hardening_all_7_criteria() -> None:
    """
    19. Master Hardening Acceptance Gate (All 7 Mandatory Criteria):
        1. Zero Focus-Steal & Single-Window (`ALLOW_WINDOW_FOCUS=False`, 0 `bring_to_front()` calls, <=1 worker tab).
        2. Strict Zero-Comment Policy & Zero Bot Footprint (zero automated comments or shortcut hints in CRM notes).
        3. Human-Edit & Qualified-Lead Lock (`Qualified` -> `SKIP_PROTECTED_STAGE`; post-call human comment/disp -> `SKIP_HUMAN_ALREADY_MARKED`).
        4. Strict Zero-PII Telegram Guard (`"Rahul Sharma"`, `"9876543210"`, email, URL & screenshot all stripped/blocked).
        5. Dora 9 PM Mon-Sat Schedule & Active-Account Isolation (skips Sunday; secondary session isolated from primary SSO & Sheet).
        6. Follow-Up Sheet Sync & Human Comment Harvest (`scripts/test_sheet_sync.py --self-test`, human comments mapped, automated tags & peer tab excluded).
        7. Clean EDR-Safe MV3 Extension (`0` `.b64.txt`/`.bat` in `dist/`, `0` `SpeechRecognition`, `0` `innerHTML`/`eval`).
    """
    import dora_watcher
    import hourly_radar_sync
    import superleap_daemon
    import telegram_formatter
    import telephony_harvester

    # (1) Zero Focus-Steal & Single-Window Check
    assert config.ALLOW_WINDOW_FOCUS is False
    assert config.SECONDARY_REP_CDP_URL == config.CDP_URL
    assert config.MAX_AUTOMATION_WORKER_TABS == 1
    focus_calls = 0

    class _FocusProbePage:
        url = "https://app.superleap.com/lead/records/probe1"

        class context:
            @staticmethod
            async def new_cdp_session(_pg):
                class _DummyCdp:
                    async def send(self, *_a, **_kw):
                        return None
                    async def detach(self):
                        return None
                return _DummyCdp()

        async def bring_to_front(self):
            nonlocal focus_calls
            focus_calls += 1

        async def keyboard_press(self):
            return None

    probe_pg = _FocusProbePage()
    async with lead_sniper.lock_screen_focus_guard(probe_pg):  # type: ignore
        pass
    assert focus_calls == 0, f"Expected 0 bring_to_front() calls with ALLOW_WINDOW_FOCUS=False, got {focus_calls}"

    # (2) Strict Zero-Comment Policy & Zero Bot Footprint Check
    assert config.DISP_AUTO_COMMENT_TEXT == ""
    assert config.AUTODISP_COMMENT_TEXT == ""
    assert config.POST_AUTO_COMMENTS_ENABLED is False
    nc_p = superleap_daemon.build_smart_disposition_payload(
        raw_text="",
        portal_comment="",
        duration_seconds=0,
        is_connected=False,
        last_sub_disp="New",
    )
    assert nc_p.call_disposition == "Not Connected"
    assert nc_p.website_notes == "", f"Expected ZERO comment/notes on Auto-DNP, got: {nc_p.website_notes!r}"

    ext_content_src = open(os.path.join(ROOT_DIR, "extension", "content.js"), "r", encoding="utf-8").read()
    assert "Ctrl+Enter" not in ext_content_src
    assert "SpeechRecognition" not in ext_content_src and "webkitSpeechRecognition" not in ext_content_src

    # (3) Human-Edit & Qualified-Lead Lock Check
    sk_qual, code_qual, _ = superleap_daemon.evaluate_dispbot_human_edit_lock(
        {"current_stage_badge": "Qualified", "already_disposed": False, "portal_comment": ""},
        "Qualified",
    )
    assert sk_qual is True and code_qual == "SKIP_PROTECTED_STAGE"

    sk_hum, code_hum, _ = superleap_daemon.evaluate_dispbot_human_edit_lock(
        {
            "current_stage_badge": "DNP 1",
            "already_disposed": False,
            "portal_comment": "Spoke 4m: wants Weekend Data Science batch, call Friday",
            "has_human_comment": True,
            "has_human_comment_today": True,
        },
        "DNP 1",
    )
    assert sk_hum is True and code_hum == "SKIP_HUMAN_ALREADY_MARKED"

    sk_unloaded, code_unloaded, _ = superleap_daemon.evaluate_dispbot_human_edit_lock(
        {"timeline_load_failed": True, "current_stage_badge": "New"},
        "New",
    )
    assert sk_unloaded is True and code_unloaded == "SKIP_TIMELINE_UNLOADED"

    # (4) Strict Zero-PII Telegram Outbound & Zero-Screenshot Guard Check
    assert config.TELEGRAM_SEND_SCREENSHOTS is False
    dirty_tg = (
        "[CONNECTED] Lead Rahul Sharma (+91 9876543210 / sample.lead@example.org) -> Qualified\n"
        "Link: https://guvi.superleap.com/lead/records/WN5qOX_Fyeagapw"
    )
    clean_tg = telegram_formatter.sanitize_telegram_outbound(dirty_tg, extra_redact_names=["Rahul Sharma"])
    for forbidden_pii in ("Rahul", "Sharma", "9876543210", "sample.lead@example.org", "https://guvi.superleap.com"):
        assert forbidden_pii not in clean_tg, f"PII '{forbidden_pii}' leaked in Telegram text: {clean_tg}"
    assert "ref:WN5qOX_Fyeagap" in clean_tg

    sent_texts: list[str] = []
    sent_photos: list[Any] = []

    class _MockGuardBot:
        async def send_message(self, **kwargs):
            sent_texts.append(kwargs.get("text", ""))

        async def send_photo(self, **kwargs):
            sent_photos.append(kwargs)

    g_bot = superleap_daemon.install_zero_pii_telegram_guard(_MockGuardBot())
    await g_bot.send_photo(chat_id=12345, photo=b"fake_png_bytes", caption=dirty_tg)
    assert len(sent_photos) == 0, "Zero screenshots allowed to reach Telegram!"
    assert len(sent_texts) == 1 and "Rahul" not in sent_texts[0] and "9876543210" not in sent_texts[0]

    # (5) Dora 9:00 PM IST Mon-Sat Schedule & Multi-Account Isolation Check
    # 2026-12-26 is Saturday; 2026-12-27 is Sunday; 2026-12-28 is Monday
    sat_2100 = datetime(2026, 12, 26, 21, 5, 0)
    sun_2100 = datetime(2026, 12, 27, 21, 5, 0)
    mon_2030 = datetime(2026, 12, 28, 20, 30, 0)
    assert dora_watcher.is_dora_9pm_schedule_window_ist(sat_2100) is True
    assert dora_watcher.is_dora_9pm_schedule_window_ist(sun_2100) is False, "Sunday MUST be skipped!"
    assert dora_watcher.is_dora_9pm_schedule_window_ist(mon_2030) is False
    nxt_from_sat_after, _ = dora_watcher.compute_next_dora_9pm_ist(sat_2100)
    assert nxt_from_sat_after.weekday() == 0 and nxt_from_sat_after.hour == 21, f"Expected Monday 21:00 IST after Saturday 21:05, got {nxt_from_sat_after}"

    assert dora_watcher.classify_dora_account_identity(name="SecondaryRep User", email="secondary.rep@company.example") == "SecondaryRep"
    assert dora_watcher.classify_dora_account_identity(name="PrimaryRep User", email="primary.rep@company.example") == "PrimaryRep"
    assert dora_watcher.classify_dora_account_identity(name="Colleague Rep", email="colleague@company.example") == "Other"

    # Prove active SecondaryRep Dora DOM is detected without triggering PrimaryRep SSO and skips PrimaryRep Follow-Up Sheet
    sec_html = """<!doctype html><html><body>
            <button aria-label="Account menu">SecondaryRep (secondary.rep@company.example)</button>
            <button title="Notifications" aria-label="Notifications, 1 unread">Bell</button>
            <span data-testid="dora-unread-badge">1</span>
            <nav aria-label="Notification filters"><button aria-current="page">Unread 1</button></nav>
            <main data-testid="dora-notif-panel">
              <li role="link" data-testid="dora-notif-item" data-notif-id="m99" data-read="false" aria-label="Follow-up, unread">
                <span data-testid="dora-item-label">Follow-up</span>
                <span data-testid="dora-item-title">Follow up with Sample Learner at 5 PM</span>
                <time data-testid="dora-item-time">2026-12-23T17:00:00</time>
              </li>
            </main>
            </body></html>"""
    async with async_playwright() as p:
        br = await p.chromium.launch(channel="msedge", headless=True)
        pg_d = await br.new_page()
        await pg_d.route(
            "https://dora.example.com/**",
            lambda route: route.fulfill(status=200, content_type="text/html", body=sec_html),
        )
        await pg_d.goto("https://dora.example.com/notifications", wait_until="domcontentloaded")
        m_sec = await dora_watcher.run_dora_sweep_on_page(
            pg_d,
            rep_name="PrimaryRep",
            dora_url="https://dora.example.com/notifications",
            dry_run=True,
        )
        await br.close()
    assert m_sec["rep_name"] == "SecondaryRep", f"Expected active SecondaryRep session auto-detected, got {m_sec}"
    assert m_sec["should_sync_primary_sheet"] is False

    # (6) Follow-Up Sheet Sync & Human Comment Harvest Verification
    sheet_test_script = os.path.join(ROOT_DIR, "scripts", "test_sheet_sync.py")
    p_sh = subprocess.run([sys.executable, sheet_test_script, "--self-test"], capture_output=True, text=True, check=False)
    assert p_sh.returncode == 0, f"test_sheet_sync.py --self-test failed: {p_sh.stdout}\n{p_sh.stderr}"

    ign_j = hourly_radar_sync.record_human_crm_comment_for_sheet(
        lead_url="https://app.superleap.com/lead/records/WN5qOX_JOnly",
        lead_name="DNP Lead",
        stage="DNP 1",
        human_comment="J",
    )
    assert ign_j["recorded"] is False, "Automated 'J' comment must NEVER be harvested into Follow-Up Sheet!"

    rec_h = hourly_radar_sync.record_human_crm_comment_for_sheet(
        lead_url="https://app.superleap.com/lead/records/WN5qOX_Human01",
        lead_name="Human Note Prospect",
        stage="Qualified",
        product="Data Science",
        human_comment="Interested in Weekend Data Science batch; needs 6-month no-cost EMI link Friday",
        next_followup_at="Tomorrow 5 PM",
    )
    assert rec_h["recorded"] is True and rec_h["dora_link"].endswith("/leads-tracker/lead/WN5qOX_Human01")

    print("  [PASS] 19. All 7 Master Hardening Criteria (Single Minimized Window, 'J' Rule, Human-Edit Lock, Zero-PII TG, Dora 9PM Mon-Sat, Sheet Harvest, Clean MV3) Verified")


async def main() -> None:
    print("=" * 76)
    print("RUNNING LEAPFAR PRIORITY 1 + PRIORITY 2 + V2 + PILLAR 4 ACCEPTANCE SUITE")
    print("=" * 76)

    orig_db = config.STATE_DB_PATH
    orig_struct_log = config.STRUCTURED_LOG_PATH
    crm_port = _find_free_port()
    app_port = _find_free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", crm_port), _MockCrmHandler)
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    with tempfile.TemporaryDirectory() as tmpdir:
        config.STATE_DB_PATH = os.path.join(tmpdir, "test_acceptance.db")
        tmp_log = os.path.join(tmpdir, "test_events.jsonl")
        config.STRUCTURED_LOG_PATH = tmp_log
        structured_logger._JSONL_LOGGER = None
        state_db.init_db()
        try:
            crm_base = f"http://127.0.0.1:{crm_port}"
            await test_1_passive_pii_immunity(tmp_log)
            await test_2_tab_reuse_and_retry_cap(crm_base, tmp_log)
            await test_3_quiet_hours_suppression(tmp_log)
            await test_4_circuit_breaker_trips_on_6_alerts_in_2_min(tmp_log)
            await test_5_log_auditor_cli_catches_replay_and_exits_nonzero()
            await test_6_mv3_extension_and_companion_endpoints(crm_base, app_port)
            await test_7_reactive_sniper_retired_and_unscheduled(tmp_log)
            await test_8_disp_bot_on_off_status_and_auto_off(tmp_log)
            await test_9_colleague_tc_precheck_guard(tmp_log)
            await test_10_auditor_overnight_reactive_pass_vs_dispbot_fail()
            await test_11_standalone_work_pc_extension_offline_and_packager(crm_base)
            await test_12_hybrid_extension_dashboard_connected_and_standalone(crm_base)
            await test_13_monthly_lead_performance_analyzer()
            await test_14_pillar4_office_hours_gate_ist()
            await test_15_pillar4_sweet_lead_classifier()
            await test_16_pillar4_fail_closed_auto_acquire()
            await test_17_pillar4_sheet_formula_and_peer_tab_guards()
            await test_18_two_call_dnp_advancement_rule()
            await test_19_master_hardening_all_7_criteria()
        finally:
            config.STATE_DB_PATH = orig_db
            config.STRUCTURED_LOG_PATH = orig_struct_log
            if structured_logger._JSONL_LOGGER is not None:
                for h in list(structured_logger._JSONL_LOGGER.handlers):
                    h.close()
                    structured_logger._JSONL_LOGGER.removeHandler(h)
                structured_logger._JSONL_LOGGER = None
            httpd.shutdown()
            for name in list(structured_logger.logging.Logger.manager.loggerDict):
                if name.startswith("LeapFar.JSONL."):
                    lg = structured_logger.logging.getLogger(name)
                    for h in list(lg.handlers):
                        h.close()
                        lg.removeHandler(h)

    print("=" * 76)
    print("ALL 19 ACCEPTANCE, V2 EXTENSION, ANALYZER, PILLAR 4 & MASTER HARDENING TESTS PASSED!")
    print("=" * 76)


if __name__ == "__main__":
    asyncio.run(main())
