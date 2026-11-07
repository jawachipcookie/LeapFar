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
CDP_URL = os.getenv("CDP_URL", "http://localhost:9222").strip()

# "dom" (fills UI inputs via Playwright) or "fetch" (sends internal API request via page.evaluate)
AUTOMATION_MODE = os.getenv("AUTOMATION_MODE", "dom").strip().lower()

# Safety switch: if True, fills the SuperLeap form on screen but does NOT click Save
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() in ("true", "1", "yes")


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
