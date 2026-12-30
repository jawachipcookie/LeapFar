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

# Loop A: 1-Minute Outbound Not Connected (Auto-DNP Increment & Auto-Qualified <3m) Watcher
DNP_WATCHER_ENABLED = os.getenv("DNP_WATCHER_ENABLED", "true").strip().lower() in ("true", "1", "yes")
AUTO_SUBMIT_DNP = os.getenv("AUTO_SUBMIT_DNP", "true").strip().lower() in ("true", "1", "yes")
AUTO_SUBMIT_SHORT_CONNECTED_QUALIFIED = os.getenv("AUTO_SUBMIT_SHORT_CONNECTED_QUALIFIED", "true").strip().lower() in (
    "true", "1", "yes"
)
SHORT_CONNECTED_QUALIFIED_MAX_SECONDS = int(os.getenv("SHORT_CONNECTED_QUALIFIED_MAX_SECONDS", "180").strip() or "180")
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "60").strip() or "60")
SUPERLEAP_FILTER_URL = os.getenv(
    "SUPERLEAP_FILTER_URL", "https://app.superleap.com/leads?filter=outbound_not_connected"
).strip()
TELEPHONY_DASHBOARD_URL = os.getenv("TELEPHONY_DASHBOARD_URL", "").strip()
POCKET_COURSES_LABEL = os.getenv("POCKET_COURSES_LABEL", "Pocket Courses").strip()

# Loop C: 24/7 (Every 5 Mins) Reactivated Lead Sniper settings
CRM_OWNER_NAME = os.getenv("CRM_OWNER_NAME", "").strip()
CRM_OWNER_EMAIL = os.getenv("CRM_OWNER_EMAIL", "").strip()
# Reactive Sniper — RETIRED per v2 policy (hard-disabled by default)
SNIPER_ENABLED = False
SNIPER_INTERVAL_MINUTES = int(os.getenv("SNIPER_INTERVAL_MINUTES", "5").strip() or "5")
SNIPER_JITTER_PCT = float(os.getenv("SNIPER_JITTER_PCT", "0.15").strip() or "0.15")
SNIPER_AUTO_CLAIM = False
AUTO_TC_OWN_REACTIVATED = False
CAPTURE_COMMENT_TEXT = os.getenv("CAPTURE_COMMENT_TEXT", "TC").strip() or "TC"
DISP_AUTO_COMMENT_TEXT = ""
AUTODISP_COMMENT_TEXT = ""
POST_AUTO_COMMENTS_ENABLED = False
ALLOW_WINDOW_FOCUS = os.getenv("ALLOW_WINDOW_FOCUS", "false").strip().lower() in ("true", "1", "yes")
VOICE_CAPTURE_ENABLED = os.getenv("VOICE_CAPTURE_ENABLED", "false").strip().lower() in ("true", "1", "yes")
DISP_DRY_RUN_LOG_ONLY = os.getenv("DISP_DRY_RUN_LOG_ONLY", "false").strip().lower() in ("true", "1", "yes")
DISP_ACTION_JITTER_MIN_SECONDS = int(os.getenv("DISP_ACTION_JITTER_MIN_SECONDS", "20").strip() or "20")
DISP_ACTION_JITTER_MAX_SECONDS = int(os.getenv("DISP_ACTION_JITTER_MAX_SECONDS", "60").strip() or "60")
MAX_SNIPES_PER_SWEEP = int(os.getenv("MAX_SNIPES_PER_SWEEP", "3").strip() or "3")
REACTIVATED_FILTER_NAME = os.getenv("REACTIVATED_FILTER_NAME", "Reactivated").strip()
REACTIVATED_FILTER_URL = os.getenv("REACTIVATED_FILTER_URL", "").strip()
STATE_DB_PATH = os.getenv("STATE_DB_PATH", "leapfar_state.db").strip()

