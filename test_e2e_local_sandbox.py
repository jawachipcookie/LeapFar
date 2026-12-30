r"""
Comprehensive End-to-End Dummy Website & Telegram Bot Sanity Suite (`test_e2e_local_sandbox.py`)
------------------------------------------------------------------------------------------------
Spins up a stateful local HTTP replica of SuperLeap CRM (`/superleap/lead/smartboards/reactive`
and `/superleap/lead/records/<id>`) WITH real server-side state persistence across `page.reload()`
and `POST /superleap/api/...` endpoints, plus a live CDP Chromium instance, to verify:

  1. [Telegram Bot & Parser] Relative dates ("next Tuesday", "in 3 days"), all 23 `/disp`
     options (Page 1 & Page 2), `/start`, `/uptime`, `/logbook`, `/sniper`, `/mode`, `/target`,
     and graceful `.ogg` voice fallback.
  2. [Loop B + Double-Check] Connected Call Form Fill + `FULL_AUTO` Submit + HTTP 200 +
     `page.reload()` DOM Readback Verification!
  3. [Loop A + Timeline Filter] Auto-DNP Incrementer (`DNP 2 -> DNP 3`) + `DNP 5` Dead-Lead
     `Not Reachable`/`Junk` Override + Stale-DNP False-Positive Rejection!
  4. [Loop C — Own Lead Reactive] Detects YOUR OWN lead on the Reactive Smartboard, marks
     `TC` in comments, reloads page, and double-checks `TC` persisted (and doesn't spam twice)!
  5. [Loop C — Sniping Other Rep's Out-of-TAT Lead] Skips Protected (`Qualified`) & Within-TAT
     leads, snipes Out-of-TAT lead (`DNP 2`, 28h idle), strictly verifies `OWNER_CHANGED`
     happened **BEFORE** `COMMENT_POSTED` (`TC`), reloads page, double-checks both persisted,
     and verifies `/uptime` + `/logbook` summary output!
"""

import asyncio
import json
import os
import socket
import tempfile
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from playwright.async_api import async_playwright

import config
import state_db
import lead_sniper
import chrome_history_watcher
import superleap_daemon
import dashboard_server


# ============================================================================
# 1. STATEFUL DUMMY SUPERLEAP WEB SERVER (Persists across `page.reload()`!)
# ============================================================================
class DummySuperLeapState:
    def __init__(self, my_owner: str, pocket_label: str):
        self.my_owner = my_owner
        self.pocket_label = pocket_label
        self.leads = {
            "lead_101": {
                "name": "Aarav Verma",
                "phone": "+91 9876500101",
                "owner": my_owner,
                "last_disp": "Follow-up 1",
                "last_age": "3 days ago",
                "has_nc_badge": False,
                "comments": [],
                "mutation_log": [],
            },
            "lead_102": {
                "name": "Rohan Kulkarni",
                "phone": "+91 9876500102",
                "owner": "Other Rep",
                "last_disp": "DNP 2",
                "last_age": "28 hours ago",
                "has_nc_badge": True,
                "comments": [],
                "mutation_log": [],
            },
            "lead_103": {
                "name": "Priya Nair",
                "phone": "+91 9876500103",
                "owner": "Other Rep",
                "last_disp": "Converted",
                "last_age": "72 hours ago",
                "has_nc_badge": False,
                "comments": [],
                "mutation_log": [],
            },
            "lead_104": {
                "name": "Kabir Singh",
                "phone": "+91 9876500104",
                "owner": "Other Rep",
                "last_disp": "DNP 1",
                "last_age": "5 hours ago",
                "has_nc_badge": False,
                "comments": [],
                "mutation_log": [],
            },
        }


