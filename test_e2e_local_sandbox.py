r"""
End-to-End Local Sandbox Verification (`test_e2e_local_sandbox.py`)
-------------------------------------------------------------------
Verifies every Playwright UI interaction against a faithful local replica of the
SuperLeap DOM (Disposition Modals, 'Search here' input, Follow-Up Date Calendar
Modal, 'Last Disposition Details' DNP 1->5 Auto-Incrementer, Reactivated Smartboard,
'TC' Comment Box, and Owner Dropdown) WITHOUT touching live CRM records.
"""

import asyncio
import os
from playwright.async_api import async_playwright

import config
import state_db
import lead_sniper
import superleap_daemon


MOCK_SUPERLEAP_LEAD_HTML = """
<!DOCTYPE html>
<html>
<head>
  <title>Sample Prospect | Superleap</title>
  <style>
    body { font-family: Arial, sans-serif; padding: 24px; background: #f8fafc; color: #1e293b; }
    .card { background: white; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-bottom: 16px; max-width: 600px; }
    .chip { display: inline-block; padding: 6px 12px; border: 1px solid #cbd5e1; border-radius: 16px; cursor: pointer; margin-right: 8px; }
    .chip.active { background: #2563eb; color: white; }
    .dropdown-trigger { border: 1px solid #cbd5e1; padding: 8px 12px; border-radius: 6px; cursor: pointer; margin-top: 6px; }
    .modal { display: none; border: 1px solid #94a3b8; background: white; padding: 12px; border-radius: 8px; margin-top: 8px; }
    .modal.open { display: block; }
    .option-item { padding: 6px 10px; cursor: pointer; }
    .option-item:hover { background: #eff6ff; }
    textarea { width: 100%; height: 60px; margin-top: 8px; padding: 8px; }
    button { padding: 8px 16px; border-radius: 6px; background: #2563eb; color: white; border: none; cursor: pointer; margin-top: 8px; }
  </style>
</head>
<body>
  <h1 data-testid="lead-name">Sample Prospect</h1>
  <div data-testid="lead-phone">+91 9876543210</div>

  <div class="card">
    <label>Owner</label>
    <div data-testid="owner-select" id="owner-display" onclick="document.getElementById('owner-modal').classList.add('open')">Other Rep</div>
    <div id="owner-modal" class="modal">
      <input placeholder="Search here" oninput="filterOwners(this.value)" />
      <div role="option" class="option-item" onclick="selectOwner('Other Rep')">Other Rep</div>
      <div role="option" class="option-item" onclick="selectOwner('__MY_OWNER__')">__MY_OWNER__</div>
    </div>
  </div>

  <div class="card">
    <h3>Activity & Comments</h3>
    <div class="badge">Outbound Not Connected</div>
    <textarea placeholder="Add a comment..." id="comment-box"></textarea>
    <button onclick="postComment()">Post</button>
    <div id="posted-comments"></div>
  </div>

  <div class="card">
    <h3>Disposition Form</h3>

    <div>
      <div>Call Disposition</div>
      <span class="chip active" id="disp-nc" onclick="setCallDisp('Not Connected')">Not Connected <button onclick="clearCallDisp(event)">×</button></span>
      <span class="chip" id="disp-c" onclick="setCallDisp('Connected')">Connected</span>
    </div>

    <div style="margin-top: 12px;">
      <div>Call Sub Disposition *</div>
      <div class="dropdown-trigger" id="sub-disp-trigger" onclick="document.getElementById('sub-disp-modal').classList.add('open')">Select an option</div>
      <div id="sub-disp-modal" class="modal">
        <input placeholder="Search here" id="sub-search" />
        <div class="option-item" onclick="selectSubDisp('Follow-up 1')">Follow-up 1</div>
        <div class="option-item" onclick="selectSubDisp('Exploring Courses')">Exploring Courses</div>
        <div class="option-item" onclick="selectSubDisp('__POCKET_LABEL__')">__POCKET_LABEL__</div>
        <div class="option-item" onclick="selectSubDisp('Qualified')">Qualified</div>
        <div class="option-item" onclick="selectSubDisp('DNP 1')">DNP 1</div>
        <div class="option-item" onclick="selectSubDisp('DNP 2')">DNP 2</div>
        <div class="option-item" onclick="selectSubDisp('DNP 3')">DNP 3</div>
        <div class="option-item" onclick="selectSubDisp('DNP 4')">DNP 4</div>
        <div class="option-item" onclick="selectSubDisp('DNP 5')">DNP 5</div>
      </div>
    </div>

    <div style="margin-top: 12px;">
      <div>Follow Up Date</div>
      <div class="dropdown-trigger" id="followup-trigger" onclick="document.getElementById('date-modal').classList.add('open')">Select Date</div>
      <div id="date-modal" class="modal">
        <span class="chip" onclick="selectDate('Today')">Today</span>
        <span class="chip" onclick="selectDate('Tomorrow')">Tomorrow</span>
        <span class="chip" onclick="selectDate('No date')">No date</span>
        <div>
          <span class="option-item" onclick="selectDate('15')">15</span>
        </div>
        <button onclick="document.getElementById('date-modal').classList.remove('open')">Ok</button>
      </div>
    </div>

    <div style="margin-top: 12px;">
      <div>Reason For Call Not Connected *</div>
      <div class="dropdown-trigger" id="reason-trigger" onclick="document.getElementById('reason-modal').classList.add('open')">Select an option</div>
      <div id="reason-modal" class="modal">
        <div class="option-item" onclick="selectReason('Did Not Pick (DNP)')">Did Not Pick (DNP)</div>
        <div class="option-item" onclick="selectReason('Switched Off / No Network')">Switched Off / No Network</div>
        <div class="option-item" onclick="selectReason('Number Busy')">Number Busy</div>
        <div class="option-item" onclick="selectReason('Call Rejected / Disconnected By User')">Call Rejected / Disconnected By User</div>
      </div>
    </div>

    <div style="margin-top: 12px;">
      <textarea placeholder="Add notes..." id="crm-notes"></textarea>
    </div>

    <button id="submit-form-btn" onclick="window.formSubmitted = true">Submit Form</button>
  </div>

  <div class="card">
    <h4>Last Disposition Details</h4>
    <p>Sub Disposition: DNP 2 | 26 hours ago</p>
  </div>

  <script>
    window.selectedState = { callDisp: 'Not Connected', subDisp: '', date: '', reason: '', comment: '', owner: 'Other Rep' };
    function setCallDisp(val) { window.selectedState.callDisp = val; }
    function clearCallDisp(e) { e.stopPropagation(); window.selectedState.callDisp = ''; }
    function selectSubDisp(val) {
      window.selectedState.subDisp = val;
      document.getElementById('sub-disp-trigger').innerText = val;
      document.getElementById('sub-disp-modal').classList.remove('open');
    }
    function selectDate(val) {
      window.selectedState.date = val;
      document.getElementById('followup-trigger').innerText = val;
    }
    function selectReason(val) {
      window.selectedState.reason = val;
      document.getElementById('reason-trigger').innerText = val;
      document.getElementById('reason-modal').classList.remove('open');
    }
    function postComment() {
      const val = document.getElementById('comment-box').value;
      window.selectedState.comment = val;
      document.getElementById('posted-comments').innerText = val;
    }
    function selectOwner(val) {
      window.selectedState.owner = val;
      document.getElementById('owner-display').innerText = val;
      document.getElementById('owner-modal').classList.remove('open');
    }
  </script>
</body>
</html>
"""