# Local Operations Dashboard & App Panel (Loopback-only by default)
DASHBOARD_ENABLED = os.getenv("DASHBOARD_ENABLED", "true").strip().lower() in ("true", "1", "yes")
DASHBOARD_HOST = "127.0.0.1"  # Hard-locked to loopback so office LAN peers can never access local telemetry
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8787").strip() or "8787")
LOCAL_WEB_PORT = int(os.getenv("LOCAL_WEB_PORT", "8765").strip() or "8765")

# Pre-Claim Anti-Collision / Race-Condition Guard Settings (`lead_sniper.py`)
CLAIM_COMMENT_REGEX = os.getenv(
    "CLAIM_COMMENT_REGEX",
    r"(?i)\b(tc|t\.c\.|taking\s*care|taken|claiming|claimed)\b",
).strip()
PRE_CLAIM_CLOCK_SKEW_BUFFER_SECONDS = int(
    os.getenv("PRE_CLAIM_CLOCK_SKEW_BUFFER_SECONDS", "120").strip() or "120"
)
PRE_CLAIM_SELECTORS = {
    "owner_label_texts": ("OwnerName", "Owner > Name"),
    "mock_owner_selector": "#owner-display, [data-testid='owner-select']",
    "comments_tab_text": "Comments",
    "comment_item_selectors": (
        "#posted-comments .comment-item",
        "[data-testid*='comment-item' i]",
        "[class*='comment-item' i]",
        "[data-testid*='comment' i]",
    ),
    "comment_author_selectors": (
        "[data-testid*='author' i]",
        ".comment-author",
        "strong",
        "b",
    ),
    "comment_time_selectors": (
        "time",
        "[data-testid*='time' i]",
        ".comment-time",
        "small",
    ),
    "activity_item_selectors": (
        "#activity-feed .activity-item",
        "[data-testid*='activity-item' i]",
        ".activity-item",
    ),
}

# Corporate Cybersecurity, DLP & DPDP Act (2023) Hardening Switches (Safe-by-Default)
TELEGRAM_SEND_SCREENSHOTS = os.getenv("TELEGRAM_SEND_SCREENSHOTS", "false").strip().lower() in (
    "true", "1", "yes"
)
UPLOAD_CRM_SCREENSHOTS_TO_TELEGRAM = TELEGRAM_SEND_SCREENSHOTS and (
    os.getenv("UPLOAD_CRM_SCREENSHOTS_TO_TELEGRAM", "false").strip().lower() in ("true", "1", "yes")
)
SAVE_LOCAL_PROOF_SCREENSHOTS = os.getenv("SAVE_LOCAL_PROOF_SCREENSHOTS", "false").strip().lower() in (
    "true", "1", "yes"
)
ALLOW_CLOUD_LLM = False
ENABLE_CHROME_SQLITE_HISTORY_COPY = os.getenv("ENABLE_CHROME_SQLITE_HISTORY_COPY", "false").strip().lower() in (
    "true", "1", "yes"
)
ALLOW_BULK_AUDIO_HARVEST = os.getenv("ALLOW_BULK_AUDIO_HARVEST", "false").strip().lower() in ("true", "1", "yes")

# Priority 1 Reliability Guardrails: Quiet Hours (21:00-09:00 default), Idempotency, Circuit Breaker & JSONL Logs
STRUCTURED_LOG_PATH = os.getenv("STRUCTURED_LOG_PATH", "logs/events.jsonl").strip() or "logs/events.jsonl"
QUIET_HOURS_ENABLED = os.getenv("QUIET_HOURS_ENABLED", "true").strip().lower() in ("true", "1", "yes")
QUIET_HOURS_START = os.getenv("QUIET_HOURS_START", "21:00").strip() or "21:00"
QUIET_HOURS_END = os.getenv("QUIET_HOURS_END", "09:00").strip() or "09:00"
STALE_ALERT_EXPIRY_MINUTES = int(os.getenv("STALE_ALERT_EXPIRY_MINUTES", "30").strip() or "30")
MAX_REMINDERS_PER_SESSION = int(os.getenv("MAX_REMINDERS_PER_SESSION", "2").strip() or "2")
CIRCUIT_BREAKER_WINDOW_SECONDS = int(os.getenv("CIRCUIT_BREAKER_WINDOW_SECONDS", "600").strip() or "600")
CIRCUIT_BREAKER_MAX_TABS_10M = int(os.getenv("CIRCUIT_BREAKER_MAX_TABS_10M", "3").strip() or "3")
CIRCUIT_BREAKER_MAX_ALERTS_10M = int(os.getenv("CIRCUIT_BREAKER_MAX_ALERTS_10M", "5").strip() or "5")
MAX_AUTOMATION_WORKER_TABS = 1

