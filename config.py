"""
Central configuration & Exact SuperLeap Schema (`config.py`)
------------------------------------------------------------
Maps 1-to-1 with the SuperLeap UI modals:
  - Call Disposition: "Connected" | "Not Connected"
  - Call Sub Disposition: 23 Connected options (with 'Search here' input) + 8 Not Connected options (DNP 1..5)
  - Follow Up Date Modal: "Today" | "Tomorrow" | "No date" | Custom Calendar Grid (1..31) + "Ok" button
  - Reason For Call Not Connected: 5 exact dropdown options
"""

import os
from typing import Literal
from dotenv import load_dotenv

load_dotenv()

# ============================================================================
# 1. ENVIRONMENT SETTINGS (Loaded from .env)
# ============================================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0").strip() or "0")

AI_PROVIDER = os.getenv("AI_PROVIDER", "local_rules").strip().lower()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b").strip()
TRAINING_VAULT_DIR = os.getenv("TRAINING_VAULT_DIR", "training_vault").strip()

APPS_SCRIPT_WEBHOOK_URL = os.getenv("APPS_SCRIPT_WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
CDP_URL = os.getenv("CDP_URL", "http://localhost:9222").strip()

# 3-Stage Safety Switch: "NETWORK_BLOCKED" | "STAGE_AND_SCREENSHOT" | "FULL_AUTO"
RunModeType = Literal["NETWORK_BLOCKED", "STAGE_AND_SCREENSHOT", "FULL_AUTO"]
RUN_MODE: str = os.getenv("RUN_MODE", "STAGE_AND_SCREENSHOT").strip().upper()
if RUN_MODE not in ("NETWORK_BLOCKED", "STAGE_AND_SCREENSHOT", "FULL_AUTO"):
    RUN_MODE = "STAGE_AND_SCREENSHOT"

DRY_RUN = RUN_MODE != "FULL_AUTO"
AUTOMATION_MODE = os.getenv("AUTOMATION_MODE", "dom").strip().lower()

# Loop A: 15-Minute Outbound Not Connected (Auto-DNP Increment) Watcher
DNP_WATCHER_ENABLED = os.getenv("DNP_WATCHER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "900").strip() or "900")
SUPERLEAP_FILTER_URL = os.getenv(
    "SUPERLEAP_FILTER_URL", "https://app.superleap.com/leads?filter=outbound_not_connected"
).strip()
POCKET_COURSES_LABEL = os.getenv("POCKET_COURSES_LABEL", "Pocket Courses").strip()

# Loop C: 24/7 (Every 15 Mins) Reactivated Lead Sniper settings
CRM_OWNER_NAME = os.getenv("CRM_OWNER_NAME", "").strip()
SNIPER_ENABLED = os.getenv("SNIPER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
SNIPER_INTERVAL_MINUTES = int(os.getenv("SNIPER_INTERVAL_MINUTES", "15").strip() or "15")
SNIPER_AUTO_CLAIM = os.getenv("SNIPER_AUTO_CLAIM", "false").strip().lower() in ("true", "1", "yes")
CAPTURE_COMMENT_TEXT = os.getenv("CAPTURE_COMMENT_TEXT", "TC").strip() or "TC"
REACTIVATED_FILTER_NAME = os.getenv("REACTIVATED_FILTER_NAME", "Reactivated").strip()
REACTIVATED_FILTER_URL = os.getenv("REACTIVATED_FILTER_URL", "").strip()
STATE_DB_PATH = os.getenv("STATE_DB_PATH", "leapfar_state.db").strip()

# URL substring used to identify the active SuperLeap tab in Chrome
SUPERLEAP_URL_MATCH = "superleap"


# ============================================================================
# 2. STRICT SUPERLEAP UI SCHEMA (Mapped from Real UI Modals)
# ============================================================================
ConnectedSubDisposition = Literal[
    "Follow-up 1",
    "Follow-up 2",
    "Qualified",
    "Agreed to Enroll",
    "Likely to Enroll",
    "Pipeline",
    "Language Barrier",
    "Junk",
    "Invalid",
    "WhatsApp Follow up",
    "Did Not Apply",
    "Classroom Lead",
    "Financial Issues",
    "Not Interested",
    "Dormant",
    "Thought Free",
    "Exploring Courses",
    "Pocket Courses",
    "Not Aware of the Course",
    "Not Looking for the Course",
    "Enroll Later",
    "DND",
    "Not Eligible",
]

NotConnectedSubDisposition = Literal[
    "DNP 1",
    "DNP 2",
    "DNP 3",
    "DNP 4",
    "DNP 5",
    "Not Reachable",
    "Not Responding 1",
    "Not Responding 2",
]

NotConnectedReason = Literal[
    "Call Rejected / Disconnected By User",
    "Switched Off / No Network",
    "Number Busy",
    "Did Not Pick (DNP)",
    "Invalid / Wrong Number",
]

# Legacy alias for backwards compatibility
DispositionType = ConnectedSubDisposition

SUPERLEAP_SELECTORS = {
    "lead_name_header": "h1, .lead-name, [data-testid='lead-name'], .lead-title, header h2",
    "lead_phone": "[data-testid='lead-phone'], a[href^='tel:'], .lead-phone",
    "notes_box": "textarea, [placeholder*='note' i], [placeholder*='comment' i], [placeholder*='remark' i]",
    "submit_button_name": "Submit Form",
}


# ============================================================================
# 3. 24/7 REACTIVATED LEAD SNIPER & TAT RULES (Mapped to Exact Superleap Tags)
# ============================================================================

# Tags/Stages that mean someone has ALREADY pipelined the lead -> NEVER TOUCH!
PROTECTED_PIPELINE_TAGS = [
    "pipeline",
    "pipelined",
    "qualified",
    "agreed to enroll",
    "likely to enroll",
    "vc scheduled",
    "vc booked",
    "vc done",
    "vc completed",
    "payment link",
    "enrolled",
    "converted",
]

# DNP / Not Connected tags -> TAT is 24 hours
DNP_TAGS = [
    "dnp 1",
    "dnp 2",
    "dnp 3",
    "dnp 4",
    "dnp 5",
    "dnp",
    "did not pick",
    "not reachable",
    "not responding 1",
    "not responding 2",
    "not responding",
    "not connected",
    "outbound not connected",
    "switched off",
    "number busy",
    "call rejected",
    "rnr",
]
DNP_TAT_HOURS = 24.0

# Follow-Up / Connected Callback tags -> TAT is 7 days (168 hours)
FOLLOWUP_TAGS = [
    "follow-up 1",
    "follow-up 2",
    "follow up",
    "whatsapp follow up",
    "exploring courses",
    "pocket courses",
    "enroll later",
    "classroom lead",
    "financial issues",
    "callback",
]
FOLLOWUP_TAT_HOURS = 7 * 24.0  # 168 hours

# Negative / Dormant labels -> Ignored on normal lists, BUT if the lead is inside the
# "Reactivated" filter, it means the lead came back to life!
NEGATIVE_TAGS = [
    "not interested",
    "junk",
    "invalid",
    "language barrier",
    "did not apply",
    "dormant",
    "thought free",
    "not aware of the course",
    "not looking for the course",
    "dnd",
    "not eligible",
    "wrong number",
]
REACTIVATED_NEGATIVE_TAT_HOURS = 24.0

CUSTOM_TAG_TAT_HOURS = {
    "new": 4.0,
    "fresh": 4.0,
    "unassigned": 0.0,
    "reactivated": 24.0,
}

SNIPER_SELECTORS = {
    "saved_filter_trigger": "[data-testid*='filter' i], button:has-text('Filter'), button:has-text('Saved'), .saved-filters",
    "lead_row": "tbody tr, [role='row'], .lead-row, [data-testid*='lead-row' i]",
    "owner_dropdown_trigger": "[data-testid*='owner' i], [aria-label*='Owner' i], .owner-select, .assignee-select, td[data-column='owner']",
    "lead_page_owner_trigger": "[data-testid*='owner' i], [aria-label*='Owner' i], label:has-text('Owner') + div, label:has-text('Assigned') + div",
    # Selectors for writing "TC" in the lead's comments/notes when capturing an out-of-TAT reactivated lead
    "lead_comment_input": "textarea[placeholder*='comment' i], textarea[placeholder*='note' i], input[placeholder*='comment' i], [contenteditable='true'], textarea",
    "lead_comment_submit": "button:has-text('Post'), button:has-text('Add Comment'), button:has-text('Comment'), button:has-text('Save'), button:has-text('Send'), button[type='submit']",
}