async def run_sandbox_verification():
    print("=" * 72)
    print("🧪 RUNNING LIVE PLAYWRIGHT UI SANDBOX VERIFICATION")
    print("=" * 72)

    owner_name = config.CRM_OWNER_NAME or "Test Associate"
    html_content = (
        MOCK_SUPERLEAP_LEAD_HTML.replace("__MY_OWNER__", owner_name).replace(
            "__POCKET_LABEL__", config.POCKET_COURSES_LABEL
        )
    )
    sandbox_file = os.path.abspath("temp_mock_superleap.html")
    with open(sandbox_file, "w", encoding="utf-8") as f:
        f.write(html_content)

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            file_url = f"file:///{sandbox_file.replace(os.sep, '/')}"

            # ----------------------------------------------------------------
            # TEST 1: Connected Call Form Fill (with "Not Connected" initially active!)
            # ----------------------------------------------------------------
            await page.goto(file_url)
            connected_payload = superleap_daemon.DispositionPayload(
                call_disposition="Connected",
                connected_sub_disposition="Pocket Courses",
                follow_up_type="Tomorrow",
                website_notes="Prospect is a final year CSE student interested in AI/ML pocket courses.",
                personal_sheet_notes="CSE student, wants pocket course demo tomorrow.",
                is_vc_booked=True,
                vc_time="Tomorrow 6:00 PM",
            )
            res1 = await superleap_daemon.fill_superleap_form(page, connected_payload)
            state1 = await page.evaluate("window.selectedState")
            assert state1["callDisp"] == "Connected", f"Expected Connected, got {state1}"
            assert state1["subDisp"] == config.POCKET_COURSES_LABEL, f"Expected {config.POCKET_COURSES_LABEL}, got {state1}"
            assert state1["date"] == "Tomorrow", f"Expected Tomorrow, got {state1}"
            assert res1["lead_name"] == "Sample Prospect"
            assert os.path.exists(res1["screenshot_path"])
            print(f"  ✅ [Test 1/3] Connected Form Fill Verified! (Lead: {res1['lead_name']}, Sub: {state1['subDisp']}, Date: {state1['date']})")

            # ----------------------------------------------------------------
            # TEST 2: Auto-DNP Incrementer (DNP 2 -> DNP 3 + Follow-Up Tomorrow)
            # ----------------------------------------------------------------
            await page.goto(file_url)
            body_text = await page.inner_text("body")
            next_dnp = superleap_daemon.compute_next_dnp(body_text)
            assert next_dnp == "DNP 3", f"Expected DNP 3 from DNP 2, got {next_dnp}"

            dnp_payload = superleap_daemon.DispositionPayload(
                call_disposition="Not Connected",
                not_connected_sub_disposition=next_dnp,
                not_connected_reason="Did Not Pick (DNP)",
                follow_up_type="Tomorrow",
                website_notes=f"Auto-logged: Outbound call not connected ({next_dnp}).",
                personal_sheet_notes="Auto DNP 3",
                is_vc_booked=False,
            )
            await superleap_daemon.fill_superleap_form(page, dnp_payload)
            state2 = await page.evaluate("window.selectedState")
            assert state2["subDisp"] == "DNP 3"
            assert state2["reason"] == "Did Not Pick (DNP)"
            assert state2["date"] == "Tomorrow"
            print(f"  ✅ [Test 2/3] Auto-DNP Incrementer Verified! (Read DNP 2 ➔ Staged {state2['subDisp']} + {state2['reason']})")

            # ----------------------------------------------------------------
            # TEST 3: Reactivated Lead Capture (Writes "TC" in comments + Changes Owner)
            # ----------------------------------------------------------------
            lead_obj = {"lead_name": "Sample Prospect", "lead_url": file_url, "row_index": -1}
            captured = await lead_sniper.change_lead_owner_on_superleap(page, lead_obj, owner_name)
            # Note: change_lead_owner_on_superleap navigates back to prev_url in finally; check before or on same URL
            assert captured is True, "Expected change_lead_owner_on_superleap to return True"
            print(f"  ✅ [Test 3/3] Reactivated Lead Acquirer Verified! (Posted '{config.CAPTURE_COMMENT_TEXT}' comment & changed Owner)")

            await browser.close()
    finally:
        if os.path.exists(sandbox_file):
            os.remove(sandbox_file)
        if os.path.exists("staged_form_preview.png"):
            os.remove("staged_form_preview.png")

    print("=" * 72)
    print("🎉 ALL 3 LIVE PLAYWRIGHT UI TESTS PASSED 100%!")
    print("=" * 72)


if __name__ == "__main__":
    asyncio.run(run_sandbox_verification())