# Reactive Watcher RETIRED (default False); Session-Only / Work-Hours DispBot Controls
REACTIVE_WATCHER_ENABLED = False
REACTIVE_INTERVAL_SECONDS = int(os.getenv("REACTIVE_INTERVAL_SECONDS", "60").strip() or "60")
DISP_BOT_QUIET_START_HOUR = int(os.getenv("DISP_BOT_QUIET_START_HOUR", "21").strip() or "21")
DISP_BOT_QUIET_END_HOUR = int(os.getenv("DISP_BOT_QUIET_END_HOUR", "9").strip() or "9")
DISP_BOT_INACTIVITY_AUTO_OFF_MIN = int(os.getenv("DISP_BOT_INACTIVITY_AUTO_OFF_MIN", "120").strip() or "120")
DISP_BOT_AUTO_ON_WORK_HOURS = os.getenv("DISP_BOT_AUTO_ON_WORK_HOURS", "true").strip().lower() in ("true", "1", "yes")

# Monthly Lead-Performance Analyzer (`lead_performance_analyzer.py`) read-only source URLs
ANALYTICS_SOURCE_URLS: list[str] = [
    u.strip() for u in os.getenv("ANALYTICS_SOURCE_URLS", "").split(",") if u.strip()
]

# Pillar 4: Hourly Office-Hours Bot Sync, Sweet-Lead Radar & Out-of-TAT Auto-Acquire (`hourly_radar_sync.py`)
OFFICE_TZ_NAME = os.getenv("OFFICE_TZ_NAME", "Asia/Kolkata").strip() or "Asia/Kolkata"
OFFICE_HOURS_START_HOUR = int(os.getenv("OFFICE_HOURS_START_HOUR", "9").strip() or "9")
OFFICE_HOURS_END_HOUR = int(os.getenv("OFFICE_HOURS_END_HOUR", "21").strip() or "21")
HOURLY_RADAR_ENABLED = os.getenv("HOURLY_RADAR_ENABLED", "true").strip().lower() in ("true", "1", "yes")
HOURLY_RADAR_INTERVAL_SECONDS = int(os.getenv("HOURLY_RADAR_INTERVAL_SECONDS", "3600").strip() or "3600")
HOURLY_RADAR_JITTER_SECONDS = int(os.getenv("HOURLY_RADAR_JITTER_SECONDS", "180").strip() or "180")
RADAR_SOURCE_URLS: list[str] = [u.strip() for u in os.getenv("RADAR_SOURCE_URLS", "").split(",") if u.strip()]
RADAR_MAX_ROWS_PER_SOURCE = int(os.getenv("RADAR_MAX_ROWS_PER_SOURCE", "250").strip() or "250")
RADAR_HIGH_COHORT_SCORE = int(os.getenv("RADAR_HIGH_COHORT_SCORE", "75").strip() or "75")
RADAR_APPROACHING_TAT_HOURS = float(os.getenv("RADAR_APPROACHING_TAT_HOURS", "4").strip() or "4")
MONTHLY_WEIGHTS_PATH = os.getenv("MONTHLY_WEIGHTS_PATH", os.path.join("reports", "monthly_lead_weights.json")).strip()
# Auto-acquire is OFF by default; when ON it stays in STAGE_AND_SCREENSHOT (audit only, no CRM writes) until set FULL_AUTO.
AUTO_ACQUIRE_OUT_OF_TAT = os.getenv("AUTO_ACQUIRE_OUT_OF_TAT", "false").strip().lower() in ("true", "1", "yes")
AUTO_ACQUIRE_RUN_MODE = os.getenv("AUTO_ACQUIRE_RUN_MODE", "STAGE_AND_SCREENSHOT").strip().upper()
if AUTO_ACQUIRE_RUN_MODE not in ("STAGE_AND_SCREENSHOT", "FULL_AUTO"):
    AUTO_ACQUIRE_RUN_MODE = "STAGE_AND_SCREENSHOT"