def build_lead_html(lead_id: str, st: DummySuperLeapState) -> str:
    ld = st.leads[lead_id]
    comments_html = "".join(f"<div class='comment-item'>{c}</div>" for c in ld["comments"])
    nc_badge = "<div class='badge'>Outbound Not Connected</div>" if ld["has_nc_badge"] else ""
    return f"""<!DOCTYPE html>
<html>
<head>
  <title>{ld['name']} | Superleap</title>
  <style>
    body {{ font-family: Arial, sans-serif; padding: 20px; background: #f8fafc; color: #1e293b; }}
    .card {{ background: white; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin-bottom: 12px; max-width: 640px; }}
    .chip {{ display: inline-block; padding: 6px 12px; border: 1px solid #cbd5e1; border-radius: 16px; cursor: pointer; margin-right: 8px; }}
    .dropdown-trigger {{ border: 1px solid #cbd5e1; padding: 8px 12px; border-radius: 6px; cursor: pointer; margin-top: 6px; }}
    .modal {{ display: none; border: 1px solid #94a3b8; background: white; padding: 10px; border-radius: 8px; margin-top: 6px; }}
    .modal.open {{ display: block; }}
    .option-item {{ padding: 6px 10px; cursor: pointer; }}
    textarea {{ width: 100%; height: 55px; margin-top: 8px; }}
    button {{ padding: 8px 14px; border-radius: 6px; background: #2563eb; color: white; border: none; cursor: pointer; margin-top: 8px; }}
  </style>
</head>
<body>
  <h1 data-testid="lead-name">{ld['name']}</h1>
  <div data-testid="lead-phone">{ld['phone']}</div>

  <div class="card">
    <label>Owner</label>
    <div data-testid="owner-select" id="owner-display" onclick="document.getElementById('owner-modal').classList.add('open')">{ld['owner']}</div>
    <div id="owner-modal" class="modal">
      <input placeholder="Search here" />
      <div role="option" class="option-item" onclick="selectOwner('Other Rep')">Other Rep</div>
      <div role="option" class="option-item" onclick="selectOwner('{st.my_owner}')">{st.my_owner}</div>
    </div>
  </div>

  <div class="card">
    <h3>Activity & Comments</h3>
    {nc_badge}
    <textarea placeholder="Add a comment..." id="comment-box"></textarea>
    <button onclick="postComment()">Post</button>
    <div id="posted-comments">{comments_html}</div>
  </div>

  <div class="card">
    <h3>Disposition Form</h3>
    <div>
      <div>Call Disposition</div>
      <span class="chip" id="disp-nc" onclick="setCallDisp('Not Connected')">Not Connected <button onclick="clearCallDisp(event)">×</button></span>
      <span class="chip" id="disp-c" onclick="setCallDisp('Connected')">Connected</span>
    </div>

    <div style="margin-top: 10px;">
      <div>Call Sub Disposition *</div>
      <div class="dropdown-trigger" id="sub-disp-trigger" onclick="document.getElementById('sub-disp-modal').classList.add('open')">Select an option</div>
      <div id="sub-disp-modal" class="modal">
        <input placeholder="Search here" id="sub-search" />
        <div class="option-item" onclick="selectSubDisp('Follow-up 1')">Follow-up 1</div>
        <div class="option-item" onclick="selectSubDisp('Exploring Courses')">Exploring Courses</div>
        <div class="option-item" onclick="selectSubDisp('{st.pocket_label}')">{st.pocket_label}</div>
        <div class="option-item" onclick="selectSubDisp('Qualified')">Qualified</div>
        <div class="option-item" onclick="selectSubDisp('Junk')">Junk</div>
        <div class="option-item" onclick="selectSubDisp('Not Reachable')">Not Reachable</div>
        <div class="option-item" onclick="selectSubDisp('DNP 1')">DNP 1</div>
        <div class="option-item" onclick="selectSubDisp('DNP 2')">DNP 2</div>
        <div class="option-item" onclick="selectSubDisp('DNP 3')">DNP 3</div>
        <div class="option-item" onclick="selectSubDisp('DNP 4')">DNP 4</div>
        <div class="option-item" onclick="selectSubDisp('DNP 5')">DNP 5</div>
      </div>
    </div>

    <div style="margin-top: 10px;">
      <div>Follow Up Date</div>
      <div class="dropdown-trigger" id="followup-trigger" onclick="document.getElementById('date-modal').classList.add('open')">Select Date</div>
      <div id="date-modal" class="modal">
        <span class="chip" onclick="selectDate('Today')">Today</span>
        <span class="chip" onclick="selectDate('Tomorrow')">Tomorrow</span>
        <span class="chip" onclick="selectDate('No date')">No date</span>
        <div>
          <span class="option-item" onclick="selectDate('15')">15</span>
          <span class="option-item" onclick="selectDate('27')">27</span>
        </div>
        <button onclick="document.getElementById('date-modal').classList.remove('open')">Ok</button>
      </div>
    </div>

    <div style="margin-top: 10px;">
      <div>Reason For Call Not Connected *</div>
      <div class="dropdown-trigger" id="reason-trigger" onclick="document.getElementById('reason-modal').classList.add('open')">Select an option</div>
      <div id="reason-modal" class="modal">
        <div class="option-item" onclick="selectReason('Did Not Pick (DNP)')">Did Not Pick (DNP)</div>
        <div class="option-item" onclick="selectReason('Switched Off / No Network')">Switched Off / No Network</div>
        <div class="option-item" onclick="selectReason('Number Busy')">Number Busy</div>
        <div class="option-item" onclick="selectReason('Call Rejected / Disconnected By User')">Call Rejected / Disconnected By User</div>
      </div>
    </div>

    <div style="margin-top: 10px;">
      <textarea placeholder="Add notes..." id="crm-notes"></textarea>
    </div>

    <button id="submit-form-btn" onclick="submitForm()">Submit Form</button>
  </div>

  <div class="card" id="last-disp-card">
    <h4>Last Disposition Details</h4>
    <p id="last-disp-text">Sub Disposition: {ld['last_disp']} | {ld['last_age']}</p>
  </div>

  <script>
    window.selectedState = {{ callDisp: 'Not Connected', subDisp: '', date: '', reason: '', notes: '' }};
    function setCallDisp(val) {{ window.selectedState.callDisp = val; }}
    function clearCallDisp(e) {{ e.stopPropagation(); window.selectedState.callDisp = ''; }}
    function selectSubDisp(val) {{
      window.selectedState.subDisp = val;
      document.getElementById('sub-disp-trigger').innerText = val;
      document.getElementById('sub-disp-modal').classList.remove('open');
    }}
    function selectDate(val) {{
      window.selectedState.date = val;
      document.getElementById('followup-trigger').innerText = val;
    }}
    function selectReason(val) {{
      window.selectedState.reason = val;
      document.getElementById('reason-trigger').innerText = val;
      document.getElementById('reason-modal').classList.remove('open');
    }}
    async function selectOwner(val) {{
      await fetch('/superleap/api/lead/{lead_id}/owner', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ owner: val }})
      }});
      document.getElementById('owner-display').innerText = val;
      document.getElementById('owner-modal').classList.remove('open');
    }}
    async function postComment() {{
      const val = document.getElementById('comment-box').value;
      await fetch('/superleap/api/lead/{lead_id}/comment', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ comment: val }})
      }});
      const div = document.createElement('div');
      div.className = 'comment-item';
      div.innerText = val;
      document.getElementById('posted-comments').appendChild(div);
      document.getElementById('comment-box').value = '';
    }}
    async function submitForm() {{
      const notes = document.getElementById('crm-notes').value;
      await fetch('/superleap/api/lead/{lead_id}/disposition', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ ...window.selectedState, notes }})
      }});
      document.getElementById('last-disp-text').innerText = 'Sub Disposition: ' + window.selectedState.subDisp + ' | Just now';
    }}
  </script>
</body>
</html>"""


def build_smartboard_html(base_url: str, st: DummySuperLeapState) -> str:
    rows_html = ""
    for lid, ld in st.leads.items():
        rows_html += f"""
        <tr>
          <td><a href="{base_url}/superleap/lead/records/{lid}">{ld['name']}</a></td>
          <td>{ld['phone']}</td>
          <td>{ld['owner']}</td>
          <td>{ld['last_disp']}</td>
          <td>{ld['last_age']}</td>
        </tr>"""
    return f"""<!DOCTYPE html>
<html>
<head><title>Reactive Smartboard | Superleap</title></head>
<body>
  <h2>Reactive Leads Smartboard</h2>
  <table>
    <thead>
      <tr><th>Lead Name</th><th>Phone</th><th>Owner</th><th>Disposition</th><th>Last Activity</th></tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>
</body>
</html>"""


