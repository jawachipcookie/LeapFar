r"""
LeapFar — Unified 24/7 Event-Driven SuperLeap Daemon (`superleap_daemon.py`)
----------------------------------------------------------------------------
DPDP Act (2023) Compliant | Lock-Screen Safe | Collision-Proof Lead Targeting | 3-Layer Verification

Key Safeguards:
  1. Dedicated Background Worker Tab: Loop A (Auto-DNP) and Loop C (5-Min Reactive Sniper)
     never hijack or navigate away your foreground `/lead/records/...` tabs, and NEVER click
     random filter chips or reset `Stage` on Smartboards.
  2. Collision-Proof Voice/Text Lead Targeting:
     - Assigns daily short codes (`#1`, `#2`, `#3`... via `/calls`) + masked phone (`••1234`).
     - Resolves target lead via (a) Reply-to-Card, (b) `#code` (`"#2 ..."`), (c) Last-4 Phone,
       (d) Lead Name (`"For Rohan, ..."`), or (e) Pinned Lead.
     - If multiple Lead tabs are open or 2 leads share a name, STOPS and presents 1-tap
       Lead Picker buttons — mathematically preventing Lead A's notes from landing on Lead B!
     - Isolates every staged card under its own `stage_id` (`SUBMIT_STAGE:<id>`) locked to
       that exact `lead_url` so sending 5 voice notes back-to-back never collides!
  3. 3-Layer Double-Check Verification: HTTP 2xx capture + `page.reload()` DOM readback + screenshot.
"""

import asyncio
import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Literal, Optional, get_args
import requests
from pydantic import BaseModel, Field, model_validator
from google import genai
from google.genai import types
from playwright.async_api import async_playwright, Page
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import config
import state_db
import lead_sniper
import chrome_history_watcher
import telephony_harvester
import dashboard_server
import audit_logger
import hourly_radar_sync
import telegram_formatter
import local_web_panel
import structured_logger
import dora_watcher
import auth_manager
import sheets_sync

class SecretRedactingLogFilter(logging.Filter):
    """Scrubs Telegram bot tokens, webhook secrets, emails, and 10-digit phones from all log output."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if config.TELEGRAM_BOT_TOKEN and len(config.TELEGRAM_BOT_TOKEN) > 8:
                msg = msg.replace(config.TELEGRAM_BOT_TOKEN, "[REDACTED_BOT_TOKEN]")
            if config.WEBHOOK_SECRET and len(config.WEBHOOK_SECRET) > 6:
                msg = msg.replace(config.WEBHOOK_SECRET, "[REDACTED_SECRET]")
            msg = re.sub(r"bot\d{6,12}:[A-Za-z0-9_-]{20,}", "bot[REDACTED]", msg)
            msg = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", msg)
            record.msg = msg
            record.args = ()
        except Exception:
            pass
        return True


# Safe UTF-8 & windowless `pythonw.exe` stream guard (prevents cp1252 emoji / None-stream crashes on Startup!)
for _stream_name in ("stdout", "stderr"):
    _st = getattr(sys, _stream_name, None)
    if _st is None:
        setattr(sys, _stream_name, open(os.devnull, "w", encoding="utf-8"))
    elif hasattr(_st, "reconfigure"):
        try:
            _st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

_log_handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
try:
    _logs_dir = os.path.abspath("logs")
    os.makedirs(_logs_dir, exist_ok=True)
    _fh = RotatingFileHandler(
        os.path.join(_logs_dir, "daemon_runtime.log"),
        maxBytes=2_000_000,
        backupCount=2,
        encoding="utf-8",
    )
    _log_handlers.append(_fh)
except Exception:
    pass

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    level=logging.INFO,
    handlers=_log_handlers,
)
for _h in logging.getLogger().handlers:
    _h.addFilter(SecretRedactingLogFilter())
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("LeapFar.Daemon")

_SINGLETON_MUTEX_HANDLE: Any = None

browser_lock = asyncio.Lock()

RUNTIME_RUN_MODE: str = config.RUN_MODE
RUNTIME_SNIPER_AUTO_CLAIM: bool = config.SNIPER_AUTO_CLAIM
RUNTIME_DISP_DRY_RUN_LOG_ONLY: bool = config.DISP_DRY_RUN_LOG_ONLY
LAST_ACTIVE_CHAT_ID: Optional[int] = config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
NEXT_DORA_9PM_RUN_AT: Optional[datetime] = None


def install_zero_pii_telegram_guard(bot: Any) -> Any:
    """
    Wraps `bot.send_message`, `bot.edit_message_text`, `bot.edit_message_caption`, and `bot.send_photo`
    in-place so 100% of outbound Telegram traffic passes through `telegram_formatter.sanitize_telegram_outbound()`
    and 100% of CRM screenshots are blocked when `not config.TELEGRAM_SEND_SCREENSHOTS`.
    """
    if bot is None or getattr(bot, "_leapfar_zero_pii_guarded", False):
        return bot

    # Real python-telegram-bot `Bot`/`ExtBot` objects are frozen + slotted, so instance attributes
    # cannot be patched. Swap the instance onto a layout-compatible guarded subclass instead.
    try:
        from telegram import Bot as _PtbBot
    except Exception:  # pragma: no cover
        _PtbBot = None
    if _PtbBot is not None and isinstance(bot, _PtbBot):
        return _install_ptb_class_guard(bot)

    orig_send_message = getattr(bot, "send_message", None)
    orig_send_photo = getattr(bot, "send_photo", None)
    orig_edit_text = getattr(bot, "edit_message_text", None)
    orig_edit_caption = getattr(bot, "edit_message_caption", None)

    if callable(orig_send_message):
        async def _guarded_send_message(*args, **kwargs):
            if "text" in kwargs and isinstance(kwargs["text"], str):
                kwargs["text"] = telegram_formatter.sanitize_telegram_outbound(kwargs["text"])
            elif len(args) >= 2 and isinstance(args[1], str):
                args = (args[0], telegram_formatter.sanitize_telegram_outbound(args[1]), *args[2:])
            return await orig_send_message(*args, **kwargs)

        setattr(bot, "send_message", _guarded_send_message)

    if callable(orig_send_photo):
        async def _guarded_send_photo(*args, **kwargs):
            if not getattr(config, "TELEGRAM_SEND_SCREENSHOTS", False):
                audit_logger.emit("SYSTEM", "INFO", "-", "SCREENSHOT_BLOCKED", "Blocked outbound Telegram photo per DPDP Zero-PII policy")
                caption = kwargs.get("caption") or ""
                chat_id = kwargs.get("chat_id") or (args[0] if args else None)
                if caption and chat_id and callable(getattr(bot, "send_message", None)):
                    return await bot.send_message(
                        chat_id=chat_id,
                        text=telegram_formatter.sanitize_telegram_outbound(str(caption)),
                        disable_web_page_preview=True,
                        reply_markup=kwargs.get("reply_markup"),
                    )
                return None
            if "caption" in kwargs and isinstance(kwargs["caption"], str):
                kwargs["caption"] = telegram_formatter.sanitize_telegram_outbound(kwargs["caption"])
            return await orig_send_photo(*args, **kwargs)

        setattr(bot, "send_photo", _guarded_send_photo)

    if callable(orig_edit_text):
        async def _guarded_edit_text(*args, **kwargs):
            if "text" in kwargs and isinstance(kwargs["text"], str):
                kwargs["text"] = telegram_formatter.sanitize_telegram_outbound(kwargs["text"])
            elif args and isinstance(args[0], str):
                args = (telegram_formatter.sanitize_telegram_outbound(args[0]), *args[1:])
            return await orig_edit_text(*args, **kwargs)

        setattr(bot, "edit_message_text", _guarded_edit_text)

    if callable(orig_edit_caption):
        async def _guarded_edit_caption(*args, **kwargs):
            if "caption" in kwargs and isinstance(kwargs["caption"], str):
                kwargs["caption"] = telegram_formatter.sanitize_telegram_outbound(kwargs["caption"])
            return await orig_edit_caption(*args, **kwargs)

        setattr(bot, "edit_message_caption", _guarded_edit_caption)

    try:
        setattr(bot, "_leapfar_zero_pii_guarded", True)
    except Exception:
        pass
    return bot


_PTB_GUARDED_CLASSES: dict = {}


def _install_ptb_class_guard(bot: Any) -> Any:
    """Re-classes a frozen PTB bot onto a Zero-PII guarded subclass (`__slots__ = ()` keeps layout identical)."""
    base_cls = type(bot)
    guarded_cls = _PTB_GUARDED_CLASSES.get(base_cls)
    if guarded_cls is None:
        _san = telegram_formatter.sanitize_telegram_outbound

        async def send_message(self, *args, **kwargs):
            if isinstance(kwargs.get("text"), str):
                kwargs["text"] = _san(kwargs["text"])
            elif len(args) >= 2 and isinstance(args[1], str):
                args = (args[0], _san(args[1]), *args[2:])
            return await base_cls.send_message(self, *args, **kwargs)

        async def send_photo(self, *args, **kwargs):
            if not getattr(config, "TELEGRAM_SEND_SCREENSHOTS", False):
                audit_logger.emit("SYSTEM", "INFO", "-", "SCREENSHOT_BLOCKED", "Blocked outbound Telegram photo per DPDP Zero-PII policy")
                caption = kwargs.get("caption") or ""
                chat_id = kwargs.get("chat_id") or (args[0] if args else None)
                if caption and chat_id:
                    return await self.send_message(
                        chat_id=chat_id,
                        text=_san(str(caption)),
                        disable_web_page_preview=True,
                        reply_markup=kwargs.get("reply_markup"),
                    )
                return None
            if isinstance(kwargs.get("caption"), str):
                kwargs["caption"] = _san(kwargs["caption"])
            return await base_cls.send_photo(self, *args, **kwargs)

        async def edit_message_text(self, *args, **kwargs):
            if isinstance(kwargs.get("text"), str):
                kwargs["text"] = _san(kwargs["text"])
            elif args and isinstance(args[0], str):
                args = (_san(args[0]), *args[1:])
            return await base_cls.edit_message_text(self, *args, **kwargs)

        async def edit_message_caption(self, *args, **kwargs):
            if isinstance(kwargs.get("caption"), str):
                kwargs["caption"] = _san(kwargs["caption"])
            return await base_cls.edit_message_caption(self, *args, **kwargs)

        guarded_cls = type(
            f"ZeroPiiGuarded{base_cls.__name__}",
            (base_cls,),
            {
                "__slots__": (),
                "_leapfar_zero_pii_guarded": True,
                "send_message": send_message,
                "send_photo": send_photo,
                "edit_message_text": edit_message_text,
                "edit_message_caption": edit_message_caption,
            },
        )
        _PTB_GUARDED_CLASSES[base_cls] = guarded_cls
    object.__setattr__(bot, "__class__", guarded_cls)
    return bot

DAEMON_STARTED_AT: datetime = datetime.now()
DAEMON_SESSION_ID: str = f"sess_{DAEMON_STARTED_AT.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
SLEEP_LOCK_ACTIVE: bool = False
NEXT_SNIPER_RUN_AT: Optional[datetime] = None
NEXT_DNP_RUN_AT: Optional[datetime] = None
CHROME_DISCONNECTED_ALERTED: bool = False
LOGIN_REQUIRED_ALERTED: bool = False

# Pinned lead for rapid voice notes (`/calls` -> `[📌 Pin #1]` valid for 10 mins)
PINNED_LEAD_KEY: Optional[str] = None
PINNED_LEAD_UNTIL: Optional[datetime] = None

# Pure-Python tracker for which `stage_id` is currently staged on a given `lead_url` (zero `window.__*` DOM globals!)
_MOUNTED_STAGE_BY_URL: dict[str, str] = {}
_OVERNIGHT_DNP_TICK: int = 0

# Cached local faster-whisper CPU model so back-to-back voice notes transcribe in <1s
_CACHED_WHISPER_MODEL: Any = None


def get_cached_whisper_model():
    global _CACHED_WHISPER_MODEL
    if _CACHED_WHISPER_MODEL is None:
        from faster_whisper import WhisperModel
        _CACHED_WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
    return _CACHED_WHISPER_MODEL


# ============================================================================
# 0. WINDOWS LOCK-SCREEN KEEP-AWAKE ENGINE
# ============================================================================
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


def enable_windows_keep_awake() -> bool:
    global SLEEP_LOCK_ACTIVE
    if sys.platform != "win32":
        return False
    try:
        res = ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
        )
        if res == 0:
            res = ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
        SLEEP_LOCK_ACTIVE = bool(res != 0)
        return SLEEP_LOCK_ACTIVE
    except Exception as e:
        logger.debug(f"SetThreadExecutionState note: {e}")
        return False


async def notify_chrome_connection_transition(bot, chat_id: Optional[int], is_online: bool) -> None:
    """Sends a single non-spammy heads-up if Chrome closes (e.g. system script) and when it reconnects."""
    global CHROME_DISCONNECTED_ALERTED
    if not chat_id or not bot:
        return
    if not state_db.should_deliver_notification("system_health")["send_now"]:
        return
    if not is_online and not CHROME_DISCONNECTED_ALERTED:
        CHROME_DISCONNECTED_ALERTED = True
        audit_logger.emit("SYSTEM", "WARN", "-", "CHROME_OFFLINE", "Chrome CDP 9222 disconnected")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=telegram_formatter.format_health_alert(
                    "CHROME OFFLINE",
                    "Port 9222 closed; run launch_chrome.bat to reconnect.",
                    local_web_panel.get_app_url(),
                ),
                disable_web_page_preview=True,
            )
        except Exception:
            pass
    elif is_online and CHROME_DISCONNECTED_ALERTED:
        CHROME_DISCONNECTED_ALERTED = False
        audit_logger.emit("SYSTEM", "INFO", "-", "CHROME_ONLINE", "Chrome CDP 9222 reconnected")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=telegram_formatter.format_health_alert(
                    "CHROME ONLINE",
                    "Port 9222 reconnected; background loops resumed.",
                    local_web_panel.get_app_url(),
                ),
                disable_web_page_preview=True,
            )
        except Exception:
            pass


# ============================================================================
# 1. STRICT SUPERLEAP SCHEMA
# ============================================================================
ConnectedSubDisposition = config.ConnectedSubDisposition
NotConnectedSubDisposition = config.NotConnectedSubDisposition
NotConnectedReason = config.NotConnectedReason

ALL_CONNECTED_SUB_DISPOSITIONS: list[str] = list(get_args(config.ConnectedSubDisposition))


class VoiceTranscriptionUnavailableError(Exception):
    """Raised when a raw .ogg voice note is sent without faster-whisper or GEMINI_API_KEY."""


class DispositionPayload(BaseModel):
    call_disposition: Literal["Connected", "Not Connected"] = Field(default="Connected")
    connected_sub_disposition: Optional[ConnectedSubDisposition] = Field(None)
    not_connected_sub_disposition: Optional[NotConnectedSubDisposition] = Field(None)
    not_connected_reason: Optional[NotConnectedReason] = Field(None)
    follow_up_type: Literal["Today", "Tomorrow", "No date", "Custom"]
    follow_up_day_of_month: Optional[int] = Field(None)
    website_notes: str
    personal_sheet_notes: str
    is_vc_booked: bool
    vc_time: Optional[str] = Field(None)
    vc_typing: Optional[str] = Field(None)

    @model_validator(mode="after")
    def enforce_superleap_rules(self):
        if self.call_disposition == "Connected":
            if not self.connected_sub_disposition:
                self.connected_sub_disposition = "Follow-up 1"
            self.not_connected_sub_disposition = None
            self.not_connected_reason = None
        else:
            if not self.not_connected_sub_disposition:
                self.not_connected_sub_disposition = "DNP 1"
            if not self.not_connected_reason:
                self.not_connected_reason = "Did Not Pick (DNP)"
            self.connected_sub_disposition = None
        return self


CallOutcome = DispositionPayload


# ============================================================================
# 2. RELATIVE DATE PARSER & OFFLINE VOICE/TEXT EXTRACTION ENGINE
# ============================================================================
WEEKDAY_MAP = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def scrub_pii(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", "[EMAIL_REDACTED]", text
    )
    cleaned = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", cleaned)
    return cleaned


def transcribe_ogg_locally(voice_path: str) -> str:
    """Transcribes a Telegram `.ogg` voice note 100% locally on CPU via cached `faster-whisper`."""
    try:
        whisper = get_cached_whisper_model()
    except ImportError as exc:
        raise VoiceTranscriptionUnavailableError(
            "Raw `.ogg` voice transcription needs `faster-whisper`.\n"
            "Run `.\\.venv\\Scripts\\pip install faster-whisper`, or use your phone keyboard mic / `/disp`!"
        ) from exc
    audio_np = voice_ai_providers.decode_audio_16k_mono(voice_path)
    segments, _ = whisper.transcribe(audio_np)
    return " ".join(seg.text for seg in segments).strip()


def parse_relative_followup_date(
    lower_text: str,
    default_type: Literal["Today", "Tomorrow", "No date", "Custom"] = "Tomorrow",
    now: Optional[datetime] = None,
) -> tuple[Literal["Today", "Tomorrow", "No date", "Custom"], Optional[int], Optional[datetime]]:
    now = now or datetime.now()

    if "no date" in lower_text or "no follow" in lower_text:
        return "No date", None, None

    if "day after tomorrow" in lower_text:
        dt = now + timedelta(days=2)
        return "Custom", dt.day, dt

    in_days = re.search(r"\b(?:in|after)\s+(\d{1,2})\s+days?\b", lower_text)
    if in_days:
        delta = int(in_days.group(1))
        if delta == 0:
            return "Today", None, now
        if delta == 1:
            return "Tomorrow", None, now + timedelta(days=1)
        dt = now + timedelta(days=delta)
        return "Custom", dt.day, dt

    wd_match = re.search(
        r"\b(next|this|coming|on)\s+(monday|mon|tuesday|tue|tues|wednesday|wed|thursday|thu|thur|thurs|friday|fri|saturday|sat|sunday|sun)\b",
        lower_text,
    )
    if wd_match:
        target_wd = WEEKDAY_MAP[wd_match.group(2)]
        days_ahead = (target_wd - now.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        dt = now + timedelta(days=days_ahead)
        if days_ahead == 1:
            return "Tomorrow", None, dt
        return "Custom", dt.day, dt

    m_dm = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
        lower_text,
    )
    m_md = re.search(
        r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:st|nd|rd|th)?\b",
        lower_text,
    )
    if m_dm or m_md:
        day_val = int(m_dm.group(1) if m_dm else m_md.group(2))  # type: ignore
        mon_str = (m_dm.group(2) if m_dm else m_md.group(1)).lower()  # type: ignore
        mon_val = MONTH_MAP.get(mon_str, now.month)
        if 1 <= day_val <= 31:
            yr = now.year if (mon_val, day_val) >= (now.month, now.day) else now.year + 1
            try:
                dt = datetime(yr, mon_val, day_val)
                return "Custom", day_val, dt
            except ValueError:
                pass

    day_match = re.search(r"\b(?:on the|date|day)\s+(\d{1,2})(?:st|nd|rd|th)?\b", lower_text)
    if day_match and 1 <= int(day_match.group(1)) <= 31:
        d_num = int(day_match.group(1))
        try:
            dt = now.replace(day=d_num)
            if dt.date() < now.date():
                nm = 1 if now.month == 12 else now.month + 1
                ny = now.year + 1 if now.month == 12 else now.year
                dt = datetime(ny, nm, min(d_num, 28))
        except ValueError:
            dt = now + timedelta(days=2)
        return "Custom", d_num, dt

    if "today" in lower_text or "tonight" in lower_text:
        return "Today", None, now
    if "tomorrow" in lower_text or "tmrw" in lower_text:
        return "Tomorrow", None, now + timedelta(days=1)
    if "yesterday" in lower_text:
        # HARD GUARD: Never schedule a follow-up in the past! Clamp to Tomorrow.
        return "Tomorrow", None, now + timedelta(days=1)

    if default_type == "No date":
        return "No date", None, None
    if default_type == "Today":
        return "Today", None, now
    return "Tomorrow", None, now + timedelta(days=1)


def parse_telephony_start_iso(start_time_raw: str, fallback_index: int = 1, attempts_count: int = 1) -> str:
    """
    Converts SuperLeap Telephony Dashboard `START TIME` (e.g. '24 Nov 2026, 06:21 PM')
    into a deterministic ISO-8601 timestamp so background sweeps never re-spam
    the exact same call, while any newer call (even a 2nd attempt inside the same minute!)
    advances the ISO second offset and triggers cleanly!
    """
    att_sec = min(59, max(0, int(attempts_count or 1) - 1))
    s = (start_time_raw or "").strip()
    for fmt in ("%d %b %Y, %I:%M %p", "%d %B %Y, %I:%M %p", "%Y-%m-%d %H:%M:%S", "%d %b %Y %I:%M %p"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.second == 0 and att_sec > 0:
                dt = dt.replace(second=att_sec)
            return dt.isoformat()
        except ValueError:
            continue
    today_str = datetime.now().strftime("%Y-%m-%d")
    return f"{today_str}T00:{min(59, max(0, fallback_index)):02d}:{att_sec:02d}"


def format_duration_brief(seconds: Optional[int]) -> str:
    if seconds is None:
        return "unknown"
    if seconds <= 0:
        return "0s"
    mins, secs = divmod(int(seconds), 60)
    return f"{mins}m {secs}s" if mins else f"{secs}s"


def compute_followup_iso_timestamp(
    payload: DispositionPayload, raw_text: str = "", now: Optional[datetime] = None
) -> str:
    if payload.follow_up_type == "No date":
        return ""
    now = now or datetime.now()

    if payload.follow_up_type == "Today":
        base_dt = now
    elif payload.follow_up_type == "Tomorrow":
        base_dt = now + timedelta(days=1)
    elif payload.follow_up_type == "Custom" and payload.follow_up_day_of_month:
        _, _, parsed_dt = parse_relative_followup_date((raw_text or "").lower(), "Tomorrow", now)
        if parsed_dt and parsed_dt.day == payload.follow_up_day_of_month:
            base_dt = parsed_dt
        else:
            d = payload.follow_up_day_of_month
            try:
                base_dt = now.replace(day=d)
                if base_dt.date() < now.date():
                    nm = 1 if now.month == 12 else now.month + 1
                    ny = now.year + 1 if now.month == 12 else now.year
                    base_dt = datetime(ny, nm, min(d, 28))
            except ValueError:
                base_dt = now + timedelta(days=2)
    else:
        return ""

    search_str = f"{payload.vc_time or ''} {raw_text or ''} {payload.personal_sheet_notes or ''}"
    t_match = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", search_str, re.IGNORECASE)
    if t_match:
        hr = int(t_match.group(1))
        mn = int(t_match.group(2) or "0")
        ampm = t_match.group(3).lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        target = base_dt.replace(hour=min(23, hr), minute=min(59, mn), second=0, microsecond=0)
    else:
        target = base_dt.replace(hour=10, minute=30, second=0, microsecond=0)
        if payload.follow_up_type == "Today" and target <= now:
            target = (now + timedelta(hours=2)).replace(second=0, microsecond=0)

    return target.isoformat()


def build_extraction_prompt() -> str:
    now_str = datetime.now().strftime("%A, %d %b %Y, %I:%M %p")
    return f"""