AUTO_ACQUIRE_MAX_PER_TICK = int(os.getenv("AUTO_ACQUIRE_MAX_PER_TICK", "2").strip() or "2")
TAT_COUNTDOWN_CHECK_SECONDS = int(os.getenv("TAT_COUNTDOWN_CHECK_SECONDS", "300").strip() or "300")
REP_NAME = os.getenv("REP_NAME", "PrimaryRep").strip() or "PrimaryRep"
SECONDARY_REP_NAME = os.getenv("SECONDARY_REP_NAME", "SecondaryRep").strip() or "SecondaryRep"
SHEET_TAB_PERSONAL = os.getenv("SHEET_TAB_PERSONAL", REP_NAME).strip() or REP_NAME
SHEET_TAB_RADAR = "Across_The_Board"
SHEET_TAB_CONNECTED = "Connected_Log"
SHEET_TAB_SYNC_LOG = "Hourly_Bot_Sync_Log"
SHEET_FORBIDDEN_TABS: list[str] = [
    x.strip().lower()
    for x in os.getenv("SHEET_FORBIDDEN_TABS", SECONDARY_REP_NAME).split(",")
    if x.strip()
]

# Colleague "TC" Pre-Check Guard
TC_REGEX = os.getenv("TC_REGEX", r"\bTC\b").strip() or r"\bTC\b"
MY_BDA_NAMES: list[str] = [
    x.strip() for x in os.getenv("MY_BDA_NAMES", "").split(",") if x.strip()
]


def get_my_bda_names() -> list[str]:
    """Returns normalized list of your own BDA display names/aliases from `MY_BDA_NAMES` + `CRM_OWNER_NAME`."""
    out: list[str] = []
    for cand in [*MY_BDA_NAMES, CRM_OWNER_NAME, CRM_OWNER_EMAIL]:
        c = " ".join((cand or "").strip().split())
        if c and "your_crm_owner" not in c.lower() and c not in out:
            out.append(c)
    return out

# CRM & Dora Portal Base URLs (configured via .env — placeholders default for public repo hygiene)
CRM_BASE_URL = os.getenv("CRM_BASE_URL", "https://crm.example.com").strip().rstrip("/") or "https://crm.example.com"
DORA_BASE_URL = os.getenv("DORA_BASE_URL", "https://dora.example.com").strip().rstrip("/") or "https://dora.example.com"
DORA_NOTIFICATIONS_URL = os.getenv(
    "DORA_NOTIFICATIONS_URL", f"{DORA_BASE_URL}/notifications"
).strip() or f"{DORA_BASE_URL}/notifications"
DORA_AUTO_READ_ENABLED = os.getenv("DORA_AUTO_READ_ENABLED", "true").strip().lower() in (
    "true", "1", "yes"
)
DORA_CONTINUOUS_POLLING_ENABLED = False
DORA_SCHEDULE_HOUR_IST = int(os.getenv("DORA_SCHEDULE_HOUR_IST", "21").strip() or "21")
DORA_SCHEDULE_MINUTE_IST = int(os.getenv("DORA_SCHEDULE_MINUTE_IST", "0").strip() or "0")
DORA_SCHEDULE_WEEKDAYS: tuple[int, ...] = (0, 1, 2, 3, 4, 5)  # Monday=0 .. Saturday=5 (Sunday=6 skipped)
DORA_DRY_RUN = os.getenv("DORA_DRY_RUN", "false").strip().lower() in (
    "true", "1", "yes"
)
DORA_AUTO_READ_INTERVAL_SECONDS = int(
    os.getenv("DORA_AUTO_READ_INTERVAL_SECONDS", "600").strip() or "600"
)
DORA_MAX_SCROLL_PAGES = int(os.getenv("DORA_MAX_SCROLL_PAGES", "120").strip() or "120")