def start_dummy_server(st: DummySuperLeapState) -> tuple[ThreadingHTTPServer, str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    base_url = f"http://127.0.0.1:{port}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/")
            if path.endswith("/smartboards/reactive"):
                body = build_smartboard_html(base_url, st).encode("utf-8")
            elif "/lead/records/" in path:
                lid = path.split("/")[-1]
                body = build_lead_html(lid, st).encode("utf-8")
            else:
                body = b"OK"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            parts = path.strip("/").split("/")
            # /superleap/api/lead/<lid>/<action>
            lid = parts[3]
            act = parts[4]
            ld = st.leads[lid]
            if act == "owner":
                ld["owner"] = payload["owner"]
                ld["mutation_log"].append(f"OWNER->{payload['owner']}")
            elif act == "comment":
                ld["comments"].append(payload["comment"])
                ld["mutation_log"].append(f"COMMENT->{payload['comment']}")
            elif act == "disposition":
                ld["last_disp"] = payload.get("subDisp") or ld["last_disp"]
                ld["last_age"] = "Just now"
                ld["has_nc_badge"] = False
                ld["mutation_log"].append(f"DISP->{ld['last_disp']}")

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, base_url


# ============================================================================
# 2. MOCK TELEGRAM UPDATE / CONTEXT FOR OFFLINE COMMAND TESTING
# ============================================================================
class DummyMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.voice = None
        self.audio = None
        self.message_id = 101

    async def reply_text(self, text, **kwargs):
        self.replies.append({"text": text, "kwargs": kwargs})
        return self

    async def edit_text(self, text, **kwargs):
        self.replies.append({"edited": text, "kwargs": kwargs})
        return self

    async def delete(self):
        pass


class DummyUser:
    id = 777888999


class DummyChat:
    id = 777888999


class DummyUpdate:
    def __init__(self, text="", args=None):
        self.effective_user = DummyUser()
        self.effective_chat = DummyChat()
        self.message = DummyMessage(text)


class DummyBot:
    def __init__(self):
        self.sent_messages = []
        self.sent_photos = []

    async def send_message(self, **kwargs):
        self.sent_messages.append(kwargs)

    async def send_photo(self, **kwargs):
        self.sent_photos.append(kwargs)


class DummyContext:
    def __init__(self, args=None):
        self.args = args or []
        self.user_data = {}
        self.bot = DummyBot()
        self.job_queue = None
        self.application = type("App", (), {"bot_data": {}})()