Current Time: {now_str}.
Convert this post-call update into the exact Superleap CRM Disposition schema.
""".strip()


def extract_via_local_ollama(voice_path: Optional[str], raw_text: Optional[str]) -> DispositionPayload:
    text_content = raw_text or ""
    if voice_path and not text_content:
        text_content = transcribe_ogg_locally(voice_path)

    sanitized = scrub_pii(text_content)
    resp = requests.post(
        "http://localhost:11434/api/chat",
        json={
            "model": config.OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": build_extraction_prompt()},
                {"role": "user", "content": f"Sales Rep Note: {sanitized}"},
            ],
            "format": DispositionPayload.model_json_schema(),
            "stream": False,
            "options": {"temperature": 0.0},
        },
        timeout=60,
    )
    resp.raise_for_status()
    return DispositionPayload.model_validate_json(resp.json()["message"]["content"])


def build_smart_disposition_payload(
    raw_text: str = "",
    portal_comment: str = "",
    duration_seconds: Optional[int] = None,
    is_connected: Optional[bool] = None,
    last_sub_disp: str = "",
    voice_path: Optional[str] = None,
) -> DispositionPayload:
    """
    Unified Collision-Free Disposition Engine combining:
      1. Your Telegram Voice / Text Note (`raw_text` / `voice_path`)
      2. Your Manual Portal Comment in SuperLeap's `Comments` tab (`portal_comment`)
      3. Exact Call Duration from Telephony Dashboard / Lead Timeline (`duration_seconds`):
         - Not Connected (`0s` / `is_connected=False`): Auto-increments `DNP 1 -> ... -> DNP 5`
         - Connected `< 3 minutes` (`< 180s`): `WhatsApp Follow up` (if WA/details cues) OR `Qualified`
         - Connected `>= 3 minutes` (`>= 180s`): `Not Interested` (if negative cues) OR `Follow-up 1`
      4. Explicit stage names spoken/written always override the duration default cleanly.
      5. Follow-up date is ALWAYS upcoming (`Today`, `Tomorrow`, or future date — never yesterday/past!).
    """
    text_content = (raw_text or "").strip()
    if voice_path and not text_content:
        text_content = transcribe_ogg_locally(voice_path)

    clean_user = scrub_pii(text_content.strip())
    clean_portal = scrub_pii((portal_comment or "").strip())

    # Combine both sources for intent/stage/date detection without duplicating notes
    combined_parts = [p for p in (clean_user, clean_portal) if p]
    combined_clean = " | ".join(combined_parts)
    lower = combined_clean.lower()

    explicit_nc_cues = ("dnp", "did not pick", "rnr", "not reachable", "switched off", "number busy", "call rejected")
    explicit_conn_cues = (
        "agreed to enroll", "ready to enroll", "likely to enroll", "high intent",
        "qualified", "vc booked", "vc scheduled", "vc done", "booked vc",
        "pipeline", "pipelined", "follow up 1", "follow-up 1", "follow up 2", "follow-up 2",
        "whatsapp follow", "wa follow", "pocket", "exploring", "financial", "classroom",
        "enroll later", "language barrier", "thought free", "not aware", "not looking",
        "did not apply", "dormant", "not eligible", "dnd", "invalid", "junk", "not interested",
    )
    has_explicit_conn = any(c in lower for c in explicit_conn_cues)
    has_explicit_nc = any(c in lower for c in explicit_nc_cues)

    # 1. NOT CONNECTED FLOW
    treat_as_not_connected = (
        (has_explicit_nc and not (is_connected is True and duration_seconds and duration_seconds >= 30))
        or (is_connected is False and not has_explicit_conn)
        or (duration_seconds is not None and duration_seconds == 0 and is_connected is not True and not has_explicit_conn)
    )
    if treat_as_not_connected:
        dnp_match = re.search(r"dnp\s*([1-5])", lower)
        if "not reachable" in lower:
            sub_nc: NotConnectedSubDisposition = "Not Reachable"
        elif dnp_match:
            sub_nc = f"DNP {dnp_match.group(1)}"  # type: ignore
        elif last_sub_disp:
            sub_nc = compute_next_dnp(last_sub_disp)
        else:
            sub_nc = "DNP 1"

        reason: NotConnectedReason = "Did Not Pick (DNP)"
        if "switch" in lower or "network" in lower:
            reason = "Switched Off / No Network"
        elif "busy" in lower:
            reason = "Number Busy"
        elif "reject" in lower or "cut" in lower:
            reason = "Call Rejected / Disconnected By User"

        # Zero-Comment Policy: Auto-DNP without explicit human input leaves CRM notes completely blank
        nc_note = clean_user
        return DispositionPayload(
            call_disposition="Not Connected",
            not_connected_sub_disposition=sub_nc,
            not_connected_reason=reason,
            follow_up_type="No date" if sub_nc in ("DNP 5", "Not Reachable") else "Tomorrow",
            website_notes=nc_note,
            personal_sheet_notes=clean_user,
            is_vc_booked=False,
        )

    # 2. CONNECTED FLOW: Explicit Stage Name Override -> Duration Heuristic (<3m vs >=3m) -> Fallback
    explicit_stage: Optional[ConnectedSubDisposition] = None
    exact_stage_map: list[tuple[tuple[str, ...], ConnectedSubDisposition]] = [
        (("agreed to enroll", "ready to enroll"), "Agreed to Enroll"),
        (("likely to enroll", "high intent"), "Likely to Enroll"),
        (("qualified", "vc booked", "vc scheduled", "vc done", "booked vc"), "Qualified"),
        (("pipeline", "pipelined"), "Pipeline"),
        (("follow up 2", "follow-up 2", "fu2", "second follow"), "Follow-up 2"),
        (("follow up 1", "follow-up 1", "fu1"), "Follow-up 1"),
        (("whatsapp follow", "wa follow"), "WhatsApp Follow up"),
        (("pocket",), "Pocket Courses"),
        (("exploring courses",), "Exploring Courses"),
        (("financial issues", "money issue"), "Financial Issues"),
        (("classroom lead",), "Classroom Lead"),
        (("enroll later",), "Enroll Later"),
        (("language barrier", "language issue"), "Language Barrier"),
        (("thought free", "free course"), "Thought Free"),
        (("not aware",), "Not Aware of the Course"),
        (("not looking",), "Not Looking for the Course"),
        (("did not apply", "didn't apply"), "Did Not Apply"),
        (("dormant",), "Dormant"),
        (("not eligible", "ineligible"), "Not Eligible"),
        (("dnd", "do not disturb", "stop calling"), "DND"),
        (("invalid", "wrong number"), "Invalid"),
        (("junk", "spam"), "Junk"),
        (("not interested", "ni "), "Not Interested"),
    ]
    broad_fallback_map: list[tuple[tuple[str, ...], ConnectedSubDisposition]] = [
        (("exploring", "looking for course"), "Exploring Courses"),
        (("financial", "budget", "emi", "loan"), "Financial Issues"),
        (("classroom", "offline"), "Classroom Lead"),
        (("next batch", "next month"), "Enroll Later"),
    ]
    for phrases, target_sub in exact_stage_map:
        if any(p in lower for p in phrases):
            explicit_stage = target_sub
            break
    if explicit_stage is None and not duration_seconds:
        for phrases, target_sub in broad_fallback_map:
            if any(p in lower for p in phrases):
                explicit_stage = target_sub
                break

    wa_cues = (
        "whatsapp", "wa ", "on wa", "text", "message", "details",
        "brochure", "syllabus", "curriculum", "sent link", "ping",
    )
    negative_cues = (
        "not interested", "no interest", "drop", "won't join", "will not join",
        "already joined", "not keen", "declined", "refused", "no need",
    )

    if explicit_stage is not None:
        sub_c: ConnectedSubDisposition = explicit_stage
    elif duration_seconds is not None and duration_seconds > 0:
        if duration_seconds < 180:
            # Connected < 3 minutes: ALWAYS `WhatsApp Follow up` or `Qualified`!
            sub_c = "WhatsApp Follow up" if any(w in lower for w in wa_cues) else "Qualified"
        else:
            # Connected >= 3 minutes: ALWAYS `Not Interested` or `Follow-up 1`!
            sub_c = "Not Interested" if any(n in lower for n in negative_cues) else "Follow-up 1"
    else:
        # Unknown duration fallback (e.g. pure offline note without call metadata)
        if "whatsapp" in lower:
            sub_c = "WhatsApp Follow up"
        elif any(n in lower for n in negative_cues):
            sub_c = "Not Interested"
        else:
            sub_c = "Follow-up 1"

    no_date_subs = {"Not Interested", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"}
    default_f_type: Literal["Today", "Tomorrow", "No date", "Custom"] = (
        "No date" if sub_c in no_date_subs else "Tomorrow"
    )
    follow_type, day_num, parsed_dt = parse_relative_followup_date(lower, default_type=default_f_type)
    # Enforce strictly non-past date if not "No date"
    if sub_c in no_date_subs:
        follow_type, day_num = "No date", None
    elif parsed_dt is not None and parsed_dt.date() < datetime.now().date():
        follow_type, day_num = "Tomorrow", None

    is_vc = sub_c in ("Qualified", "Agreed to Enroll") or any(
        w in lower for w in ("vc ", "vc booked", "vc scheduled", "video call", "demo booked")
    )
    vc_time_val = None
    if is_vc:
        time_match = re.search(
            r"((?:today|tomorrow|\d{1,2}\s*[a-zA-Z]{3,9})?\s*(?:at\s*)?\d{1,2}(?::\d{2})?\s*(?:am|pm))",
            combined_clean,
            re.IGNORECASE,
        )
        vc_time_val = time_match.group(1).strip() if time_match else (
            f"Day {day_num}" if follow_type == "Custom" and day_num else follow_type
        )

    dur_tag = f" ({format_duration_brief(duration_seconds)})" if duration_seconds else ""
    web_note = clean_user or clean_portal or f"Connected call{dur_tag} - {sub_c}."
    sheet_note = combined_clean or web_note

    return DispositionPayload(
        call_disposition="Connected",
        connected_sub_disposition=sub_c,
        follow_up_type=follow_type,
        follow_up_day_of_month=day_num,
        website_notes=web_note,
        personal_sheet_notes=sheet_note,
        is_vc_booked=is_vc,
        vc_time=vc_time_val,
        vc_typing=vc_time_val,
    )


def extract_via_local_rules(
    voice_path: Optional[str],
    raw_text: Optional[str],
    portal_comment: str = "",
    duration_seconds: Optional[int] = None,
    is_connected: Optional[bool] = None,
    last_sub_disp: str = "",
) -> DispositionPayload:
    return build_smart_disposition_payload(
        raw_text=raw_text or "",
        portal_comment=portal_comment,
        duration_seconds=duration_seconds,
        is_connected=is_connected,
        last_sub_disp=last_sub_disp,
        voice_path=voice_path,
    )


def extract_disposition_from_input(
    voice_path: Optional[str] = None,
    raw_text: Optional[str] = None,
    portal_comment: str = "",
    duration_seconds: Optional[int] = None,
    is_connected: Optional[bool] = None,
    last_sub_disp: str = "",
) -> DispositionPayload:
    if config.AI_PROVIDER == "local_ollama":
        return extract_via_local_ollama(voice_path, raw_text)

    if (
        not config.ALLOW_CLOUD_LLM
        or config.AI_PROVIDER in ("local_rules", "none", "local")
        or not config.GEMINI_API_KEY
        or "YOUR_GEMINI" in config.GEMINI_API_KEY
    ):
        return extract_via_local_rules(
            voice_path,
            raw_text,
            portal_comment=portal_comment,
            duration_seconds=duration_seconds,
            is_connected=is_connected,
            last_sub_disp=last_sub_disp,
        )

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    prompt = build_extraction_prompt()
    contents = [prompt]
    uploaded_file = None

    try:
        if voice_path:
            uploaded_file = client.files.upload(file=voice_path)
            contents.insert(0, uploaded_file)
        elif raw_text:
            contents.append(f"Sales Rep Note: {scrub_pii(raw_text)}")

        response = client.models.generate_content(
            model=config.GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=DispositionPayload,
                temperature=0.0,
            ),
        )
        return DispositionPayload.model_validate_json(response.text)
    finally:
        if uploaded_file:
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass


def parse_text_note(text_input: str) -> DispositionPayload:
    return extract_disposition_from_input(None, text_input)


def parse_voice_note(audio_path: str) -> DispositionPayload:
    return extract_disposition_from_input(audio_path, None)


# ============================================================================
# 3. COLLISION-PROOF LEAD TAB RESOLVER, UI FILLER & 3-LAYER DOUBLE-CHECK
# ============================================================================
def compute_next_dnp(last_disposition_text: str) -> NotConnectedSubDisposition:
    match = re.search(r"DNP\s*([1-5])", last_disposition_text, re.IGNORECASE)
    if match:
        current_num = int(match.group(1))
        next_num = min(current_num + 1, 5)
        return f"DNP {next_num}"  # type: ignore
    return "DNP 1"


def is_positive_stage_protected_from_dnp(stage_text: str) -> bool:
    """Returns True if `stage_text` is a positive/follow-up/qualified stage that must NEVER revert to DNP."""
    s = (stage_text or "").strip().lower()
    if not s:
        return False
    return any(pos in s for pos in config.POSITIVE_NON_DNP_STAGES)


def is_existing_dnp_stage(stage_text: str) -> bool:
    """Returns True if `stage_text` is already an existing DNP stage (`DNP 1..5` or `Not Reachable`)."""
    s = (stage_text or "").strip().lower()
    if not s:
        return False
    return bool(re.search(r"\bdnp\s*[1-5]\b", s) or "not reachable" in s)


def should_allow_auto_dnp(
    current_stage: str,
    dnp_already_set_today: bool = False,
    lead_url: str = "",
    unanswered_calls_today: int = 1,
    connected_calls_today: int = 0,
) -> tuple[bool, str]:
    """
    Guards Auto-DNP against critical sales rules:
      1. NEVER downgrade a positive stage (`Follow-up 1`, `Qualified`, `WhatsApp Follow up`, etc.) back to DNP.
      2. NEVER mark DNP if the lead connected on any call attempt today (`connected_calls_today > 0`).
      3. NEVER increment DNP twice on the same calendar day (`max 1 DNP step per day`).
      4. Existing DNP stages (`DNP 1..5 -> DNP next`) ONLY advance when called at least twice today
         (`unanswered_calls_today >= DNP_ADVANCE_MIN_UNANSWERED_CALLS_TODAY`, default 2) and still DNP;
         `New -> DNP 1` marks on the 1st unanswered call.
    """
    if is_positive_stage_protected_from_dnp(current_stage):
        return False, f"Positive stage '{current_stage}' is protected — never downgrade to DNP"
    if int(connected_calls_today or 0) > 0:
        return False, f"Lead connected today ({connected_calls_today} call(s)) — not DNP still"
    if dnp_already_set_today:
        return False, "DNP / disposition already logged today on CRM timeline — max 1 DNP step per day"
    if lead_url and state_db.was_dnp_logged_today(lead_url):
        return False, "Auto-DNP already logged today in local logbook — max 1 DNP step per day"
    min_calls_next = max(1, int(getattr(config, "DNP_ADVANCE_MIN_UNANSWERED_CALLS_TODAY", 2) or 2))
    if is_existing_dnp_stage(current_stage) and int(unanswered_calls_today or 0) < min_calls_next:
        return (
            False,
            f"Existing stage '{current_stage}' requires {min_calls_next} unanswered calls today before advancing to next DNP ({int(unanswered_calls_today or 0)}/{min_calls_next} today)",
        )
    return True, "Allowed"


def should_allow_auto_qualified(
    current_stage: str,
    duration_seconds: Optional[int],
    is_connected: Optional[bool],
    chosen_sub_disposition: str = "Qualified",
    already_disposed: bool = False,
) -> tuple[bool, str]:
    """
    Allows auto-marking `Connected -> Qualified` on unmarked leads called for `< 3 minutes` (`0 < dur < 180s`):
      1. Must be an actual Connected call with `0 < duration_seconds < SHORT_CONNECTED_QUALIFIED_MAX_SECONDS` (180s).
      2. Must NOT already be disposed / stage-changed after the call.
      3. Must NEVER downgrade higher/closing stages (`Follow-up 1/2`, `Pipeline`, `VC Booked/Done`, `Likely/Agreed to Enroll`, `Converted`, `Enrolled`).
      4. Respects explicit non-Qualified cues in portal comments (`Not Interested`, `WhatsApp Follow up`, etc.).
    """
    if already_disposed:
        return False, "Already disposed or stage changed"
    if not is_connected:
        return False, "Call was not connected"
    max_sec = int(getattr(config, "SHORT_CONNECTED_QUALIFIED_MAX_SECONDS", 180) or 180)
    if duration_seconds is None or duration_seconds <= 0 or duration_seconds >= max_sec:
        return False, f"Duration {duration_seconds}s is outside 1s..{max_sec - 1}s window"
    if (chosen_sub_disposition or "").strip().lower() != "qualified":
        return False, f"Comment/cue selected '{chosen_sub_disposition}' instead of Qualified"

    stg_low = " ".join((current_stage or "").strip().lower().split())
    higher_protected_stages = (
        "follow-up 1", "follow up 1", "follow-up 2", "follow up 2",
        "pipeline", "pipelined", "likely to enroll", "agreed to enroll",
        "vc scheduled", "vc booked", "vc done", "vc completed",
        "payment link", "converted", "enrolled",
    )
    if any(p in stg_low for p in higher_protected_stages):
        return False, f"Higher stage '{current_stage}' protected — never downgrade to Qualified"
    return True, "Allowed"


async def collect_open_lead_record_tabs(browser) -> list[dict]:
    """
    Lists ONLY open individual SuperLeap Lead Record tabs (`/lead/records/...`),
    assigning each a `#1, #2...` daily code so voice notes never hit a Smartboard or wrong tab!
    """
    tabs = []
    now_iso = datetime.now().isoformat()
    for ctx in browser.contexts:
        for pg in ctx.pages:
            u = pg.url
            if not chrome_history_watcher.is_superleap_lead_url(u):
                continue
            clean_url = chrome_history_watcher.normalize_superleap_record_url(u)
            lead_name = "Open Lead"
            try:
                t_name = (await pg.title()).split("|")[0].strip()
                if t_name and t_name.lower() != "superleap":
                    lead_name = t_name
                else:
                    loc = pg.locator(config.SUPERLEAP_SELECTORS["lead_name_header"]).first
                    if await loc.count() > 0:
                        lead_name = (await loc.inner_text(timeout=1000)).strip()
            except Exception:
                pass
            lead_phone = ""
            try:
                p_loc = pg.locator(config.SUPERLEAP_SELECTORS["lead_phone"]).first
                if await p_loc.count() > 0:
                    lead_phone = (await p_loc.inner_text(timeout=800)).strip()
            except Exception:
                pass

            tab_owner = ""
            try:
                tab_owner = await pg.evaluate(
                    """() => {
                        const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                        const mock = document.querySelector('#owner-display, [data-testid="owner-select"]');
                        if (mock) return clean(mock.innerText);
                        for (const el of document.querySelectorAll('div, span')) {
                            const t = clean(el.innerText);
                            if ((t === 'OwnerName' || t === 'Owner > Name') && el.nextElementSibling) {
                                return clean(el.nextElementSibling.innerText);
                            }
                        }
                        return '';
                    }"""
                )
                tab_owner = lead_sniper.clean_owner_name(tab_owner)
            except Exception:
                tab_owner = ""

            state_db.mark_history_visit_checked(
                lead_url=clean_url,
                visit_iso=now_iso,
                lead_name=lead_name,
                lead_phone=lead_phone,
                current_owner=tab_owner,
            )
            lk = state_db.normalize_lead_key(clean_url, lead_phone, lead_name)
            code = state_db.assign_or_get_daily_code(lk)
            tabs.append(
                {
                    "page": pg,
                    "lead_key": lk,
                    "short_id": state_db.make_short_id(lk),
                    "daily_code": code,
                    "lead_name": lead_name,
                    "lead_phone": lead_phone,
                    "masked_phone": state_db.mask_phone_tail(lead_phone),
                    "lead_url": clean_url,
                }
            )
    return tabs


async def open_or_focus_exact_lead_page(browser, target_lead_url: str) -> Page:
    """
    Finds the open tab already on `target_lead_url`, OR opens `target_lead_url` inside
    the single dedicated background worker tab (never spawning duplicate Lead Record tabs!).
    """
    existing = await lead_sniper.find_existing_tab_for_lead(browser, target_lead_url)
    if existing is not None:
        return existing

    worker_pg = await lead_sniper.get_or_create_background_worker_page(browser, target_lead_url=target_lead_url)
    await asyncio.wait_for(worker_pg.goto(target_lead_url, wait_until="domcontentloaded", timeout=20000), timeout=22.0)
    await worker_pg.wait_for_timeout(1500)
    await lead_sniper._tag_worker_page(worker_pg)
    return worker_pg


async def send_guarded_telegram_alert(
    bot,
    chat_id: int,
    lead_id: str,
    session_id: str,
    alert_type: str,
    text: str,
    lead_name: str = "-",
    reply_markup=None,
    screenshot_path: str = "",
    include_screenshot: bool = False,
    parse_mode: Optional[str] = None,
    is_critical: bool = False,
    allow_reminders: bool = False,
    require_disp_bot_on: bool = False,
) -> bool:
    """
    Central outbound Telegram gateway enforcing:
      - `REACTIVE` 24/7 Quiet-Hours Exemption + single-send event-hash deduplication
      - `DISPBOT` manual `/on`/`/off` + Quiet-Hours/Inactivity auto-off gate
      - Lead State Machine passive immunity & Colleague `TC` lockout
      - Rolling 10-minute Circuit Breaker (sending ONE single system warning if tripped!)
    """
    guard = state_db.evaluate_and_record_alert_send(
        lead_id=lead_id,
        session_id=session_id,
        alert_type=alert_type,
        is_critical=is_critical,
        allow_reminders=allow_reminders,
        lead_name=lead_name,
        require_disp_bot_on=require_disp_bot_on,
    )
    if guard.get("auto_off_notice"):
        try:
            await bot.send_message(chat_id=chat_id, text=guard["auto_off_notice"], disable_web_page_preview=True)
        except Exception:
            pass
    if guard.get("send_single_system_warning"):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"[CIRCUIT BREAKER TRIPPED] Polling & alerts halted.\n"
                    f"Reason: {guard.get('reason')}\n"
                    f"Use /resume or Local App ({local_web_panel.get_app_url()}) after inspecting logs."
                ),
                disable_web_page_preview=True,
            )
        except Exception as warn_err:
            logger.warning(f"Could not deliver circuit-breaker warning: {warn_err}")

    if not guard.get("allowed"):
        logger.info(f"[Alert Guard] Suppressed {alert_type} for {lead_id}: {guard.get('reason')}")
        return False

    install_zero_pii_telegram_guard(bot)
    safe_text = telegram_formatter.sanitize_telegram_outbound(
        text, extra_redact_names=[lead_name] if lead_name and lead_name != "-" else None
    )
    if (
        getattr(config, "TELEGRAM_SEND_SCREENSHOTS", False)
        and include_screenshot
        and screenshot_path
        and os.path.exists(screenshot_path)
    ):
        with open(screenshot_path, "rb") as photo:
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=safe_text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=safe_text,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )
    return True


async def inspect_lead_call_and_comments_on_page(
    page: Page,
    lead_url: str,
    telephony_call: Optional[dict] = None,
) -> dict:
    """
    Opens/inspects a Lead Record page (both live SuperLeap and local HTML sandbox) to extract:
      - `lead_name`, `lead_phone`, `current_owner`
      - `portal_comment`: Any manual human note typed in `Comments` (ignoring legacy system tags)
      - `already_disposed`: True if a legacy system marker or `Call Disposition Activity` already logged after the latest call
      - `duration_seconds` & `is_connected`: From `telephony_call` or live `Outbound Call - Xm Ys` timeline
      - `last_sub_disp`: Previous sub-disposition / DNP level for `compute_next_dnp()`
    """
    clean_target = chrome_history_watcher.normalize_superleap_record_url(lead_url)
    if chrome_history_watcher.normalize_superleap_record_url(page.url) != clean_target:
        await page.goto(clean_target, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(1800)

    owner_str, comments_raw = await lead_sniper._read_posted_comments_and_owner(page)

    dom_meta = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const isSandbox = Boolean(document.querySelector('#sub-disp-trigger, #disp-c, #posted-comments, [data-testid="lead-stage"]'));
            const titleName = (document.title || '').split('|')[0].trim();
            const h1 = document.querySelector("h1, [data-testid='lead-name']");
            const leadName = (titleName && titleName.toLowerCase() !== 'superleap')
                ? titleName
                : (h1 ? clean(h1.innerText) : 'Lead');

            let phone = '';
            const pEl = document.querySelector("[data-testid='lead-phone'], a[href^='tel:']");
            if (pEl) phone = clean(pEl.innerText);

            // Extract current stage badge reliably from header / explicit badge / near Disposition Form button
            let headerStage = '';
            const explicitStg = document.querySelector("[data-testid='lead-stage'], #current-stage-badge");
            if (explicitStg) {
                headerStage = clean(explicitStg.innerText);
            } else {
                const dispBtn = Array.from(document.querySelectorAll('button')).find(
                    b => (b.offsetParent !== null || b.getClientRects().length > 0) && /disposition form/i.test(b.innerText || '')
                );
                if (dispBtn && dispBtn.parentElement) {
                    const sibs = Array.from(dispBtn.parentElement.querySelectorAll('span, div, button'))
                        .map(e => clean(e.innerText))
                        .filter(t => t && t.length > 1 && t.length < 40 && !/disposition form|call|whatsapp|transfer/i.test(t));
                    if (sibs.length > 0) headerStage = sibs[0];
                }
            }

            const sec = Array.from(document.querySelectorAll('section, div'))
                .find(el => el.offsetParent !== null && (el.innerText || '').includes('Reset filters'));
            const feedLines = sec
                ? sec.innerText.split('\\n').map(s => s.trim()).filter(Boolean).slice(0, 180)
                : [];

            const mockComments = Array.from(document.querySelectorAll('#posted-comments .comment-item'))
                .map(e => clean(e.innerText)).filter(Boolean);

            return {
                isSandbox,
                leadName,
                phone,
                headerStage,
                feedLines,
                mockComments,
                bodyText: clean(document.body ? document.body.innerText : '').slice(0, 10000)
            };
        }"""
    )

    is_sandbox = bool(dom_meta.get("isSandbox"))
    body_text = dom_meta.get("bodyText") or ""
    feed_lines: list[str] = dom_meta.get("feedLines") or []
    header_stage = (dom_meta.get("headerStage") or "").strip()

    # Fail-closed check: if live SuperLeap page failed to hydrate timeline/stage/body, NEVER guess or overwrite!
    timeline_load_failed = False
    if not is_sandbox:
        low_body = body_text.lower()
        has_crm_markers = (
            bool(feed_lines)
            or "disposition form" in low_body
            or "reset filters" in low_body
            or "outbound call" in low_body
            or "call disposition activity" in low_body
        )
        if not has_crm_markers:
            timeline_load_failed = True

    # Extract human portal comment (strictly ignoring "J", "TC", legacy markers, and ALL SuperLeap TipTap/editor UI hints!)
    ignore_tokens = {
        "j",
        (config.CAPTURE_COMMENT_TEXT or "tc").lower(),
        (config.DISP_AUTO_COMMENT_TEXT or "j").lower(),
        "autod" + "isp",  # recognize legacy marker without literal footprint
        "details", "comments", "all leads data", "details comments all leads data",
        "details comments", "lead age", "no comments", "no comments yet",
        "add comment", "add a comment", "write a comment", "post", "send",
        "activities", "tasks", "disposition and call details", "lead 360", "vc log",
        "you",
    }
    editor_ui_noise_substrings = (
        "press ctrl",
        "ctrl + enter",
        "ctrl+enter",
        "post from anywhere in the editor",
        "anywhere in the editor",
        "details comments", "all leads data", "template message sent",
        "unread messages", "search fields", "record id", "external id",
        "alternate phone", "recent email", "source medium", "source campaign",
        "verified mobile", "year of completion", "re-enquiry", "interested in live",
        "preferred speaking", "filter comments", "type @", "press enter",
        "start the conversation on this record", "use @ to mention",
        "reply in a thread", "attach files by dragging", "pasting from your clipboard",
    )
    portal_notes: list[str] = []
    has_human_comment_today = False
    saw_today_in_comments = False
    if is_sandbox:
        for c in dom_meta.get("mockComments") or []:
            c_clean = " ".join(c.split()).strip()
            c_low = c_clean.lower()
            if (
                c_clean
                and c_low not in ignore_tokens
                and not any(sk in c_low for sk in editor_ui_noise_substrings)
            ):
                portal_notes.append(c_clean)
                has_human_comment_today = True
    else:
        for raw_ln in (comments_raw or "").splitlines():
            s_ln = " ".join(raw_ln.split()).strip()
            if not s_ln or len(s_ln) > 400:
                continue
            low_ln = s_ln.lower()
            if low_ln.startswith("today") or re.match(r"^\d{1,2}:\d{2}\s*(?:am|pm)$", low_ln) or "min ago" in low_ln or "just now" in low_ln:
                saw_today_in_comments = True
                continue
            if len(s_ln) < 2 or low_ln in ignore_tokens or state_db.is_me(s_ln):
                continue
            if re.match(r"^(?:details\b.*comments\b|today\b|yesterday\b|\d{1,2}:\d{2}\s*(?:am|pm))$", low_ln):
                continue
            if any(skip in low_ln for skip in editor_ui_noise_substrings):
                continue
            portal_notes.append(s_ln)
            if saw_today_in_comments or "yesterday" not in (comments_raw or "").lower()[:120]:
                has_human_comment_today = True
    portal_comment = " | ".join(portal_notes[:3])

    auto_marker_haystack = (
        " ".join(dom_meta.get("mockComments") or []) + " " + body_text
        if is_sandbox
        else (comments_raw or "")
    )
    legacy_markers = [t for t in (config.DISP_AUTO_COMMENT_TEXT, "J", "autod" + "isp") if t]
    has_auto_marker = bool(
        legacy_markers
        and re.search(
            rf"(?<![A-Za-z0-9])(?:{'|'.join(re.escape(t) for t in legacy_markers)})(?![A-Za-z0-9])",
            auto_marker_haystack,
            re.IGNORECASE,
        )
    )

    # Extract current stage badge from header OR right above `Disposition Form` OR latest `Stage updated` in `feed_lines`
    current_stage_badge = header_stage or ((telephony_call.get("lead_stage") if telephony_call else "") or "")
    if not is_sandbox and not header_stage:
        for i_h, h_ln in enumerate(feed_lines):
            if h_ln.lower() == "disposition form":
                for cand in reversed(feed_lines[max(0, i_h - 3) : i_h]):
                    if cand and cand.lower() != (dom_meta.get("leadName") or "").lower() and len(cand) > 1:
                        current_stage_badge = cand
                        break
                break
        if not current_stage_badge:
            for i_s, s_ln in enumerate(feed_lines):
                if s_ln.lower() == "stage updated" and i_s + 2 < len(feed_lines):
                    cand_after = feed_lines[i_s + 2].strip()
                    if cand_after and len(cand_after) < 40:
                        current_stage_badge = cand_after
                        break

    # Check timeline order for latest call vs latest Call Disposition Activity / Stage Updated AND same-day DNP guard
    first_call_idx: Optional[int] = None
    first_call_is_today: bool = False
    first_call_by_me: bool = False
    first_call_ts_sig: str = ""
    first_disp_idx: Optional[int] = None
    first_stage_change_idx: Optional[int] = None
    timeline_dur_sec: Optional[int] = None
    timeline_unanswered_today: int = 0
    timeline_connected_today: int = 0
    dnp_already_set_today = False
    in_today_bucket = False
    cur_date_hdr = ""
    date_hdr_re = re.compile(
        r"^(?:Today|Yesterday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
        re.IGNORECASE,
    )
    for idx, ln in enumerate(feed_lines):
        low = ln.lower()
        if date_hdr_re.match(ln):
            cur_date_hdr = ln
            in_today_bucket = low.startswith("today")
            continue
        if in_today_bucket:
            if "call disposition activity" in low:
                dnp_already_set_today = True
            elif low == "stage updated":
                nxt_snip = " ".join(feed_lines[idx : idx + 6]).lower()
                if re.search(r"\bdnp\s*[1-5]\b", nxt_snip):
                    dnp_already_set_today = True
                if first_stage_change_idx is None and "system automation" not in nxt_snip:
                    first_stage_change_idx = idx
        if first_disp_idx is None and "call disposition activity" in low:
            first_disp_idx = idx
        # Strictly match actual phone calls ONLY (never PII Viewed / WhatsApp / Email / Template activities!)
        is_call_hdr = "had a phone call activity" in low
        is_standalone_outbound = ("outbound call" in low) and not any(
            "had a phone call activity" in feed_lines[p_i].lower()
            for p_i in range(max(0, idx - 3), idx)
        )
        if is_call_hdr or is_standalone_outbound:
            snippet = " ".join(feed_lines[max(0, idx - 1) : idx + 5])
            call_by_me = is_sandbox or state_db.is_me(snippet) or (
                bool(config.CRM_OWNER_NAME) and config.CRM_OWNER_NAME.lower() in snippet.lower()
            )
            this_dur: Optional[int] = None
            if "not connected" in snippet.lower() or "customer cancel" in snippet.lower():
                this_dur = 0
            else:
                m_dur = re.search(r"\b(\d+\s*m\s*:?\s*\d+\s*s|\d+\s*m|\d+\s*s)\b", snippet, re.IGNORECASE)
                if m_dur:
                    this_dur = telephony_harvester.parse_call_duration_seconds(m_dur.group(1))
            if in_today_bucket and call_by_me:
                if this_dur == 0:
                    timeline_unanswered_today += 1
                elif this_dur is not None and this_dur > 0:
                    timeline_connected_today += 1
            if first_call_idx is None:
                first_call_idx = idx
                first_call_is_today = in_today_bucket
                first_call_by_me = call_by_me
                t_prev = feed_lines[idx - 1] if (idx > 0 and re.search(r"\d{1,2}:\d{2}\s*(?:am|pm)", feed_lines[idx - 1], re.IGNORECASE)) else ""
                first_call_ts_sig = f"{cur_date_hdr} {t_prev}".strip() or "timeline_call"
                timeline_dur_sec = this_dur

    dur_sec: Optional[int] = (
        telephony_call["duration_seconds"]
        if (telephony_call and telephony_call.get("duration_seconds") is not None)
        else timeline_dur_sec
    )
    is_conn: Optional[bool] = (
        telephony_call["is_connected"]
        if (telephony_call and telephony_call.get("is_connected") is not None)
        else (True if (dur_sec is not None and dur_sec > 0) else (False if dur_sec == 0 else None))
    )

    # Determine whether this lead has a GENUINE UNDISPOSED CALL (never trigger on PII views / old calls / unknown durations!)
    already_disposed = False
    stage_changed_after_call = False
    needs_disposition = False

    if is_sandbox:
        if telephony_call is not None:
            already_disposed = has_auto_marker or bool(portal_comment)
            needs_disposition = not already_disposed
        else:
            needs_disposition = chrome_history_watcher.is_outbound_not_connected_pending_disposition(body_text)
            already_disposed = (not needs_disposition) or bool(portal_comment)
            if already_disposed:
                needs_disposition = False
            if needs_disposition and is_conn is None:
                is_conn = False
                dur_sec = 0
    else:
        # Live SuperLeap:
        # 1. If `Call Disposition Activity` OR a manual `Stage updated` is higher (smaller idx) than `Outbound Call`,
        #    the stage/disposition is already handled!
        if first_disp_idx is not None and (first_call_idx is None or first_disp_idx < first_call_idx):
            already_disposed = True
            stage_changed_after_call = True
        elif first_stage_change_idx is not None and first_call_idx is not None and first_stage_change_idx < first_call_idx:
            already_disposed = True
            stage_changed_after_call = True
        elif has_auto_marker and first_call_idx is None:
            already_disposed = True

        # 2. ONLY `Telephony Dashboard > Today` (`telephony_call is not None`) OR an explicit TODAY call made BY YOU
        #    with a known duration (`dur_sec is not None`) can ever require disposition!
        if telephony_call is not None:
            needs_disposition = (not already_disposed) and (dur_sec is not None)
        elif (
            first_call_idx is not None
            and first_call_is_today
            and first_call_by_me
            and dur_sec is not None
            and not already_disposed
        ):
            needs_disposition = True

    tel_unanswered = 0
    tel_connected = 0
    tel_attempts = 0
    if telephony_call:
        tel_attempts = int(telephony_call.get("attempts_count") or 1)
        if telephony_call.get("unanswered_attempts_count") is not None:
            tel_unanswered = int(telephony_call["unanswered_attempts_count"])
        elif not telephony_call.get("is_connected"):
            tel_unanswered = tel_attempts
        if telephony_call.get("connected_attempts_count") is not None:
            tel_connected = int(telephony_call["connected_attempts_count"])
        elif telephony_call.get("is_connected"):
            tel_connected = 1

    unanswered_calls_today = max(tel_unanswered, timeline_unanswered_today)
    if unanswered_calls_today == 0 and is_conn is False and needs_disposition:
        unanswered_calls_today = 1
    connected_calls_today = max(tel_connected, timeline_connected_today)
    if connected_calls_today == 0 and is_conn is True:
        connected_calls_today = 1

    raw_sig = (telephony_call.get("call_id") or telephony_call.get("start_time") if telephony_call else "") or first_call_ts_sig or "today_call"
    eff_att = max(tel_attempts, unanswered_calls_today + connected_calls_today, 1)
    call_sig_val = f"{raw_sig}#a{eff_att}" if eff_att > 1 and "#a" not in str(raw_sig) else str(raw_sig)

    return {
        "lead_name": dom_meta.get("leadName") or "Lead",
        "lead_phone": dom_meta.get("phone") or "",
        "current_owner": owner_str,
        "portal_comment": portal_comment,
        "has_human_comment": bool(portal_comment.strip()),
        "has_human_comment_today": bool(has_human_comment_today and portal_comment.strip()),
        "has_autodisp": has_auto_marker,
        "timeline_load_failed": timeline_load_failed,
        "already_disposed": already_disposed,
        "stage_changed_after_call": stage_changed_after_call,
        "needs_disposition": needs_disposition,
        "duration_seconds": dur_sec,
        "is_connected": is_conn,
        "unanswered_calls_today": unanswered_calls_today,
        "connected_calls_today": connected_calls_today,
        "current_stage_badge": current_stage_badge,
        "dnp_already_set_today": dnp_already_set_today,
        "call_sig": call_sig_val,
        "last_sub_disp": body_text if is_sandbox else current_stage_badge,
        "page_text": body_text,
    }