# Isolated Dora DOM selectors (override via captured_dora_dom.json or here without touching engine logic)
DORA_SELECTORS: dict[str, str] = {
    "account_menu_btn": 'button[aria-label="Account menu"]',
    "bell_button": 'button[title="Notifications"], [data-testid="dora-notif-bell"]',
    "badge_count": '[data-testid="dora-unread-badge"], button[title="Notifications"]',
    "panel_container": 'main, [data-testid="dora-notif-panel"]',
    "filter_nav_buttons": 'nav[aria-label="Notification filters"] button',
    "unread_item": 'li[role="link"][aria-label*="unread" i], [data-testid="dora-notif-item"][data-read="false"]',
    "any_item": 'li[role="link"], [data-testid="dora-notif-item"]',
    "item_label": '[data-testid="dora-item-label"], span.rounded-full.border',
    "item_title": '[data-testid="dora-item-title"], span.font-bold',
    "item_body": '[data-testid="dora-item-body"], span.truncate > span.text-\\[var\\(--color-muted\\)\\]',
    "item_time": '[data-testid="dora-item-time"], time, span[title]',
    "mark_all_read_btn": 'button:has-text("Mark all read"), button:has-text("Mark all as read"), [data-testid="dora-mark-all-read"]',
    "per_item_mark_read_btn": 'button[aria-label="Mark as read"], button[title="Mark read"], [data-testid="dora-item-mark-read"]',
    "refresh_btn": 'button[aria-label="Refresh"], [data-testid="dora-refresh"]',
    "older_page_btn": 'button[aria-label="Older"], [data-testid="dora-page-next"]',
    "newer_page_btn": 'button[aria-label="Newer"], [data-testid="dora-page-prev"]',
    "google_sso_redirect_btn": 'button:has-text("Continue with Google"), button:has-text("Sign in with Google")',
    "google_sso_gsi_iframe": 'iframe[src*="accounts.google.com/gsi/button"]',
}

# Multi-Rep Profile Configuration (parameterized via .env — zero hardcoded personal identities)
GOOGLE_ACCOUNT_EMAIL = os.getenv("GOOGLE_ACCOUNT_EMAIL", "").strip() or CRM_OWNER_EMAIL
TELEGRAM_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", "0").strip() or "0") or ALLOWED_USER_ID
FOLLOW_UPS_SHEET_ID = os.getenv("FOLLOW_UPS_SHEET_ID", "").strip()
FOLLOW_UPS_SHEET_WEBHOOK_URL = (
    os.getenv("FOLLOW_UPS_SHEET_WEBHOOK_URL", "").strip() or APPS_SCRIPT_WEBHOOK_URL
)
SECONDARY_REP_EMAIL = os.getenv("SECONDARY_REP_EMAIL", "").strip()
SECONDARY_REP_CDP_URL = CDP_URL
SECONDARY_REP_TELEGRAM_CHAT_ID = (
    int(os.getenv("SECONDARY_REP_TELEGRAM_CHAT_ID", "0").strip() or "0") or TELEGRAM_CHAT_ID
)

REP_PROFILES: dict[str, dict] = {
    REP_NAME: {
        "rep_name": REP_NAME,
        "followup_tab": SHEET_TAB_PERSONAL,
        "queue_tab": f"{SHEET_TAB_PERSONAL}_Queue",
        "header_row": 5,
        "google_email": GOOGLE_ACCOUNT_EMAIL or CRM_OWNER_EMAIL,
        "cdp_url": CDP_URL,
        "chrome_profile_dir": os.path.join(os.environ.get("USERPROFILE", ""), "ChromeSuperleapProfile"),
        "telegram_chat_id": TELEGRAM_CHAT_ID,
        "followup_columns": [
            "Lead Name",
            "Contact Number",
            "Lead CRM Link",
            "Product",
            "Lead Pain Points & Notes",
            "Pitch & Discussion Points",
            "Next Step",
            "Status",
        ],
    },
    SECONDARY_REP_NAME: {
        "rep_name": SECONDARY_REP_NAME,
        "followup_tab": SECONDARY_REP_NAME,
        "queue_tab": f"{SECONDARY_REP_NAME}_Queue",
        "header_row": 1,
        "google_email": SECONDARY_REP_EMAIL,
        "cdp_url": CDP_URL,
        "chrome_profile_dir": os.path.join(os.environ.get("USERPROFILE", ""), "ChromeSuperleapProfile"),
        "telegram_chat_id": SECONDARY_REP_TELEGRAM_CHAT_ID,
        "followup_columns": [
            "Lead Link",
            "Lead Name",
            "Lead Number",
            "Comments",
            "Next Step",
        ],
    },
}


