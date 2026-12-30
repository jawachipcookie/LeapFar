r"""
LeapFar x Dora Multi-Rep Acceptance Suite (`tests/test_dora_multirep_suite.py`)
-------------------------------------------------------------------------------
Verifies all 4 mandatory acceptance criteria against isolated temp SQLite + local HTTP mock DOMs:
  1. Dora Parse-Before-Read Test (5 unread -> parse/classify 3 actionable -> Mark All Read -> reload verify 0)
  2. Multi-Rep Sheet Routing Test (`PrimaryRep` vs `SecondaryRep` strict tab/column isolation + zero duplicates on replay)
  3. Google SSO Account Chooser Auto-Select & 2FA Fail-Closed Test (exactly 1 deduplicated `[AUTH NEEDED]` alert)
  4. Startup Telegram `[LIVE]` Confirmation Test (exactly 1 compact verified boot alert)
"""

import asyncio
import http.server
import os
import socketserver
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

import auth_manager
import config
import dora_watcher
import sheets_sync
import state_db
import superleap_daemon


class _MockPortalState:
    def __init__(self):
        self.unread_items = [
            {
                "id": "n1",
                "label": "Follow-up soon",
                "title": "Follow up with Priya Sharma at 4:00 PM",
                "body": "DNP 1 · Full Stack Development",
                "ts": "2026-12-03T10:00:00",
                "href": "https://app.superleap.com/lead/records/SL_PRIYA01",
                "read": False,
            },
            {
                "id": "n2",
                "label": "Missed calls",
                "title": "Missed call from Rahul Verma",
                "body": "Learner called back for fee plan",
                "ts": "2026-12-03T10:15:00",
                "href": "https://app.superleap.com/lead/records/SL_RAHUL02",
                "read": False,
            },
            {
                "id": "n3",
                "label": "New lead",
                "title": "New lead: Ananya Iyer — Data Science · Facebook",
                "body": "Fresh enquiry assigned — SLA 15m",
                "ts": "2026-12-03T10:20:00",
                "href": "https://app.superleap.com/lead/records/SL_ANANYA03",
                "read": False,
            },
            {
                "id": "n4",
                "label": "System",
                "title": "Daily sync completed",
                "body": "CRM mirror healthy",
                "ts": "2026-12-03T09:00:00",
                "href": "",
                "read": False,
            },
            {
                "id": "n5",
                "label": "Announcement",
                "title": "Weekly townhall on Friday",
                "body": "General office announcement",
                "ts": "2026-12-03T08:30:00",
                "href": "",
                "read": False,
            },
        ]