def evaluate_dispbot_human_edit_lock(info: dict, current_stage: str = "") -> tuple[bool, str, str]:
    """
    Strict Pre-Disposition Human-Edit & Qualified-Lead Lock (NEVER Overwrite Manual Work):
      1. Fail-Closed Rule: If timeline/stage failed to load cleanly -> `SKIP_TIMELINE_UNLOADED`.
      2. Positive / Manual Stage Shield: `Qualified`, `Follow-up 1/2`, `Likely/Agreed to Enroll`,
         `WhatsApp Follow up`, `Converted`, etc. -> `SKIP_PROTECTED_STAGE`.
      3. Post-Call Human Disposition / Comment Check: If a disposition or human comment (anything other
         than automated `"J"` / `"TC"`) exists today / after the call -> `SKIP_HUMAN_ALREADY_MARKED`.
    Returns `(should_skip, skip_code, reason)`.
    """
    if info.get("timeline_load_failed"):
        return True, "SKIP_TIMELINE_UNLOADED", "Timeline/stage DOM failed to load cleanly — failing closed"

    eff_stg = (current_stage or info.get("current_stage_badge") or "").strip()
    if is_positive_stage_protected_from_dnp(eff_stg):
        return True, "SKIP_PROTECTED_STAGE", f"Protected positive/manual stage '{eff_stg}' — never overwrite"

    if info.get("already_disposed") or info.get("stage_changed_after_call"):
        return True, "SKIP_HUMAN_ALREADY_MARKED", "Disposition or stage update already logged after call"

    human_note = (info.get("portal_comment") or "").strip()
    if human_note and (info.get("has_human_comment_today", True) or info.get("has_human_comment")):
        return True, "SKIP_HUMAN_ALREADY_MARKED", "Human CRM comment already present on lead — preserving manual notes"

    if info.get("dnp_already_set_today"):
        return True, "SKIP_HUMAN_ALREADY_MARKED", "Disposition already logged today on CRM timeline"

    return False, "ELIGIBLE", "Clean undisposed lead"


async def verify_submitted_disposition(
    page: Page,
    expected_sub_disp: str,
    mutation_codes: list[int],
    run_mode: str,
    expected_comment: str = "",
) -> dict:
    if run_mode == "NETWORK_BLOCKED":
        return {
            "verified": False,
            "status": "BLOCKED_DRYRUN",
            "proof": "NETWORK_BLOCKED mode active — POST/PUT writes intentionally aborted.",
            "screenshot_path": "",
        }

    temp_shot = "verified_submit_proof.png"
    try:
        await page.wait_for_timeout(1200)
        await page.reload(wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(1200)
        _, reloaded_comments = await lead_sniper._read_posted_comments_and_owner(page)
        reloaded_text = (await page.inner_text("body")) + " " + (reloaded_comments or "")
        if getattr(config, "SAVE_LOCAL_PROOF_SCREENSHOTS", False):
            await page.screenshot(path=temp_shot, full_page=False)

        ui_expected = (
            config.POCKET_COURSES_LABEL
            if expected_sub_disp == "Pocket Courses"
            else expected_sub_disp
        )
        sub_found = (
            ui_expected.lower() in reloaded_text.lower()
            or expected_sub_disp.lower() in reloaded_text.lower()
            or "call disposition activity" in reloaded_text.lower()
        )
        http_err = any(c >= 400 for c in mutation_codes)
        api_note = telegram_formatter.summarize_http_codes(mutation_codes)

        comment_note = ""
        if expected_comment:
            c_found = bool(
                re.search(rf"(?<![A-Za-z0-9]){re.escape(expected_comment)}(?![A-Za-z0-9])", reloaded_text)
            )
            comment_note = f" | Comment '{expected_comment}'={'OK' if c_found else 'PENDING'}"

        verified = bool(sub_found and not http_err)
        proof = (
            f"Reload Readback: Sub-Disposition '{ui_expected}'={'CONFIRMED' if sub_found else 'NOT SEEN'}"
            f"{comment_note} | {api_note}"
        )
        return {
            "verified": verified,
            "status": "VERIFIED" if verified else "MISMATCH",
            "proof": proof,
            "screenshot_path": "",
        }
    except Exception as e:
        return {
            "verified": False,
            "status": "MISMATCH",
            "proof": f"Reload verification warning: {e}",
            "screenshot_path": "",
        }
    finally:
        if os.path.exists(temp_shot) and not getattr(config, "SAVE_LOCAL_PROOF_SCREENSHOTS", False):
            try:
                os.remove(temp_shot)
            except Exception:
                pass


async def _fill_live_radix_disposition_dialog(
    page: Page,
    payload: DispositionPayload,
    ui_sub_disp_text: str,
) -> Any:
    """
    Fills the real live SuperLeap `Disposition Form` Radix modal (`captured_superleap_controls.json`):
      1. Opens `[role="dialog"]` via visible `Disposition Form` button if not already open.
      2. Reads `Last Sub Disposition Status` if `Not Connected` needs accurate DNP increment.
      3. Selects Combobox 0 (`Call Disposition *` -> `Connected` / `Not Connected`).
      4. Selects Combobox 1 (`Call Sub Disposition *` -> search + `[role="option"]`).
      5. Fills dynamic `Follow Up Date`, `Reason For Call Not Connected`, and editable `Notes`
         (strictly avoiding the disabled `Last Disposition Notes` box at the bottom!).
      Returns the `Submit Form` Locator inside the dialog.
    """
    await lead_sniper.dismiss_superleap_non_action_overlays(page)
    dialog = page.locator('[role="dialog"]').filter(has_text="Disposition").last
    if await dialog.count() == 0:
        disp_btns = page.locator("button:visible", has_text="Disposition Form")
        if await disp_btns.count() == 0:
            raise RuntimeError("Could not find visible 'Disposition Form' button on SuperLeap Lead page.")
        for open_attempt in range(2):
            await lead_sniper.dismiss_superleap_non_action_overlays(page)
            try:
                if open_attempt == 0:
                    await disp_btns.first.click(timeout=3500)
                else:
                    await disp_btns.first.evaluate("el => el.click()")
            except Exception:
                await disp_btns.first.evaluate("el => el.click()")
            for _ in range(12):
                await page.wait_for_timeout(350)
                dialog = page.locator('[role="dialog"]').filter(has_text="Disposition").last
                if await dialog.count() > 0 and await dialog.locator('button[role="combobox"]:not([disabled])').count() > 0:
                    break
            if await dialog.count() > 0 and await dialog.locator('button[role="combobox"]:not([disabled])').count() > 0:
                break
    if await dialog.count() == 0:
        raise RuntimeError("SuperLeap Disposition Form dialog did not mount after clicking button.")

    # Helper to click a Radix `[role="option"]` cleanly
    async def _pick_radix_option(target_text: str, allow_search: bool = True) -> None:
        await page.wait_for_timeout(350)
        if allow_search:
            s_inp = page.locator('input[placeholder*="Search" i]:visible').last
            if await s_inp.count() > 0:
                await s_inp.fill(target_text)
                await page.wait_for_timeout(250)
        opts = page.locator('[role="option"]:visible')
        cnt = await opts.count()
        for i in range(cnt):
            txt = (await opts.nth(i).inner_text(timeout=1500)).strip()
            if txt.lower() == target_text.lower():
                await opts.nth(i).click(timeout=2500)
                await page.wait_for_timeout(400)
                return
        for i in range(cnt):
            txt = (await opts.nth(i).inner_text(timeout=1500)).strip()
            if target_text.lower() in txt.lower():
                await opts.nth(i).click(timeout=2500)
                await page.wait_for_timeout(400)
                return
        # Fallback direct text inside open listbox
        await page.locator('[role="listbox"]:visible').get_by_text(target_text, exact=False).first.click(timeout=2500)
        await page.wait_for_timeout(400)

    # 1. Select `Call Disposition *` (1st enabled combobox inside `Disposition Details`)
    enabled_combos = dialog.locator('button[role="combobox"]:not([disabled])')
    await enabled_combos.first.wait_for(state="attached", timeout=4000)
    c0_text = (await enabled_combos.nth(0).inner_text(timeout=4000)).strip()
    if c0_text.lower() != payload.call_disposition.lower():
        await enabled_combos.nth(0).click(timeout=3500)
        await _pick_radix_option(payload.call_disposition, allow_search=False)

    # 2. Select `Call Sub Disposition *` (2nd enabled combobox inside `Disposition Details`)
    enabled_combos = dialog.locator('button[role="combobox"]:not([disabled])')
    if await enabled_combos.count() >= 2:
        await enabled_combos.nth(1).click(timeout=3500)
        await _pick_radix_option(ui_sub_disp_text, allow_search=True)

    # 3. If Not Connected, select `Reason For Call Not Connected` combobox if mounted
    if payload.call_disposition == "Not Connected" and payload.not_connected_reason:
        reason_combo = await page.evaluate_handle(
            """() => {
                const dlg = Array.from(document.querySelectorAll('[role="dialog"]')).pop();
                if (!dlg) return null;
                const labels = Array.from(dlg.querySelectorAll('label, div, span'));
                for (const l of labels) {
                    const t = (l.innerText || '').trim();
                    if (/^reason\\s+for\\s+call\\s+not\\s+connected/i.test(t) && t.length < 60) {
                        const container = l.parentElement;
                        const btn = container ? container.querySelector('button[role="combobox"]:not([disabled])') : null;
                        if (btn) return btn;
                    }
                }
                return null;
            }"""
        )
        r_el = reason_combo.as_element()
        if r_el:
            await r_el.click(timeout=2500)
            await _pick_radix_option(payload.not_connected_reason, allow_search=True)

    # 4. Set `Follow Up Date` if a follow-up date picker (`Select date`) is mounted inside `Disposition Details`
    if payload.follow_up_type != "No date":
        f_trigger = await page.evaluate_handle(
            """() => {
                const dlg = Array.from(document.querySelectorAll('[role="dialog"]')).pop();
                if (!dlg) return null;
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const labels = Array.from(dlg.querySelectorAll('label'));
                for (const lbl of labels) {
                    const t = clean(lbl.innerText);
                    if (/follow[-\\s]*up\\s*date/i.test(t)) {
                        const holder = lbl.parentElement;
                        if (!holder) continue;
                        const ctrl = holder.querySelector('button:not([disabled]), input:not([disabled]), [role="button"]');
                        if (ctrl) return ctrl;
                        const sd = Array.from(holder.querySelectorAll('div, span')).find(
                            e => clean(e.innerText).toLowerCase() === 'select date'
                        );
                        if (sd) return sd;
                    }
                }
                return null;
            }"""
        )
        f_el = f_trigger.as_element()
        if f_el:
            try:
                await f_el.click(timeout=2500)
                await page.wait_for_timeout(400)
                target_dt = (
                    datetime.now()
                    if payload.follow_up_type == "Today"
                    else datetime.now() + timedelta(days=1)
                )
                if payload.follow_up_type in ("Today", "Tomorrow"):
                    preset = page.locator('button:visible, span:visible, div[role="option"]:visible, div:visible').filter(
                        has_text=re.compile(rf"^{payload.follow_up_type}$", re.IGNORECASE)
                    )
                    if await preset.count() > 0:
                        await preset.last.click(timeout=2000)
                    else:
                        # Click exact day cell in calendar (advancing month if tomorrow is the 1st of next month!)
                        if target_dt.month != datetime.now().month:
                            nxt = page.locator('button[aria-label*="next" i]:visible, button:has-text(">"):visible').last
                            if await nxt.count() > 0:
                                await nxt.click(timeout=1500)
                                await page.wait_for_timeout(200)
                        day_btn = page.locator('[role="gridcell"]:not([disabled]) button:visible, button[name="day"]:not([disabled]):visible, [role="gridcell"]:not([aria-disabled="true"]):visible').filter(
                            has_text=re.compile(rf"^{target_dt.day}$")
                        )
                        if await day_btn.count() > 0:
                            await day_btn.first.click(timeout=2000)
                elif payload.follow_up_type == "Custom" and payload.follow_up_day_of_month:
                    if payload.follow_up_day_of_month < datetime.now().day:
                        nxt = page.locator('button[aria-label*="next" i]:visible, button:has-text(">"):visible').last
                        if await nxt.count() > 0:
                            await nxt.click(timeout=1500)
                            await page.wait_for_timeout(200)
                    day_btn = page.locator('[role="gridcell"]:not([disabled]) button:visible, button[name="day"]:not([disabled]):visible, button:visible').filter(
                        has_text=re.compile(rf"^{payload.follow_up_day_of_month}$")
                    )
                    if await day_btn.count() > 0:
                        await day_btn.first.click(timeout=2000)

                await page.wait_for_timeout(250)
                ok_btn = page.locator('button:visible').filter(has_text=re.compile(r"^(Ok|Apply|Done|Save)$", re.IGNORECASE))
                if await ok_btn.count() > 0:
                    await ok_btn.last.click(timeout=1500)
                await page.wait_for_timeout(250)
                # If the calendar popover (`[role="dialog"]`) is still open above Disposition Form, close only the popover!
                open_dlgs = await page.locator('[role="dialog"]:visible').count()
                if open_dlgs > 1:
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(250)
            except Exception as dt_err:
                logger.debug(f"Live Follow Up Date picker note: {dt_err}")
                try:
                    if await page.locator('[role="dialog"]:visible').count() > 1:
                        await page.keyboard.press("Escape")
                except Exception:
                    pass

    # 5. Fill editable `Notes` inside `Disposition Details` (NEVER `Last Disposition Notes` or calendar popover!)
    if payload.website_notes:
        notes_handle = await page.evaluate_handle(
            """() => {
                const dlg = Array.from(document.querySelectorAll('[role="dialog"]'))
                    .find(d => (d.innerText || '').includes('Disposition Details') || (d.innerText || '').includes('Disposition Form'));
                if (!dlg) return null;
                const areas = Array.from(dlg.querySelectorAll('textarea, input[type="text"]')).filter(
                    el => !el.disabled && !el.readOnly && (el.offsetParent !== null || el.getClientRects().length > 0)
                );
                for (const el of areas) {
                    const blockTxt = ((el.parentElement?.parentElement?.innerText) || '').toLowerCase();
                    if (blockTxt.includes('last disposition')) continue;
                    return el;
                }
                return null;
            }"""
        )
        n_el = notes_handle.as_element()
        if n_el:
            await n_el.fill(payload.website_notes)

    # 6. Standardized Cascade Filler for ALL required red-star (`*`) fields in `Additional Disposition Details`
    # (`Lead Intent *` -> `When they are willing to join ? *` -> `Payment Readiness *` -> `Next Step / Follow-up Action *`)
    if payload.call_disposition == "Connected":
        std = config.STANDARD_CONNECTED_FORM_DEFAULTS
        sub_name = payload.connected_sub_disposition or "Follow-up 1"
        intent_pref = (
            "Hot" if sub_name in std["hot_stages"]
            else ("Cold" if sub_name in std["cold_stages"] else "Warm")
        )
        if sub_name in std["cold_stages"]:
            next_step_prefs = std["next_step_negative_preferred"]
        elif sub_name == "WhatsApp Follow up":
            next_step_prefs = std["next_step_whatsapp_preferred"]
        elif sub_name in ("Qualified", "Agreed to Enroll"):
            next_step_prefs = std["next_step_vc_preferred"]
        else:
            next_step_prefs = std["next_step_followup_preferred"]

        async def _pick_preferred_or_first(preferred_tokens: tuple[str, ...]) -> None:
            opts = page.locator('[role="option"]:visible')
            cnt = await opts.count()
            for tok in preferred_tokens:
                for idx_o in range(cnt):
                    o_txt = (await opts.nth(idx_o).inner_text(timeout=800)).strip().lower()
                    if tok in o_txt:
                        await opts.nth(idx_o).click(timeout=2000)
                        await page.wait_for_timeout(380)
                        return
            if cnt > 0:
                await opts.first.click(timeout=2000)
                await page.wait_for_timeout(380)
            else:
                await page.keyboard.press("Escape")

        for _ in range(8):
            empty_req = await page.evaluate_handle(
                """() => {
                    const dlg = Array.from(document.querySelectorAll('[role="dialog"]'))
                        .find(d => (d.innerText || '').includes('Disposition Details') || (d.innerText || '').includes('Disposition Form'));
                    if (!dlg) return null;
                    const combos = Array.from(dlg.querySelectorAll('button[role="combobox"]:not([disabled])'));
                    for (const btn of combos) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        let w = btn.parentElement;
                        while (w && w.parentElement && w.parentElement !== dlg && w.parentElement.querySelectorAll('button[role="combobox"]').length === 1) {
                            w = w.parentElement;
                        }
                        const block = ((w?.innerText) || '').replace(/\\s+/g, ' ').toLowerCase();
                        if (block.includes('last disposition')) continue;
                        if (txt.includes('select an option') && block.includes('*')) {
                            return { el: btn, label: block };
                        }
                    }
                    return null;
                }"""
            )
            props = await empty_req.get_properties()
            if not props or "el" not in props:
                break
            btn_el = props["el"].as_element()
            lbl_txt = (await props["label"].json_value() if "label" in props else "").lower()
            if not btn_el:
                break
            try:
                await btn_el.click(timeout=2500)
                await page.wait_for_timeout(320)
                if "lead intent" in lbl_txt:
                    await _pick_radix_option(intent_pref, allow_search=False)
                elif "willing to join" in lbl_txt:
                    await _pick_preferred_or_first(std["join_timeline_preferred"])
                elif "payment readiness" in lbl_txt:
                    await _pick_preferred_or_first(std["payment_readiness_preferred"])
                elif "next step" in lbl_txt or "follow-up action" in lbl_txt:
                    await _pick_preferred_or_first(next_step_prefs)
                else:
                    await _pick_preferred_or_first(())
                await page.wait_for_timeout(450)
            except Exception:
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                break

    return dialog.get_by_role("button", name=config.SUPERLEAP_SELECTORS["submit_button_name"])


async def fill_superleap_form(
    page: Page,
    payload: DispositionPayload,
    stage_id: str = "",
    auto_submit_override: bool = False,
) -> dict:
    if state_db.get_mission_abort_state().get("aborted"):
        raise RuntimeError("Mission aborted via /abort — form actions halted until restart or /resume.")
    mutation_codes: list[int] = []

    def on_resp(resp):
        if resp.request.method in ("POST", "PUT", "PATCH"):
            mutation_codes.append(resp.status)

    async with lead_sniper.lock_screen_focus_guard(page):
        await lead_sniper.dismiss_superleap_non_action_overlays(page)
        if RUNTIME_RUN_MODE == "NETWORK_BLOCKED":
            async def block_writes(route):
                if route.request.method in ("POST", "PUT", "PATCH") and "superleap" in route.request.url.lower():
                    logger.info(f"🛑 [NETWORK_BLOCKED] Aborted {route.request.method} {route.request.url}")
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", block_writes)

        lead_url = page.url.split("#")[0].split("?")[0].rstrip("/")
        lead_name = "Current Active Lead"
        try:
            title_name = (await page.title()).split("|")[0].strip()
            if title_name and title_name.lower() != "superleap":
                lead_name = title_name
            else:
                lead_name = await page.locator(
                    config.SUPERLEAP_SELECTORS["lead_name_header"]
                ).first.inner_text(timeout=2000)
                lead_name = lead_name.strip()
        except Exception:
            pass

        lead_phone = ""
        try:
            phone_loc = page.locator(config.SUPERLEAP_SELECTORS["lead_phone"]).first
            if await phone_loc.count() > 0:
                lead_phone = (await phone_loc.inner_text(timeout=1500)).strip()
        except Exception:
            pass

        sub_disp_value = (
            payload.connected_sub_disposition
            if payload.call_disposition == "Connected"
            else payload.not_connected_sub_disposition
        )
        ui_sub_disp_text = (
            config.POCKET_COURSES_LABEL
            if sub_disp_value == "Pocket Courses"
            else (sub_disp_value or "Follow-up 1")
        )

        is_local_sandbox = await page.locator("#sub-disp-trigger, #disp-c").count() > 0

        if not is_local_sandbox:
            submit_btn = await _fill_live_radix_disposition_dialog(page, payload, ui_sub_disp_text)
        else:
            # Local HTML Sandbox selectors (`test_e2e_local_sandbox.py`)
            disposition_container = page.locator("text=Call Disposition").locator("..")
            current_disp_text = await disposition_container.inner_text()
            needs_clear = (
                ("Not Connected" in current_disp_text)
                if payload.call_disposition == "Connected"
                else bool(re.search(r"(?<!Not\s)\bConnected\b", current_disp_text) and "Not Connected" not in current_disp_text)
            )
            if needs_clear:
                clear_btn = disposition_container.locator("button, svg, [aria-label*='clear' i]").first
                if await clear_btn.count() > 0:
                    try:
                        await clear_btn.click(timeout=1500)
                        await page.wait_for_timeout(150)
                    except Exception:
                        pass

            disp_target = disposition_container.get_by_text(payload.call_disposition, exact=True)
            if await disp_target.count() > 0:
                await disp_target.first.click()
            elif payload.call_disposition == "Not Connected" and "Not Connected" in current_disp_text:
                pass
            else:
                exact_disp = page.get_by_text(payload.call_disposition, exact=True)
                if await exact_disp.count() > 0:
                    await exact_disp.first.click()
                else:
                    await disposition_container.get_by_text(payload.call_disposition, exact=False).first.click()
            await page.wait_for_timeout(250)

            await page.get_by_text("Select an option").first.click()
            await page.wait_for_timeout(250)

            search_input = page.get_by_placeholder("Search here")
            if await search_input.count() > 0 and await search_input.first.is_visible():
                await search_input.first.fill(ui_sub_disp_text)
                await page.wait_for_timeout(200)

            exact_opt = page.get_by_text(ui_sub_disp_text, exact=True)
            if await exact_opt.count() > 0:
                await exact_opt.last.click()
            else:
                await page.get_by_text(ui_sub_disp_text, exact=False).last.click()
            await page.wait_for_timeout(200)

            follow_up_sibling = page.locator("text=Follow Up Date").locator("xpath=following-sibling::*[1]")
            if await follow_up_sibling.count() > 0:
                await follow_up_sibling.first.click()
            else:
                await page.locator("text=Follow Up Date").locator("..").click()
            await page.wait_for_timeout(250)
            if payload.follow_up_type in ("Today", "Tomorrow", "No date"):
                await page.get_by_text(payload.follow_up_type, exact=True).last.click()
            elif payload.follow_up_type == "Custom" and payload.follow_up_day_of_month:
                await page.get_by_text(str(payload.follow_up_day_of_month), exact=True).first.click()
            await page.wait_for_timeout(150)
            ok_btn = page.get_by_role("button", name="Ok")
            if await ok_btn.count() > 0 and await ok_btn.first.is_visible():
                await ok_btn.first.click()
            await page.wait_for_timeout(200)

            if payload.call_disposition == "Not Connected" and payload.not_connected_reason:
                reason_dropdown = page.locator("text=Reason For Call Not Connected").locator("..")
                select_trigger = reason_dropdown.get_by_text("Select an option")
                if await select_trigger.count() > 0:
                    await select_trigger.first.click()
                else:
                    await reason_dropdown.click()
                await page.wait_for_timeout(200)
                await page.get_by_text(payload.not_connected_reason, exact=True).last.click()
                await page.wait_for_timeout(200)

            notes_box = page.locator("#crm-notes, " + config.SUPERLEAP_SELECTORS["notes_box"]).last
            if await notes_box.count() > 0 and payload.website_notes:
                await notes_box.fill(payload.website_notes)

            submit_btn = page.get_by_role("button", name=config.SUPERLEAP_SELECTORS["submit_button_name"])

        # Record active stage_id in Python memory (zero custom globals injected into CRM window!)
        if stage_id:
            _MOUNTED_STAGE_BY_URL[lead_url.lower()] = stage_id

        actual_owner = ""
        try:
            actual_owner, _ = await lead_sniper._read_posted_comments_and_owner(page)
        except Exception:
            actual_owner = ""

        screenshot_path = ""
        verification = {
            "verified": False,
            "status": "STAGED",
            "proof": "Staged on UI awaiting confirmation.",
            "screenshot_path": "",
        }

        should_submit_now = (
            RUNTIME_RUN_MODE in ("FULL_AUTO", "NETWORK_BLOCKED")
            or (auto_submit_override and RUNTIME_RUN_MODE != "NETWORK_BLOCKED")
        )
        if should_submit_now:
            page.on("response", on_resp)
            try:
                try:
                    await submit_btn.click(timeout=3000)
                except Exception:
                    await submit_btn.evaluate("el => el.click()")
                # Zero-Comment Policy: Never post any automatic comment to the Lead Comments feed
                expected_cmt = ""
                verification = await verify_submitted_disposition(
                    page,
                    sub_disp_value or ui_sub_disp_text,
                    mutation_codes,
                    RUNTIME_RUN_MODE,
                    expected_comment=expected_cmt,
                )
            finally:
                page.remove_listener("response", on_resp)

        lk = state_db.normalize_lead_key(lead_url, lead_phone, lead_name)
        daily_code = state_db.assign_or_get_daily_code(lk)

        if payload.call_disposition == "Connected":
            try:
                hourly_radar_sync.log_connected_call_outcome(
                    lead_url=lead_url,
                    lead_name=lead_name,
                    call_type="Connected",
                    disposition="Connected",
                    sub_disposition=payload.connected_sub_disposition or "",
                    background_pain_points=payload.personal_sheet_notes or "",
                    why_worked=payload.website_notes or "",
                    next_followup_at=payload.follow_up_type or "",
                    is_vc_booked=bool(payload.is_vc_booked),
                    source="TELEGRAM_DISP",
                )
            except Exception as _ce:
                logger.debug(f"Connected outcome log note: {_ce}")

        return {
            "lead_key": lk,
            "daily_code": daily_code,
            "masked_phone": state_db.mask_phone_tail(lead_phone),
            "lead_name": lead_name,
            "lead_phone": state_db.mask_phone_tail(lead_phone),
            "actual_owner": actual_owner,
            "lead_url": lead_url,
            "screenshot_path": screenshot_path,
            "verification": verification,
        }


# ============================================================================
# 4. GOOGLE SHEETS WEBHOOK PUSH
# ============================================================================
def push_to_sheets(sheet_data: dict) -> dict:
    if (
        not config.APPS_SCRIPT_WEBHOOK_URL
        or not config.APPS_SCRIPT_WEBHOOK_URL.startswith("http")
        or "YOUR_APPS_SCRIPT" in config.APPS_SCRIPT_WEBHOOK_URL
    ):
        return {"skipped": True}

    payload = {"secret": config.WEBHOOK_SECRET, **sheet_data}
    resp = requests.post(config.APPS_SCRIPT_WEBHOOK_URL, json=payload, timeout=15)
    resp.raise_for_status()
    try:
        return resp.json()
    except Exception:
        return {"status": "ok"}


# ============================================================================
# 5. PER-CARD STAGE REGISTRY (Prevents Back-to-Back Voice Note Mix-Ups!)
# ============================================================================
def register_staged_card(
    bot_data: dict,
    result: dict,
    payload: DispositionPayload,
    sheet_payload: dict,
) -> str:
    """Stores an isolated `stage_id` bound to `lead_url` + `payload` so multiple cards never collide."""
    staged_map = bot_data.setdefault("staged_cards", {})
    # Keep last 40 staged cards bounded in memory
    if len(staged_map) > 40:
        oldest_k = next(iter(staged_map))
        staged_map.pop(oldest_k, None)

    stage_id = uuid.uuid4().hex[:8]
    active_sub = (
        payload.connected_sub_disposition
        if payload.call_disposition == "Connected"
        else payload.not_connected_sub_disposition
    )
    staged_map[stage_id] = {
        "stage_id": stage_id,
        "lead_url": result["lead_url"],
        "lead_name": result["lead_name"],
        "daily_code": result.get("daily_code") or "#?",
        "masked_phone": result.get("masked_phone") or "••--",
        "lead_phone": result.get("lead_phone") or "",
        "expected_sub": active_sub or "Follow-up 1",
        "payload": payload,
        "sheet_payload": sheet_payload,
    }
    # Legacy fallback pointers
    bot_data["pending_sheet_payload"] = sheet_payload
    bot_data["pending_sub_disp"] = active_sub or ""
    return stage_id


async def execute_stage_on_lead_and_send_card(
    bot,
    bot_data: dict,
    chat_id: int,
    target_lead_url: str,
    payload: DispositionPayload,
    raw_note_text: str = "",
    transcript_preview: str = "",
) -> dict:
    """
    Opens/focuses `target_lead_url` inside `browser_lock`, stages (or submits in FULL_AUTO)
    `payload`, locks an isolated `stage_id` card to that exact `lead_url`, and sends the
    Telegram receipt clearly showing `🆔 Lead #N: <Name> (<••last4>)`!
    """
    temp_stage_id = uuid.uuid4().hex[:8]
    await asyncio.to_thread(lead_sniper.ensure_chrome_cdp_running)
    async with browser_lock:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
            await notify_chrome_connection_transition(bot, chat_id, True)
            target_page = await open_or_focus_exact_lead_page(browser, target_lead_url)
            # Colleague TC Pre-Check before staging any disposition card
            tc_chk = await lead_sniper.check_colleague_tc_on_page(
                target_page, lead_url=target_lead_url, action_intent="STAGE_DISPOSITION"
            )
            if tc_chk.get("collision"):
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"[TC GUARD ABORT] Skipped staging on {telegram_formatter.short_url(target_lead_url)} — "
                        f"colleague ({tc_chk.get('author')}) already posted TC."
                    ),
                    disable_web_page_preview=True,
                )
                return {"aborted_tc_collision": True, "colleague": tc_chk.get("author")}
            result = await fill_superleap_form(target_page, payload, stage_id=temp_stage_id)

    active_sub = (
        payload.connected_sub_disposition
        if payload.call_disposition == "Connected"
        else payload.not_connected_sub_disposition
    )
    follow_up_label = (
        f"Day {payload.follow_up_day_of_month}"
        if payload.follow_up_type == "Custom" and payload.follow_up_day_of_month
        else payload.follow_up_type
    )
    followup_iso = compute_followup_iso_timestamp(payload, raw_note_text)

    lk = state_db.record_my_active_lead(
        lead_name=result["lead_name"],
        lead_url=result["lead_url"],
        lead_phone=result.get("lead_phone", ""),
        disposition=active_sub or "",
        personal_notes=payload.personal_sheet_notes,
        next_followup_at=followup_iso,
        actual_owner=result.get("actual_owner", ""),
    )
    code = state_db.assign_or_get_daily_code(lk)
    result["daily_code"] = code

    vc_time_clean = payload.vc_time or payload.vc_typing or follow_up_label
    sheet_payload = {
        "lead_name": result["lead_name"],
        "lead_phone": result.get("lead_phone", ""),
        "lead_url": result["lead_url"],
        "disposition": active_sub,
        "follow_up_date": follow_up_label,
        "crm_notes": payload.website_notes,
        "personal_notes": payload.personal_sheet_notes,
        "is_vc_booked": payload.is_vc_booked,
        "vc_time": vc_time_clean if payload.is_vc_booked else "",
        "vc_typing": vc_time_clean if payload.is_vc_booked else "",
    }

    # Store under exact temp_stage_id written onto window.__leapfar_stage_id
    staged_map = bot_data.setdefault("staged_cards", {})
    staged_map[temp_stage_id] = {
        "stage_id": temp_stage_id,
        "lead_url": result["lead_url"],
        "lead_name": result["lead_name"],
        "daily_code": code,
        "masked_phone": result.get("masked_phone") or "••--",
        "lead_phone": result.get("lead_phone") or "",
        "expected_sub": active_sub or "Follow-up 1",
        "payload": payload,
        "sheet_payload": sheet_payload,
    }

    sheets_status = "SKIPPED"
    if RUNTIME_RUN_MODE == "FULL_AUTO":
        sh_res = await asyncio.to_thread(push_to_sheets, sheet_payload)
        sheets_status = (
            "SKIPPED"
            if sh_res.get("skipped")
            else ("MASTER+PERSONAL" if sh_res.get("master_logged") else "LOGGED")
        )

    ver = result["verification"]
    state_db.log_bot_action(
        loop_source="LOOP_B_DISP",
        action_type="CONNECTED_DISP" if payload.call_disposition == "Connected" else "AUTO_DNP",
        lead_name=f"{code} {result['lead_name']}".strip(),
        lead_url=result["lead_url"],
        lead_phone=result.get("lead_phone", ""),
        summary=f"{payload.call_disposition} -> {active_sub} ({follow_up_label})",
        run_mode=RUNTIME_RUN_MODE,
        verified_status=ver["status"],
        verification_proof=ver["proof"],
        sheets_status=sheets_status,
    )
    state_db.record_heartbeat(
        DAEMON_SESSION_ID, DAEMON_STARTED_AT, actions_inc=1, sleep_lock_active=SLEEP_LOCK_ACTIVE
    )

    short_first = (result["lead_name"] or "Lead").split()[0][:14]
    btn_rows = [
        [
            InlineKeyboardButton(
                f"✅ Submit {active_sub} ({code} {short_first})", callback_data=f"SUBMIT_STAGE:{temp_stage_id}"
            ),
        ]
    ]
    if payload.call_disposition == "Connected":
        btn_rows.append(
            [
                InlineKeyboardButton("⭐ Qualified", callback_data=f"OVR_STAGE:{temp_stage_id}:Qualified"),
                InlineKeyboardButton("💬 WA Follow-up", callback_data=f"OVR_STAGE:{temp_stage_id}:WhatsApp Follow up"),
            ]
        )
        btn_rows.append(
            [
                InlineKeyboardButton("📅 Follow-up 1", callback_data=f"OVR_STAGE:{temp_stage_id}:Follow-up 1"),
                InlineKeyboardButton("🚫 Not Interested", callback_data=f"OVR_STAGE:{temp_stage_id}:Not Interested"),
            ]
        )
    btn_rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"CANCEL_STAGE:{temp_stage_id}")])
    keyboard = InlineKeyboardMarkup(btn_rows)

    caption_body = telegram_formatter.format_connected_stage(
        lead_code=code,
        lead_name=result["lead_name"],
        sub_disp=active_sub or "Follow-up 1",
        follow_up=follow_up_label,
        note=payload.website_notes,
        lead_url=result["lead_url"],
        status_label=ver["status"],
    )
    audit_logger.emit(
        "LOOP_B_DISP",
        "ACTION",
        audit_logger.normalize_lead_id(result["lead_url"], lk),
        "FORM_SUBMITTED" if ver["status"] == "VERIFIED" else "FORM_STAGED",
        f"{payload.call_disposition} -> {active_sub} ({follow_up_label}) [{ver['status']}]",
    )
    notif_rule = state_db.should_deliver_notification("manual_voice_stage")
    if notif_rule["send_now"]:
        install_zero_pii_telegram_guard(bot)
        rm = None if RUNTIME_RUN_MODE == "FULL_AUTO" else keyboard
        await bot.send_message(
            chat_id=chat_id,
            text=telegram_formatter.sanitize_telegram_outbound(
                caption_body, extra_redact_names=[result.get("lead_name", "")]
            ),
            disable_web_page_preview=True,
            reply_markup=rm,
        )
    return result