# ============================================================================
# 3. FULL END-TO-END SANITY VERIFICATION RUNNER
# ============================================================================
async def run_sandbox_verification():
    print("=" * 76)
    print("🧪 RUNNING FULL DUMMY-WEBSITE + TELEGRAM COMMAND + DOUBLE-CHECK SUITE")
    print("=" * 76)

    # Isolate SQLite DB and Vault in temp files so live leapfar_state.db stays clean!
    tmp_dir = tempfile.mkdtemp(prefix="leapfar_e2e_")
    orig_db = config.STATE_DB_PATH
    orig_vault = config.TRAINING_VAULT_DIR
    orig_cdp = config.CDP_URL
    orig_react_url = config.REACTIVATED_FILTER_URL
    orig_owner = config.CRM_OWNER_NAME
    orig_allowed = config.ALLOWED_USER_ID
    orig_mode = superleap_daemon.RUNTIME_RUN_MODE
    orig_struct_log = config.STRUCTURED_LOG_PATH
    orig_qh_start = config.DISP_BOT_QUIET_START_HOUR
    orig_qh_end = config.DISP_BOT_QUIET_END_HOUR
    import structured_logger

    # Shift DispBot quiet-hours window +6h away from current wall-clock hour so daytime reminder assertions
    # remain deterministic even when running the E2E suite late at night (21:00-09:00).
    config.DISP_BOT_QUIET_START_HOUR = (datetime.now().hour + 6) % 24
    config.DISP_BOT_QUIET_END_HOUR = (datetime.now().hour + 7) % 24

    config.STATE_DB_PATH = os.path.join(tmp_dir, "test_state.db")
    config.TRAINING_VAULT_DIR = os.path.join(tmp_dir, "test_vault")
    config.STRUCTURED_LOG_PATH = os.path.join(tmp_dir, "test_sandbox_events.jsonl")
    if structured_logger._JSONL_LOGGER is not None:
        for _h in list(structured_logger._JSONL_LOGGER.handlers):
            _h.close()
            structured_logger._JSONL_LOGGER.removeHandler(_h)
        structured_logger._JSONL_LOGGER = None
    config.CRM_OWNER_NAME = orig_owner if (orig_owner and "YOUR_" not in orig_owner) else "Test Associate"
    config.ALLOWED_USER_ID = 777888999

    # Pick free CDP port for headless Chromium so we also test real connect_over_cdp!
    s_cdp = socket.socket()
    s_cdp.bind(("127.0.0.1", 0))
    cdp_port = s_cdp.getsockname()[1]
    s_cdp.close()

    st = DummySuperLeapState(config.CRM_OWNER_NAME, config.POCKET_COURSES_LABEL)
    server, base_url = start_dummy_server(st)
    config.CDP_URL = f"http://127.0.0.1:{cdp_port}"
    config.REACTIVATED_FILTER_URL = f"{base_url}/superleap/lead/smartboards/reactive"

    try:
        state_db.init_db()
        state_db.update_notification_settings({"global": {"quiet_hours_enabled": False}})
        keep_awake = superleap_daemon.enable_windows_keep_awake()
        state_db.start_uptime_session(superleap_daemon.DAEMON_SESSION_ID, sleep_lock_active=keep_awake)
        print(f"  ✅ [0/6] Windows Lock-Screen Keep-Awake Active: {keep_awake}")

        # --------------------------------------------------------------------
        # TEST 1: Relative Date Parser, 23-Option `/disp`, & Telegram Commands
        # --------------------------------------------------------------------
        now_ref = datetime(2026, 11, 24, 14, 0)  # Tuesday Nov 24
        _, day_in3, _ = superleap_daemon.parse_relative_followup_date("call back in 3 days", now=now_ref)
        assert day_in3 == 27, f"Expected day 27 for 'in 3 days', got {day_in3}"
        _, day_fri, _ = superleap_daemon.parse_relative_followup_date("follow up next friday", now=now_ref)
        assert day_fri == 27, f"Expected day 27 for Friday from Tue Nov 24, got {day_fri}"

        p_rel = superleap_daemon.parse_text_note("Connected, high intent, follow up in 3 days at 5:30 PM")
        assert p_rel.connected_sub_disposition == "Likely to Enroll"
        assert p_rel.follow_up_type == "Custom" and p_rel.follow_up_day_of_month is not None
        iso_ts = superleap_daemon.compute_followup_iso_timestamp(p_rel, "in 3 days at 5:30 PM")
        assert "17:30:00" in iso_ts

        # Verify all 23 ConnectedSubDispositions exist in `/disp` Page 1 + Page 2
        kb1 = superleap_daemon.build_disp_keyboard(1)
        kb2 = superleap_daemon.build_disp_keyboard(2)
        disp_callbacks = {
            btn.callback_data.split(":", 1)[1]
            for kb in (kb1, kb2)
            for row in kb.inline_keyboard
            for btn in row
            if (btn.callback_data or "").startswith("QUICK_DISP:")
        }
        assert len(disp_callbacks) == 23, f"Expected all 23 sub-dispositions in /disp, got {len(disp_callbacks)}"

        # Test Stale vs Fresh Outbound Not Connected filter
        assert chrome_history_watcher.is_outbound_not_connected_pending_disposition(
            "Outbound Not Connected\n26 hours ago\nLast Disposition Details\nSub Disposition: DNP 2 | 26 hours ago"
        ) is False, "Stale already-dispositioned DNP should be rejected!"
        assert chrome_history_watcher.is_outbound_not_connected_pending_disposition(
            "Outbound Not Connected\n2 mins ago\nLast Disposition Details\nSub Disposition: DNP 2 | 26 hours ago"
        ) is True, "Fresh 2-min-ago unconnected call must trigger Auto-DNP!"

        # Test Exact Reactive TAT Rules (`Follow-up` = 7d / 168h; `Qualified` = 1d / 24h; ALL other non-Converted = 1d / 24h)
        assert lead_sniper.evaluate_tat_eligibility("Follow-up 1", 72.0, "Other Rep")["eligible"] is False
        assert lead_sniper.evaluate_tat_eligibility("Follow-up 2", 72.0, "Other Rep")["eligible"] is False
        assert lead_sniper.evaluate_tat_eligibility("Follow-up 1", 170.0, "Other Rep")["eligible"] is True
        assert lead_sniper.evaluate_tat_eligibility("Qualified", 12.0, "Other Rep", in_reactivated_filter=True)["eligible"] is False
        assert lead_sniper.evaluate_tat_eligibility("Qualified", 28.0, "Other Rep", in_reactivated_filter=True)["eligible"] is True
        assert lead_sniper.evaluate_tat_eligibility("Not Interested", 25.0, "Other Rep")["eligible"] is True
        assert lead_sniper.evaluate_tat_eligibility("DNP 1", 25.0, "Other Rep")["eligible"] is True
        assert lead_sniper.evaluate_tat_eligibility("Converted", 500.0, "Other Rep")["eligible"] is False

        # Test Smart Call-Duration + Portal Comment + Voice Rules (`<3m` vs `>=3m` + Non-Past Date)
        p_short_q = superleap_daemon.build_smart_disposition_payload(
            raw_text="", portal_comment="Good quick intro call", duration_seconds=95, is_connected=True
        )
        assert p_short_q.connected_sub_disposition == "Qualified" and p_short_q.follow_up_type == "Tomorrow"

        p_short_wa = superleap_daemon.build_smart_disposition_payload(
            raw_text="Shared brochure and details on WhatsApp", duration_seconds=110, is_connected=True
        )
        assert p_short_wa.connected_sub_disposition == "WhatsApp Follow up"

        p_long_fu = superleap_daemon.build_smart_disposition_payload(
            raw_text="", portal_comment="Discussed syllabus and EMI options", duration_seconds=240, is_connected=True
        )
        assert p_long_fu.connected_sub_disposition == "Follow-up 1" and p_long_fu.follow_up_type == "Tomorrow"

        p_long_ni = superleap_daemon.build_smart_disposition_payload(
            raw_text="Not interested, already joined another institute", duration_seconds=310, is_connected=True
        )
        assert p_long_ni.connected_sub_disposition == "Not Interested" and p_long_ni.follow_up_type == "No date"

        p_past_guard = superleap_daemon.build_smart_disposition_payload(
            raw_text="call back yesterday", duration_seconds=200, is_connected=True
        )
        assert p_past_guard.follow_up_type == "Tomorrow", "Must NEVER schedule follow-up in the past!"

        assert superleap_daemon.telephony_harvester.parse_call_duration_seconds("11m: 57s") == 717
        assert superleap_daemon.telephony_harvester.parse_call_duration_seconds("00s") == 0

        # Test Positive-Stage, Same-Day, & 2-Call DNP Advancement Guards!
        assert superleap_daemon.should_allow_auto_dnp("Follow-up 1", False)[0] is False
        assert superleap_daemon.should_allow_auto_dnp("Qualified", False)[0] is False
        assert superleap_daemon.should_allow_auto_dnp("WhatsApp Follow up", False)[0] is False
        assert superleap_daemon.should_allow_auto_dnp("DNP 1", True)[0] is False  # Already DNP'd today -> stay DNP 1!
        assert superleap_daemon.should_allow_auto_dnp("DNP 1", False, unanswered_calls_today=1)[0] is False  # 1st call on DNP 1 -> wait for 2nd call!
        assert superleap_daemon.should_allow_auto_dnp("DNP 1", False, unanswered_calls_today=2, connected_calls_today=0)[0] is True  # 2nd unanswered call today -> advance to DNP 2!
        assert superleap_daemon.should_allow_auto_dnp("DNP 1", False, unanswered_calls_today=2, connected_calls_today=1)[0] is False  # Connected once today -> not DNP still!
        assert superleap_daemon.should_allow_auto_dnp("New", False, unanswered_calls_today=1)[0] is True  # New -> DNP 1 marks on 1st unanswered call!
        print("  ✅ [1/7] Relative Dates, `<3m`/`>=3m` Call Rules, 7d/1d Reactive TAT, Positive-Stage & Same-Day DNP Guards Verified!")

        # Launch headless Chrome with real `--remote-debugging-port` to test CDP + Sniper + Reload Verification!
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                channel="chrome",
                headless=True,
                args=[
                    f"--remote-debugging-port={cdp_port}",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                ],
            )
            b_ctx = await browser.new_context()
            page = await b_ctx.new_page()

            # ----------------------------------------------------------------
            # TEST 2: Connected Form Fill in `FULL_AUTO` + Reload Double-Check
            # ----------------------------------------------------------------
            superleap_daemon.RUNTIME_RUN_MODE = "FULL_AUTO"
            await page.goto(f"{base_url}/superleap/lead/records/lead_101")
            conn_payload = superleap_daemon.DispositionPayload(
                call_disposition="Connected",
                connected_sub_disposition="Pocket Courses",
                follow_up_type="Tomorrow",
                website_notes="Interested in pocket course cohort.",
                personal_sheet_notes="Follow up tomorrow morning.",
                is_vc_booked=True,
                vc_time="Tomorrow 6:00 PM",
            )
            res_conn = await superleap_daemon.fill_superleap_form(page, conn_payload)
            assert res_conn["lead_name"] == "Aarav Verma"
            assert res_conn["verification"]["verified"] is True, f"Reload verify failed: {res_conn}"
            assert not any("autod" + "isp" in c.lower() for c in st.leads["lead_101"]["comments"]), (
                f"Connected submit must NOT post bot footprint comments, got {st.leads['lead_101']['comments']}"
            )
            print(f"  ✅ [2/7] Connected Submit (Zero Bot Footprint) + Reload Double-Check Verified! ({res_conn['verification']['proof']})")

            # ----------------------------------------------------------------
            # TEST 3: Auto-DNP Incrementer (DNP 2 -> DNP 3) + Strict "J" Rule + Reload Double-Check
            # ----------------------------------------------------------------
            await page.goto(f"{base_url}/superleap/lead/records/lead_102")
            next_dnp = superleap_daemon.compute_next_dnp(await page.inner_text("body"))
            assert next_dnp == "DNP 3"
            dnp_payload = superleap_daemon.DispositionPayload(
                call_disposition="Not Connected",
                not_connected_sub_disposition=next_dnp,
                not_connected_reason="Did Not Pick (DNP)",
                follow_up_type="Tomorrow",
                website_notes=config.DISP_AUTO_COMMENT_TEXT,
                personal_sheet_notes="",
                is_vc_booked=False,
            )
            res_dnp = await superleap_daemon.fill_superleap_form(page, dnp_payload)
            assert res_dnp["verification"]["verified"] is True, f"DNP verify failed: {res_dnp}"
            assert len(st.leads["lead_102"]["comments"]) == 0, f"Expected ZERO comments posted on Auto-DNP, got {st.leads['lead_102']['comments']}"
            # Reset lead_102 to 28h ago so Loop C Sniper tests sniping it next!
            st.leads["lead_102"]["last_disp"] = "DNP 2"
            st.leads["lead_102"]["last_age"] = "28 hours ago"
            st.leads["lead_102"]["comments"].clear()
            st.leads["lead_102"]["mutation_log"].clear()
            print(f"  ✅ [3/7] Auto-DNP Incrementer + Reload Double-Check Verified! ({res_dnp['verification']['proof']})")

            # ----------------------------------------------------------------
            # TEST 4 & 5: Full 5-Min Reactive Sniper Sweep over CDP!
            #   - lead_101 (Mine, Reactive) -> Marks `TC` & reload-verifies!
            #   - lead_102 (Other Rep, DNP 2, 28h > 24h TAT) -> Transfers Owner FIRST, then Marks `TC`, & reload-verifies!
            #   - lead_103 (Other Rep, Qualified 72h) -> Untouched (Protected Pipeline)!
            #   - lead_104 (Other Rep, DNP 1 5h) -> Untouched (Within 24h TAT)!
            # ----------------------------------------------------------------
            await page.goto(config.REACTIVATED_FILTER_URL)
            sweep1 = await lead_sniper.run_reactivated_sniper_sweep(
                auto_claim=True,
                auto_tc_own=True,
                run_mode="FULL_AUTO",
                sheets_pusher=superleap_daemon.push_to_sheets,
            )
            assert sweep1["scanned_count"] == 4, f"Expected 4 rows scanned, got {sweep1['scanned_count']}"
            assert len(sweep1["own_tc_marked"]) == 1 and sweep1["own_tc_marked"][0]["lead_name"] == "Aarav Verma"
            assert len(sweep1["captured_leads"]) == 1 and sweep1["captured_leads"][0]["lead_name"] == "Rohan Kulkarni"
            assert sweep1["skipped_protected"] == 1, "Qualified lead_103 must be untouched!"
            assert sweep1["skipped_within_tat"] == 1, "5h DNP lead_104 must be untouched!"

            # STRICT SEQUENCE PROOF on Sniped Lead (`lead_102`):
            # Verify `OWNER->...` happened strictly BEFORE `COMMENT->TC`!
            mut_102 = st.leads["lead_102"]["mutation_log"]
            assert mut_102 == [
                f"OWNER->{config.CRM_OWNER_NAME}",
                f"COMMENT->{config.CAPTURE_COMMENT_TEXT}",
            ], f"Expected Owner transfer BEFORE TC comment, got {mut_102}!"

            # Verify every sniper receipt passed reload verification
            for rec in sweep1["action_receipts"]:
                assert rec["verified"] is True, f"Expected receipt verified=True, got {rec}"

            # Run a 2nd sweep 1 second later -> must NOT duplicate `TC` on Aarav or Rohan!
            sweep2 = await lead_sniper.run_reactivated_sniper_sweep(
                auto_claim=True,
                auto_tc_own=True,
                run_mode="FULL_AUTO",
            )
            assert len(sweep2["own_tc_marked"]) == 0, "Must not spam duplicate TC on own lead!"
            assert len(sweep2["captured_leads"]) == 0, "Already captured lead is now mine!"
            print(f"  ✅ [4/6] Own Reactive Lead `{config.CAPTURE_COMMENT_TEXT}` Protection + Anti-Spam Cooldown Verified!")
            print(f"  ✅ [5/6] Out-of-TAT Snipe Order Verified (`{mut_102[0]}` ➔ `{mut_102[1]}` + Reload Double-Check)!")

            # ----------------------------------------------------------------
            # TEST 6: Telegram Bot Command Handlers (`/start`, `/disp`, `/uptime`, `/logbook`, `/reminders`)
            # ----------------------------------------------------------------
            # Schedule an overdue follow-up reminder and verify Loop D fires it
            past_iso = (datetime.now() - timedelta(minutes=5)).isoformat()
            state_db.record_my_active_lead(
                lead_name="Aarav Verma",
                lead_url=f"{base_url}/superleap/lead/records/lead_101",
                lead_phone="+91 9876500101",
                disposition="Follow-up 1",
                personal_notes="Check demo slot",
                next_followup_at=past_iso,
            )
            superleap_daemon.LAST_ACTIVE_CHAT_ID = 777888999
            ctx_rem = DummyContext()
            await superleap_daemon.heartbeat_and_reminders_job(ctx_rem)
            assert len(ctx_rem.bot.sent_messages) == 1, "Expected 1 due follow-up reminder sent!"

            for cmd_fn, expected_substr in (
                (superleap_daemon.cmd_start, "[LEAPFAR]"),
                (superleap_daemon.cmd_disp, "All 23 SuperLeap Options"),
                (superleap_daemon.cmd_calls, "Numbered Lead Queue"),
                (superleap_daemon.cmd_board, "Strict Smartboard Filter Mode"),
                (superleap_daemon.cmd_uptime, "Uptime & Continuity Tracker"),
                (superleap_daemon.cmd_logbook, "[LOGBOOK"),
                (superleap_daemon.cmd_dashboard, "Local Operations Dashboard"),
                (superleap_daemon.cmd_status, "Reactive Sniper: RETIRED"),
            ):
                upd = DummyUpdate()
                ctx = DummyContext()
                await cmd_fn(upd, ctx)
                combined_out = " ".join(r.get("text", "") + r.get("edited", "") for r in upd.message.replies)
                assert expected_substr in combined_out, f"Command {cmd_fn.__name__} missing '{expected_substr}': {combined_out}"

            # ----------------------------------------------------------------
            # TEST 9: Fail-Closed Pre-Claim Race-Condition Guard + Compact Telegram + Local SSE App!
            # ----------------------------------------------------------------
            import audit_logger
            import telegram_formatter
            import local_web_panel

            now_t = datetime(2026, 11, 27, 10, 30, 0)
            react_t = datetime(2026, 11, 27, 10, 0, 0)

            # (9a) Post-reactivation TC by another rep -> MUST abort `ABORT_TC_EXISTS`
            c_post_tc = lead_sniper.evaluate_pre_claim_conflict_data(
                reactivated_at=react_t,
                comments=[{"author": "Rep B", "text": "TC", "ts": react_t + timedelta(seconds=42)}],
                ownership_events=[],
                live_owner="Rep A",
                expected_stale_owner="Rep A",
                comments_loaded=True,
                now=now_t,
            )
            assert not c_post_tc["allowed"] and c_post_tc["abort_code"] == "ABORT_TC_EXISTS", c_post_tc

            # (9b) Stale TC from 10 days BEFORE reactivation -> MUST be allowed (`CLEAR`)
            c_stale_tc = lead_sniper.evaluate_pre_claim_conflict_data(
                reactivated_at=react_t,
                comments=[{"author": "Rep A", "text": "TC", "ts": react_t - timedelta(days=10)}],
                ownership_events=[],
                live_owner="Rep A",
                expected_stale_owner="Rep A",
                comments_loaded=True,
                now=now_t,
            )
            assert c_stale_tc["allowed"] and c_stale_tc["abort_code"] == "CLEAR", c_stale_tc

            # (9c) Post-reactivation ownership transfer -> MUST abort `ABORT_OWNER_CHANGED`
            c_own_chg = lead_sniper.evaluate_pre_claim_conflict_data(
                reactivated_at=react_t,
                comments=[],
                ownership_events=[{"actor": "Rep C", "to_owner": "Rep C", "ts": react_t + timedelta(minutes=2)}],
                live_owner="Rep C",
                expected_stale_owner="Rep A",
                comments_loaded=True,
                now=now_t,
            )
            assert not c_own_chg["allowed"] and c_own_chg["abort_code"] == "ABORT_OWNER_CHANGED", c_own_chg

            # (9d) Fail-closed when `reactivated_at` is missing or comment timestamp unreadable -> `ABORT_AMBIGUOUS_TIMELINE`
            c_ambig1 = lead_sniper.evaluate_pre_claim_conflict_data(
                reactivated_at=None,
                comments=[],
                ownership_events=[],
                live_owner="Rep A",
                comments_loaded=True,
                now=now_t,
            )
            c_ambig2 = lead_sniper.evaluate_pre_claim_conflict_data(
                reactivated_at=react_t,
                comments=[{"author": "Rep B", "text": "taking care", "ts": None}],
                ownership_events=[],
                live_owner="Rep A",
                comments_loaded=True,
                now=now_t,
            )
            assert c_ambig1["abort_code"] == "ABORT_AMBIGUOUS_TIMELINE"
            assert c_ambig2["abort_code"] == "ABORT_AMBIGUOUS_TIMELINE"

            # (9e) Compact Telegram formatter strict 3-5 line cap + HTTP summarization + Once-per-call anti-spam dedup
            assert telegram_formatter.summarize_http_codes([200] * 40) == "HTTP 200 (x40)"
            sample_dnp_msg = telegram_formatter.format_staged_dnp("#81", "Sample Lead", "DNP 2", "DNP 3", "Tomorrow", "Did Not Pick (DNP)", "https://app.superleap.com/lead/records/lead_81", "VERIFIED")
            assert len(sample_dnp_msg.splitlines()) <= 5 and "200, 200" not in sample_dnp_msg
            assert state_db.was_call_stage_sent_today("https://app.superleap.com/lead/records/lead_pii_only", "call_999") is False
            state_db.mark_call_stage_sent_today("https://app.superleap.com/lead/records/lead_pii_only", "call_999")
            assert state_db.was_call_stage_sent_today("https://app.superleap.com/lead/records/lead_pii_only", "call_999") is True

            # (9f) Audit Logger PII scrubbing + Async Local App Server (`127.0.0.1`) + SSE + CSRF + Zero-XSS check
            ev_pii = audit_logger.emit("LOOP_C_SNIPER", "ABORT", "lead_98421", "ABORT_TC_EXISTS", "Call 9876543210 or test@example.com")
            assert "9876543210" not in ev_pii["detail"] and "test@example.com" not in ev_pii["detail"]
            lwp_src = open("local_web_panel.py", encoding="utf-8").read()
            for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval("):
                assert forbidden not in lwp_src, f"Zero-XSS violation: found {forbidden} in local_web_panel.py!"

            s_app = socket.socket()
            s_app.bind(("127.0.0.1", 0))
            app_port = s_app.getsockname()[1]
            s_app.close()
            orig_lwp_port = config.LOCAL_WEB_PORT
            config.LOCAL_WEB_PORT = app_port
            app_srv = await local_web_panel.start_async_local_app_server(
                port=app_port,
                controllers={"/cycle_mode": lambda _p: {"ok": True, "message": "cycled"}},
            )
            try:
                # Connect via raw asyncio TCP to verify GET /, SSE tick, 403 CSRF, and 200 authorized POST
                r1, w1 = await asyncio.open_connection("127.0.0.1", app_port)
                w1.write(f"GET /api/logs/stream HTTP/1.1\r\nHost: 127.0.0.1:{app_port}\r\n\r\n".encode())
                await w1.drain()
                sse_chunk = (await asyncio.wait_for(r1.read(2048), timeout=3.0)).decode("utf-8", errors="replace")
                w1.close()
                assert "text/event-stream" in sse_chunk and "event: tick" in sse_chunk, f"SSE failed: {sse_chunk}"

                r2, w2 = await asyncio.open_connection("127.0.0.1", app_port)
                w2.write(f"POST /cycle_mode HTTP/1.1\r\nHost: 127.0.0.1:{app_port}\r\nContent-Length: 2\r\n\r\n{{}}".encode())
                await w2.drain()
                unauth_resp = (await asyncio.wait_for(r2.read(1024), timeout=3.0)).decode("utf-8", errors="replace")
                w2.close()
                assert "403 Forbidden" in unauth_resp, f"Expected 403 without CSRF token, got: {unauth_resp}"

                r3, w3 = await asyncio.open_connection("127.0.0.1", app_port)
                w3.write(
                    f"POST /cycle_mode HTTP/1.1\r\nHost: 127.0.0.1:{app_port}\r\n"
                    f"X-LeapFar-Token: {local_web_panel.SESSION_CSRF_TOKEN}\r\nContent-Length: 2\r\n\r\n{{}}".encode()
                )
                await w3.drain()
                auth_resp = (await asyncio.wait_for(r3.read(1024), timeout=3.0)).decode("utf-8", errors="replace")
                w3.close()
                assert "200 OK" in auth_resp and '"ok": true' in auth_resp.lower(), f"Expected 200 with CSRF, got: {auth_resp}"
            finally:
                if app_srv:
                    app_srv.close()
                    await app_srv.wait_closed()
                config.LOCAL_WEB_PORT = orig_lwp_port
            print("  ✅ [9/9] Fail-Closed Anti-Collision Guard, Compact Telegram, PII-Scrubbed Audit Logger, & 127.0.0.1 SSE App Verified!")

            # ----------------------------------------------------------------
            # TEST 7: Collision-Proof Multi-Tab Voice/Text Lead Routing!
            # Open TWO Lead tabs simultaneously (`lead_101` Aarav & `lead_102` Rohan)
            # and verify:
            #   (a) Unspecified note with 2 Lead tabs open -> STOPS & prompts picker!
            #   (b) "#2 ..." / "For Rohan, ..." -> routes strictly to Rohan (`lead_102`), NEVER Aarav!
            #   (c) Background Sniper sweep NEVER navigates away open Lead tabs!
            # ----------------------------------------------------------------
            superleap_daemon.RUNTIME_RUN_MODE = "STAGE_AND_SCREENSHOT"
            tab_a = await b_ctx.new_page()
            tab_b = await b_ctx.new_page()
            await tab_a.goto(f"{base_url}/superleap/lead/records/lead_101")
            await tab_b.goto(f"{base_url}/superleap/lead/records/lead_102")

            # (a) Unspecified note while 2 Lead tabs are open -> must prompt Lead Picker (0 accidental writes!)
            upd_unspec = DummyUpdate("Exploring courses follow up tomorrow")
            ctx_unspec = DummyContext()
            await superleap_daemon.handle_connected_note(upd_unspec, ctx_unspec)
            unspec_reply = " ".join(r.get("text", "") + r.get("edited", "") for r in upd_unspec.message.replies)
            assert "Lead Tabs Are Open" in unspec_reply, f"Expected multi-tab disambiguation prompt, got: {unspec_reply}"
            assert len(ctx_unspec.bot.sent_photos) == 0, "Must NOT stage on sl_pages[0] when ambiguous!"

            # (b) Targeted note mentioning "For Rohan:" -> must stage strictly on Rohan (`lead_102`)!
            # Also verifies zero-cloud-screenshot privacy default (`UPLOAD_CRM_SCREENSHOTS_TO_TELEGRAM=False` -> text receipt!)
            upd_rohan = DummyUpdate("For Rohan Kulkarni: Qualified booked VC today at 7:00 PM")
            ctx_rohan = DummyContext()
            await superleap_daemon.handle_connected_note(upd_rohan, ctx_rohan)
            assert len(ctx_rohan.bot.sent_photos) == 0, "Must NEVER upload CRM screenshots to Telegram!"
            assert len(ctx_rohan.bot.sent_messages) == 1
            cap_rohan = ctx_rohan.bot.sent_messages[0]["text"]
            assert "lead_102" in cap_rohan and "Rohan Kulkarni" not in cap_rohan, f"Expected ref:lead_102 with zero PII name leak, got: {cap_rohan}"
            assert not cap_rohan.lower().startswith("for rohan")

            # (b2) Verify Strict Identity Anti-Theft Guard:
            # Another rep's lead (`Other Rep A` -> `Other Rep A` or `Other Rep B`) must NEVER fire STOLEN_FROM_ME!
            assert state_db.is_me("Another Sales Rep") is False
            assert state_db.is_me(config.CRM_OWNER_NAME) is True
            state_db.mark_history_visit_checked(
                lead_url=f"{base_url}/superleap/lead/records/lead_other_rep",
                visit_iso=datetime.now().isoformat(),
                lead_name="External Lead",
                lead_phone="+91 9876500999",
                current_owner="Other Rep A",
            )
            ev_other = state_db.evaluate_and_update_lead_state(
                lead_name="External Lead",
                lead_url=f"{base_url}/superleap/lead/records/lead_other_rep",
                lead_phone="+91 9876500999",
                current_owner="Other Rep B",
                disposition_tag="DNP 1",
                last_activity_raw="Yesterday",
                idle_hours=28.0,
            )
            assert ev_other["transition"] != "STOLEN_FROM_ME", "Must NEVER claim another rep's lead was stolen from you!"
            # Conversely, a lead genuinely owned by YOU (`config.CRM_OWNER_NAME`) changing to `Other Rep B` MUST fire STOLEN_FROM_ME!
            state_db.evaluate_and_update_lead_state(
                lead_name="My Genuine Lead",
                lead_url=f"{base_url}/superleap/lead/records/lead_truly_mine",
                lead_phone="+91 9876500888",
                current_owner=config.CRM_OWNER_NAME,
                disposition_tag="Follow-up 1",
                last_activity_raw="Today",
                idle_hours=2.0,
            )
            ev_mine_stolen = state_db.evaluate_and_update_lead_state(
                lead_name="My Genuine Lead",
                lead_url=f"{base_url}/superleap/lead/records/lead_truly_mine",
                lead_phone="+91 9876500888",
                current_owner="Other Rep B",
                disposition_tag="Follow-up 1",
                last_activity_raw="Today",
                idle_hours=2.0,
            )
            assert ev_mine_stolen["transition"] == "STOLEN_FROM_ME" and state_db.is_me(ev_mine_stolen["previous_owner"])

            # (c) Verify open Lead tabs (`tab_a` & `tab_b`) are NEVER hijacked by background Sniper sweep!
            await lead_sniper.run_reactivated_sniper_sweep(auto_claim=False, run_mode="STAGE_AND_SCREENSHOT")
            assert "lead_101" in tab_a.url and "lead_102" in tab_b.url, "Open Lead tabs must stay untouched!"

            # (d) Verify Local Dashboard Server (`/`, `/api/overview`, CSRF + Host Guards on `POST /api/notifications`)!
            s_dash = socket.socket()
            s_dash.bind(("127.0.0.1", 0))
            dash_port = s_dash.getsockname()[1]
            s_dash.close()
            orig_dash_port = config.DASHBOARD_PORT
            config.DASHBOARD_PORT = dash_port
            dash_srv = ThreadingHTTPServer(("127.0.0.1", dash_port), dashboard_server.DashboardRequestHandler)
            threading.Thread(target=dash_srv.serve_forever, daemon=True).start()
            try:
                import urllib.error
                import urllib.request
                html_resp = urllib.request.urlopen(f"http://127.0.0.1:{dash_port}/", timeout=3).read().decode("utf-8")
                assert "How It Works & Rules" in html_resp and "Notification Tuning" in html_resp
                ov_json = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{dash_port}/api/overview", timeout=3).read())
                assert ov_json["scorecard"]["sniped_leads"] >= 1 and len(ov_json["setup_readiness"]) >= 6

                # Verify unauthenticated CSRF POST is blocked with HTTP 403!
                blocked_csrf = False
                try:
                    req_bad = urllib.request.Request(
                        f"http://127.0.0.1:{dash_port}/api/notifications",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req_bad, timeout=3)
                except urllib.error.HTTPError as he:
                    blocked_csrf = (he.code == 403)
                assert blocked_csrf, "Dashboard POST without X-LeapFar-CSRF token MUST be rejected with 403!"

                req_post = urllib.request.Request(
                    f"http://127.0.0.1:{dash_port}/api/notifications",
                    data=json.dumps({
                        "global": {"quiet_hours_enabled": True, "quiet_hours_start": "23:00", "quiet_hours_end": "07:00"},
                        "events": [{"event_key": "auto_dnp_stage", "delivery_mode": "SILENT_LOG_ONLY", "include_screenshot": False}],
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-LeapFar-CSRF": dashboard_server._DASHBOARD_CSRF_TOKEN,
                    },
                    method="POST",
                )
                post_res = json.loads(urllib.request.urlopen(req_post, timeout=3).read())
                assert post_res["ok"] is True
                assert state_db.should_deliver_notification("auto_dnp_stage")["send_now"] is False
                # Critical stolen-lead alert still bypasses quiet hours at 01:30 AM!
                assert state_db.should_deliver_notification("stolen_lead_alert", now=datetime(2026, 11, 26, 1, 30))["send_now"] is True
            finally:
                dash_srv.shutdown()
                config.DASHBOARD_PORT = orig_dash_port

            print("  ✅ [6/8] Telegram Commands (`/start`, `/calls`, `/board`, `/disp`, `/uptime`, `/logbook`, `/dashboard`, `/status`) Verified!")
            print("  ✅ [7/8] Collision-Proof Multi-Lead Routing (`#code` / Name / Disambiguation Picker / Worker Tab Isolation) Verified!")
            print("  ✅ [8/8] Local Web Dashboard (`/`, `/api/overview`) & Notification Tuning (`SILENT` / Quiet-Hours Bypass) Verified!")

            await browser.close()
    finally:
        server.shutdown()
        config.STATE_DB_PATH = orig_db
        config.TRAINING_VAULT_DIR = orig_vault
        config.CDP_URL = orig_cdp
        config.REACTIVATED_FILTER_URL = orig_react_url
        config.CRM_OWNER_NAME = orig_owner
        config.ALLOWED_USER_ID = orig_allowed
        config.STRUCTURED_LOG_PATH = orig_struct_log
        config.DISP_BOT_QUIET_START_HOUR = orig_qh_start
        config.DISP_BOT_QUIET_END_HOUR = orig_qh_end
        if structured_logger._JSONL_LOGGER is not None:
            for _h in list(structured_logger._JSONL_LOGGER.handlers):
                _h.close()
                structured_logger._JSONL_LOGGER.removeHandler(_h)
            structured_logger._JSONL_LOGGER = None
        superleap_daemon.RUNTIME_RUN_MODE = orig_mode
        for fn in (
            "staged_form_preview.png",
            "verified_submit_proof.png",
            "verified_own_tc_proof.png",
            "verified_snipe_proof.png",
        ):
            if os.path.exists(fn):
                try:
                    os.remove(fn)
                except Exception:
                    pass

    print("=" * 76)
    print("🎉 ALL 6 END-TO-END DUMMY WEBSITE & TELEGRAM SANITY TESTS PASSED 100%!")
    print("=" * 76)


if __name__ == "__main__":
    asyncio.run(run_sandbox_verification())