def _start_mock_http_server(portal_state: _MockPortalState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_html(self, html: str, status: int = 200):
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/api/mark_all_read":
                for it in portal_state.unread_items:
                    it["read"] = True
                resp = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/notifications"):
                unread = [it for it in portal_state.unread_items if not it["read"]]
                rows_html = []
                for it in unread:
                    rows_html.append(
                        f'<li role="link" data-testid="dora-notif-item" data-notif-id="{it["id"]}" '
                        f'data-read="false" data-href="{it["href"]}" aria-label="{it["label"]}: {it["title"]}, unread">'
                        f'<span data-testid="dora-item-label">{it["label"]}</span> '
                        f'<span data-testid="dora-item-title">{it["title"]}</span> '
                        f'<span data-testid="dora-item-body">{it["body"]}</span> '
                        f'<time data-testid="dora-item-time" title="{it["ts"]}">{it["ts"]}</time>'
                        f'<a href="{it["href"]}">open</a>'
                        f'<button type="button" aria-label="Mark as read">Read</button>'
                        f"</li>"
                    )
                list_html = (
                    f"<ul>{''.join(rows_html)}</ul>"
                    if rows_html
                    else "<div>All caught up — You have no unread notifications.</div>"
                )
                mark_btn = (
                    '<button type="button" id="mark-all" onclick="fetch(\'/api/mark_all_read\',{method:\'POST\'}).then(()=>location.reload())">Mark all read</button>'
                    if unread
                    else ""
                )
                self._send_html(
                    f"""<!doctype html><html><body>
                    <button title="Notifications" aria-label="Notifications, {len(unread)} unread">Bell</button>
                    <span data-testid="dora-unread-badge">{len(unread)}</span>
                    <nav aria-label="Notification filters">
                        <button aria-current="page">Unread {len(unread)}</button>
                    </nav>
                    {mark_btn}
                    <main data-testid="dora-notif-panel">{list_html}</main>
                    </body></html>"""
                )
                return

            if self.path.startswith("/dora_login"):
                self._send_html(
                    """<!doctype html><html><body>
                    <h1>Sign in to Dora</h1>
                    <button type="button" onclick="location.href='/google_chooser'">Continue with Google</button>
                    </body></html>"""
                )
                return

            if self.path.startswith("/google_chooser"):
                self._send_html(
                    """<!doctype html><html><body>
                    <div data-google-chooser="true">
                      <h1>Choose an account</h1>
                      <div role="link" data-identifier="primary.rep@company.example" onclick="location.href='/notifications'">
                        Primary Rep (primary.rep@company.example)
                      </div>
                      <div role="link" data-identifier="other@example.com">Other Account</div>
                    </div>
                    </body></html>"""
                )
                return

            if self.path.startswith("/google_2fa"):
                self._send_html(
                    """<!doctype html><html><body>
                    <h1>2-Step Verification</h1>
                    <p>Verify it's you — enter code from Google Authenticator</p>
                    <input type="tel" name="totpPin" aria-label="Enter code" />
                    </body></html>"""
                )
                return

            self._send_html("<html><body>OK</body></html>")

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


class TestDoraMultiRepSuite(unittest.TestCase):
    def setUp(self):
        self._orig_db = config.STATE_DB_PATH
        self._tmp_dir = tempfile.TemporaryDirectory()
        config.STATE_DB_PATH = os.path.join(self._tmp_dir.name, "test_dora_multirep.db")
        state_db.init_db()
        dora_watcher.reset_dora_circuit_breaker()
        sheets_sync.reset_sheets_circuit_breaker()
        auth_manager.clear_portal_auth_pause("Dora", "PrimaryRep")
        auth_manager.clear_portal_auth_pause("Dora", "SecondaryRep")

    def tearDown(self):
        config.STATE_DB_PATH = self._orig_db
        self._tmp_dir.cleanup()

    def test_1_dora_parse_before_read_and_verify_zero(self):
        """Test 1: Parse 5 unread (2 follow-up, 1 fresh, 2 info-only) -> store in SQLite -> Mark All Read -> reload verify 0."""
        portal_state = _MockPortalState()
        httpd, port = _start_mock_http_server(portal_state)
        try:
            async def _run():
                async with async_playwright() as p:
                    browser = await p.chromium.launch(channel="chrome", headless=True)
                    page = await browser.new_page()
                    try:
                        # Dry-run check first: parses all 5 without marking read
                        dry_m = await dora_watcher.run_dora_sweep_on_page(
                            page,
                            rep_name="PrimaryRep",
                            dora_url=f"http://127.0.0.1:{port}/notifications",
                            dry_run=True,
                        )
                        self.assertEqual(dry_m["unread_before"], 5)
                        self.assertEqual(dry_m["parsed_count"], 5)
                        self.assertEqual(dry_m["actionable_followups_extracted"], 3)
                        self.assertEqual(dry_m["marked_read_count"], 0)
                        self.assertEqual(dry_m["unread_after"], 5)
                        self.assertEqual(dry_m["status"], "DRY_RUN")

                        # Live read-before-clear pass: parses 5, marks all 5 read, reloads, verifies 0
                        m = await dora_watcher.run_dora_sweep_on_page(
                            page,
                            rep_name="PrimaryRep",
                            dora_url=f"http://127.0.0.1:{port}/notifications",
                            dry_run=False,
                        )
                        return m
                    finally:
                        await browser.close()

            metrics = asyncio.run(_run())
            self.assertEqual(metrics["unread_before"], 5)
            self.assertEqual(metrics["parsed_count"], 5)
            self.assertEqual(metrics["actionable_followups_extracted"], 3)
            self.assertEqual(metrics["marked_read_count"], 5)
            self.assertEqual(metrics["unread_after"], 0)
            self.assertTrue(metrics["verified_zero_unread"])
            self.assertEqual(metrics["status"], "OK")

            # Verify SQLite persistence & exact category classification
            rows = state_db.get_unsynced_dora_notifications("PrimaryRep")
            self.assertEqual(len(rows), 5)
            cats = sorted(r["category"] for r in rows)
            self.assertEqual(
                cats,
                ["FOLLOW_UP_DUE", "FOLLOW_UP_DUE", "FRESH_OR_REACTIVE_LEAD", "INFO_ONLY", "INFO_ONLY"],
            )
            self.assertTrue(all(int(r["marked_read"]) == 1 for r in rows))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_2_multi_rep_sheet_routing_and_zero_duplicates(self):
        """Test 2: PrimaryRep & SecondaryRep route strictly to isolated tabs with zero cross-contamination & zero dupes on replay."""
        state_db.upsert_dora_notification(
            notif_hash="vh1",
            rep_name="PrimaryRep",
            ts_iso="2026-12-03T11:00:00",
            category="FOLLOW_UP_DUE",
            action_required=1,
            lead_id="SL_V01",
            lead_name="Primary Lead Alpha",
            lead_url="https://crm.example.com/lead/records/SL_V01",
            summary="Follow up with Primary Lead Alpha at 4 PM",
            marked_read=1,
        )
        state_db.upsert_dora_notification(
            notif_hash="mh1",
            rep_name="SecondaryRep",
            ts_iso="2026-12-03T11:05:00",
            category="FRESH_OR_REACTIVE_LEAD",
            action_required=1,
            lead_id="SL_M01",
            lead_name="Secondary Lead Beta",
            lead_url="https://crm.example.com/lead/records/SL_M01",
            summary="New lead: Secondary Lead Beta assigned",
            marked_read=1,
        )

        # In-memory simulator mirroring `google_apps_script.js` tab routing & dedup
        workbook = {
            "PrimaryRep": {},       # key -> row dict
            "SecondaryRep": {},     # key -> row dict
            "PrimaryRep_Queue": [],
            "SecondaryRep_Queue": [],
            "Team_Calling_Stats": {},  # (date, rep) -> stats
            "Audit_Action_Log": [],
        }

        def fake_apps_script(url, payload):
            fu_tab = payload["followup_tab"]
            q_tab = payload["queue_tab"]
            for row in payload["followups"]:
                workbook[fu_tab][row["dedup_key"]] = row
            workbook[q_tab] = list(payload["queue_rows"])
            st = payload["calling_stats"]
            workbook["Team_Calling_Stats"][(st["date"], st["rep"])] = st
            workbook["Audit_Action_Log"].extend(payload["audit_rows"])
            return 200, {"status": "ok", "followup_tab": fu_tab, "queue_tab": q_tab}

        r_v1 = sheets_sync.sync_rep_to_follow_ups_sheet("PrimaryRep", webhook_url="https://mock.script/exec", post_fn=fake_apps_script)
        r_m1 = sheets_sync.sync_rep_to_follow_ups_sheet("SecondaryRep", webhook_url="https://mock.script/exec", post_fn=fake_apps_script)
        self.assertTrue(r_v1["ok"])
        self.assertTrue(r_m1["ok"])
        self.assertEqual(r_v1["followup_tab"], "PrimaryRep")
        self.assertEqual(r_v1["queue_tab"], "PrimaryRep_Queue")
        self.assertEqual(r_m1["followup_tab"], "SecondaryRep")
        self.assertEqual(r_m1["queue_tab"], "SecondaryRep_Queue")

        # Verify strict isolation & exact schema columns per rep
        self.assertEqual(list(workbook["PrimaryRep"].keys()), ["id:sl_v01"])
        self.assertIn("pain_points_notes", workbook["PrimaryRep"]["id:sl_v01"])
        self.assertEqual(list(workbook["SecondaryRep"].keys()), ["id:sl_m01"])
        self.assertIn("comments", workbook["SecondaryRep"]["id:sl_m01"])
        self.assertNotIn("pain_points_notes", workbook["SecondaryRep"]["id:sl_m01"])
        self.assertEqual(len(workbook["PrimaryRep_Queue"]), 1)
        self.assertEqual(workbook["PrimaryRep_Queue"][0]["lead_name"], "Primary Lead Alpha")
        self.assertEqual(len(workbook["SecondaryRep_Queue"]), 1)
        self.assertEqual(workbook["SecondaryRep_Queue"][0]["lead_name"], "Secondary Lead Beta")
        self.assertEqual(len(workbook["Audit_Action_Log"]), 2)

        # Replay exact same sync -> 0 duplicate followups, 0 duplicate audit entries, 0 cross-contamination
        r_v2 = sheets_sync.sync_rep_to_follow_ups_sheet("PrimaryRep", webhook_url="https://mock.script/exec", post_fn=fake_apps_script)
        r_m2 = sheets_sync.sync_rep_to_follow_ups_sheet("SecondaryRep", webhook_url="https://mock.script/exec", post_fn=fake_apps_script)
        self.assertEqual(r_v2["followups_sent"], 0)
        self.assertEqual(r_m2["followups_sent"], 0)
        self.assertEqual(len(workbook["PrimaryRep"]), 1)
        self.assertEqual(len(workbook["SecondaryRep"]), 1)
        self.assertEqual(len(workbook["Audit_Action_Log"]), 2)
        self.assertEqual(len(workbook["Team_Calling_Stats"]), 2)

    def test_3_google_sso_chooser_and_2fa_fail_closed(self):
        """Test 3: Auto-selects configured Google account tile; 2FA prompt fails closed with 1 compact [AUTH NEEDED] alert."""
        portal_state = _MockPortalState()
        httpd, port = _start_mock_http_server(portal_state)
        tg_messages = []

        async def fake_tg(msg: str):
            tg_messages.append(msg)

        try:
            async def _run():
                async with async_playwright() as p:
                    browser = await p.chromium.launch(channel="chrome", headless=True)
                    page = await browser.new_page()
                    try:
                        # 3a. Redirect login -> Google Account Chooser -> auto-selects primary.rep@company.example -> authenticated
                        await page.goto(f"http://127.0.0.1:{port}/dora_login", wait_until="domcontentloaded")
                        res_ok = await auth_manager.ensure_portal_authenticated(
                            page,
                            portal="Dora",
                            rep_name="PrimaryRep",
                            google_email="primary.rep@company.example",
                            send_telegram_fn=fake_tg,
                        )
                        self.assertTrue(res_ok["ok"])
                        self.assertTrue(res_ok["renewed"])
                        self.assertIn("/notifications", page.url)
                        self.assertEqual(len(tg_messages), 0)

                        # 3b. 2FA screen -> fails closed, pauses portal, emits EXACTLY 1 compact [AUTH NEEDED] alert
                        await page.goto(f"http://127.0.0.1:{port}/google_2fa", wait_until="domcontentloaded")
                        res_2fa_1 = await auth_manager.ensure_portal_authenticated(
                            page,
                            portal="Dora",
                            rep_name="PrimaryRep",
                            google_email="primary.rep@company.example",
                            send_telegram_fn=fake_tg,
                        )
                        res_2fa_2 = await auth_manager.ensure_portal_authenticated(
                            page,
                            portal="Dora",
                            rep_name="PrimaryRep",
                            google_email="primary.rep@company.example",
                            send_telegram_fn=fake_tg,
                        )
                        self.assertFalse(res_2fa_1["ok"])
                        self.assertTrue(res_2fa_1["needs_manual_auth"])
                        self.assertFalse(res_2fa_2["ok"])
                        self.assertTrue(auth_manager.is_portal_auth_paused("Dora", "PrimaryRep"))
                    finally:
                        await browser.close()

            asyncio.run(_run())
            self.assertEqual(len(tg_messages), 1)
            self.assertIn("[AUTH NEEDED]", tg_messages[0])
            self.assertLessEqual(len(tg_messages[0].splitlines()), 3)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_4_startup_live_telegram_alert_once(self):
        """Test 4: Cold boot emits EXACTLY 1 compact [LIVE] Telegram confirmation with verified metrics."""
        tg_messages = []

        async def fake_tg(msg: str):
            tg_messages.append(msg)

        async def fake_sl():
            return True

        async def fake_dora():
            return {
                "unread_before": 14,
                "parsed_count": 14,
                "actionable_followups_extracted": 3,
                "marked_read_count": 14,
                "unread_after": 0,
                "verified_zero_unread": True,
                "status": "OK",
            }

        async def fake_sheets(_m):
            return {"ok": True}

        r1 = asyncio.run(
            superleap_daemon.verify_boot_and_notify_live(
                rep_name="PrimaryRep",
                session_id="boot_sess_001",
                send_telegram_fn=fake_tg,
                dora_sweep_fn=fake_dora,
                superleap_check_fn=fake_sl,
                sheets_sync_fn=fake_sheets,
                run_mode="FULL_AUTO",
            )
        )
        # Replay with same boot session ID must NOT duplicate Telegram alert
        r2 = asyncio.run(
            superleap_daemon.verify_boot_and_notify_live(
                rep_name="PrimaryRep",
                session_id="boot_sess_001",
                send_telegram_fn=fake_tg,
                dora_sweep_fn=fake_dora,
                superleap_check_fn=fake_sl,
                sheets_sync_fn=fake_sheets,
                run_mode="FULL_AUTO",
            )
        )

        self.assertTrue(r1["sent"])
        self.assertFalse(r2["sent"])
        self.assertEqual(len(tg_messages), 1)
        expected = (
            "[LIVE] LeapFar + Dora Bot Started (PrimaryRep)\n"
            "Dora: 14 read -> 0 unread (3 follow-ups captured)\n"
            "Sheets: Synced | SuperLeap: Active | Mode: FULL_AUTO"
        )
        self.assertEqual(tg_messages[0], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