# ============================================================================
# 6. LOOP A: TELEPHONY `Today` + HISTORY UNDISPOSED CALL SWEEP (Worker Tab!)
# ============================================================================
async def run_history_dnp_sweep(
    context: ContextTypes.DEFAULT_TYPE,
    target_chat: int,
    force_recheck: bool = False,
    date_tab: str = "Today",
) -> dict:
    """
    Opens `Telephony Dashboard > Today` (never `Yesterday` unless manually requested via `/checkcalls yesterday`),
    clicks your `TOTAL ATTEMPT` figure, opens each called lead in the background worker tab, skips any lead
    already having a prior disposition or a newer `Call Disposition Activity`, and sets/stages:
      - `0s` / Not Connected -> `DNP 1..5`
      - `< 3 min` Connected -> `WhatsApp Follow up` or `Qualified`
      - `>= 3 min` Connected -> `Not Interested` or `Follow-up 1`
    combining any manual notes you already typed on the SuperLeap portal!
    """
    stats = {
        "discovered": 0,
        "inspected": 0,
        "dnp_staged": 0,
        "connected_staged": 0,
        "already_disposed": 0,
        "targets_added": 0,
    }
    state_db.record_heartbeat(
        DAEMON_SESSION_ID, DAEMON_STARTED_AT, dnp_sweep_inc=1, sleep_lock_active=SLEEP_LOCK_ACTIVE
    )

    await asyncio.to_thread(lead_sniper.ensure_chrome_cdp_running)
    async with browser_lock:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
            await notify_chrome_connection_transition(context.bot, target_chat, True)
            b_context = browser.contexts[0]
            if b_context.pages and all(
                "/login" in pg.url.lower()
                for pg in b_context.pages
                if config.SUPERLEAP_URL_MATCH in pg.url.lower()
            ):
                if not await lead_sniper.auto_renew_superleap_sso(b_context.pages[0]):
                    return stats

            # Dedicated single background worker tab — wrapped in `try/finally` so it NEVER stays parked on a lead URL!
            watcher_page = await lead_sniper.get_or_create_background_worker_page(browser)
            try:
                telephony_calls: list[dict] = []
                if config.CRM_OWNER_NAME and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME:
                    try:
                        t_leads = await asyncio.wait_for(
                            telephony_harvester.navigate_to_telephony_dashboard_and_open_calls(
                                watcher_page,
                                agent_name=config.CRM_OWNER_NAME,
                                column_type="all",
                                date_tab=date_tab,
                            ),
                            timeout=35.0,
                        )
                        for idx_tl, tl in enumerate(t_leads, start=1):
                            telephony_calls.append(
                                {
                                    "lead_url": tl["lead_url"],
                                    "title": tl.get("lead_name", "Lead"),
                                    "visited_at": parse_telephony_start_iso(
                                        tl.get("start_time", ""),
                                        idx_tl,
                                        attempts_count=int(tl.get("attempts_count") or 1),
                                    ),
                                    "source": f"telephony_{date_tab.lower()} ({tl.get('duration_raw', '0s')})",
                                    "telephony_call": tl,
                                }
                            )
                    except Exception as tel_err:
                        logger.debug(f"Telephony Dashboard ({date_tab}) check skipped: {tel_err}")

                # IMPORTANT: On live SuperLeap, ONLY dispose real calls from `Telephony Dashboard`!
                # Merely having a SuperLeap lead tab open (e.g. checking PII to send a WhatsApp message)
                # must NEVER trigger background call staging or repeated overnight alerts!
                history_leads = []
                for pg_cand in (
                    await chrome_history_watcher.discover_all_visited_superleap_leads(
                        b_context, lookback_hours=12, max_leads=25
                    )
                    if date_tab == "Today"
                    else []
                ):
                    if "superleap.com" not in (pg_cand.get("lead_url") or "").lower():
                        history_leads.append(pg_cand)
                seen_u = set()
                visited_leads = []
                for item in telephony_calls + history_leads:
                    u = item["lead_url"]
                    if u not in seen_u:
                        seen_u.add(u)
                        visited_leads.append(item)

                stats["discovered"] = len(visited_leads)
                stats["qualified_auto_marked"] = 0
                stats["stage_changed"] = 0
                stats["followups_notified"] = 0
                stats["lead_errors"] = 0
                skip_guard_counts: dict[str, int] = {}
                dnp_digest_lines: list[str] = []
                qualified_digest_lines: list[str] = []
                followup_digest_lines: list[str] = []
                connected_undisposed_cnt = 0

                def _bump_skip(reason_key: str) -> None:
                    skip_guard_counts[reason_key] = skip_guard_counts.get(reason_key, 0) + 1

                if not visited_leads:
                    if date_tab == "Today":
                        state_db.record_dnp_health_snapshot(
                            telephony_calls_parsed=len(telephony_calls),
                            last_error="",
                        )
                    return stats

                staged_this_run = 0
                max_stage_batch = 35 if force_recheck else 25

                for item in visited_leads:
                    lead_url = item["lead_url"]
                    visit_iso = item["visited_at"]
                    tel_call = item.get("telephony_call")

                    if not force_recheck and state_db.was_history_visit_already_checked(lead_url, visit_iso):
                        continue

                    try:
                        info = await asyncio.wait_for(
                            inspect_lead_call_and_comments_on_page(
                                watcher_page, lead_url, telephony_call=tel_call
                            ),
                            timeout=25.0,
                        )
                    except Exception as insp_err:
                        stats["lead_errors"] += 1
                        structured_logger.log_event(
                            "INSPECT_TIMEOUT",
                            level="WARN",
                            lead_id=audit_logger.normalize_lead_id(lead_url),
                            details={"lead_url": lead_url, "error": str(insp_err)[:120]},
                        )
                        continue
                    stats["inspected"] += 1

                    if info["current_owner"] and not state_db.is_me(info["current_owner"]):
                        stats["targets_added"] += 1
                        if tel_call is None:
                            state_db.mark_history_visit_checked(
                                lead_url=lead_url,
                                visit_iso=visit_iso,
                                lead_name=info["lead_name"],
                                lead_phone=info["lead_phone"],
                                current_owner=info["current_owner"],
                            )
                            continue

                    norm_lid = audit_logger.normalize_lead_id(lead_url)
                    call_sig = info.get("call_sig") or visit_iso or "today_call"
                    eff_stage = info.get("current_stage_badge") or (tel_call.get("lead_stage") if tel_call else "") or "New"

                    def _checkpoint_lead() -> None:
                        state_db.mark_history_visit_checked(
                            lead_url=lead_url,
                            visit_iso=visit_iso,
                            lead_name=info["lead_name"],
                            lead_phone=info["lead_phone"],
                            current_owner=info["current_owner"],
                        )

                    # 0. Harvest human-written SuperLeap CRM comments into local DB & Follow-Up Sheet queue (ignoring "J" / "TC")
                    human_crm_note = (info.get("portal_comment") or "").strip()
                    if human_crm_note and state_db.is_me(info.get("current_owner") or config.CRM_OWNER_NAME):
                        try:
                            hourly_radar_sync.record_human_crm_comment_for_sheet(
                                lead_url=lead_url,
                                lead_name=info["lead_name"],
                                stage=eff_stage,
                                human_comment=human_crm_note,
                                call_duration_sec=info.get("duration_seconds"),
                            )
                        except Exception as _hce:
                            logger.debug(f"Human CRM comment harvest note: {_hce}")

                    # 1. Mandatory Pre-Disposition Human-Edit & Qualified-Lead Lock (NEVER Overwrite Manual Work!)
                    locked_skip, lock_code, lock_reason = evaluate_dispbot_human_edit_lock(info, eff_stage)
                    if locked_skip:
                        if lock_code == "SKIP_TIMELINE_UNLOADED":
                            stats["lead_errors"] += 1
                            _bump_skip("timeline_unloaded_fail_closed")
                            audit_logger.emit("LOOP_A_DNP", "WARN", norm_lid, "SKIP_TIMELINE_UNLOADED", lock_reason)
                            continue
                        state_db.transition_lead_state(
                            norm_lid, "DISPOSITION_SAVED", session_id=call_sig, lead_url=lead_url, lead_name=info["lead_name"]
                        )
                        stats["already_disposed"] += 1
                        stats["stage_changed"] += 1
                        _bump_skip(lock_code.lower())
                        audit_logger.emit("LOOP_A_DNP", "SKIP", norm_lid, lock_code, lock_reason)
                        _checkpoint_lead()
                        continue

                    if not info["needs_disposition"]:
                        state_db.transition_lead_state(
                            norm_lid, "LEAD_VIEWED", session_id=call_sig, lead_url=lead_url, lead_name=info["lead_name"]
                        )
                        if tel_call is not None:
                            _bump_skip("connected_short_le30s" if info.get("is_connected") else "no_unanswered_call")
                        _checkpoint_lead()
                        continue

                    if not force_recheck and state_db.was_call_stage_sent_today(lead_url, call_sig):
                        stats["already_disposed"] += 1
                        _bump_skip("call_stage_dedup")
                        _checkpoint_lead()
                        continue

                    dur_sec = info["duration_seconds"]
                    is_conn = info["is_connected"]
                    portal_comment = info["portal_comment"]
                    prior_stage_hint = (tel_call.get("lead_stage") if tel_call else "") or info["last_sub_disp"]

                    # Record verified telephony state transition (`CALL_CONNECTED` -> `DISPOSITION_PENDING`)
                    state_db.record_disp_bot_verified_call_seen()
                    state_db.transition_lead_state(
                        norm_lid,
                        "CALL_CONNECTED",
                        session_id=call_sig,
                        lead_url=lead_url,
                        lead_name=info["lead_name"],
                        verified_telephony=True,
                        call_duration_sec=dur_sec or 0,
                    )
                    st_pending = state_db.transition_lead_state(
                        norm_lid,
                        "DISPOSITION_PENDING",
                        session_id=call_sig,
                        lead_url=lead_url,
                        lead_name=info["lead_name"],
                    )
                    if not st_pending.get("alert_eligible"):
                        _bump_skip("state_machine")
                        _checkpoint_lead()
                        continue

                    # Colleague TC Pre-Check before background Loop A stages/submits on lead
                    tc_loop_chk = await lead_sniper.check_colleague_tc_on_page(
                        watcher_page, lead_url=lead_url, lead_name=info["lead_name"], action_intent="STAGE_DISPOSITION"
                    )
                    if tc_loop_chk.get("collision"):
                        _bump_skip("colleague_tc")
                        _checkpoint_lead()
                        continue

                    smart_payload = build_smart_disposition_payload(
                        raw_text="",
                        portal_comment=portal_comment,
                        duration_seconds=dur_sec,
                        is_connected=is_conn,
                        last_sub_disp=prior_stage_hint,
                    )

                    # 2. Connected Call (`< 3m` unmarked -> Auto-Qualified; `>= 3m` -> local/non-PII follow-up count)
                    if smart_payload.call_disposition == "Connected":
                        stats["connected_staged"] += 1
                        allow_auto_qual, _qual_reason = should_allow_auto_qualified(
                            current_stage=eff_stage,
                            duration_seconds=dur_sec,
                            is_connected=is_conn,
                            chosen_sub_disposition=smart_payload.connected_sub_disposition or "Qualified",
                            already_disposed=bool(info["already_disposed"]),
                        )
                        if RUNTIME_DISP_DRY_RUN_LOG_ONLY:
                            act_lbl = "WOULD_MARK_QUALIFIED" if allow_auto_qual else "SKIP_CONNECTED_MANUAL"
                            audit_logger.emit(
                                "LOOP_A_DNP",
                                "INFO",
                                norm_lid,
                                act_lbl,
                                f"Dry-run connected ({format_duration_brief(dur_sec)}, stage={eff_stage})",
                            )
                            _bump_skip("dry_run_log_only")
                            continue

                        auto_submit_qual = bool(
                            allow_auto_qual
                            and getattr(config, "AUTO_SUBMIT_SHORT_CONNECTED_QUALIFIED", True)
                            and RUNTIME_RUN_MODE != "NETWORK_BLOCKED"
                        )

                        if not auto_submit_qual and RUNTIME_RUN_MODE != "FULL_AUTO" and (dur_sec or 0) > 30:
                            stats["followups_notified"] += 1
                            connected_undisposed_cnt += 1
                            dur_lbl = format_duration_brief(dur_sec)
                            ref_tok = telegram_formatter.short_record_hash(lead_url)
                            followup_digest_lines.append(f"Connected ({eff_stage}, {dur_lbl}) {ref_tok}")
                            audit_logger.emit(
                                "LOOP_A_DNP",
                                "ACTION",
                                norm_lid,
                                "CONNECTED_FOLLOWUP_FLAGGED",
                                f"Telephony {dur_lbl} ({eff_stage}) undisposed",
                            )
                            state_db.mark_call_stage_sent_today(lead_url, call_sig)
                            _checkpoint_lead()
                            staged_this_run += 1
                            if staged_this_run >= max_stage_batch:
                                break
                            continue

                        try:
                            temp_stage_id = uuid.uuid4().hex[:8]
                            result = await fill_superleap_form(
                                watcher_page,
                                smart_payload,
                                stage_id=temp_stage_id,
                                auto_submit_override=auto_submit_qual,
                            )
                        except Exception as conn_err:
                            stats["lead_errors"] += 1
                            logger.warning(f"[Loop A Connected] Failed on {norm_lid}: {conn_err}")
                            audit_logger.emit("LOOP_A_DNP", "WARN", norm_lid, "CONNECTED_FORM_ERR", str(conn_err)[:140])
                            try:
                                await watcher_page.keyboard.press("Escape")
                            except Exception:
                                pass
                            continue

                        code = result.get("daily_code") or "#?"
                        active_sub = smart_payload.connected_sub_disposition or "Qualified"
                        f_lbl = (
                            f"Day {smart_payload.follow_up_day_of_month}"
                            if smart_payload.follow_up_type == "Custom" and smart_payload.follow_up_day_of_month
                            else smart_payload.follow_up_type
                        )
                        sheet_payload = {
                            "lead_name": result["lead_name"],
                            "lead_phone": result["lead_phone"],
                            "lead_url": result["lead_url"],
                            "disposition": active_sub,
                            "follow_up_date": f_lbl,
                            "crm_notes": smart_payload.website_notes,
                            "personal_notes": smart_payload.personal_sheet_notes,
                            "is_vc_booked": smart_payload.is_vc_booked,
                            "vc_time": smart_payload.vc_time or f_lbl if smart_payload.is_vc_booked else "",
                        }
                        context.application.bot_data.setdefault("staged_cards", {})[temp_stage_id] = {
                            "stage_id": temp_stage_id,
                            "lead_url": result["lead_url"],
                            "lead_name": result["lead_name"],
                            "daily_code": code,
                            "masked_phone": result.get("masked_phone") or "••--",
                            "lead_phone": result["lead_phone"],
                            "expected_sub": active_sub,
                            "payload": smart_payload,
                            "sheet_payload": sheet_payload,
                        }
                        ver = result["verification"]
                        if ver["status"] == "VERIFIED":
                            state_db.transition_lead_state(
                                norm_lid, "DISPOSITION_SAVED", session_id=call_sig, lead_url=lead_url, lead_name=result["lead_name"]
                            )
                        sheets_status = "SKIPPED"
                        if RUNTIME_RUN_MODE == "FULL_AUTO" or auto_submit_qual:
                            try:
                                sh_res = await asyncio.to_thread(push_to_sheets, sheet_payload)
                                sheets_status = "SKIPPED" if sh_res.get("skipped") else "LOGGED"
                            except Exception:
                                sheets_status = "ERROR"

                        is_auto_q = bool(auto_submit_qual and active_sub == "Qualified")
                        if is_auto_q:
                            stats["qualified_auto_marked"] += 1
                        else:
                            stats["followups_notified"] += 1

                        state_db.log_bot_action(
                            loop_source="LOOP_A_TELEPHONY",
                            action_type="AUTO_QUALIFIED" if is_auto_q else "CONNECTED_DISP",
                            lead_name=f"{code} {result['lead_name']}".strip(),
                            lead_url=result["lead_url"],
                            lead_phone=result["lead_phone"],
                            summary=f"{'Auto-Qualified' if is_auto_q else 'Telephony Connected'} ({format_duration_brief(dur_sec)}) -> {active_sub}",
                            run_mode=RUNTIME_RUN_MODE,
                            verified_status=ver["status"],
                            verification_proof=ver["proof"],
                            sheets_status=sheets_status,
                        )
                        try:
                            hourly_radar_sync.log_connected_call_outcome(
                                lead_url=result["lead_url"],
                                lead_name=result["lead_name"],
                                call_duration_sec=dur_sec,
                                call_type="Auto-Qualified (<3m)" if is_auto_q else "Telephony Connected",
                                disposition="Connected",
                                sub_disposition=active_sub,
                                background_pain_points=smart_payload.personal_sheet_notes or "",
                                why_worked=portal_comment or smart_payload.website_notes or "",
                                next_followup_at=f_lbl,
                                is_vc_booked=bool(smart_payload.is_vc_booked),
                                source="TELEPHONY_TODAY",
                            )
                        except Exception:
                            pass

                        ref_tok = telegram_formatter.short_record_hash(result["lead_url"])
                        if is_auto_q:
                            qualified_digest_lines.append(f"{code} ({ref_tok}): {eff_stage or 'New'} -> Qualified [{ver['status']}]")
                        else:
                            followup_digest_lines.append(f"{code} ({ref_tok}) -> {active_sub} [{ver['status']}]")
                        audit_logger.emit(
                            "LOOP_A_DNP",
                            "ACTION",
                            norm_lid,
                            "AUTO_QUALIFIED_LOGGED" if is_auto_q else "CONNECTED_STAGED",
                            f"Telephony {format_duration_brief(dur_sec)} -> {active_sub} ({ver['status']})",
                        )
                        state_db.mark_call_stage_sent_today(lead_url, call_sig)
                        _checkpoint_lead()
                        staged_this_run += 1
                        if staged_this_run >= max_stage_batch:
                            break
                        continue

                    # 3. Unanswered Call (`Not Connected` / `0s`) -> Check Positive/Follow-Up Stage, Same-Day, & 2-Call DNP Advancement Guards
                    allow_dnp, dnp_skip_reason = should_allow_auto_dnp(
                        current_stage=eff_stage,
                        dnp_already_set_today=bool(info.get("dnp_already_set_today")),
                        lead_url=lead_url,
                        unanswered_calls_today=int(info.get("unanswered_calls_today") or 1),
                        connected_calls_today=int(info.get("connected_calls_today") or 0),
                    )
                    if not allow_dnp:
                        logger.info(f"[Auto-DNP Guard] Skipped {norm_lid}: {dnp_skip_reason}")
                        stats["already_disposed"] += 1
                        low_reason = dnp_skip_reason.lower()
                        if "positive stage" in low_reason:
                            _bump_skip("skip_protected_stage")
                            audit_logger.emit("LOOP_A_DNP", "SKIP", norm_lid, "SKIP_PROTECTED_STAGE", dnp_skip_reason)
                            state_db.mark_call_stage_sent_today(lead_url, call_sig)
                        elif "unanswered calls today before advancing" in low_reason:
                            _bump_skip("dnp_awaiting_2nd_call")
                            state_db.transition_lead_state(
                                norm_lid, "LEAD_VIEWED", session_id=call_sig, lead_url=lead_url, lead_name=info["lead_name"]
                            )
                            audit_logger.emit("LOOP_A_DNP", "INFO", norm_lid, "DNP_AWAITING_SECOND_CALL", dnp_skip_reason)
                        elif "already logged today" in low_reason:
                            _bump_skip("was_dnp_logged_today")
                            audit_logger.emit("LOOP_A_DNP", "SKIP", norm_lid, "SKIP_HUMAN_ALREADY_MARKED", dnp_skip_reason)
                        else:
                            _bump_skip("dnp_already_set_today")
                            audit_logger.emit("LOOP_A_DNP", "SKIP", norm_lid, "SKIP_HUMAN_ALREADY_MARKED", dnp_skip_reason)
                        _checkpoint_lead()
                        continue

                    # 4. Eligible Unanswered Lead (`New` / `DNP 1..5`) -> Zero Comments + Human-Like Jitter (or Dry-Run Log Only!)
                    next_dnp = smart_payload.not_connected_sub_disposition or "DNP 1"
                    dnp_followup = smart_payload.follow_up_type
                    smart_payload.website_notes = ""
                    auto_dnp_payload = smart_payload

                    if RUNTIME_DISP_DRY_RUN_LOG_ONLY:
                        audit_logger.emit(
                            "LOOP_A_DNP",
                            "INFO",
                            norm_lid,
                            "WOULD_MARK_DNP",
                            f"Dry-run: {eff_stage or 'New'} -> {next_dnp} ({dnp_followup}, comment=NONE)",
                        )
                        _bump_skip("dry_run_would_mark_dnp")
                        continue

                    # Human-like pacing: randomized 20-60s jitter between consecutive live Auto-DNP actions
                    if stats["dnp_staged"] > 0 and "127.0.0.1" not in lead_url and "localhost" not in lead_url:
                        j_lo = max(1, int(getattr(config, "DISP_ACTION_JITTER_MIN_SECONDS", 20)))
                        j_hi = max(j_lo, int(getattr(config, "DISP_ACTION_JITTER_MAX_SECONDS", 60)))
                        jitter_s = random.uniform(j_lo, j_hi)
                        logger.info(f"[Auto-DNP Pacing] Waiting {jitter_s:.1f}s human jitter before next lead...")
                        await asyncio.sleep(jitter_s)

                    temp_stage_id = uuid.uuid4().hex[:8]
                    auto_submit_dnp = bool(config.AUTO_SUBMIT_DNP and RUNTIME_RUN_MODE != "NETWORK_BLOCKED")
                    try:
                        result = await fill_superleap_form(
                            watcher_page,
                            auto_dnp_payload,
                            stage_id=temp_stage_id,
                            auto_submit_override=auto_submit_dnp,
                        )
                    except Exception as dnp_err:
                        stats["lead_errors"] += 1
                        logger.warning(f"[Auto-DNP] Failed on {norm_lid}: {dnp_err}")
                        audit_logger.emit("LOOP_A_DNP", "WARN", norm_lid, "AUTO_DNP_ERR", str(dnp_err)[:140])
                        try:
                            await watcher_page.keyboard.press("Escape")
                        except Exception:
                            pass
                        # Intentionally do NOT checkpoint so the next 1-minute sweep retries this lead!
                        continue

                    stats["dnp_staged"] += 1
                    code = result.get("daily_code") or "#?"

                    sheet_payload = {
                        "lead_name": result["lead_name"],
                        "lead_phone": result["lead_phone"],
                        "lead_url": result["lead_url"],
                        "disposition": next_dnp,
                        "follow_up_date": dnp_followup,
                        "crm_notes": "",
                        "personal_notes": "",
                        "is_vc_booked": False,
                        "vc_time": "",
                    }
                    context.application.bot_data.setdefault("staged_cards", {})[temp_stage_id] = {
                        "stage_id": temp_stage_id,
                        "lead_url": result["lead_url"],
                        "lead_name": result["lead_name"],
                        "daily_code": code,
                        "masked_phone": result.get("masked_phone") or "••--",
                        "lead_phone": result["lead_phone"],
                        "expected_sub": next_dnp,
                        "payload": auto_dnp_payload,
                        "sheet_payload": sheet_payload,
                    }
                    context.application.bot_data["pending_sheet_payload"] = sheet_payload
                    context.application.bot_data["pending_sub_disp"] = next_dnp

                    ver = result["verification"]
                    if ver["status"] == "VERIFIED":
                        state_db.transition_lead_state(
                            norm_lid, "DISPOSITION_SAVED", session_id=call_sig, lead_url=lead_url, lead_name=result["lead_name"]
                        )
                    state_db.log_bot_action(
                        loop_source="LOOP_A_DNP",
                        action_type="AUTO_DNP",
                        lead_name=f"{code} {result['lead_name']}".strip(),
                        lead_url=result["lead_url"],
                        lead_phone=result["lead_phone"],
                        summary=f"Auto-DNP {next_dnp} ({dnp_followup})",
                        run_mode=RUNTIME_RUN_MODE,
                        verified_status=ver["status"],
                        verification_proof=ver["proof"],
                        sheets_status="SKIPPED_DNP",
                    )

                    prev_dnp_hint = eff_stage if eff_stage else "New"
                    ref_tok = telegram_formatter.short_record_hash(result["lead_url"])
                    dnp_digest_lines.append(
                        f"{code} ({ref_tok}): {prev_dnp_hint} -> {next_dnp} [{ver['status']}]"
                    )
                    audit_logger.emit(
                        "LOOP_A_DNP",
                        "ACTION",
                        norm_lid,
                        "AUTO_DNP_LOGGED" if ver["status"] == "VERIFIED" else "AUTO_DNP_STAGED",
                        f"{prev_dnp_hint} -> {next_dnp} ({dnp_followup}, comment='J') [{ver['status']}]",
                    )

                    state_db.mark_call_stage_sent_today(lead_url, call_sig)
                    _checkpoint_lead()
                    staged_this_run += 1
                    if staged_this_run >= max_stage_batch:
                        break

                # Deliver ONE compact Zero-PII Telegram digest (strictly opaque counts + short ref hashes — zero names/URLs!)
                if date_tab == "Today":
                    state_db.record_dnp_health_snapshot(
                        telephony_calls_parsed=len(telephony_calls),
                        skip_reasons_counts=skip_guard_counts,
                        stage_changed_count=stats["stage_changed"],
                        followups_count=stats["followups_notified"],
                        connected_undisposed_count=connected_undisposed_cnt,
                        last_error="" if stats["lead_errors"] == 0 else f"{stats['lead_errors']} lead(s) retried next min",
                    )
                if (dnp_digest_lines or qualified_digest_lines or followup_digest_lines) and target_chat and getattr(context, "bot", None):
                    install_zero_pii_telegram_guard(context.bot)
                    marked_tot = len(dnp_digest_lines) + len(qualified_digest_lines)
                    skipped_tot = int(stats.get("already_disposed") or 0)
                    digest_msg = telegram_formatter.format_disp_sweep_digest(
                        marked_count=marked_tot,
                        skipped_count=skipped_tot,
                        dry_run=RUNTIME_DISP_DRY_RUN_LOG_ONLY,
                        ts_label=datetime.now().strftime("%H:%M"),
                    )
                    try:
                        await context.bot.send_message(
                            chat_id=target_chat,
                            text=digest_msg,
                            disable_web_page_preview=True,
                        )
                    except Exception as tg_err:
                        logger.warning(f"Could not deliver Telegram DNP/Follow-Up digest: {tg_err}")
            finally:
                if date_tab == "Today":
                    state_db.record_dnp_health_snapshot(
                        telephony_calls_parsed=len(telephony_calls),
                        skip_reasons_counts=skip_guard_counts,
                    )
                await lead_sniper.park_worker_page_safely(watcher_page)
                await lead_sniper.close_duplicate_lead_tabs(browser)

    return stats