def get_rep_profile(rep_name: str = "") -> dict:
    """Returns normalized profile configuration for the configured primary, secondary, or custom rep."""
    target = (rep_name or REP_NAME or "PrimaryRep").strip()
    for k, v in REP_PROFILES.items():
        if k.lower() == target.lower():
            return dict(v)
    return {
        "rep_name": target,
        "followup_tab": target,
        "queue_tab": f"{target}_Queue",
        "header_row": 1,
        "google_email": GOOGLE_ACCOUNT_EMAIL,
        "cdp_url": CDP_URL,
        "chrome_profile_dir": os.path.join(os.environ.get("USERPROFILE", ""), f"Chrome{target}Profile"),
        "telegram_chat_id": TELEGRAM_CHAT_ID,
        "followup_columns": ["Lead Link", "Lead Name", "Lead Number", "Comments", "Next Step"],
    }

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

# Standardized defaults for required red-star (*) fields in SuperLeap's `Additional Disposition Details`
# Cascading dropdowns (`Lead Intent *` -> `When they are willing to join ? *` -> `Payment Readiness *` -> `Next Step *`)
STANDARD_CONNECTED_FORM_DEFAULTS = {
    "hot_stages": {"Qualified", "Agreed to Enroll", "Likely to Enroll", "Pipeline"},
    "cold_stages": {"Not Interested", "Enroll Later", "Dormant", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"},
    "join_timeline_preferred": ("within 15", "within 1 month", "this month", "next month", "immediate"),
    "payment_readiness_preferred": ("emi", "loan", "arrange", "ready", "self"),
    "next_step_negative_preferred": ("no further follow-up required", "no further", "none"),
    "next_step_whatsapp_preferred": ("whatsapp", "brochure", "details", "follow-up"),
    "next_step_vc_preferred": ("vc", "video", "demo", "counselling", "follow-up"),
    "next_step_followup_preferred": ("follow-up call", "call back", "follow-up", "call"),
}


# ============================================================================
# 3. 24/7 REACTIVATED LEAD SNIPER & TAT RULES (Mapped to Exact Superleap Tags)
# ============================================================================

# Minimum unanswered call attempts required today before advancing an EXISTING DNP stage (DNP 1..5 -> next DNP).
# (`New -> DNP 1` still marks on the 1st unanswered call; `DNP 1 -> DNP 2..5` requires 2 unanswered calls today with 0 connects.)
DNP_ADVANCE_MIN_UNANSWERED_CALLS_TODAY: int = int(os.getenv("DNP_ADVANCE_MIN_UNANSWERED_CALLS_TODAY", "2"))

# Positive / Connected stages that MUST NEVER be downgraded back to DNP if a follow-up call goes unanswered
POSITIVE_NON_DNP_STAGES = (
    "follow-up 1",
    "follow up 1",
    "follow-up 2",
    "follow up 2",
    "qualified",
    "whatsapp follow up",
    "whatsapp follow-up",
    "agreed to enroll",
    "likely to enroll",
    "pipeline",
    "pipelined",
    "exploring courses",
    "pocket courses",
    "classroom lead",
    "financial issues",
    "enroll later",
    "payment link",
    "vc scheduled",
    "vc booked",
    "vc done",
    "vc completed",
    "converted",
    "enrolled",
)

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
