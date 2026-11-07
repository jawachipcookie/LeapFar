"""
Central configuration & SuperLeap customization file.
When you inspect SuperLeap later, you only need to update the constants in Section 2 below!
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
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
APPS_SCRIPT_WEBHOOK_URL = os.getenv("APPS_SCRIPT_WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
CDP_URL = os.getenv("CDP_URL", "http://localhost:9222").strip()

# "dom" (fills UI inputs via Playwright) or "fetch" (sends internal API request via page.evaluate)
AUTOMATION_MODE = os.getenv("AUTOMATION_MODE", "dom").strip().lower()

# Safety switch: if True, fills the SuperLeap form on screen but does NOT click Save
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in ("true", "1", "yes")

# 24/7 Hourly Reactivated Lead Sniper settings
CRM_OWNER_NAME = os.getenv("CRM_OWNER_NAME", "").strip()
SNIPER_ENABLED = os.getenv("SNIPER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
SNIPER_INTERVAL_MINUTES = int(os.getenv("SNIPER_INTERVAL_MINUTES", "60").strip() or "60")
SNIPER_AUTO_CLAIM = os.getenv("SNIPER_AUTO_CLAIM", "false").strip().lower() in ("true", "1", "yes")
REACTIVATED_FILTER_NAME = os.getenv("REACTIVATED_FILTER_NAME", "Reactivated").strip()
REACTIVATED_FILTER_URL = os.getenv("REACTIVATED_FILTER_URL", "").strip()
STATE_DB_PATH = os.getenv("STATE_DB_PATH", "leapfar_state.db").strip()


# ============================================================================
# 2. SUPERLEAP CUSTOMIZATION (Update these after running `recon_superleap.py`)
# ============================================================================

# URL substring used to identify the active SuperLeap tab in Chrome
SUPERLEAP_URL_MATCH = "superleap"

# Replace/edit these strings with the EXACT text options in your SuperLeap Disposition dropdown:
DispositionType = Literal[
    "Connected - Interested",
    "VC Scheduled",
    "Follow Up / Callback",
    "RNR (Ring No Response)",
    "Switch Off / Not Reachable",
    "Busy / Cut the Call",
    "Not Interested",
    "Invalid / Wrong Number",
    "Already Enrolled / Duplicate",
]

# DOM Selectors for SuperLeap (Used when AUTOMATION_MODE="dom")
SUPERLEAP_SELECTORS = {
    # CSS selector(s) to scrape the Lead's Name from the top of the page
    "lead_name_header": "h1, [data-testid='lead-name'], .lead-name, .lead-title, header h2",

    # CSS selector(s) to scrape the Lead's Phone/Email if needed (optional)
    "lead_phone": "[data-testid='lead-phone'], a[href^='tel:'], .lead-phone",

    # Label or selector for the Disposition dropdown trigger
    "disposition_label": "Disposition",
    "disposition_fallback_selector": "[name*='disposition' i], [placeholder*='Disposition' i], [data-testid*='disposition' i]",

    # Placeholder or selector for Call Notes textarea
    "notes_placeholder": "Add notes",
    "notes_fallback_selector": "textarea, [name*='note' i], [placeholder*='note' i], [placeholder*='remark' i]",

    # Follow-up date & time input selectors
    "followup_date_selector": "input[type='date'], input[type='datetime-local'], [placeholder*='Follow' i], [name*='follow' i]",
    "followup_time_selector": "input[type='time'], [placeholder*='Time' i]",

    # Submit / Save button text
    "save_button_text": "Save",
    "save_button_fallback_selector": "button[type='submit'], button:has-text('Save'), button:has-text('Submit'), button:has-text('Update')",
}

# Optional: Internal API Fetch Replay template (Used when AUTOMATION_MODE="fetch")
# Run `python recon_superleap.py` and submit 1 disposition manually to auto-capture these!
SUPERLEAP_FETCH_CONFIG = {
    "url_template": "https://api.superleap.com/v1/leads/{lead_id}/disposition",
    "method": "POST",
    # Map your internal API JSON keys here:
    "field_mapping": {
        "disposition": "disposition",
        "notes": "notes",
        "follow_up_date": "follow_up_at",
    },
}


# ============================================================================
# 3. 24/7 REACTIVATED LEAD SNIPER & TAT RULES
# ============================================================================

# Tags/Stages that mean someone has ALREADY pipelined the lead -> NEVER TOUCH!
PROTECTED_PIPELINE_TAGS = [
    "pipelined",
    "pipeline",
    "vc scheduled",
    "vc booked",
    "vc done",
    "vc completed",
    "demo scheduled",
    "demo done",
    "payment link",
    "registration paid",
    "enrolled",
    "converted",
    "closed won",
    "hot lead",
]

# DNP (Did Not Pick) tags -> TAT is 24 hours
DNP_TAGS = [
    "dnp",
    "did not pick",
    "rnr",
    "ring no response",
    "switch off",
    "switched off",
    "not reachable",
    "unreachable",
    "busy",
    "cut the call",
    "disconnected",
    "no answer",
    "nc",
    "not connected",
]
DNP_TAT_HOURS = 24.0

# Follow-Up / Callback tags -> TAT is 7 days (168 hours)
FOLLOWUP_TAGS = [
    "follow up",
    "follow-up",
    "followup",
    "callback",
    "call back",
    "connected - interested",
    "interested",
    "call later",
    "needs time",
    "discussing with parents",
]
FOLLOWUP_TAT_HOURS = 7 * 24.0  # 168 hours

# Negative labels -> Ignored on normal lists, BUT if the lead is inside the
# "Reactivated" filter, it means the lead came back to life!
# If the previous owner hasn't touched it since reactivation (or within REACTIVATED_NEGATIVE_TAT_HOURS), claim it.
NEGATIVE_TAGS = [
    "not interested",
    "ni",
    "invalid",
    "wrong number",
    "junk",
    "lost",
    "closed lost",
    "dropped",
    "unqualified",
    "do not call",
]
REACTIVATED_NEGATIVE_TAT_HOURS = 24.0

# Custom per-tag TAT overrides (in hours) for any other specific tags in SuperLeap:
CUSTOM_TAG_TAT_HOURS = {
    "new": 4.0,
    "fresh": 4.0,
    "unassigned": 0.0,
    "reactivated": 24.0,
}

# Selectors for the SuperLeap Leads List / Reactivated Filter View
SNIPER_SELECTORS = {
    # Saved filter button/tab or filter menu trigger
    "saved_filter_trigger": "[data-testid*='filter' i], button:has-text('Filter'), button:has-text('Saved'), .saved-filters",
    # Row selector inside the SuperLeap leads table/list
    "lead_row": "tbody tr, [role='row'], .lead-row, [data-testid*='lead-row' i]",
    # Inside a row (or lead detail page), how to change owner:
    "owner_dropdown_trigger": "[data-testid*='owner' i], [aria-label*='Owner' i], .owner-select, .assignee-select, td[data-column='owner']",
    # On an individual lead page, selector for Owner field:
    "lead_page_owner_trigger": "[data-testid*='owner' i], [aria-label*='Owner' i], label:has-text('Owner') + div, label:has-text('Assigned') + div",
}