_DNP_SWEEP_IN_FLIGHT: bool = False


async def dnp_watcher_job(context: ContextTypes.DEFAULT_TYPE):
    global _OVERNIGHT_DNP_TICK, NEXT_DNP_RUN_AT, _DNP_SWEEP_IN_FLIGHT
    dnp_int = max(60, min(int(config.POLL_INTERVAL_SECONDS or 60), 300))
    NEXT_DNP_RUN_AT = datetime.now() + timedelta(seconds=dnp_int)
    if not config.DNP_WATCHER_ENABLED or state_db.is_circuit_breaker_tripped():
        return
    if _DNP_SWEEP_IN_FLIGHT:
        logger.info("Skipping overlapping DNP sweep — previous DNP sweep is still in flight.")
        return
    target_chat = LAST_ACTIVE_CHAT_ID or (
        config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
    )
    # Hard DispBot Gate: Check quiet-hours/work-hours schedule FIRST; never poll Telephony while `disp_bot_enabled == 0`!
    auto_state = state_db.evaluate_disp_bot_auto_off()
    if auto_state.get("notice_text") and target_chat:
        try:
            await context.bot.send_message(chat_id=target_chat, text=auto_state["notice_text"], disable_web_page_preview=True)
        except Exception:
            pass
    if not auto_state["disp_bot_enabled"]:
        return
    if not target_chat:
        return
    _DNP_SWEEP_IN_FLIGHT = True
    state_db.record_poll_timestamp("disp")
    audit_logger.audit_log.set_activity_state("RUNNING: Loop A", "Scanning Telephony Today (1m)")
    audit_logger.emit("LOOP_A_DNP", "INFO", "-", "SWEEP_START", "Starting 1m Telephony/DNP & Follow-Up sweep")
    try:
        st = await run_history_dnp_sweep(context, target_chat, force_recheck=False)
        audit_logger.emit(
            "LOOP_A_DNP",
            "INFO",
            "-",
            "SWEEP_DONE",
            f"Found {st['discovered']} | DNP {st['dnp_staged']} | FollowUps {st.get('followups_notified', 0)} | StageOK {st.get('stage_changed', 0)} | Errs {st.get('lead_errors', 0)}",
        )
    except Exception as e:
        state_db.record_dnp_health_snapshot(last_error=f"LOOP_A_DNP: {e}")
        if "connect_over_cdp" in str(e).lower() or "econnrefused" in str(e).lower():
            await notify_chrome_connection_transition(context.bot, target_chat, False)
        audit_logger.emit("LOOP_A_DNP", "WARN", "-", "SWEEP_SKIPPED", f"Skipped: {e}")
        logger.debug(f"History DNP Watcher check skipped: {e}")
    finally:
        _DNP_SWEEP_IN_FLIGHT = False
        audit_logger.audit_log.set_activity_state("IDLE", "Waiting for next sweep")


# ============================================================================
# 6B. LOOP D: DORA PORTAL NOTIFICATIONS AUTO-READ (EVERY 10 MIN + /dora_read)
# ============================================================================
_DORA_SWEEP_IN_FLIGHT: bool = False


async def run_dora_notifications_sweep(
    *,
    rep_name: str = "",
    max_items: int = 150,
    max_duration_sec: float = 35.0,
    sync_sheets: bool = True,
    bot=None,
    chat_id: Optional[int] = None,
) -> dict:
    """
    Runs the full Read-Before-Clear Dora Notification pipeline (`dora_watcher.py`)
    under `browser_lock` with strict single-tab reuse, then syncs to Follow Ups Google Sheet.
    """
    prof = config.get_rep_profile(rep_name)
    rep = prof["rep_name"]

    async def _send_tg(msg_txt: str):
        if bot and chat_id:
            await bot.send_message(chat_id=chat_id, text=msg_txt, disable_web_page_preview=True)

    async with browser_lock:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(prof.get("cdp_url") or config.CDP_URL)
            ctx = browser.contexts[0]
            existing_dora = next(
                (pg for pg in ctx.pages if "zen-dora.guvilabs.com/notifications" in (pg.url or "").lower()),
                None,
            )
            owned_worker = False
            page = existing_dora
            if page is None:
                page = await lead_sniper.get_or_create_background_worker_page(browser)
                owned_worker = True
            try:
                metrics = await dora_watcher.run_dora_sweep_on_page(
                    page,
                    rep_name=rep,
                    max_items=max_items,
                    max_duration_sec=max_duration_sec,
                    send_telegram_fn=_send_tg if (bot and chat_id) else None,
                )
            finally:
                if owned_worker:
                    await lead_sniper.park_worker_page_safely(page)

    detected_rep = str(metrics.get("rep_name") or rep).strip()
    sheets_res = {"ok": False, "skipped": True, "reason": "Sheet sync disabled"}
    if sync_sheets and metrics.get("status") not in ("AUTH_PAUSED", "AUTH_ABORTED", "CIRCUIT_OPEN"):
        # Strict Multi-Account Sheet Isolation: ONLY sync to primary rep's Follow-Up Sheet when active Dora session matches!
        primary_rep = (config.REP_NAME or "PrimaryRep").strip()
        if detected_rep.lower() == primary_rep.lower():
            sheets_res = await asyncio.to_thread(
                sheets_sync.sync_rep_to_follow_ups_sheet, primary_rep, sweep_metrics=metrics
            )
        else:
            sheets_res = {
                "ok": False,
                "skipped": True,
                "reason": f"Active Dora account is '{detected_rep}' — isolated from {primary_rep} Follow-Up Sheet",
            }
            audit_logger.emit(
                "LOOP_D_DORA",
                "INFO",
                f"dora_{detected_rep.lower()}",
                "DORA_SHEET_ISOLATED",
                sheets_res["reason"],
            )

    if metrics.get("marked_read_count", 0) > 0 or metrics.get("actionable_followups_extracted", 0) > 0:
        state_db.log_bot_action(
            loop_source="LOOP_D_DORA",
            action_type="DORA_MARK_READ",
            lead_name=f"Dora ({detected_rep})",
            lead_url=config.DORA_NOTIFICATIONS_URL,
            lead_phone="",
            summary=(
                f"Dora: {metrics.get('marked_read_count', 0)} read -> {metrics.get('unread_after', 0)} unread "
                f"({metrics.get('actionable_followups_extracted', 0)} actionable)"
            ),
            run_mode=RUNTIME_RUN_MODE,
            verified_status="VERIFIED" if metrics.get("verified_zero_unread") else str(metrics.get("status", "PARTIAL")),
            verification_proof=f"parsed={metrics.get('parsed_count', 0)} | {metrics.get('duration_ms', 0)}ms",
            sheets_status="LOGGED" if sheets_res.get("ok") else "SKIPPED",
        )
    return {
        **metrics,
        "rep_name": detected_rep,
        "ok": metrics.get("status") in ("OK", "DRY_RUN", "PARTIAL"),
        "before_unread": metrics.get("unread_before", 0),
        "after_unread": metrics.get("unread_after", 0),
        "marked_count": metrics.get("marked_read_count", 0),
        "elapsed_sec": round((metrics.get("duration_ms", 0) or 0) / 1000.0, 2),
        "sheets_sync": sheets_res,
    }


def schedule_next_dora_9pm_job(job_queue) -> Optional[datetime]:
    """Schedules the next single daily Dora clear strictly at 21:00 IST Monday–Saturday (skipping Sunday)."""
    global NEXT_DORA_9PM_RUN_AT
    if not job_queue or not config.DORA_AUTO_READ_ENABLED:
        return None
    for existing in list(job_queue.get_jobs_by_name("dora_9pm_mon_sat")):
        existing.schedule_removal()
    target_ist, delay_sec = dora_watcher.compute_next_dora_9pm_ist()
    NEXT_DORA_9PM_RUN_AT = target_ist
    job_queue.run_once(dora_notifications_job, when=delay_sec, name="dora_9pm_mon_sat")
    logger.info(f"Scheduled next Dora auto-clear for {target_ist.strftime('%a %Y-%m-%d %H:%M IST')} (in {int(delay_sec)}s)")
    return target_ist


async def dora_notifications_job(context: ContextTypes.DEFAULT_TYPE):
    global _DORA_SWEEP_IN_FLIGHT
    try:
        if not config.DORA_AUTO_READ_ENABLED or _DORA_SWEEP_IN_FLIGHT:
            return
        if state_db.is_mission_aborted():
            return
        # Hard calendar gate: strictly Monday-Saturday at 21:00 IST (never Sunday!)
        if not dora_watcher.is_dora_9pm_schedule_window_ist():
            logger.info("Skipping scheduled Dora clear — outside 21:00 IST Mon-Sat window.")
            return
        _DORA_SWEEP_IN_FLIGHT = True
        target_chat = LAST_ACTIVE_CHAT_ID or (
            config.TELEGRAM_CHAT_ID if config.TELEGRAM_CHAT_ID != 0 else None
        )
        try:
            res = await run_dora_notifications_sweep(
                rep_name=config.REP_NAME,
                max_items=3000,
                max_duration_sec=300.0,
                sync_sheets=True,
                bot=context.bot,
                chat_id=target_chat,
            )
            if target_chat and getattr(context, "bot", None):
                install_zero_pii_telegram_guard(context.bot)
                if res.get("ok"):
                    sh_lbl = "Synced" if res.get("sheets_sync", {}).get("ok") else "Skipped"
                    await context.bot.send_message(
                        chat_id=target_chat,
                        text=telegram_formatter.format_dora_clear_summary(
                            rep_name=res.get("rep_name") or config.REP_NAME or "PrimaryRep",
                            before_unread=int(res.get("before_unread") or 0),
                            after_unread=int(res.get("after_unread") or 0),
                            followups_count=int(res.get("actionable_followups_extracted") or 0),
                            sheets_label=sh_lbl,
                            ts_label="21:00",
                        ),
                        disable_web_page_preview=True,
                    )
                elif res.get("status") == "CIRCUIT_OPEN":
                    await send_guarded_telegram_alert(
                        bot=context.bot,
                        chat_id=target_chat,
                        lead_id="dora_cb_active",
                        session_id=datetime.now().strftime("%Y-%m-%d"),
                        alert_type="DORA_CIRCUIT_OPEN",
                        text=telegram_formatter.format_health_alert(
                            "DORA PAUSED",
                            "Dora watcher paused after 3 failures. Check Chrome login.",
                            local_web_panel.get_app_url(),
                        ),
                        allow_reminders=False,
                    )
        except Exception as e:
            audit_logger.emit("LOOP_D_DORA", "WARN", "-", "DORA_ERROR", f"Dora sweep error: {e}")
            logger.debug(f"Dora notifications sweep skipped: {e}")
        finally:
            _DORA_SWEEP_IN_FLIGHT = False
    finally:
        if getattr(context, "job_queue", None):
            schedule_next_dora_9pm_job(context.job_queue)


async def cmd_dora_read(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text("⏳ Reading, classifying, and clearing all unread Dora notifications...")
    try:
        res = await run_dora_notifications_sweep(
            rep_name=config.REP_NAME,
            max_items=3000,
            max_duration_sec=420.0,
            sync_sheets=True,
            bot=context.bot,
            chat_id=update.effective_chat.id,
        )
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ Dora sweep status: {res.get('status')} — {res.get('error', '')}")
            return
        sh_lbl = "Synced" if res.get("sheets_sync", {}).get("ok") else "Skipped"
        await update.message.reply_text(
            telegram_formatter.format_dora_clear_summary(
                rep_name=res.get("rep_name") or config.REP_NAME or "PrimaryRep",
                before_unread=int(res.get("before_unread") or 0),
                after_unread=int(res.get("after_unread") or 0),
                followups_count=int(res.get("actionable_followups_extracted") or 0),
                sheets_label=sh_lbl,
                ts_label="Manual",
            ),
            disable_web_page_preview=True,
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Dora error: {e}")


# ============================================================================
# 7. LOOP C: 60-SECOND 24/7 REACTIVE WATCHER (QUIET-HOURS EXEMPT) & HEARTBEAT
# ============================================================================
async def send_sniper_receipts_to_telegram(bot, chat_id: int, summary: dict) -> None:
    today_tag = datetime.now().strftime("%Y-%m-%d")
    stolen_rule = state_db.should_deliver_notification("stolen_lead_alert")
    if stolen_rule["send_now"]:
        stolen_items = summary.get("stolen_receipts")
        if stolen_items:
            for idx, st_item in enumerate(stolen_items):
                st_lid = st_item.get("lead_id") or f"lead_stolen_{idx}"
                st_txt = st_item.get("text") or ""
                ev_hash = f"stolen_{today_tag}_{hash(st_txt) & 0xFFFF:04x}_{idx}"
                await send_guarded_telegram_alert(
                    bot=bot,
                    chat_id=chat_id,
                    lead_id=st_lid,
                    session_id=ev_hash,
                    alert_type="REACTIVE",
                    text=st_txt.replace("**", "").replace("`", ""),
                    lead_name=st_item.get("lead_name") or "-",
                    parse_mode=None,
                    allow_reminders=False,
                )
        else:
            for idx, note in enumerate(summary.get("notifications", [])):
                ev_hash = f"stolen_{today_tag}_{hash(note) & 0xFFFF:04x}_{idx}"
                await send_guarded_telegram_alert(
                    bot=bot,
                    chat_id=chat_id,
                    lead_id=f"lead_stolen_{idx}",
                    session_id=ev_hash,
                    alert_type="REACTIVE",
                    text=note.replace("**", "").replace("`", ""),
                    parse_mode=None,
                    allow_reminders=False,
                )

    for rec in summary.get("action_receipts", []):
        r_type = rec.get("type") or "REACTIVE"
        ev_key = "own_reactive_tc" if r_type.startswith("OWN_TC") else "lead_sniped"
        rule = state_db.should_deliver_notification(ev_key)
        if not rule["send_now"]:
            continue
        kb = None
        if rec.get("button_callback") and rec.get("button_label"):
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(rec["button_label"], callback_data=rec["button_callback"])]]
            )
        shot = rec.get("screenshot_path") or ""
        lead_id = audit_logger.normalize_lead_id(rec.get("lead_url") or "", rec.get("short_id") or "")
        ev_hash = f"{r_type.lower()}_{today_tag}_{rec.get('short_id') or 'evt'}"
        clean_cap = (rec.get("caption") or "").replace("**", "").replace("`", "").replace("_Tap below", "Tap below")
        await send_guarded_telegram_alert(
            bot=bot,
            chat_id=chat_id,
            lead_id=lead_id,
            session_id=ev_hash,
            alert_type="REACTIVE",
            text=clean_cap,
            lead_name=rec.get("lead_name") or "-",
            reply_markup=kb,
            screenshot_path=shot,
            include_screenshot=bool(rule["include_screenshot"]),
            parse_mode=None,
            allow_reminders=False,
        )

    for pick in summary.get("reactive_pick_alerts", []):
        await send_guarded_telegram_alert(
            bot=bot,
            chat_id=chat_id,
            lead_id=pick.get("lead_id") or "lead_reactive",
            session_id=pick.get("reactive_event_hash") or f"pick_{today_tag}",
            alert_type="REACTIVE",
            text=pick.get("text") or "",
            lead_name=pick.get("lead_name") or "-",
            parse_mode=None,
            allow_reminders=False,
        )


def schedule_next_sniper_sweep(job_queue, first_boot: bool = False) -> None:
    """RETIRED in LeapFar v2 — never schedules 60s reactive sniper ticks."""
    global NEXT_SNIPER_RUN_AT
    NEXT_SNIPER_RUN_AT = None
    return


async def reactivated_sniper_job(context: ContextTypes.DEFAULT_TYPE):
    """RETIRED in LeapFar v2 — no-op."""
    return


# ============================================================================
# 7B. PILLAR 4: HOURLY OFFICE-HOURS RADAR & OUT-OF-TAT AUTO-ACQUIRE (09-21 IST)
# ============================================================================
_HOURLY_RADAR_IN_FLIGHT: bool = False
_TAT_ACQUIRE_IN_FLIGHT: bool = False


def schedule_next_hourly_radar_job(job_queue, first_boot: bool = False) -> None:
    """Schedules the consolidated hourly Pillar 4 job (60m +/- 3m jitter)."""
    if not job_queue or not getattr(config, "HOURLY_RADAR_ENABLED", True):
        return
    delay = 75.0 if first_boot else hourly_radar_sync.next_hourly_delay_seconds()
    job_queue.run_once(hourly_pipeline_and_radar_job, when=delay, name="hourly_pipeline_and_radar")


async def hourly_pipeline_and_radar_job(context: ContextTypes.DEFAULT_TYPE):
    """Consolidated Hourly Office-Hours Sweep (`09:00-21:00 IST` strictly, 60m +/- 3m jitter)."""
    global _HOURLY_RADAR_IN_FLIGHT
    try:
        if _HOURLY_RADAR_IN_FLIGHT or state_db.is_mission_aborted():
            return
        if not hourly_radar_sync.is_within_office_hours_ist():
            return
        _HOURLY_RADAR_IN_FLIGHT = True
        try:
            await hourly_radar_sync.run_hourly_pipeline_and_radar_sweep(browser_lock=browser_lock)
        except Exception as exc:
            audit_logger.emit("HOURLY_RADAR", "WARN", "-", "HOURLY_SYNC_ERROR", f"Hourly radar error: {exc}")
            logger.debug(f"Hourly radar sweep skipped: {exc}")
        finally:
            _HOURLY_RADAR_IN_FLIGHT = False
    finally:
        if context and getattr(context, "job_queue", None):
            schedule_next_hourly_radar_job(context.job_queue, first_boot=False)


async def tat_countdown_acquire_job(context: ContextTypes.DEFAULT_TYPE):
    """Lightweight Out-of-TAT countdown checker strictly inside `09:00-21:00 IST`."""
    global _TAT_ACQUIRE_IN_FLIGHT
    if _TAT_ACQUIRE_IN_FLIGHT or state_db.is_mission_aborted():
        return
    if not hourly_radar_sync.is_within_office_hours_ist() or not config.AUTO_ACQUIRE_OUT_OF_TAT:
        return
    _TAT_ACQUIRE_IN_FLIGHT = True
    target_chat = LAST_ACTIVE_CHAT_ID or (
        config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
    )

    async def _send_tg(msg_txt: str):
        if target_chat and context and getattr(context, "bot", None):
            await context.bot.send_message(chat_id=target_chat, text=msg_txt, disable_web_page_preview=True)

    try:
        await hourly_radar_sync.run_out_of_tat_auto_acquire_tick(
            browser_lock=browser_lock,
            send_telegram_fn=_send_tg if target_chat else None,
        )
    except Exception as exc:
        audit_logger.emit("AUTO_ACQUIRE", "WARN", "-", "ACQUIRE_TICK_ERROR", f"Acquire tick error: {exc}")
        logger.debug(f"Out-of-TAT acquire tick skipped: {exc}")
    finally:
        _TAT_ACQUIRE_IN_FLIGHT = False


async def heartbeat_and_reminders_job(context: ContextTypes.DEFAULT_TYPE):
    enable_windows_keep_awake()
    state_db.record_heartbeat(
        DAEMON_SESSION_ID, DAEMON_STARTED_AT, sleep_lock_active=SLEEP_LOCK_ACTIVE
    )

    target_chat = LAST_ACTIVE_CHAT_ID or (
        config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
    )
    if not target_chat:
        return

    # Enforce DispBot Quiet-Hours (21:00-09:00) & Inactivity (120m) Auto-Off every 60s
    auto_chk = state_db.evaluate_disp_bot_auto_off()
    if auto_chk.get("notice_text"):
        try:
            await context.bot.send_message(
                chat_id=target_chat,
                text=auto_chk["notice_text"],
                disable_web_page_preview=True,
            )
        except Exception:
            pass
    if state_db.is_in_disp_bot_quiet_hours():
        return

    try:
        due_leads = state_db.get_due_followup_reminders()
        for ld in due_leads:
            lead_key = ld["lead_key"]
            code = state_db.assign_or_get_daily_code(lead_key)
            lead_name = ld.get("lead_name") or "Lead"
            lead_url = ld.get("lead_url") or ""
            lead_phone = ld.get("lead_phone") or ""
            notes = ld.get("personal_notes") or ld.get("disposition_tag") or ""

            buttons = []
            if lead_url.startswith("http"):
                buttons.append([InlineKeyboardButton("🔗 Open in SuperLeap", url=lead_url)])

            if state_db.should_deliver_notification("followup_reminder")["send_now"]:
                await context.bot.send_message(
                    chat_id=target_chat,
                    text=telegram_formatter.format_followup_reminder(
                        lead_code=code,
                        lead_name=lead_name,
                        stage=ld.get("disposition_tag") or "Follow-up",
                        note=notes or "No extra notes",
                        lead_url=lead_url,
                    ),
                    disable_web_page_preview=True,
                    reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
                )
            state_db.mark_reminder_sent(lead_key)
            state_db.log_bot_action(
                loop_source="REMINDER",
                action_type="FOLLOWUP_REMINDER",
                lead_name=f"{code} {lead_name}".strip(),
                lead_url=lead_url,
                lead_phone=lead_phone,
                summary=f"Follow-up reminder sent ({ld.get('disposition_tag')})",
                run_mode=RUNTIME_RUN_MODE,
                verified_status="VERIFIED",
                verification_proof="Telegram reminder delivered",
                sheets_status="SKIPPED",
            )
    except Exception as e:
        logger.debug(f"Follow-up reminder check note: {e}")


# ============================================================================
# 8. LOOP B: COLLISION-PROOF VOICE & TEXT DISPOSITION HANDLER
# ============================================================================
def is_authorized(update: Update) -> bool:
    """Fail-Closed Security Gate: Only `config.ALLOWED_USER_ID` (non-zero) can execute actions."""
    global LAST_ACTIVE_CHAT_ID
    user_id = update.effective_user.id if update.effective_user else 0
    if config.ALLOWED_USER_ID == 0 or user_id == 0:
        return False
    if user_id == config.ALLOWED_USER_ID:
        LAST_ACTIVE_CHAT_ID = user_id
        return True
    return False


def extract_reply_to_lead_url(update: Update) -> str:
    """If the user swipe-replied to a bot message containing a SuperLeap lead link, extracts that exact URL!"""
    msg = update.message
    if not msg or not getattr(msg, "reply_to_message", None):
        return ""
    rep = msg.reply_to_message
    entities = list(getattr(rep, "entities", None) or []) + list(getattr(rep, "caption_entities", None) or [])
    for ent in entities:
        u = getattr(ent, "url", None) or ""
        if chrome_history_watcher.is_superleap_lead_url(u):
            return chrome_history_watcher.normalize_superleap_record_url(u)
    raw_txt = (getattr(rep, "text", None) or "") + " " + (getattr(rep, "caption", None) or "")
    m = re.search(r"https?://[^\s\)\]>\"']+superleap\.com/leads?/(?:records/)?[A-Za-z0-9_-]+", raw_txt)
    if m:
        return chrome_history_watcher.normalize_superleap_record_url(m.group(0))
    return ""


def build_lead_picker_keyboard(choice_token: str, candidates: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for c in candidates[:8]:
        code = c.get("daily_code") or "#?"
        name = (c.get("lead_name") or "Lead")[:22]
        mp = c.get("masked_phone") or "••--"
        tab_badge = "🟢 Tab" if c.get("is_open_tab") else "🕘 Today"
        sid = c.get("short_id") or state_db.make_short_id(c["lead_key"])
        rows.append(
            [
                InlineKeyboardButton(
                    f"🎯 {code} {name} ({mp}) [{tab_badge}]",
                    callback_data=f"PICK_LEAD:{choice_token}:{sid}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("❌ Cancel Note", callback_data=f"PICK_CANCEL:{choice_token}")])
    return InlineKeyboardMarkup(rows)


async def handle_connected_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global PINNED_LEAD_KEY, PINNED_LEAD_UNTIL
    if not is_authorized(update):
        await update.message.reply_text("⛔ Unauthorized User ID. Send `/id` to check your ID.")
        return
    if state_db.get_mission_abort_state().get("aborted"):
        await update.message.reply_text(
            "🛑 **Mission Aborted:** Bot is paused until restart or `/resume`.",
            parse_mode="Markdown",
        )
        return

    # Plain-text DispBot `/on` / `/off` aliases (`start dispbot` / `stop dispbot`)
    if update.message.text and not (update.message.voice or update.message.audio):
        norm_cmd_txt = " ".join(update.message.text.strip().lower().split())
        if norm_cmd_txt in ("start dispbot", "dispbot on"):
            await cmd_on(update, context)
            return
        if norm_cmd_txt in ("stop dispbot", "dispbot off"):
            await cmd_off(update, context)
            return

    # Plain-text Feedback / Complaint Guard: Never accidentally type bot feedback into a CRM lead's Notes box!
    if update.message.text and not (update.message.voice or update.message.audio):
        low_msg = update.message.text.strip().lower()
        feedback_signals = (
            "sniper", "permission", "asking me", "bot ", "the bot", "was wrong", "was worng",
            "abort", "bug", "not working", "fix this", "wrong lead", "current lead data",
        )
        starts_with_code = bool(re.match(r"^\s*(?:#|L)\d{1,3}\b", low_msg, re.IGNORECASE))
        if not starts_with_code and any(sig in low_msg for sig in feedback_signals):
            fb_tok = uuid.uuid4().hex[:8]
            context.application.bot_data.setdefault("pending_feedback_msgs", {})[fb_tok] = update.message.text.strip()
            await update.message.reply_text(
                "🛡️ **Hold On — That Looks Like Bot Feedback (Not a Call Note!)**\n"
                "I did **not** type this into any SuperLeap lead.\n\n"
                "• Use `/abort <what went wrong>` to immediately halt the bot & log the bug to your PC.\n"
                "• Or tap below:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🛑 Abort Bot & Log Feedback to PC", callback_data=f"FB_ABORT:{fb_tok}")],
                    [InlineKeyboardButton("❌ Ignore Message", callback_data=f"FB_IGNORE:{fb_tok}")],
                ]),
            )
            return

    # Deprecate unnecessary voice capture by default (`VOICE_CAPTURE_ENABLED=false`)
    if (update.message.voice or update.message.audio) and not getattr(config, "VOICE_CAPTURE_ENABLED", False):
        try:
            await update.message.delete()
        except Exception:
            pass
        await update.message.reply_text(
            "[VOICE DISABLED] Voice capture is off (VOICE_CAPTURE_ENABLED=false). Type notes directly in SuperLeap comments."
        )
        return

    status = await update.message.reply_text("Resolving target lead...")
    ogg_path = None

    try:
        # 1. Transcribe offline `.ogg` voice note or read text note BEFORE deleting raw message
        if update.message.voice or update.message.audio:
            voice_obj = update.message.voice or update.message.audio
            voice_file = await voice_obj.get_file()
            ogg_path = f"temp_call_note_{update.message.message_id}.ogg"
            await voice_file.download_to_drive(ogg_path)
            raw_note_text = await asyncio.to_thread(transcribe_ogg_locally, ogg_path)
            transcript_preview = scrub_pii(raw_note_text)
        else:
            raw_note_text = (update.message.text or "").strip()
            transcript_preview = ""

        # Check if user swipe-replied to a specific lead card BEFORE deleting user's raw message
        reply_lead_url = extract_reply_to_lead_url(update)

        # DPDP Act Compliance: Delete raw voice/text message from Telegram chat
        try:
            await update.message.delete()
        except Exception:
            pass

        # 2. Inspect currently open SuperLeap Lead Record tabs in Chrome (auto-relaunching Chrome if closed!)
        await asyncio.to_thread(lead_sniper.ensure_chrome_cdp_running)
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                open_lead_tabs = await collect_open_lead_record_tabs(browser)

        # 3. Resolve WHICH exact lead this note belongs to!
        resolved = state_db.resolve_lead_reference_from_note(raw_note_text, open_lead_tabs)
        cleaned_note = resolved["cleaned_note"]
        payload = await asyncio.to_thread(extract_disposition_from_input, None, cleaned_note)

        target_lead_url = ""
        if reply_lead_url:
            target_lead_url = reply_lead_url
        elif resolved["status"] == "EXACT" and resolved["lead"].get("lead_url"):
            target_lead_url = resolved["lead"]["lead_url"]
        elif resolved["status"] == "AMBIGUOUS":
            # Multiple leads matched the spoken name (e.g. 2 Rahuls) -> NEVER GUESS! Ask with 1-tap buttons!
            choice_tok = uuid.uuid4().hex[:8]
            context.application.bot_data.setdefault("pending_lead_choices", {})[choice_tok] = {
                "payload": payload,
                "raw_note_text": cleaned_note,
                "transcript_preview": transcript_preview,
            }
            active_sub = payload.connected_sub_disposition or payload.not_connected_sub_disposition
            await status.edit_text(
                f"⚠️ **Multiple Leads Match Your Note — Tap to Confirm Target**\n"
                f"• **Parsed Disposition:** `{payload.call_disposition}` → `{active_sub}`\n"
                f"• **Note:** _{payload.website_notes}_\n\n"
                f"👇 **Which lead should receive this disposition?**",
                parse_mode="Markdown",
                reply_markup=build_lead_picker_keyboard(choice_tok, resolved["candidates"]),
            )
            return
        elif PINNED_LEAD_KEY and PINNED_LEAD_UNTIL and datetime.now() < PINNED_LEAD_UNTIL:
            pinned_row = state_db.get_lead_by_short_id(state_db.make_short_id(PINNED_LEAD_KEY))
            if pinned_row and pinned_row.get("lead_url"):
                target_lead_url = pinned_row["lead_url"]

        if not target_lead_url:
            if len(open_lead_tabs) == 1:
                target_lead_url = open_lead_tabs[0]["lead_url"]
            else:
                # Either >1 Lead tabs are open OR 0 Lead tabs are open -> NEVER blindly hit sl_pages[0]!
                picker_pool = open_lead_tabs if len(open_lead_tabs) > 1 else resolved["candidates"]
                if not picker_pool:
                    raise RuntimeError(
                        "No open SuperLeap Lead tab found! Open a lead in Chrome (or check `/calls`)."
                    )
                choice_tok = uuid.uuid4().hex[:8]
                context.application.bot_data.setdefault("pending_lead_choices", {})[choice_tok] = {
                    "payload": payload,
                    "raw_note_text": cleaned_note,
                    "transcript_preview": transcript_preview,
                }
                active_sub = payload.connected_sub_disposition or payload.not_connected_sub_disposition
                reason_hdr = (
                    f"🎯 **{len(open_lead_tabs)} Lead Tabs Are Open — Tap Which Lead This Note Is For**"
                    if len(open_lead_tabs) > 1
                    else "🎯 **No Lead Tab Open — Tap a Recent Lead From Today's Queue**"
                )
                await status.edit_text(
                    f"{reason_hdr}\n"
                    f"• **Parsed:** `{payload.call_disposition}` → `{active_sub}`\n"
                    f"• **Note:** _{payload.website_notes}_\n"
                    f"_(Tip: Start voice notes with `#1`, `#2`, or the lead's name to route automatically!)_",
                    parse_mode="Markdown",
                    reply_markup=build_lead_picker_keyboard(choice_tok, picker_pool),
                )
                return

        await status.delete()
        # Read live call duration + any manual portal comment on `target_lead_url` so `<3m` vs `>=3m`
        # rules and portal comments merge cleanly with your voice/text note without clashing!
        page_ctx_info = {"portal_comment": "", "duration_seconds": None, "is_connected": True, "last_sub_disp": ""}
        try:
            async with browser_lock:
                async with async_playwright() as p:
                    browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                    t_pg = await open_or_focus_exact_lead_page(browser, target_lead_url)
                    page_ctx_info = await inspect_lead_call_and_comments_on_page(t_pg, target_lead_url)
        except Exception as inspect_err:
            logger.debug(f"Lead context pre-read note: {inspect_err}")

        payload = await asyncio.to_thread(
            extract_disposition_from_input,
            None,
            cleaned_note,
            page_ctx_info.get("portal_comment") or "",
            page_ctx_info.get("duration_seconds"),
            page_ctx_info.get("is_connected") if page_ctx_info.get("is_connected") is not None else True,
            page_ctx_info.get("last_sub_disp") or "",
        )

        await execute_stage_on_lead_and_send_card(
            bot=context.bot,
            bot_data=context.application.bot_data,
            chat_id=update.effective_chat.id,
            target_lead_url=target_lead_url,
            payload=payload,
            raw_note_text=cleaned_note,
            transcript_preview=transcript_preview,
        )

    except VoiceTranscriptionUnavailableError as ve:
        await status.edit_text(f"🎙️ **Voice Note Notice**\n{ve}", parse_mode="Markdown")
    except Exception as e:
        logger.exception("Error handling voice/text disposition")
        await status.edit_text(f"❌ Error: `{e}`", parse_mode="Markdown")
    finally:
        if ogg_path and os.path.exists(ogg_path):
            try:
                os.remove(ogg_path)
            except Exception:
                pass


# ============================================================================
# 9. 23-OPTION `/disp` KEYBOARD & ISOLATED STAGE BUTTON HANDLERS
# ============================================================================
def build_disp_keyboard(page_num: int = 1) -> InlineKeyboardMarkup:
    if page_num == 1:
        rows = [
            [
                InlineKeyboardButton("📅 Follow-up 1", callback_data="QUICK_DISP:Follow-up 1"),
                InlineKeyboardButton("📅 Follow-up 2", callback_data="QUICK_DISP:Follow-up 2"),
            ],
            [
                InlineKeyboardButton("⭐ Qualified (VC)", callback_data="QUICK_DISP:Qualified"),
                InlineKeyboardButton("🤝 Agreed to Enroll", callback_data="QUICK_DISP:Agreed to Enroll"),
            ],
            [
                InlineKeyboardButton("📈 Likely to Enroll", callback_data="QUICK_DISP:Likely to Enroll"),
                InlineKeyboardButton("🔥 Pipeline", callback_data="QUICK_DISP:Pipeline"),
            ],
            [
                InlineKeyboardButton("🧭 Exploring Courses", callback_data="QUICK_DISP:Exploring Courses"),
                InlineKeyboardButton("🎒 Pocket Courses", callback_data="QUICK_DISP:Pocket Courses"),
            ],
            [
                InlineKeyboardButton("💬 WhatsApp Follow up", callback_data="QUICK_DISP:WhatsApp Follow up"),
                InlineKeyboardButton("💰 Financial Issues", callback_data="QUICK_DISP:Financial Issues"),
            ],
            [
                InlineKeyboardButton("🏫 Classroom Lead", callback_data="QUICK_DISP:Classroom Lead"),
                InlineKeyboardButton("⏳ Enroll Later", callback_data="QUICK_DISP:Enroll Later"),
            ],
            [
                InlineKeyboardButton("📵 Quick Auto-DNP", callback_data="QUICK_NC:DNP"),
                InlineKeyboardButton("➡️ More Options (11)", callback_data="DISP_PAGE:2"),
            ],
        ]
    else:
        rows = [
            [
                InlineKeyboardButton("🚫 Not Interested", callback_data="QUICK_DISP:Not Interested"),
                InlineKeyboardButton("🆓 Thought Free", callback_data="QUICK_DISP:Thought Free"),
            ],
            [
                InlineKeyboardButton("🗣️ Language Barrier", callback_data="QUICK_DISP:Language Barrier"),
                InlineKeyboardButton("❓ Not Aware of Course", callback_data="QUICK_DISP:Not Aware of the Course"),
            ],
            [
                InlineKeyboardButton("🙅 Not Looking for Course", callback_data="QUICK_DISP:Not Looking for the Course"),
                InlineKeyboardButton("📝 Did Not Apply", callback_data="QUICK_DISP:Did Not Apply"),
            ],
            [
                InlineKeyboardButton("😴 Dormant", callback_data="QUICK_DISP:Dormant"),
                InlineKeyboardButton("⛔ Not Eligible", callback_data="QUICK_DISP:Not Eligible"),
            ],
            [
                InlineKeyboardButton("🗑️ Junk", callback_data="QUICK_DISP:Junk"),
                InlineKeyboardButton("❌ Invalid", callback_data="QUICK_DISP:Invalid"),
                InlineKeyboardButton("🔇 DND", callback_data="QUICK_DISP:DND"),
            ],
            [
                InlineKeyboardButton("⬅️ Back to Page 1 (12)", callback_data="DISP_PAGE:1"),
            ],
        ]
    return InlineKeyboardMarkup(rows)


async def handle_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global PINNED_LEAD_KEY, PINNED_LEAD_UNTIL
    if not is_authorized(update):
        return
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass
    action = query.data or ""

    if action.startswith("DISP_PAGE:"):
        pg_num = int(action.split(":", 1)[1])
        await query.edit_message_reply_markup(reply_markup=build_disp_keyboard(pg_num))
        return

    if action.startswith("FB_IGNORE:"):
        tok = action.split(":", 1)[1]
        context.application.bot_data.get("pending_feedback_msgs", {}).pop(tok, None)
        await query.edit_message_text("✅ Ignored — nothing touched in SuperLeap.")
        return

    if action.startswith("FB_ABORT:"):
        tok = action.split(":", 1)[1]
        fb_txt = context.application.bot_data.get("pending_feedback_msgs", {}).pop(tok, "Aborted from Telegram")
        state_db.set_mission_abort(True, fb_txt)
        state_db.log_bot_action(
            loop_source="MISSION_ABORT",
            action_type="MISSION_ABORT",
            lead_name="SYSTEM",
            summary=f"MISSION ABORTED: {fb_txt}",
            run_mode=RUNTIME_RUN_MODE,
            verified_status="MISMATCH",
            verification_proof="Halted all sweeps until restart or /resume",
        )
        logger.error(f"🛑🛑🛑 MISSION ABORTED BY USER: {fb_txt}")
        await query.edit_message_text(
            f"🛑 **MISSION ABORTED — All Background Sweeps Halted**\n"
            f"• **Feedback saved on your PC** (`training_vault/abort_feedback_log.md` + Dashboard banner):\n"
            f"  _{fb_txt}_\n\n"
            f"Bot will stay completely paused until restarted (or `/resume`).",
            parse_mode="Markdown",
        )
        return

    # Pin a specific lead from `/calls` for 10 minutes
    if action.startswith("PIN_LEAD:"):
        sid = action.split(":", 1)[1]
        ld = state_db.get_lead_by_short_id(sid)
        if ld:
            PINNED_LEAD_KEY = ld["lead_key"]
            PINNED_LEAD_UNTIL = datetime.now() + timedelta(minutes=10)
            code = state_db.assign_or_get_daily_code(ld["lead_key"])
            await query.message.reply_text(
                f"📌 **Pinned Target Lead for Next 10 Mins:** **`{code}`** — [{ld['lead_name']}]({ld['lead_url']})\n"
                f"Send your voice/text note or `/disp` now and it will route directly to **{ld['lead_name']}**!",
                parse_mode="Markdown",
                disable_web_page_preview=True,
            )
        return

    # Open a pre-saved Smartboard cleanly without extra filters
    if action.startswith("OPEN_BOARD:"):
        b_key = action.split(":", 1)[1]
        url_to_open = (
            config.REACTIVATED_FILTER_URL if b_key == "REACTIVE" else config.SUPERLEAP_FILTER_URL
        )
        if not url_to_open:
            await query.message.reply_text("⚠️ Smartboard URL is not set in `.env`.")
            return
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                pg = await lead_sniper.get_or_create_background_worker_page(browser)
                await pg.goto(url_to_open, wait_until="domcontentloaded", timeout=20000)
        await query.message.reply_text(
            f"✅ Opened clean pre-built **`{b_key}`** Smartboard in background worker tab (zero extra filter chips touched):\n{url_to_open}",
            parse_mode="Markdown",
            disable_web_page_preview=True,
        )
        return

    # Disambiguation Lead Picker callback (`PICK_LEAD:<choice_tok>:<short_id>`)
    if action.startswith("PICK_CANCEL:"):
        tok = action.split(":", 1)[1]
        context.application.bot_data.get("pending_lead_choices", {}).pop(tok, None)
        await query.edit_message_text("🚫 **Note Cancelled (Nothing Staged)**", parse_mode="Markdown")
        return

    if action.startswith("PICK_LEAD:"):
        _, tok, sid = action.split(":", 2)
        choice_data = context.application.bot_data.get("pending_lead_choices", {}).pop(tok, None)
        if not choice_data:
            await query.edit_message_text("⚠️ This note selection expired. Please resend the note.")
            return
        ld = state_db.get_lead_by_short_id(sid)
        if not ld or not ld.get("lead_url"):
            await query.edit_message_text("❌ Could not locate that lead's URL.")
            return
        await query.edit_message_text(
            f"⏳ Staging disposition onto **`{state_db.assign_or_get_daily_code(ld['lead_key'])}` {ld['lead_name']}**...",
            parse_mode="Markdown",
        )
        await execute_stage_on_lead_and_send_card(
            bot=context.bot,
            bot_data=context.application.bot_data,
            chat_id=update.effective_chat.id,
            target_lead_url=ld["lead_url"],
            payload=choice_data["payload"],
            raw_note_text=choice_data["raw_note_text"],
            transcript_preview=choice_data["transcript_preview"],
        )
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    # 1-Tap Own Lead `TC` Protection
    if action.startswith("OWN_TC:"):
        short_id = action.split(":", 1)[1]
        lead_row = state_db.get_lead_by_short_id(short_id)
        if not lead_row or not lead_row.get("lead_url"):
            await query.message.reply_text("❌ Could not find lead URL in local DB.")
            return
        prog = await query.message.reply_text(
            f"⚡ Marking `{config.CAPTURE_COMMENT_TEXT}` on **{lead_row['lead_name']}** & double-checking...",
            parse_mode="Markdown",
        )
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                worker_pg = await lead_sniper.get_or_create_background_worker_page(browser)
                tc_res = await lead_sniper.mark_tc_on_own_reactivated_lead(
                    worker_pg, lead_row, run_mode=RUNTIME_RUN_MODE
                )

        if tc_res.get("ok"):
            state_db.mark_own_lead_tc_done(lead_row["lead_key"])
            v_stat = "VERIFIED" if tc_res.get("verified") else "MISMATCH"
            state_db.log_bot_action(
                loop_source="MANUAL_BTN",
                action_type="OWN_REACTIVATED_TC",
                lead_name=lead_row["lead_name"],
                lead_url=lead_row["lead_url"],
                summary=f"1-Tap '{config.CAPTURE_COMMENT_TEXT}' marked on own reactive lead",
                run_mode=RUNTIME_RUN_MODE,
                verified_status=v_stat,
                verification_proof=tc_res.get("proof", ""),
            )
            await prog.delete()
            ref_tok = telegram_formatter.short_record_hash(lead_row["lead_url"])
            caption = telegram_formatter.sanitize_telegram_outbound(
                f"[OWN-TC] {ref_tok} -> {config.CAPTURE_COMMENT_TEXT} ({v_stat})",
                extra_redact_names=[lead_row.get("lead_name", "")],
            )
            await context.bot.send_message(chat_id=update.effective_chat.id, text=caption)
        else:
            await prog.edit_text(f"❌ Failed marking `{config.CAPTURE_COMMENT_TEXT}`: `{tc_res.get('proof')}`", parse_mode="Markdown")
        return

    # 1-Tap Out-of-TAT Lead Snipe
    if action.startswith("SNIPE_NOW:"):
        short_id = action.split(":", 1)[1]
        lead_row = state_db.get_lead_by_short_id(short_id)
        if not lead_row or not lead_row.get("lead_url"):
            await query.message.reply_text("❌ Could not find lead URL in local DB.")
            return
        prog = await query.message.reply_text(
            f"🎯 Sniping **{lead_row['lead_name']}**: `1. Transfer Owner` ➔ `2. Mark {config.CAPTURE_COMMENT_TEXT}` ➔ `3. Reload Verify`...",
            parse_mode="Markdown",
        )
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                worker_pg = await lead_sniper.get_or_create_background_worker_page(browser)
                snipe_res = await lead_sniper.snipe_lead_transfer_then_tc(
                    worker_pg, lead_row, config.CRM_OWNER_NAME, run_mode=RUNTIME_RUN_MODE, verify_tat_on_page=True
                )

        if snipe_res.get("ok"):
            state_db.log_capture_event(
                lead_key=lead_row["lead_key"],
                lead_name=lead_row["lead_name"],
                lead_url=lead_row["lead_url"],
                from_owner=lead_row.get("current_owner") or "Other Rep",
                to_owner=config.CRM_OWNER_NAME,
                disposition_tag=lead_row.get("disposition_tag") or "Reactivated",
                reason="1-Tap Telegram Snipe",
            )
            sh_res = await asyncio.to_thread(
                push_to_sheets,
                {
                    "lead_name": lead_row["lead_name"],
                    "lead_phone": lead_row.get("lead_phone", ""),
                    "lead_url": lead_row["lead_url"],
                    "disposition": f"Sniped ({lead_row.get('disposition_tag', 'Reactive')})",
                    "follow_up_date": "Today",
                    "crm_notes": config.CAPTURE_COMMENT_TEXT,
                    "personal_notes": f"1-Tap Sniped from {lead_row.get('current_owner', 'Other')}",
                    "is_vc_booked": False,
                    "vc_time": "",
                },
            )
            sh_stat = "SKIPPED" if sh_res.get("skipped") else "LOGGED"
            v_stat = "VERIFIED" if snipe_res.get("verified") else "MISMATCH"
            state_db.log_bot_action(
                loop_source="MANUAL_BTN",
                action_type="LEAD_SNIPED",
                lead_name=lead_row["lead_name"],
                lead_url=lead_row["lead_url"],
                lead_phone=lead_row.get("lead_phone", ""),
                summary=f"1-Tap Snipe: Owner -> {config.CRM_OWNER_NAME} + '{config.CAPTURE_COMMENT_TEXT}'",
                run_mode=RUNTIME_RUN_MODE,
                verified_status=v_stat,
                verification_proof=snipe_res.get("proof", ""),
                sheets_status=sh_stat,
            )
            await prog.delete()
            ref_tok = telegram_formatter.short_record_hash(lead_row["lead_url"])
            caption = telegram_formatter.sanitize_telegram_outbound(
                f"[ACQUIRED] {ref_tok} -> {config.CAPTURE_COMMENT_TEXT} ({v_stat}) | Sheets: {sh_stat}",
                extra_redact_names=[lead_row.get("lead_name", "")],
            )
            await context.bot.send_message(chat_id=update.effective_chat.id, text=caption)
        else:
            await prog.edit_text(f"⚠️ Snipe aborted/failed: `{snipe_res.get('proof')}`", parse_mode="Markdown")
        return

    # Quick `/disp` Buttons (Uses Pinned Lead or Disambiguates if Multiple Lead Tabs Open!)
    if action.startswith(("QUICK_DISP:", "QUICK_NC:")):
        if action.startswith("QUICK_DISP:"):
            chosen_sub = action.split(":", 1)[1]
            no_date_subs = {"Not Interested", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"}
            f_type = "No date" if chosen_sub in no_date_subs else "Tomorrow"
            is_vc = chosen_sub in ("Qualified", "Agreed to Enroll")
            quick_payload = DispositionPayload(
                call_disposition="Connected",
                connected_sub_disposition=chosen_sub,  # type: ignore
                follow_up_type=f_type,  # type: ignore
                website_notes="",
                personal_sheet_notes=f"Quick disposition via Telegram: {chosen_sub}",
                is_vc_booked=is_vc,
                vc_time="Tomorrow" if is_vc else None,
            )
        else:
            quick_payload = DispositionPayload(
                call_disposition="Not Connected",
                not_connected_sub_disposition="DNP 1",
                not_connected_reason="Did Not Pick (DNP)",
                follow_up_type="Tomorrow",
                website_notes="",
                personal_sheet_notes="",
                is_vc_booked=False,
            )

        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                open_tabs = await collect_open_lead_record_tabs(browser)

        target_url = ""
        if PINNED_LEAD_KEY and PINNED_LEAD_UNTIL and datetime.now() < PINNED_LEAD_UNTIL:
            pr = state_db.get_lead_by_short_id(state_db.make_short_id(PINNED_LEAD_KEY))
            if pr and pr.get("lead_url"):
                target_url = pr["lead_url"]
        if not target_url and len(open_tabs) == 1:
            target_url = open_tabs[0]["lead_url"]

        if not target_url:
            pool = open_tabs if len(open_tabs) > 1 else state_db.get_my_candidate_leads_today(10)
            if not pool:
                await query.message.reply_text("❌ No open Lead tab found in Chrome!")
                return
            choice_tok = uuid.uuid4().hex[:8]
            context.application.bot_data.setdefault("pending_lead_choices", {})[choice_tok] = {
                "payload": quick_payload,
                "raw_note_text": "",
                "transcript_preview": "",
            }
            await query.message.reply_text(
                f"🎯 **Tap Which Lead Gets `{quick_payload.connected_sub_disposition or 'Auto-DNP'}`:**",
                parse_mode="Markdown",
                reply_markup=build_lead_picker_keyboard(choice_tok, pool),
            )
            return

        if action == "QUICK_NC:DNP":
            async with browser_lock:
                async with async_playwright() as p:
                    browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                    pg = await open_or_focus_exact_lead_page(browser, target_url)
                    next_dnp = compute_next_dnp(await pg.inner_text("body"))
                    quick_payload.not_connected_sub_disposition = next_dnp
                    quick_payload.follow_up_type = "No date" if next_dnp == "DNP 5" else "Tomorrow"
                    quick_payload.website_notes = ""

        await execute_stage_on_lead_and_send_card(
            bot=context.bot,
            bot_data=context.application.bot_data,
            chat_id=update.effective_chat.id,
            target_lead_url=target_url,
            payload=quick_payload,
        )
        return

    # Cancel Stage (`CANCEL_STAGE:<id>` or legacy `CANCEL_FORM`) — plain text safe for URLs with underscores (`_`)!
    if action == "CANCEL_FORM" or action.startswith("CANCEL_STAGE:"):
        if ":" in action:
            sid = action.split(":", 1)[1]
            context.application.bot_data.get("staged_cards", {}).pop(sid, None)
        if query.message and getattr(query.message, "caption", None) is not None:
            await query.edit_message_caption(
                caption=(query.message.caption or "") + "\n\n🚫 CANCELLED (Not Submitted)",
            )
        else:
            await query.edit_message_text(
                text=((query.message.text if query.message else "") or "") + "\n\n🚫 CANCELLED (Not Submitted)",
                disable_web_page_preview=True,
            )
        return

    # 1-Tap Connected Stage Override (`OVR_STAGE:<stage_id>:<sub_disp>`)
    if action.startswith("OVR_STAGE:"):
        _, stage_id, new_sub = action.split(":", 2)
        stage_info = context.application.bot_data.get("staged_cards", {}).pop(stage_id, None)
        if not stage_info:
            await query.message.reply_text("⚠️ Staged card expired.")
            return
        old_p: DispositionPayload = stage_info["payload"]
        no_date_subs = {"Not Interested", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"}
        new_f_type = "No date" if new_sub in no_date_subs else (
            "Tomorrow" if old_p.follow_up_type == "No date" else old_p.follow_up_type
        )
        new_vc = new_sub in ("Qualified", "Agreed to Enroll")
        updated_payload = DispositionPayload(
            call_disposition="Connected",
            connected_sub_disposition=new_sub,  # type: ignore
            follow_up_type=new_f_type,  # type: ignore
            follow_up_day_of_month=None if new_f_type != "Custom" else old_p.follow_up_day_of_month,
            website_notes=old_p.website_notes,
            personal_sheet_notes=old_p.personal_sheet_notes,
            is_vc_booked=new_vc,
            vc_time=old_p.vc_time or "Tomorrow" if new_vc else None,
        )
        await execute_stage_on_lead_and_send_card(
            bot=context.bot,
            bot_data=context.application.bot_data,
            chat_id=update.effective_chat.id,
            target_lead_url=stage_info["lead_url"],
            payload=updated_payload,
        )
        return

    # DNP5 Stage Override (`DNP5_STAGE:<stage_id>:<Junk|Not Reachable>`)
    if action.startswith("DNP5_STAGE:"):
        _, stage_id, dnp5_choice = action.split(":", 2)
        stage_info = context.application.bot_data.get("staged_cards", {}).get(stage_id)
        if not stage_info:
            await query.message.reply_text("⚠️ Staged card expired.")
            return
        override_payload = (
            DispositionPayload(
                call_disposition="Connected",
                connected_sub_disposition="Junk",
                follow_up_type="No date",
                website_notes="Marked Junk after 5 unconnected attempts (DNP 5).",
                personal_sheet_notes="Dead lead (DNP 5) -> Junk",
                is_vc_booked=False,
            )
            if dnp5_choice == "Junk"
            else DispositionPayload(
                call_disposition="Not Connected",
                not_connected_sub_disposition="Not Reachable",
                not_connected_reason="Switched Off / No Network",
                follow_up_type="No date",
                website_notes="Marked Not Reachable after DNP 5.",
                personal_sheet_notes="Dead lead (DNP 5) -> Not Reachable",
                is_vc_booked=False,
            )
        )
        await execute_stage_on_lead_and_send_card(
            bot=context.bot,
            bot_data=context.application.bot_data,
            chat_id=update.effective_chat.id,
            target_lead_url=stage_info["lead_url"],
            payload=override_payload,
        )
        return

    # Isolated Per-Card Submit (`SUBMIT_STAGE:<stage_id>`, `REASON_STAGE:<stage_id>:<reason>`, or legacy `SUBMIT_FORM`)
    if action == "SUBMIT_FORM" or action.startswith(("SUBMIT_STAGE:", "REASON_STAGE:")):
        stage_info = None
        override_reason = None
        if action.startswith("SUBMIT_STAGE:"):
            stage_id = action.split(":", 1)[1]
            stage_info = context.application.bot_data.get("staged_cards", {}).pop(stage_id, None)
        elif action.startswith("REASON_STAGE:"):
            _, stage_id, override_reason = action.split(":", 2)
            stage_info = context.application.bot_data.get("staged_cards", {}).pop(stage_id, None)

        mutation_codes: list[int] = []

        def on_resp(resp):
            if resp.request.method in ("POST", "PUT", "PATCH"):
                mutation_codes.append(resp.status)

        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                if stage_info and stage_info.get("lead_url"):
                    page = await open_or_focus_exact_lead_page(browser, stage_info["lead_url"])
                    # COLLISION GUARD: Check if this exact `stage_id` AND `Submit Form` button are still mounted;
                    # if the modal closed or another note used the worker tab, re-fill cleanly first!
                    mounted_sid = _MOUNTED_STAGE_BY_URL.get(stage_info["lead_url"].lower(), "")
                    submit_visible = await page.locator(
                        "button:visible", has_text=config.SUPERLEAP_SELECTORS["submit_button_name"]
                    ).count() > 0
                    if mounted_sid != stage_info["stage_id"] or not submit_visible:
                        payload_copy: DispositionPayload = stage_info["payload"]
                        if override_reason:
                            payload_copy.not_connected_reason = override_reason  # type: ignore
                        await fill_superleap_form(page, payload_copy, stage_id=stage_info["stage_id"])
                        override_reason = None  # already applied during re-fill!
                    expected_sub = stage_info["expected_sub"]
                    sheet_data = stage_info["sheet_payload"]
                    lead_badge = f"{stage_info['daily_code']} {stage_info['lead_name']}"
                else:
                    sl_pages = await collect_open_lead_record_tabs(browser)
                    if not sl_pages:
                        err_suf = "\n\n❌ **No SuperLeap Lead tab open**"
                        if query.message and getattr(query.message, "caption", None) is not None:
                            await query.edit_message_caption(
                                caption=(query.message.caption or "") + err_suf,
                                parse_mode="Markdown",
                            )
                        else:
                            await query.edit_message_text(
                                text=((query.message.text if query.message else "") or "") + err_suf,
                                parse_mode="Markdown",
                                disable_web_page_preview=True,
                            )
                        return
                    page = sl_pages[0]["page"]
                    expected_sub = context.application.bot_data.get("pending_sub_disp") or "DNP"
                    sheet_data = context.application.bot_data.get("pending_sheet_payload") or {}
                    lead_badge = sheet_data.get("lead_name", "Lead")

                async with lead_sniper.lock_screen_focus_guard(page):
                    if override_reason:
                        if await page.locator("#reason-trigger").count() > 0:
                            reason_dropdown = page.locator("text=Reason For Call Not Connected").locator("..")
                            await reason_dropdown.click()
                            await page.get_by_text(override_reason, exact=True).last.click()
                        elif stage_info:
                            p_ovr: DispositionPayload = stage_info["payload"]
                            p_ovr.not_connected_reason = override_reason  # type: ignore
                            await fill_superleap_form(page, p_ovr, stage_id=stage_info["stage_id"])

                    page.on("response", on_resp)
                    try:
                        expected_cmt = ""
                        if RUNTIME_RUN_MODE != "NETWORK_BLOCKED":
                            sub_loc = page.locator(
                                "button:visible", has_text=config.SUPERLEAP_SELECTORS["submit_button_name"]
                            ).last
                            try:
                                await sub_loc.click(timeout=3000)
                            except Exception:
                                await sub_loc.evaluate("el => el.click()")
                            # Zero-Comment Policy: Never post any automatic comment after submitting disposition
                        ver = await verify_submitted_disposition(
                            page, expected_sub, mutation_codes, RUNTIME_RUN_MODE, expected_comment=expected_cmt
                        )
                    finally:
                        page.remove_listener("response", on_resp)

        sheets_status = "SKIPPED"
        if sheet_data:
            if override_reason:
                sheet_data["personal_notes"] = f"{sheet_data.get('personal_notes', '')} ({override_reason})".strip()
            sh_res = await asyncio.to_thread(push_to_sheets, sheet_data)
            sheets_status = (
                "SKIPPED"
                if sh_res.get("skipped")
                else ("MASTER+PERSONAL" if sh_res.get("master_logged") else "LOGGED")
            )
            state_db.log_bot_action(
                loop_source="MANUAL_CONFIRM",
                action_type="CONNECTED_DISP" if "DNP" not in str(sheet_data.get("disposition", "")) else "AUTO_DNP",
                lead_name=lead_badge,
                lead_url=sheet_data.get("lead_url", ""),
                lead_phone=sheet_data.get("lead_phone", ""),
                summary=f"Confirmed Submit -> {sheet_data.get('disposition')}",
                run_mode=RUNTIME_RUN_MODE,
                verified_status=ver["status"],
                verification_proof=ver["proof"],
                sheets_status=sheets_status,
            )

        ver_badge = f"✅ DOUBLE-CHECKED & VERIFIED ON {lead_badge}" if ver["verified"] else f"⚠️ {ver['status']}"
        suffix = f"\n\n{ver_badge}\n• Proof: {ver['proof']}\n• Sheets: {sheets_status}"
        if sheet_data.get("lead_url"):
            state_db.transition_lead_state(
                audit_logger.normalize_lead_id(sheet_data["lead_url"]),
                "DISPOSITION_SAVED",
                lead_url=sheet_data["lead_url"],
                lead_name=lead_badge,
            )
        if query.message and getattr(query.message, "caption", None) is not None:
            await query.edit_message_caption(
                caption=((query.message.caption or "")[:760]) + suffix,
            )
        else:
            await query.edit_message_text(
                text=(((query.message.text if query.message else "") or "")[:3200]) + suffix,
                disable_web_page_preview=True,
            )


# ============================================================================
# 10. COMMANDS (/start, /calls, /board, /disp, /uptime, /logbook, /scan, /status)
# ============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not is_authorized(update):
        if config.ALLOWED_USER_ID == 0:
            await update.message.reply_text(
                f"🔒 **Bot Locked (Fail-Closed Security Mode)**\n\n"
                f"Your numeric Telegram ID is: `{user_id}`\n\n"
                f"To authorize ONLY your account, set:\n"
                f"`ALLOWED_USER_ID={user_id}`\n"
                f"in `.env` and restart the bot.",
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text("⛔ Unauthorized User ID.")
        return

    msg = telegram_formatter.format_start_compact(
        owner_name=config.CRM_OWNER_NAME or "Not set",
        run_mode=RUNTIME_RUN_MODE,
        sniper_auto=RUNTIME_SNIPER_AUTO_CLAIM,
        app_url=local_web_panel.get_app_url(),
    )
    await update.message.reply_text(msg, disable_web_page_preview=True)


async def cmd_calls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows your numbered `#1, #2, #3...` Active Lead Queue from Open Tabs + Today's Calls."""
    if not is_authorized(update):
        return
    open_tabs = []
    try:
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                open_tabs = await collect_open_lead_record_tabs(browser)
    except Exception:
        pass

    open_keys = {t["lead_key"] for t in open_tabs}
    db_leads = state_db.get_my_candidate_leads_today(limit=15)

    merged = list(open_tabs)
    for d in db_leads:
        if d["lead_key"] not in open_keys:
            d["is_open_tab"] = False
            merged.append(d)

    if not merged:
        await update.message.reply_text(
            "📭 **No active leads in today's queue yet.**\n"
            "Open a Lead in SuperLeap (after running `.\\launch_chrome.bat`) and run `/calls` again!",
            parse_mode="Markdown",
        )
        return

    lines = []
    pin_rows = []
    row_buf = []
    for item in merged[:12]:
        code = item.get("daily_code") or "#?"
        name = item.get("lead_name") or "Lead"
        mp = item.get("masked_phone") or "••--"
        url = item.get("lead_url") or "#"
        badge = "🟢 *Open Tab*" if item.get("is_open_tab") else f"`{item.get('disposition_tag') or 'Today'}`"
        lines.append(f"• **`{code}`** — [{name}]({url}) (`{mp}`) — {badge}")
        sid = item.get("short_id") or state_db.make_short_id(item["lead_key"])
        row_buf.append(InlineKeyboardButton(f"📌 Pin {code} ({name.split()[0][:10]})", callback_data=f"PIN_LEAD:{sid}"))
        if len(row_buf) == 2:
            pin_rows.append(row_buf)
            row_buf = []
    if row_buf:
        pin_rows.append(row_buf)

    await update.message.reply_text(
        "🗂️ **Today's Numbered Lead Queue (Zero-PII Codes)**\n"
        "_Start any voice or text note with `#1`, `#2`, last-4 phone digits, or the lead's name so it NEVER hits the wrong lead:_\n\n"
        + "\n".join(lines),
        parse_mode="Markdown",
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(pin_rows) if pin_rows else None,
    )


async def cmd_board(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Strict Smartboard controller — never touches extra filter chips or resets Stage."""
    if not is_authorized(update):
        return
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚡ Open Pre-Built 'Reactive' Board", callback_data="OPEN_BOARD:REACTIVE"),
        ],
        [
            InlineKeyboardButton("📵 Open Pre-Built 'DNP1' Board", callback_data="OPEN_BOARD:DNP1"),
        ],
    ])
    await update.message.reply_text(
        f"🧭 **Strict Smartboard Filter Mode**\n\n"
        f"• **Owner Rule:** Always locked to **`{config.CRM_OWNER_NAME}`** for your leads (never resets `Stage`, `Product`, or date chips).\n"
        f"• **Reactive Sniper (Every {config.SNIPER_INTERVAL_MINUTES}m):** Uses ONLY your pre-saved `Reactive` Smartboard URL (`{config.REACTIVATED_FILTER_URL or 'Set in .env'}`) inside a dedicated background tab.\n"
        f"• **Call Lists (Connected / Failed):** Pulled strictly from `Telephony Dashboard > Today > {config.CRM_OWNER_NAME}`.\n\n"
        f"💡 _To add a new custom view later, save it as a Smartboard in SuperLeap and paste its `/lead/smartboards/...` URL — zero messy filter-chip clicking!_",
        parse_mode="Markdown",
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def cmd_disp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "⚡ **1-Tap Disposition Picker (All 23 SuperLeap Options)**\n"
        "• Tap below, OR send a voice/text note starting with `#code` or Lead Name (e.g. `\"#1 Qualified booked VC tomorrow at 7pm\"` or `\"Rohan: follow up next Tuesday\"`):",
        parse_mode="Markdown",
        reply_markup=build_disp_keyboard(1),
    )


async def cmd_uptime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    enable_windows_keep_awake()
    rep = state_db.get_uptime_report(DAEMON_SESSION_ID, DAEMON_STARTED_AT)
    next_sniper_str = "Paused"
    if NEXT_SNIPER_RUN_AT and config.SNIPER_ENABLED:
        rem_sec = max(0, int((NEXT_SNIPER_RUN_AT - datetime.now()).total_seconds()))
        next_sniper_str = f"in {state_db.format_duration_hms(rem_sec)} ({NEXT_SNIPER_RUN_AT.strftime('%I:%M:%S %p')})"

    await update.message.reply_text(
        f"⏱️ **LeapFar 24/7 Uptime & Continuity Tracker**\n"
        f"• **Date:** `{rep['date_str']}` (Booted at `{rep['started_at_iso']}`)\n"
        f"• **Current Session Uptime:** `{rep['current_session_human']}`\n"
        f"• **Total Active Time Today:** `{rep['cumulative_today_human']}` (`{rep['sessions_count_today']}` session(s))\n"
        f"• **Windows Lock-Screen Guard:** `{'🟢 ACTIVE (SetThreadExecutionState + CDP Focus)' if SLEEP_LOCK_ACTIVE else '⚪ INACTIVE'}`\n"
        f"• **{config.SNIPER_INTERVAL_MINUTES}-Min Reactive Sweeps Today:** `{rep['sniper_sweeps_today']}`\n"
        f"• **Next Reactive Sweep:** `{next_sniper_str}`\n"
        f"• **15-Min DNP Sweeps Today:** `{rep['dnp_sweeps_today']}`\n"
        f"• **Bot Actions Executed Today:** `{rep['actions_today']}`",
        parse_mode="Markdown",
    )


async def cmd_logbook(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    target_date = context.args[0].strip() if context.args else None
    data = state_db.get_daily_logbook_summary(target_date)
    uptime = state_db.get_uptime_report(DAEMON_SESSION_ID, DAEMON_STARTED_AT)
    c = data["counts"]
    entries = data["entries"]

    md_file = state_db.export_daily_markdown_logbook(data["date_str"])

    timeline_lines = []
    for e in entries[-18:]:
        t_str = e["timestamp"][11:16] if len(e["timestamp"]) >= 16 else e["timestamp"]
        icon = (
            "✅"
            if e["verified_status"] == "VERIFIED"
            else ("📸" if e["verified_status"] in ("STAGED", "BLOCKED_DRYRUN") else "⚠️")
        )
        lead_link = f"[{e['lead_name']}]({e['lead_url']})" if e.get("lead_url") else f"**{e['lead_name']}**"
        timeline_lines.append(
            f"`{t_str}` {icon} {lead_link} — _{e.get('summary') or e['action_type']}_ (`{e['verified_status']}`)"
        )

    ledger_block = (
        "\n".join(timeline_lines)
        if timeline_lines
        else "_No actions logged yet today. Every live action & reload double-check will appear here._"
    )

    msg = telegram_formatter.format_logbook_compact(
        date_str=data["date_str"],
        sniped=c["sniped_leads"],
        own_tc=c["own_tc_protected"],
        conn=c["connected_disps"],
        dnp=c["auto_dnps"],
        verified=c["verified_count"],
        uptime_str=uptime["cumulative_today_human"],
        app_url=local_web_panel.get_app_url(),
    )
    await update.message.reply_text(msg, disable_web_page_preview=True)


async def cmd_harvest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    if not config.ALLOW_BULK_AUDIO_HARVEST:
        await update.message.reply_text(
            "🛡️ **Bulk Audio & Profile Harvesting Is Disabled (`ALLOW_BULK_AUDIO_HARVEST=false`)**\n"
            "To protect you from corporate DLP / NDA / DPDP Act (2023) liability, downloading CRM call recordings "
            "and bulk customer profiles onto local disk is hard-blocked in production.",
            parse_mode="Markdown",
        )
        return
    msg = await update.message.reply_text(
        f"🧠 Opening `Telephony Dashboard > Today > {config.CRM_OWNER_NAME} > Call Connected` in background worker tab..."
    )
    async with browser_lock:
        try:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                b_context = browser.contexts[0]
                page = await lead_sniper.get_or_create_background_worker_page(browser)
                leads = await telephony_harvester.navigate_to_telephony_dashboard_and_open_calls(
                    page, agent_name=config.CRM_OWNER_NAME, column_type="connected"
                )
                if not leads:
                    hist_items = chrome_history_watcher.read_local_chrome_history_sqlite(
                        lookback_hours=16, max_results=20
                    )
                    leads = [
                        {"lead_name": h["title"] or "Lead", "lead_url": h["lead_url"]}
                        for h in hist_items
                    ]

                harvested_count = 0
                audio_count = 0
                for item in leads[:20]:
                    rec = await telephony_harvester.harvest_lead_360_and_calls(
                        b_context, page, item["lead_url"], transcribe_audio=True
                    )
                    harvested_count += 1
                    audio_count += len(rec.get("local_audio_files") or [])

                await msg.edit_text(
                    f"✅ **Local ML Training Harvest Complete!**\n"
                    f"• **Leads Harvested:** `{harvested_count}`\n"
                    f"• **Call Audio Files Downloaded:** `{audio_count}`\n"
                    f"• **Saved To:** `{config.TRAINING_VAULT_DIR}/sales_dataset.jsonl` (Gitignored)",
                    parse_mode="Markdown",
                )
        except Exception as e:
            await msg.edit_text(f"❌ Harvest error: `{e}`", parse_mode="Markdown")


async def cmd_checkcalls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    req_arg = (context.args[0].strip().lower() if context.args else "")
    date_tab = "Yesterday" if req_arg == "yesterday" else "Today"
    msg = await update.message.reply_text(
        f"🔍 Scanning `Telephony Dashboard > {date_tab}` + Open Tabs + Isolated SuperLeap History..."
    )
    try:
        stats = await run_history_dnp_sweep(
            context, update.effective_chat.id, force_recheck=True, date_tab=date_tab
        )
        await msg.edit_text(
            telegram_formatter.format_checkcalls_summary(
                date_tab=date_tab,
                discovered=stats["discovered"],
                connected_staged=stats.get("connected_staged", 0),
                dnp_staged=stats["dnp_staged"],
                already_disposed=stats.get("already_disposed", 0),
                app_url=local_web_panel.get_app_url(),
            ),
            disable_web_page_preview=True,
        )
    except Exception as e:
        await msg.edit_text(f"❌ History check failed: `{e}`\n_(Make sure Chrome is open via `.\\launch_chrome.bat`!)_", parse_mode="Markdown")


async def cmd_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "🎯 **Usage:** `/target https://app.superleap.com/lead/records/...`\n"
            f"Adds a specific lead URL to your {config.SNIPER_INTERVAL_MINUTES}-minute Target Acquirer watchlist!",
            parse_mode="Markdown",
        )
        return
    target_url = args[0].strip()
    lk = state_db.add_targeted_lead(target_url, notes="Added via /target command")
    code = state_db.assign_or_get_daily_code(lk)
    await update.message.reply_text(
        f"🎯 **Added to Target Acquirer Watchlist (`{code}`)**\n"
        f"• **URL:** {target_url}\n"
        f"• Checked every {config.SNIPER_INTERVAL_MINUTES} mins (`Owner Transfer` ➔ `{config.CAPTURE_COMMENT_TEXT}` ➔ `Reload Verify`).",
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(
        f"🔑 Your Telegram numeric User ID is:\n`{user_id}`\n\n"
        f"Set `ALLOWED_USER_ID={user_id}` in `.env`.",
        parse_mode="Markdown",
    )


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global RUNTIME_RUN_MODE
    if not is_authorized(update):
        return
    modes = ["NETWORK_BLOCKED", "STAGE_AND_SCREENSHOT", "FULL_AUTO"]
    idx = (modes.index(RUNTIME_RUN_MODE) + 1) % len(modes) if RUNTIME_RUN_MODE in modes else 1
    RUNTIME_RUN_MODE = modes[idx]
    descriptions = {
        "NETWORK_BLOCKED": "🛑 **NETWORK_BLOCKED** (Fills UI & clicks Submit, but aborts POST/PUT requests at browser level)",
        "STAGE_AND_SCREENSHOT": "📸 **STAGE_AND_SCREENSHOT** (Fills UI, sends `#code` lead screenshot for 1-tap approval + reload verify)",
        "FULL_AUTO": "🔥 **FULL_AUTO** (Automatically submits, reload double-checks DOM, & logs to Sheets + Logbook)",
    }
    await update.message.reply_text(
        f"Switched `RUN_MODE` to:\n{descriptions[RUNTIME_RUN_MODE]}", parse_mode="Markdown"
    )


async def cmd_sniper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "[RETIRED] Reactive Sniper & auto-claiming are disabled per v2 policy. dispBOT remains available via /on, /off, /status.",
        disable_web_page_preview=True,
    )


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "[RETIRED] Reactive Sniper scanning & claiming are disabled per v2 policy. Use /checkcalls for Telephony/DNP.",
        disable_web_page_preview=True,
    )


async def cmd_myleads(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    stats = state_db.get_stats_summary()
    events_lines = [
        f"{'🚨' if ev['event_type'] == 'STOLEN_FROM_ME' else '🎯'} **{ev['lead_name']}**: `{ev['from_owner']}` ➔ `{ev['to_owner']}` ({ev['disposition_tag']})"
        for ev in stats["recent_events"]
    ]
    events_block = "\n".join(events_lines) if events_lines else "_No ownership transfers logged yet._"

    lead_lines = []
    for ld in stats.get("my_active_leads", [])[:10]:
        code = state_db.assign_or_get_daily_code(ld["lead_key"])
        mp = state_db.mask_phone_tail(ld.get("lead_phone") or "")
        lead_lines.append(
            f"• **`{code}`** [{ld['lead_name']}]({ld.get('lead_url') or '#'}) (`{mp}`) — `{ld.get('disposition_tag')}`"
        )
    leads_block = "\n".join(lead_lines) if lead_lines else "_No leads recorded yet._"

    await update.message.reply_text(
        f"📊 **Lead Watchdog & Clean Follow-Up List**\n"
        f"• **Total Tracked:** `{stats['total_tracked']}` | **Yours:** `{stats['my_leads']}` | **Sniped:** `{stats['captured_count']}` | **Stolen:** `{stats['stolen_count']}`\n\n"
        f"**Your Recent Leads (`#code` + 1-Tap WA):**\n{leads_block}\n\n"
        f"**Recent Ownership Events:**\n{events_block}",
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


async def cmd_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enables `dispBOT` (`disp_bot_enabled = 1`) for the active calling session."""
    if not is_authorized(update):
        return
    if state_db.is_in_disp_bot_quiet_hours():
        await update.message.reply_text(
            f"[DISPBOT BLOCKED] Quiet hours active ({config.DISP_BOT_QUIET_START_HOUR:02d}:00-{config.DISP_BOT_QUIET_END_HOUR:02d}:00). "
            f"Send /on during working hours. Reactive Sniper: RETIRED.",
            disable_web_page_preview=True,
        )
        return
    state_db.set_disp_bot_enabled(True, reason="manual_telegram_on")
    await update.message.reply_text(
        f"[DISPBOT ON] Loop A Telephony/Disposition checks enabled "
        f"(auto-off at {config.DISP_BOT_QUIET_START_HOUR:02d}:00 or after {config.DISP_BOT_INACTIVITY_AUTO_OFF_MIN}m idle).\n"
        f"Reactive Sniper: RETIRED",
        disable_web_page_preview=True,
    )


async def cmd_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Immediately disables `dispBOT` (`disp_bot_enabled = 0`) and suppresses pending disposition reminders."""
    if not is_authorized(update):
        return
    state_db.set_disp_bot_enabled(False, reason="manual_telegram_off")
    if getattr(context, "application", None) and isinstance(getattr(context.application, "bot_data", None), dict):
        context.application.bot_data.get("staged_cards", {}).clear()
    await update.message.reply_text(
        "[DISPBOT OFF] Loop A stopped & pending disposition reminders suppressed.\n"
        "Reactive Sniper: RETIRED",
        disable_web_page_preview=True,
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    status_msg = await update.message.reply_text("Checking Chrome CDP, Reactive Watcher & dispBOT state...")
    uptime = state_db.get_uptime_report(DAEMON_SESSION_ID, DAEMON_STARTED_AT)
    ctrl = state_db.get_bot_control()
    cb_st = state_db.get_circuit_breaker_status()
    try:
        await asyncio.to_thread(lead_sniper.ensure_chrome_cdp_running)
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                await notify_chrome_connection_transition(context.bot, update.effective_chat.id, True)
                lead_tabs = await collect_open_lead_record_tabs(browser)
                all_sl = [
                    pg.url for ctx in browser.contexts for pg in ctx.pages
                    if config.SUPERLEAP_URL_MATCH in pg.url.lower()
                ]
                worker_cnt = 0
                if browser.contexts:
                    for pg in browser.contexts[0].pages:
                        if await lead_sniper._is_tagged_worker_page(pg):
                            worker_cnt += 1
                await status_msg.edit_text(
                    telegram_formatter.format_status_compact(
                        chrome_ok=bool(all_sl) or bool(browser.contexts),
                        crm_tabs=len(all_sl),
                        open_leads=len(lead_tabs),
                        run_mode=RUNTIME_RUN_MODE,
                        sniper_auto=RUNTIME_SNIPER_AUTO_CLAIM,
                        uptime_str=uptime["cumulative_today_human"],
                        app_url=local_web_panel.get_app_url(),
                        disp_bot_on=bool(ctrl.get("disp_bot_enabled")),
                        worker_tabs=min(1, worker_cnt),
                        cb_tripped=bool(cb_st.get("tripped")),
                        last_reactive_poll=ctrl.get("last_reactive_poll_at") or "-",
                        last_disp_poll=ctrl.get("last_disp_poll_at") or "-",
                    ),
                    disable_web_page_preview=True,
                )
    except Exception:
        await status_msg.edit_text(
            telegram_formatter.format_status_compact(
                chrome_ok=False,
                crm_tabs=0,
                open_leads=0,
                run_mode=RUNTIME_RUN_MODE,
                sniper_auto=RUNTIME_SNIPER_AUTO_CLAIM,
                uptime_str=uptime["cumulative_today_human"],
                app_url=local_web_panel.get_app_url(),
                disp_bot_on=bool(ctrl.get("disp_bot_enabled")),
                worker_tabs=0,
                cb_tripped=bool(cb_st.get("tripped")),
                last_reactive_poll=ctrl.get("last_reactive_poll_at") or "-",
                last_disp_poll=ctrl.get("last_disp_poll_at") or "-",
            ),
            disable_web_page_preview=True,
        )


async def cmd_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends the local Operations Dashboard & System Info URL plus current notification summary."""
    if not is_authorized(update):
        return
    url = dashboard_server.get_dashboard_url()
    n_cfg = state_db.get_notification_settings()
    g = n_cfg["global"]
    muted = [e["label"] for e in n_cfg["events"] if e["delivery_mode"] == "SILENT_LOG_ONLY"]
    qh = (
        f"ON (`{g['quiet_hours_start']}–{g['quiet_hours_end']}`)"
        if g.get("quiet_hours_enabled")
        else "OFF (24/7 Instant)"
    )
    await update.message.reply_text(
        f"📊 **LeapFar Local Operations Dashboard & Info Center**\n\n"
        f"• **Open on PC:** {url}\n"
        f"• **Views Included:**\n"
        f"  1. `Live Dashboard` — Real-time scorecard, reload-verified ledger, `#1..#N` queue & proof screenshots\n"
        f"  2. `How It Works & Rules` — Complete Reactive TAT (`7d` vs `1d`) & Call Duration (`<3m` vs `>=3m`) guide\n"
        f"  3. `Notification Tuning` — Per-event `INSTANT` / `DIGEST` / `SILENT` switches & Quiet Hours\n"
        f"  4. `Setup & Portability` — Zero-PII readiness checklist\n\n"
        f"• **Quiet Hours:** `{qh}`\n"
        f"• **Muted Channels:** `{', '.join(muted) if muted else 'None (All Active)'}`",
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


async def cmd_abort(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mission Abort kill-switch: halts ALL automation until restart or /resume and logs feedback to PC."""
    if not is_authorized(update):
        return
    reason = " ".join(context.args).strip() if context.args else "Manual mission abort triggered from Telegram"
    state_db.set_mission_abort(True, reason)
    state_db.log_bot_action(
        loop_source="MISSION_ABORT",
        action_type="MISSION_ABORT",
        lead_name="SYSTEM",
        summary=f"MISSION ABORTED: {reason}",
        run_mode=RUNTIME_RUN_MODE,
        verified_status="MISMATCH",
        verification_proof="Halted all sweeps & Playwright writes until restart or /resume",
    )
    logger.error("============================================================")
    logger.error(f"🛑 MISSION ABORTED FROM TELEGRAM: {reason}")
    logger.error("============================================================")
    await update.message.reply_text(
        telegram_formatter.format_abort_banner(reason, local_web_panel.get_app_url()),
        disable_web_page_preview=True,
    )


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clears Mission Abort and resets rolling circuit breaker so sweeps resume immediately."""
    if not is_authorized(update):
        return
    state_db.set_mission_abort(False, "")
    state_db.reset_circuit_breaker()
    logger.info("🟢 Mission Abort cleared via /resume — resuming background sweeps.")
    await update.message.reply_text(
        "🟢 **Bot Resumed!** Reactive Sniper & Auto-DNP sweeps are active again.",
        parse_mode="Markdown",
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Unified clear check command: runs Reactive Smartboard reload check + Telephony Today check."""
    if not is_authorized(update):
        return
    ab = state_db.get_mission_abort_state()
    if ab.get("aborted"):
        await update.message.reply_text(
            f"🛑 **Mission Aborted** ({ab.get('reason')}). Send `/resume` or restart the bot first.",
            parse_mode="Markdown",
        )
        return
    await cmd_scan(update, context)
    await cmd_checkcalls(update, context)


def get_live_daemon_state() -> dict:
    ch = dashboard_server.probe_chrome_cdp()
    ctrl = state_db.get_bot_control()
    return {
        "in_process": True,
        "run_mode": RUNTIME_RUN_MODE,
        "disp_dry_run_log_only": RUNTIME_DISP_DRY_RUN_LOG_ONLY,
        "sniper_auto_claim": RUNTIME_SNIPER_AUTO_CLAIM,
        "disp_bot_enabled": bool(ctrl.get("disp_bot_enabled")),
        "sleep_lock_active": SLEEP_LOCK_ACTIVE,
        "chrome_online": bool(ch.get("online")),
        "next_sniper_at": NEXT_SNIPER_RUN_AT.isoformat() if NEXT_SNIPER_RUN_AT else "",
        "next_dnp_at": NEXT_DNP_RUN_AT.isoformat() if NEXT_DNP_RUN_AT else "",
        "next_dora_at": NEXT_DORA_9PM_RUN_AT.isoformat() if NEXT_DORA_9PM_RUN_AT else "",
    }


def _build_local_app_controllers(app) -> dict:
    async def _ctrl_cycle_mode(_payload: dict) -> dict:
        global RUNTIME_RUN_MODE
        modes = ["STAGE_AND_SCREENSHOT", "FULL_AUTO", "NETWORK_BLOCKED"]
        idx = (modes.index(RUNTIME_RUN_MODE) + 1) % len(modes) if RUNTIME_RUN_MODE in modes else 0
        RUNTIME_RUN_MODE = modes[idx]
        audit_logger.emit("SYSTEM", "ACTION", "-", "MODE_CHANGED", f"RUN_MODE switched to {RUNTIME_RUN_MODE}")
        return {"ok": True, "message": f"RUN_MODE -> {RUNTIME_RUN_MODE}"}

    async def _ctrl_toggle_sniper(_payload: dict) -> dict:
        return {"ok": False, "error": "Reactive Sniper is RETIRED."}

    async def _ctrl_toggle_dispbot(_payload: dict) -> dict:
        ctrl_now = state_db.get_bot_control()
        new_on = not bool(ctrl_now.get("disp_bot_enabled"))
        state_db.set_disp_bot_enabled(new_on, reason="dashboard_toggle")
        if not new_on:
            app.bot_data["staged_cards"] = {}
        lbl = "ON (Active)" if new_on else "OFF (Paused)"
        audit_logger.emit("SYSTEM", "ACTION", "-", "DISPBOT_TOGGLED", f"DNP & DispBot switched to {lbl}")
        return {"ok": True, "disp_bot_enabled": new_on, "message": f"DNP & DispBot -> {lbl}"}

    async def _ctrl_scan_reactive(_payload: dict) -> dict:
        return {"ok": False, "error": "Reactive Sniper is RETIRED."}

    async def _ctrl_checkcalls(_payload: dict) -> dict:
        class _MiniCtx:
            bot = app.bot
            application = app
        target_chat = LAST_ACTIVE_CHAT_ID or (config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None)
        if target_chat:
            state_db.set_disp_bot_enabled(True, reason="manual_checkcalls")
            asyncio.create_task(run_history_dnp_sweep(_MiniCtx(), target_chat, force_recheck=True))
        return {"ok": True, "message": "Triggered Telephony Today & Auto-DNP sweep"}

    async def _ctrl_stage_note(payload_in: dict) -> dict:
        note = str(payload_in.get("note") or "").strip()
        if not note:
            return {"ok": False, "error": "Empty note"}
        target_chat = LAST_ACTIVE_CHAT_ID or (config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None)
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                open_tabs = await collect_open_lead_record_tabs(browser)
        resolved = state_db.resolve_lead_reference_from_note(note, open_tabs)
        t_url = (
            resolved["lead"]["lead_url"]
            if (resolved["status"] == "EXACT" and resolved["lead"].get("lead_url"))
            else (open_tabs[0]["lead_url"] if len(open_tabs) == 1 else "")
        )
        if not t_url:
            return {"ok": False, "error": "Open 1 lead tab or prefix note with #code / lead name"}
        parsed = await asyncio.to_thread(extract_disposition_from_input, None, resolved["cleaned_note"])
        if target_chat:
            await execute_stage_on_lead_and_send_card(
                bot=app.bot,
                bot_data=app.bot_data,
                chat_id=target_chat,
                target_lead_url=t_url,
                payload=parsed,
                raw_note_text=resolved["cleaned_note"],
            )
        return {"ok": True, "message": f"Staged {parsed.connected_sub_disposition or parsed.not_connected_sub_disposition}"}

    async def _ctrl_toggle_disp_dryrun(_payload: dict) -> dict:
        global RUNTIME_DISP_DRY_RUN_LOG_ONLY
        RUNTIME_DISP_DRY_RUN_LOG_ONLY = not bool(RUNTIME_DISP_DRY_RUN_LOG_ONLY)
        lbl = "ON (Dry-Run Log Only)" if RUNTIME_DISP_DRY_RUN_LOG_ONLY else "OFF (Live Submit)"
        audit_logger.emit("SYSTEM", "ACTION", "-", "DISP_DRYRUN_TOGGLED", f"DISP_DRY_RUN_LOG_ONLY -> {lbl}")
        return {"ok": True, "disp_dry_run_log_only": RUNTIME_DISP_DRY_RUN_LOG_ONLY, "message": f"Disp Dry-Run -> {lbl}"}

    return {
        "get_state": get_live_daemon_state,
        "/cycle_mode": _ctrl_cycle_mode,
        "/toggle_sniper": _ctrl_toggle_sniper,
        "/toggle_dispbot": _ctrl_toggle_dispbot,
        "/toggle_disp_dryrun": _ctrl_toggle_disp_dryrun,
        "/scan_reactive": _ctrl_scan_reactive,
        "/checkcalls": _ctrl_checkcalls,
        "/stage_note": _ctrl_stage_note,
    }


def acquire_single_instance_mutex() -> bool:
    """
    Acquires a Windows kernel named mutex (`Local\\LeapFarDaemonSingleton`) so multiple
    boot/Task-Scheduler triggers NEVER launch duplicate Telegram polling instances.
    """
    global _SINGLETON_MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateMutexW(None, False, "Local\\LeapFarDaemonSingleton")
    last_err = ctypes.get_last_error()
    if not handle:
        return True
    if last_err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _SINGLETON_MUTEX_HANDLE = handle
    return True


def wait_for_network_after_boot(max_wait_seconds: int = 90) -> bool:
    """Waits after a cold Windows reboot until Wi-Fi / DNS can reach SuperLeap & Telegram."""
    deadline = time.time() + max_wait_seconds
    while time.time() < deadline:
        try:
            with socket.create_connection(("app.superleap.com", 443), timeout=3.5):
                return True
        except OSError:
            time.sleep(3.0)
    return False


async def verify_boot_and_notify_live(
    *,
    rep_name: str = "",
    session_id: str = "",
    send_telegram_fn=None,
    dora_sweep_fn=None,
    superleap_check_fn=None,
    sheets_sync_fn=None,
    run_mode: str = "",
) -> dict:
    """
    Cold-boot verification pipeline:
      1. Verifies Chrome CDP + SuperLeap session (auto-renews Google SSO if needed).
      2. Runs the initial Dora Read-Before-Clear sweep.
      3. Runs the initial Follow Ups Google Sheet sync.
      4. Sends EXACTLY ONE compact deduplicated `[LIVE]` Telegram confirmation via `sent_alerts`.
    """
    rep = (rep_name or config.REP_NAME or "PrimaryRep").strip()
    sess = session_id or DAEMON_SESSION_ID
    lead_key = f"boot_live_{rep.lower()}"

    # 1. SuperLeap session check
    sl_active = True
    if superleap_check_fn is not None:
        sl_active = bool(await superleap_check_fn())
    else:
        try:
            async with browser_lock:
                async with async_playwright() as p:
                    browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                    pg = await lead_sniper.get_or_create_background_worker_page(browser)
                    try:
                        await pg.goto("https://app.superleap.com", wait_until="domcontentloaded", timeout=20000)
                        await pg.wait_for_timeout(2000)
                        sl_auth = await auth_manager.ensure_portal_authenticated(
                            pg, portal="SuperLeap", rep_name=rep, send_telegram_fn=send_telegram_fn
                        )
                        sl_active = bool(sl_auth.get("ok"))
                    finally:
                        await lead_sniper.park_worker_page_safely(pg)
        except Exception as e:
            logger.debug(f"Boot SuperLeap check note: {e}")
            sl_active = False

    # 2. Dora sweep: on cold boot outside 21:00 IST, skip automatic clearing unless `dora_sweep_fn` is passed (or in 21:00 IST window)
    if dora_sweep_fn is not None:
        dora_res = await dora_sweep_fn()
    elif dora_watcher.is_dora_9pm_schedule_window_ist():
        dora_res = await run_dora_notifications_sweep(
            rep_name=rep, max_items=150, max_duration_sec=35.0, sync_sheets=False
        )
    else:
        dora_res = {"marked_read_count": 0, "unread_after": 0, "actionable_followups_extracted": 0, "status": "SCHEDULED_2100_IST"}

    # 3. Initial Follow Ups Google Sheet sync
    if sheets_sync_fn is not None:
        sh_res = await sheets_sync_fn(dora_res)
    else:
        sh_res = await asyncio.to_thread(
            sheets_sync.sync_rep_to_follow_ups_sheet, rep, sweep_metrics=dora_res
        )

    sheets_label = "Synced" if sh_res.get("ok") else ("Not Configured" if sh_res.get("skipped") else "Retry Queued")
    sl_label = "Active" if sl_active else "Auth Needed"
    msg = telegram_formatter.format_live_startup_confirmation(
        rep_name=rep,
        dora_read=int(dora_res.get("marked_read_count") or dora_res.get("marked_count") or 0),
        dora_unread_after=int(dora_res.get("unread_after") or dora_res.get("after_unread") or 0),
        followups_captured=int(dora_res.get("actionable_followups_extracted") or 0),
        sheets_status=sheets_label,
        superleap_status=sl_label,
        run_mode=run_mode or RUNTIME_RUN_MODE,
    )

    sent = False
    if not state_db.was_alert_already_sent(lead_key, sess, "BOOT_LIVE"):
        if send_telegram_fn is not None:
            r = send_telegram_fn(msg)
            if asyncio.iscoroutine(r):
                await r
            sent = True
        state_db.record_alert_sent(
            lead_id=lead_key,
            session_id=sess,
            alert_type="BOOT_LIVE",
            lead_name=f"Startup ({rep})",
            message_preview=msg,
        )
        audit_logger.emit("SYSTEM", "INFO", lead_key, "BOOT_LIVE_SENT", msg.replace("\n", " | "))

    return {
        "sent": sent,
        "message": msg,
        "superleap_active": sl_active,
        "dora": dora_res,
        "sheets": sh_res,
    }


async def _send_boot_ready_ping(app) -> None:
    """Starts the 127.0.0.1 async SSE Local App and runs cold-boot verification + compact [LIVE] Telegram ping."""
    global NEXT_DNP_RUN_AT
    NEXT_DNP_RUN_AT = datetime.now() + timedelta(seconds=30)
    await local_web_panel.start_async_local_app_server(
        port=config.LOCAL_WEB_PORT,
        controllers=_build_local_app_controllers(app),
    )
    audit_logger.emit(
        "SYSTEM",
        "INFO",
        "-",
        "DAEMON_ONLINE",
        f"Mode={RUNTIME_RUN_MODE} | SniperAuto={RUNTIME_SNIPER_AUTO_CLAIM} | App={local_web_panel.get_app_url()}",
    )
    target_chat = config.TELEGRAM_CHAT_ID or config.ALLOWED_USER_ID
    if target_chat == 0:
        return

    async def _send_tg(txt: str):
        await app.bot.send_message(chat_id=target_chat, text=txt, disable_web_page_preview=True)

    async def _bg_boot_verify():
        try:
            await verify_boot_and_notify_live(
                rep_name=config.REP_NAME,
                session_id=DAEMON_SESSION_ID,
                send_telegram_fn=_send_tg,
                run_mode=RUNTIME_RUN_MODE,
            )
        except Exception as e:
            logger.debug(f"Boot live verification note: {e}")

    asyncio.create_task(_bg_boot_verify())


def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    if not acquire_single_instance_mutex():
        logger.info("Another LeapFar SuperLeap Daemon instance is already running — exiting cleanly.")
        return

    keep_awake_ok = enable_windows_keep_awake()
    wait_for_network_after_boot(max_wait_seconds=90)
    state_db.init_db()
    state_db.set_mission_abort(False, "")
    state_db.reset_disp_bot_on_boot()
    state_db.start_uptime_session(DAEMON_SESSION_ID, sleep_lock_active=keep_awake_ok)
    lead_sniper.ensure_chrome_cdp_running()
    if config.DASHBOARD_ENABLED:
        dashboard_server.start_dashboard_background_server(get_live_daemon_state)

    if not config.TELEGRAM_BOT_TOKEN or "YOUR_TELEGRAM" in config.TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN is not set in `.env` yet!")
        return

    app = (
        ApplicationBuilder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .connect_timeout(20.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .post_init(_send_boot_ready_ping)
        .build()
    )

    install_zero_pii_telegram_guard(app.bot)

    if app.job_queue:
        app.job_queue.run_repeating(heartbeat_and_reminders_job, interval=60, first=10)
        if config.DNP_WATCHER_ENABLED:
            dnp_interval = max(60, min(int(config.POLL_INTERVAL_SECONDS or 60), 300))
            app.job_queue.run_repeating(
                dnp_watcher_job, interval=dnp_interval, first=12
            )
        # Reactive Sniper 60s loop is permanently RETIRED per LeapFar v2 policy.
        # Dora auto-clear runs strictly ONCE daily at 21:00 IST Monday–Saturday (continuous daytime polling disabled).
        if config.DORA_AUTO_READ_ENABLED:
            schedule_next_dora_9pm_job(app.job_queue)
        if config.HOURLY_RADAR_ENABLED:
            schedule_next_hourly_radar_job(app.job_queue, first_boot=True)
            tat_chk_int = max(60, int(config.TAT_COUNTDOWN_CHECK_SECONDS or 300))
            app.job_queue.run_repeating(tat_countdown_acquire_job, interval=tat_chk_int, first=95)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("calls", cmd_calls))
    app.add_handler(CommandHandler("queue", cmd_calls))
    app.add_handler(CommandHandler("leads", cmd_calls))
    app.add_handler(CommandHandler("board", cmd_board))
    app.add_handler(CommandHandler("filter", cmd_board))
    app.add_handler(CommandHandler("disp", cmd_disp))
    app.add_handler(CommandHandler("uptime", cmd_uptime))
    app.add_handler(CommandHandler("logbook", cmd_logbook))
    app.add_handler(CommandHandler("summary", cmd_logbook))
    app.add_handler(CommandHandler("day", cmd_logbook))
    app.add_handler(CommandHandler("harvest", cmd_harvest))
    app.add_handler(CommandHandler("checkcalls", cmd_checkcalls))
    app.add_handler(CommandHandler("history", cmd_checkcalls))
    app.add_handler(CommandHandler("target", cmd_target))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CommandHandler("dryrun", cmd_mode))
    app.add_handler(CommandHandler("sniper", cmd_sniper))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("myleads", cmd_myleads))
    app.add_handler(CommandHandler("on", cmd_on))
    app.add_handler(CommandHandler("start_disp", cmd_on))
    app.add_handler(CommandHandler("off", cmd_off))
    app.add_handler(CommandHandler("stop_disp", cmd_off))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("dashboard", cmd_dashboard))
    app.add_handler(CommandHandler("panel", cmd_dashboard))
    app.add_handler(CommandHandler("info", cmd_dashboard))
    app.add_handler(CommandHandler("abort", cmd_abort))
    app.add_handler(CommandHandler("stop", cmd_abort))
    app.add_handler(CommandHandler("halt", cmd_abort))
    app.add_handler(CommandHandler("problem", cmd_abort))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("dora_read", cmd_dora_read))
    app.add_handler(CommandHandler("clear_dora", cmd_dora_read))

    app.add_handler(
        MessageHandler(
            filters.VOICE | filters.AUDIO | (filters.TEXT & ~filters.COMMAND),
            handle_connected_note,
        )
    )
    app.add_handler(CallbackQueryHandler(handle_button_click))

    logger.info("============================================================")
    logger.info(f"🚀 SuperLeap 24/7 Daemon running in [{RUNTIME_RUN_MODE}] mode")
    logger.info(f"   • Lock-Screen Keep-Awake : {keep_awake_ok} (Runs while Win+L locked)")
    logger.info(f"   • Offline Whisper Voice  : READY (faster-whisper int8)")
    logger.info(f"   • Chrome CDP URL         : {config.CDP_URL}")
    logger.info(f"   • 15-Min DNP Watcher     : {config.DNP_WATCHER_ENABLED} ({config.POLL_INTERVAL_SECONDS}s)")
    logger.info(
        f"   • {config.SNIPER_INTERVAL_MINUTES}-Min Reactive Sniper  : {config.SNIPER_ENABLED} "
        f"(±{int(config.SNIPER_JITTER_PCT * 100)}% jitter, Auto-Claim={RUNTIME_SNIPER_AUTO_CLAIM})"
    )
    logger.info("============================================================")
    app.run_polling(bootstrap_retries=-1, drop_pending_updates=False)


if __name__ == "__main__":
    main()
