r"""
LeapFar — Unified Event-Driven SuperLeap Daemon (`superleap_daemon.py`)
-----------------------------------------------------------------------
DPDP Act (2023) Compliant | 3-Stage Safety Switch | Single Browser Lock

Manages 3 coordinated loops sharing `browser_lock`:
  - LOOP A (15-Min Auto DNP Watcher): Detects "Outbound Not Connected", reads
    "Last Disposition Details", auto-increments DNP 1 -> DNP 5, fills Tomorrow +
    Did Not Pick (DNP), and sends screenshot with 1-tap reason override buttons.
  - LOOP B (Instant Voice/Text Connected Handler): Extracts strict 23-option
    ConnectedSubDisposition schema, types into "Search here", clicks Follow Up Date
    modal (Today / Tomorrow / No date / Custom Day + Ok), fills Website Notes,
    auto-purges raw Telegram message (DPDP compliance), and sends screenshot for 1-tap approval.
  - LOOP C (60-Min Reactivated Lead Sniper & Anti-Theft Watchdog): Scans your
    "Reactivated" filter, alerts if anyone steals your leads, and flags/claims
    out-of-TAT leads (DNP >= 24h, Follow-up >= 7d, Protected Pipeline untouched).
"""

import os
import re
import json
import asyncio
import logging
from datetime import datetime
from typing import Literal, Optional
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

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("LeapFar.Daemon")

# Shared lock so Loop A (15m DNP), Loop B (Voice/Text), and Loop C (60m Sniper) never collide
browser_lock = asyncio.Lock()

# Runtime toggleable state
RUNTIME_RUN_MODE: str = config.RUN_MODE
RUNTIME_SNIPER_AUTO_CLAIM: bool = config.SNIPER_AUTO_CLAIM
LAST_ACTIVE_CHAT_ID: Optional[int] = config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None


# ============================================================================
# 1. STRICT SUPERLEAP SCHEMA (Mapped 1-to-1 from UI Screenshots)
# ============================================================================
ConnectedSubDisposition = config.ConnectedSubDisposition
NotConnectedSubDisposition = config.NotConnectedSubDisposition
NotConnectedReason = config.NotConnectedReason


class DispositionPayload(BaseModel):
    call_disposition: Literal["Connected", "Not Connected"] = Field(
        default="Connected",
        description="Default to Connected when user sends a voice/text note about a conversation.",
    )
    connected_sub_disposition: Optional[ConnectedSubDisposition] = Field(
        None, description="Required if call_disposition is Connected"
    )
    not_connected_sub_disposition: Optional[NotConnectedSubDisposition] = Field(
        None, description="Required if call_disposition is Not Connected"
    )
    not_connected_reason: Optional[NotConnectedReason] = Field(
        None, description="Required if call_disposition is Not Connected"
    )
    follow_up_type: Literal["Today", "Tomorrow", "No date", "Custom"] = Field(
        description="Quick date button to click in the Follow Up Date modal"
    )
    follow_up_day_of_month: Optional[int] = Field(
        None, description="Day number (1-31) if follow_up_type is Custom"
    )
    website_notes: str = Field(
        description="Clean, professional third-person summary for the Superleap CRM Notes field (contains no PII)."
    )
    personal_sheet_notes: str = Field(
        description="Detailed notes for personal tracking sheet (background, objections, timing)."
    )
    is_vc_booked: bool = Field(
        description="True if lead is Qualified / VC scheduled and must be added to the Team Master Sheet."
    )
    vc_time: Optional[str] = Field(
        None,
        description="Exact VC date/time for the Team Master Sheet (e.g. 'Today 7:00 PM' or '09 Nov 6:30 PM') if is_vc_booked is True. No remarks.",
    )
    vc_typing: Optional[str] = Field(
        None, description="Legacy alias for vc_time if is_vc_booked is True."
    )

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


# Backwards-compatible alias for setup_and_test.py
CallOutcome = DispositionPayload


# ============================================================================
# 2. DPDP-COMPLIANT VOICE / TEXT TO VALIDATED SCHEMA (GEMINI OR LOCAL OLLAMA)
# ============================================================================
def scrub_pii(text: str) -> str:
    """DPDP Act Safeguard: Redacts any accidental phone numbers or emails before AI processing."""
    if not text:
        return ""
    cleaned = re.sub(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", "[EMAIL_REDACTED]", text
    )
    cleaned = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", cleaned)
    return cleaned


def build_extraction_prompt() -> str:
    now_str = datetime.now().strftime("%A, %d %b %Y, %I:%M %p")
    return f"""
Current Time: {now_str}.
Convert this post-call update into the exact Superleap CRM Disposition schema.
Rules:
- Map the conversation outcome to the closest exact `connected_sub_disposition` (or `not_connected_sub_disposition` if they didn't pick up).
- If they didn't specify a follow-up date for a follow-up/pipeline lead, default `follow_up_type` to 'Tomorrow'.
- If they specify a specific date of the month (e.g., 'on the 15th' or 'next Tuesday'), set `follow_up_type` to 'Custom' and `follow_up_day_of_month` to that day number (1-31).
- If the lead is Not Interested, Junk, Invalid, DND, or Not Eligible, set `follow_up_type` to 'No date'.
- Keep `website_notes` concise, third-person, and professional for the official CRM (zero PII).
- Set `is_vc_booked` to True if the lead is Qualified, Agreed to Enroll, or booked a VC/demo session.
""".strip()


def extract_via_local_ollama(voice_path: Optional[str], raw_text: Optional[str]) -> DispositionPayload:
    """100% Offline Local CPU Option: faster-whisper + Ollama (qwen2.5:3b)."""
    text_content = raw_text or ""
    if voice_path:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            raise RuntimeError(
                "For AI_PROVIDER=local_ollama voice transcription, install faster-whisper: "
                "pip install faster-whisper"
            )
        whisper = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = whisper.transcribe(voice_path)
        text_content = " ".join(seg.text for seg in segments).strip()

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
    content = resp.json()["message"]["content"]
    return DispositionPayload.model_validate_json(content)


def extract_via_local_rules(voice_path: Optional[str], raw_text: Optional[str]) -> DispositionPayload:
    """
    Zero-API / Zero-Cloud Fallback Parser:
    Works with 0 external API keys! If a voice note is sent, uses local CPU `faster-whisper`
    if installed; if text is sent (e.g. dictated via your phone keyboard's built-in mic button),
    maps keywords deterministically to the exact 23 SuperLeap sub-dispositions.
    """
    text_content = raw_text or ""
    if voice_path and not text_content:
        try:
            from faster_whisper import WhisperModel
            whisper = WhisperModel("base", device="cpu", compute_type="int8")
            segments, _ = whisper.transcribe(voice_path)
            text_content = " ".join(seg.text for seg in segments).strip()
        except ImportError:
            raise RuntimeError(
                "No GEMINI_API_KEY configured for raw .ogg audio. Either:\n"
                "1. Use your phone keyboard's mic button to dictate text into Telegram (0 API keys needed!), OR\n"
                "2. Run `pip install faster-whisper` for offline CPU voice transcription, OR\n"
                "3. Add a free GEMINI_API_KEY in `.env`."
            )

    clean = scrub_pii(text_content.strip())
    lower = clean.lower()

    # 1. Check if Not Connected was explicitly stated
    if any(k in lower for k in ("dnp", "did not pick", "rnr", "not reachable", "switched off", "busy")):
        dnp_match = re.search(r"dnp\s*([1-5])", lower)
        sub_nc: NotConnectedSubDisposition = f"DNP {dnp_match.group(1)}" if dnp_match else "DNP 1"  # type: ignore
        reason: NotConnectedReason = "Did Not Pick (DNP)"
        if "switch" in lower or "network" in lower:
            reason = "Switched Off / No Network"
        elif "busy" in lower:
            reason = "Number Busy"
        elif "reject" in lower or "cut" in lower:
            reason = "Call Rejected / Disconnected By User"
        return DispositionPayload(
            call_disposition="Not Connected",
            not_connected_sub_disposition=sub_nc,
            not_connected_reason=reason,
            follow_up_type="No date" if sub_nc == "DNP 5" else "Tomorrow",
            website_notes=clean,
            personal_sheet_notes=clean,
            is_vc_booked=False,
        )

    # 2. Map Connected Sub-Disposition from keywords
    sub_c: ConnectedSubDisposition = "Follow-up 1"
    keyword_map: list[tuple[tuple[str, ...], ConnectedSubDisposition]] = [
        (("agreed to enroll", "ready to enroll"), "Agreed to Enroll"),
        (("likely to enroll", "high intent"), "Likely to Enroll"),
        (("qualified", "vc booked", "vc scheduled", "vc done", "booked vc"), "Qualified"),
        (("pipeline", "pipelined"), "Pipeline"),
        (("follow up 2", "follow-up 2", "fu2", "second follow"), "Follow-up 2"),
        (("whatsapp", "wa follow"), "WhatsApp Follow up"),
        (("pocket",), "Pocket Courses"),
        (("exploring", "looking for course"), "Exploring Courses"),
        (("financial", "budget", "emi", "loan", "money issue"), "Financial Issues"),
        (("classroom", "offline"), "Classroom Lead"),
        (("enroll later", "next batch", "next month"), "Enroll Later"),
        (("language",), "Language Barrier"),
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
    for phrases, target_sub in keyword_map:
        if any(p in lower for p in phrases):
            sub_c = target_sub
            break

    # 3. Determine Follow-Up Type & Day
    no_date_subs = {"Not Interested", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"}
    follow_type: Literal["Today", "Tomorrow", "No date", "Custom"] = (
        "No date" if sub_c in no_date_subs else "Tomorrow"
    )
    day_num: Optional[int] = None

    day_match = re.search(r"\b(?:on the|date|day)\s+(\d{1,2})(?:st|nd|rd|th)?\b", lower)
    if day_match and 1 <= int(day_match.group(1)) <= 31:
        follow_type = "Custom"
        day_num = int(day_match.group(1))
    elif "today" in lower or "tonight" in lower:
        follow_type = "Today"
    elif "no date" in lower or "no follow" in lower:
        follow_type = "No date"

    # 4. VC Detection & Timing Extraction
    is_vc = sub_c in ("Qualified", "Agreed to Enroll") or any(
        w in lower for w in ("vc ", "vc booked", "vc scheduled", "video call", "demo booked")
    )
    vc_time_val = None
    if is_vc:
        time_match = re.search(
            r"((?:today|tomorrow|\d{1,2}\s*[a-zA-Z]{3,9})?\s*(?:at\s*)?\d{1,2}(?::\d{2})?\s*(?:am|pm))",
            clean,
            re.IGNORECASE,
        )
        vc_time_val = time_match.group(1).strip() if time_match else follow_type

    return DispositionPayload(
        call_disposition="Connected",
        connected_sub_disposition=sub_c,
        follow_up_type=follow_type,
        follow_up_day_of_month=day_num,
        website_notes=clean,
        personal_sheet_notes=clean,
        is_vc_booked=is_vc,
        vc_time=vc_time_val,
        vc_typing=vc_time_val,
    )


def extract_disposition_from_input(
    voice_path: Optional[str] = None, raw_text: Optional[str] = None
) -> DispositionPayload:
    """
    Extracts validated `DispositionPayload`:
      - If `AI_PROVIDER=local_ollama`: uses local faster-whisper + Ollama.
      - If `AI_PROVIDER=local_rules` OR if `GEMINI_API_KEY` is not set: uses 100% local rule parser!
      - Otherwise: uses Gemini 2.5 Flash Free Tier.
    """
    if config.AI_PROVIDER == "local_ollama":
        return extract_via_local_ollama(voice_path, raw_text)

    if (
        config.AI_PROVIDER in ("local_rules", "none", "local")
        or not config.GEMINI_API_KEY
        or "YOUR_GEMINI" in config.GEMINI_API_KEY
    ):
        return extract_via_local_rules(voice_path, raw_text)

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
# 3. SUPERLEAP PLAYWRIGHT UI FILLER (Mapped to Exact Screenshots)
# ============================================================================
def compute_next_dnp(last_disposition_text: str) -> NotConnectedSubDisposition:
    """Reads 'Last Disposition Details' and increments DNP 1 -> DNP 2 -> ... -> DNP 5."""
    match = re.search(r"DNP\s*([1-5])", last_disposition_text, re.IGNORECASE)
    if match:
        current_num = int(match.group(1))
        next_num = min(current_num + 1, 5)
        return f"DNP {next_num}"  # type: ignore
    return "DNP 1"


async def fill_superleap_form(page: Page, payload: DispositionPayload) -> dict:
    """
    Fills the Superleap Disposition Form on the active page:
      1. Call Disposition ("Connected" or "Not Connected")
      2. Call Sub Disposition (uses "Search here" box in Connected modal, or clicks DNP option)
      3. Follow Up Date modal ("Today", "Tomorrow", "No date", or Calendar Day 1..31 -> "Ok")
      4. Reason For Call Not Connected (if Not Connected)
      5. Website Notes textarea
      6. Highlights "Submit Form" in red & captures `staged_form_preview.png`
    """
    await page.bring_to_front()

    # Stage 1 Safety Switch: Intercept & block any write requests if in NETWORK_BLOCKED mode
    if RUNTIME_RUN_MODE == "NETWORK_BLOCKED":
        async def block_writes(route):
            if route.request.method in ("POST", "PUT", "PATCH") and "superleap" in route.request.url.lower():
                logger.info(
                    f"🛑 [NETWORK_BLOCKED] Intercepted {route.request.method} {route.request.url} | "
                    f"Payload: {route.request.post_data}"
                )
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

    # 1. Set Call Disposition ("Connected" or "Not Connected")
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
        pass  # Already selected as "Not Connected ×" chip
    else:
        exact_disp = page.get_by_text(payload.call_disposition, exact=True)
        if await exact_disp.count() > 0:
            await exact_disp.first.click()
        else:
            await disposition_container.get_by_text(payload.call_disposition, exact=False).first.click()
    await page.wait_for_timeout(250)

    # 2. Set Call Sub Disposition
    await page.get_by_text("Select an option").first.click()
    await page.wait_for_timeout(250)
    sub_disp_value = (
        payload.connected_sub_disposition
        if payload.call_disposition == "Connected"
        else payload.not_connected_sub_disposition
    )
    # Map generic "Pocket Courses" to exact local UI label configured in .env
    ui_sub_disp_text = (
        config.POCKET_COURSES_LABEL
        if sub_disp_value == "Pocket Courses"
        else (sub_disp_value or "Follow-up 1")
    )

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

    # 3. Set Follow Up Date modal
    # Click the visible field immediately following the "Follow Up Date" label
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

    # 4. If Not Connected, fill 'Reason For Call Not Connected'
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

    # 5. Fill Website Notes field
    notes_box = page.locator(config.SUPERLEAP_SELECTORS["notes_box"]).first
    if await notes_box.count() > 0 and payload.website_notes:
        await notes_box.fill(payload.website_notes)

    # 6. Highlight Submit Form button and capture verification screenshot
    submit_btn = page.get_by_role("button", name=config.SUPERLEAP_SELECTORS["submit_button_name"])
    await submit_btn.evaluate("el => el.style.border = '4px solid #ff0055'")
    screenshot_path = "staged_form_preview.png"
    await page.screenshot(path=screenshot_path, full_page=False)

    if RUNTIME_RUN_MODE in ("FULL_AUTO", "NETWORK_BLOCKED"):
        await submit_btn.click()

    return {
        "lead_name": lead_name,
        "lead_phone": lead_phone,
        "lead_url": lead_url,
        "screenshot_path": screenshot_path,
    }


# ============================================================================
# 4. GOOGLE SHEETS WEBHOOK PUSH (Authenticated with WEBHOOK_SECRET)
# ============================================================================
def push_to_sheets(sheet_data: dict) -> dict:
    if not config.APPS_SCRIPT_WEBHOOK_URL or not config.APPS_SCRIPT_WEBHOOK_URL.startswith("http"):
        return {"skipped": True}

    payload = {"secret": config.WEBHOOK_SECRET, **sheet_data}
    resp = requests.post(config.APPS_SCRIPT_WEBHOOK_URL, json=payload, timeout=15)
    resp.raise_for_status()
    try:
        return resp.json()
    except Exception:
        return {"status": "ok"}


# ============================================================================
# 5. LOOP A: 15-MINUTE CHROME HISTORY & WORK SYNCED TABS AUTO-DNP WATCHER
# ============================================================================
async def run_history_dnp_sweep(context: ContextTypes.DEFAULT_TYPE, target_chat: int, force_recheck: bool = False) -> dict:
    """
    Discovers all SuperLeap leads you visited across:
      1. Open Chrome tabs
      2. Work Device Synced Tabs (`chrome://history/syncedTabs`)
      3. Local Chrome History (`History` SQLite DB & `chrome://history`)
    Visits each unchecked lead URL, checks if you made an `Outbound Not Connected` call
    without logging a disposition, and automatically stages/submits the Auto-DNP form!
    Also auto-registers any visited lead owned by another rep into the Target Acquirer queue.
    """
    stats = {"discovered": 0, "inspected": 0, "dnp_staged": 0, "targets_added": 0}

    async with browser_lock:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
            b_context = browser.contexts[0]

            # Use existing SuperLeap tab or open one
            sl_pages = [
                pg for pg in b_context.pages if config.SUPERLEAP_URL_MATCH in pg.url.lower()
            ]
            watcher_page = sl_pages[0] if sl_pages else await b_context.new_page()

            # 0. Check Live Telephony Dashboard -> Today -> CRM_OWNER_NAME -> Not Connected first!
            telephony_dnp_leads = []
            if config.CRM_OWNER_NAME and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME:
                try:
                    t_leads = await telephony_harvester.navigate_to_telephony_dashboard_and_open_calls(
                        watcher_page, agent_name=config.CRM_OWNER_NAME, column_type="not_connected"
                    )
                    now_iso = datetime.now().isoformat()
                    for tl in t_leads:
                        telephony_dnp_leads.append(
                            {
                                "lead_url": tl["lead_url"],
                                "title": tl.get("lead_name", "Lead"),
                                "visited_at": now_iso,
                                "source": "telephony_dashboard_today",
                            }
                        )
                except Exception as tel_err:
                    logger.debug(f"Telephony Dashboard Not-Connected check skipped: {tel_err}")

            # 1-3. Combine with Open Tabs + Work Device Synced Tabs + Chrome History SQLite DB
            history_leads = await chrome_history_watcher.discover_all_visited_superleap_leads(
                b_context, lookback_hours=12, max_leads=25
            )
            seen_u = set()
            visited_leads = []
            for item in telephony_dnp_leads + history_leads:
                u = item["lead_url"]
                if u not in seen_u:
                    seen_u.add(u)
                    visited_leads.append(item)

            stats["discovered"] = len(visited_leads)
            if not visited_leads:
                return stats

            for item in visited_leads:
                lead_url = item["lead_url"]
                visit_iso = item["visited_at"]

                if not force_recheck and state_db.was_history_visit_already_checked(lead_url, visit_iso):
                    continue

                info = await chrome_history_watcher.inspect_lead_page_for_pending_dnp_or_target(
                    watcher_page, lead_url
                )
                stats["inspected"] += 1

                # Record visit in SQLite (auto-adds to Target Watchlist if owned by another rep!)
                state_db.mark_history_visit_checked(
                    lead_url=lead_url,
                    visit_iso=visit_iso,
                    lead_name=info["lead_name"],
                    lead_phone=info["lead_phone"],
                    current_owner=info["current_owner"],
                )
                if info["current_owner"] and not state_db.is_me(info["current_owner"]):
                    stats["targets_added"] += 1

                if not info["needs_auto_dnp"]:
                    continue

                page_text = info["page_text"]
                next_dnp = compute_next_dnp(page_text)
                dnp_num = int(re.search(r"(\d)", next_dnp).group(1)) if re.search(r"(\d)", next_dnp) else 1

                # Smart DNP Lifecycle Rules:
                # - DNP 1 & 2: Follow-up Tomorrow (Call again)
                # - DNP 3 & 4: Follow-up Tomorrow, DO NOT CALL AGAIN -> Escalate to WhatsApp
                # - DNP 5    : Dead lead -> Set Follow-up to "No date" & let human decide
                dnp_followup = "No date" if dnp_num >= 5 else "Tomorrow"

                auto_dnp_payload = DispositionPayload(
                    call_disposition="Not Connected",
                    not_connected_sub_disposition=next_dnp,
                    not_connected_reason="Did Not Pick (DNP)",
                    follow_up_type=dnp_followup,
                    website_notes=f"Auto-logged: Outbound call not connected ({next_dnp}).",
                    personal_sheet_notes=f"Outbound Not Connected - {next_dnp} (via {item['source']})",
                    is_vc_booked=False,
                )

                result = await fill_superleap_form(watcher_page, auto_dnp_payload)
                stats["dnp_staged"] += 1

                context.application.bot_data["pending_sheet_payload"] = {
                    "lead_name": result["lead_name"],
                    "lead_phone": result["lead_phone"],
                    "lead_url": result["lead_url"],
                    "disposition": next_dnp,
                    "follow_up_date": dnp_followup,
                    "crm_notes": auto_dnp_payload.website_notes,
                    "personal_notes": auto_dnp_payload.personal_sheet_notes,
                    "is_vc_booked": False,
                    "vc_time": "",
                }

                digits = "".join(ch for ch in (result.get("lead_phone") or "") if ch.isdigit())[-10:]
                wa_url = f"https://wa.me/91{digits}" if len(digits) == 10 else None

                if dnp_num >= 5:
                    action_banner = "💀 **DEAD LEAD (`DNP 5`) — Human Decision Required**\n_Follow-up set to `No date`. Keep in DNP 5 or mark Not Reachable / Junk below:_"
                elif dnp_num >= 3:
                    action_banner = "📵 **`DNP 3+` REACHED — DO NOT CALL AGAIN!**\n_Unreachable too long — escalate via WhatsApp instead._"
                else:
                    action_banner = "📞 **Standard DNP — Scheduled for Callback Tomorrow**"

                buttons = [
                    [
                        InlineKeyboardButton(f"✅ Submit {next_dnp}", callback_data="SUBMIT_FORM"),
                        InlineKeyboardButton("📴 Switched Off", callback_data="REASON_SWITCHED_OFF"),
                    ],
                    [
                        InlineKeyboardButton("📞 Number Busy", callback_data="REASON_BUSY"),
                        InlineKeyboardButton("🚫 Rejected", callback_data="REASON_REJECTED"),
                    ],
                    [
                        InlineKeyboardButton("❌ Cancel", callback_data="CANCEL_FORM"),
                    ],
                ]
                if wa_url:
                    buttons.insert(0, [InlineKeyboardButton("💬 Message Lead on WhatsApp", url=wa_url)])

                keyboard = InlineKeyboardMarkup(buttons)

                with open(result["screenshot_path"], "rb") as photo:
                    await context.bot.send_photo(
                        chat_id=target_chat,
                        photo=photo,
                        caption=(
                            f"🔔 **History/Tab Watcher: Outbound Not Connected**\n"
                            f"{action_banner}\n\n"
                            f"• **Lead:** [{result['lead_name']}]({result['lead_url']})\n"
                            f"• **Source:** `{item['source']}`\n"
                            f"• **Phone:** `{result.get('lead_phone') or 'See CRM'}`\n"
                            f"• **Staged:** `Not Connected` → `{next_dnp}`\n"
                            f"• **Follow-up:** `{dnp_followup}`\n"
                            f"• **Mode:** `{RUNTIME_RUN_MODE}`"
                        ),
                        parse_mode="Markdown",
                        reply_markup=keyboard,
                    )

                # In STAGE_AND_SCREENSHOT mode, pause on the staged lead so the user can tap Confirm!
                if RUNTIME_RUN_MODE == "STAGE_AND_SCREENSHOT":
                    break

    return stats


async def dnp_watcher_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs every 15 minutes, scans Chrome History + Work Synced Tabs + Open Tabs for un-dispositioned calls."""
    if not config.DNP_WATCHER_ENABLED:
        return

    target_chat = LAST_ACTIVE_CHAT_ID or (
        config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
    )
    if not target_chat:
        return

    try:
        await run_history_dnp_sweep(context, target_chat, force_recheck=False)
    except Exception as e:
        logger.debug(f"15-min History DNP Watcher check skipped: {e}")


# ============================================================================
# 6. LOOP C: 60-MINUTE REACTIVATED LEAD SNIPER & OWNERSHIP WATCHDOG
# ============================================================================
async def reactivated_sniper_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs hourly (sharing `browser_lock`) to check the Reactivated filter for TAT & stolen leads."""
    if not config.SNIPER_ENABLED:
        return

    target_chat = LAST_ACTIVE_CHAT_ID or (
        config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
    )

    async with browser_lock:
        try:
            summary = await lead_sniper.run_reactivated_sniper_sweep(
                auto_claim=RUNTIME_SNIPER_AUTO_CLAIM
            )
            if target_chat and summary["notifications"]:
                for note in summary["notifications"]:
                    await context.bot.send_message(
                        chat_id=target_chat,
                        text=note,
                        parse_mode="Markdown",
                        disable_web_page_preview=True,
                    )
        except Exception as e:
            logger.debug(f"Hourly Reactivated Sniper sweep skipped: {e}")


# ============================================================================
# 7. LOOP B: VOICE / TEXT CONNECTED HANDLER (DPDP Auto-Purge + Screenshot)
# ============================================================================
def is_authorized(update: Update) -> bool:
    global LAST_ACTIVE_CHAT_ID
    user_id = update.effective_user.id if update.effective_user else 0
    if config.ALLOWED_USER_ID == 0:
        LAST_ACTIVE_CHAT_ID = user_id
        return True
    if user_id == config.ALLOWED_USER_ID:
        LAST_ACTIVE_CHAT_ID = user_id
        return True
    return False


async def handle_connected_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("⛔ Unauthorized User ID. Send `/id` to check your ID.")
        return

    status = await update.message.reply_text("⏳ Extracting standardized SuperLeap disposition...")
    ogg_path = None

    try:
        if update.message.voice or update.message.audio:
            voice_obj = update.message.voice or update.message.audio
            voice_file = await voice_obj.get_file()
            ogg_path = f"temp_call_note_{update.message.message_id}.ogg"
            await voice_file.download_to_drive(ogg_path)
            payload = await asyncio.to_thread(extract_disposition_from_input, ogg_path, None)
        else:
            payload = await asyncio.to_thread(
                extract_disposition_from_input, None, update.message.text
            )

        # DPDP Act Compliance: Immediately delete raw voice/text message from Telegram
        try:
            await update.message.delete()
        except Exception:
            pass

        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                sl_pages = [
                    pg
                    for ctx in browser.contexts
                    for pg in ctx.pages
                    if config.SUPERLEAP_URL_MATCH in pg.url.lower()
                ]
                if not sl_pages:
                    raise RuntimeError("No active SuperLeap tab found in Chrome (Port 9222).")
                result = await fill_superleap_form(sl_pages[0], payload)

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

        # Register lead as yours in local SQLite anti-theft DB
        state_db.record_my_active_lead(
            lead_name=result["lead_name"],
            lead_url=result["lead_url"],
            lead_phone=result.get("lead_phone", ""),
            disposition=active_sub or "",
        )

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
        context.user_data["pending_sheet_payload"] = sheet_payload
        context.application.bot_data["pending_sheet_payload"] = sheet_payload

        if RUNTIME_RUN_MODE == "FULL_AUTO":
            await asyncio.to_thread(push_to_sheets, sheet_payload)

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Confirm & Submit Form", callback_data="SUBMIT_FORM"),
                InlineKeyboardButton("❌ Cancel", callback_data="CANCEL_FORM"),
            ]
        ])

        await status.delete()
        with open(result["screenshot_path"], "rb") as photo:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=photo,
                caption=(
                    f"🎯 **Staged Disposition (`{RUNTIME_RUN_MODE}`)**\n"
                    f"• **Lead:** {result['lead_name']}\n"
                    f"• **Disposition:** `{payload.call_disposition}` → `{active_sub}`\n"
                    f"• **Follow-up:** `{follow_up_label}`\n"
                    f"• **CRM Note:** _{payload.website_notes}_\n"
                    f"• **Master Sheet VC:** `{'YES' if payload.is_vc_booked else 'NO'}`"
                ),
                parse_mode="Markdown",
                reply_markup=None if RUNTIME_RUN_MODE == "FULL_AUTO" else keyboard,
            )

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
# 8. 1-TAP TELEGRAM CONFIRMATION & DNP REASON OVERRIDE HANDLER
# ============================================================================
REASON_OVERRIDE_MAP: dict[str, NotConnectedReason] = {
    "REASON_SWITCHED_OFF": "Switched Off / No Network",
    "REASON_BUSY": "Number Busy",
    "REASON_REJECTED": "Call Rejected / Disconnected By User",
}


async def handle_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data or ""

    if action.startswith("QUICK_DISP:"):
        chosen_sub = action.split("QUICK_DISP:", 1)[1]
        no_date_subs = {"Not Interested", "Junk", "Invalid", "DND", "Not Eligible", "Did Not Apply"}
        f_type = "No date" if chosen_sub in no_date_subs else "Tomorrow"
        is_vc = chosen_sub in ("Qualified", "Agreed to Enroll")
        quick_payload = DispositionPayload(
            call_disposition="Connected",
            connected_sub_disposition=chosen_sub,  # type: ignore
            follow_up_type=f_type,  # type: ignore
            website_notes=f"Call connected - {chosen_sub}",
            personal_sheet_notes=f"Quick disposition via Telegram: {chosen_sub}",
            is_vc_booked=is_vc,
            vc_time="Tomorrow" if is_vc else None,
        )
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                sl_pages = [
                    pg for ctx in browser.contexts for pg in ctx.pages
                    if config.SUPERLEAP_URL_MATCH in pg.url.lower()
                ]
                if not sl_pages:
                    await query.message.reply_text("❌ No active SuperLeap tab found in Chrome.")
                    return
                res = await fill_superleap_form(sl_pages[0], quick_payload)

        sheet_payload = {
            "lead_name": res["lead_name"],
            "lead_phone": res.get("lead_phone", ""),
            "lead_url": res["lead_url"],
            "disposition": chosen_sub,
            "follow_up_date": f_type,
            "crm_notes": quick_payload.website_notes,
            "personal_notes": quick_payload.personal_sheet_notes,
            "is_vc_booked": is_vc,
            "vc_time": "Tomorrow" if is_vc else "",
        }
        context.user_data["pending_sheet_payload"] = sheet_payload
        context.application.bot_data["pending_sheet_payload"] = sheet_payload

        confirm_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Confirm & Submit Form", callback_data="SUBMIT_FORM"),
                InlineKeyboardButton("❌ Cancel", callback_data="CANCEL_FORM"),
            ]
        ])
        with open(res["screenshot_path"], "rb") as photo:
            await context.bot.send_photo(
                chat_id=update.effective_chat.id,
                photo=photo,
                caption=(
                    f"🎯 **Staged Quick Disposition (`{RUNTIME_RUN_MODE}`)**\n"
                    f"• **Lead:** {res['lead_name']}\n"
                    f"• **Disposition:** `Connected` → `{chosen_sub}`\n"
                    f"• **Follow-up:** `{f_type}`"
                ),
                parse_mode="Markdown",
                reply_markup=None if RUNTIME_RUN_MODE == "FULL_AUTO" else confirm_kb,
            )
        return

    if action == "CANCEL_FORM":
        await query.edit_message_caption(
            caption=(query.message.caption or "") + "\n\n🚫 **CANCELLED (Not Submitted)**",
            parse_mode="Markdown",
        )
        return

    if action in ("SUBMIT_FORM", "REASON_SWITCHED_OFF", "REASON_BUSY", "REASON_REJECTED"):
        override_reason = REASON_OVERRIDE_MAP.get(action)
        async with browser_lock:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                sl_pages = [
                    pg
                    for ctx in browser.contexts
                    for pg in ctx.pages
                    if config.SUPERLEAP_URL_MATCH in pg.url.lower()
                ]
                if not sl_pages:
                    await query.edit_message_caption(
                        caption=(query.message.caption or "") + "\n\n❌ **No SuperLeap tab open**",
                        parse_mode="Markdown",
                    )
                    return

                page = sl_pages[0]
                await page.bring_to_front()

                # If user tapped one of the 1-tap DNP Reason override buttons, update dropdown first
                if override_reason:
                    reason_dropdown = page.locator("text=Reason For Call Not Connected").locator("..")
                    await reason_dropdown.click()
                    await page.get_by_text(override_reason, exact=True).last.click()

                if RUNTIME_RUN_MODE != "NETWORK_BLOCKED":
                    await page.get_by_role(
                        "button", name=config.SUPERLEAP_SELECTORS["submit_button_name"]
                    ).click()

        sheet_data = (
            context.user_data.get("pending_sheet_payload")
            or context.application.bot_data.get("pending_sheet_payload")
        )
        if sheet_data:
            if override_reason:
                sheet_data["personal_notes"] = f"{sheet_data.get('personal_notes', '')} ({override_reason})".strip()
            await asyncio.to_thread(push_to_sheets, sheet_data)

        suffix = (
            f"\n\n✅ **SUBMITTED ({override_reason})**"
            if override_reason
            else "\n\n✅ **SUBMITTED TO SUPERLEAP & SHEETS**"
        )
        await query.edit_message_caption(
            caption=(query.message.caption or "") + suffix,
            parse_mode="Markdown",
        )


# ============================================================================
# 9. UTILITY COMMANDS (/start, /id, /mode, /status, /scan, /sniper, /myleads)
# ============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg = (
        f"🚀 **LeapFar SuperLeap Daemon (`{RUNTIME_RUN_MODE}`)**\n\n"
        f"• **Your Telegram ID:** `{user_id}`\n"
        f"• **AI Provider:** `{config.AI_PROVIDER.upper()}`\n"
        f"• **CRM Owner Identity:** `{config.CRM_OWNER_NAME or 'Not set'}`\n"
        f"• **15-Min Auto-DNP Watcher:** `{'ON' if config.DNP_WATCHER_ENABLED else 'OFF'}`\n"
        f"• **60-Min Reactivated Sniper:** `{'AUTO-CLAIM' if RUNTIME_SNIPER_AUTO_CLAIM else 'WATCH-ONLY'}`\n\n"
        f"**Commands:**\n"
        f"• `/disp` — 1-Tap Disposition Picker buttons (Zero AI needed!)\n"
        f"• `/harvest` — Crawl `Telephony Dashboard > Today > Call Connected` & harvest Lead 360 + Call Audio + Your Comments into `training_vault/`\n"
        f"• `/checkcalls` — Scan Chrome History + Work Synced Tabs for un-dispositioned calls\n"
        f"• `/target <url>` — Add a lead URL to the Target Watchlist for out-of-TAT capture\n"
        f"• `/mode` — Cycle `NETWORK_BLOCKED` ➔ `STAGE_AND_SCREENSHOT` ➔ `FULL_AUTO`\n"
        f"• `/scan` — Run immediate Reactivated + Targeted Leads TAT sweep\n"
        f"• `/sniper` — Toggle Reactivated Lead Auto-Claim ON/OFF\n"
        f"• `/myleads` — View SQLite anti-theft watchdog & clean follow-up list\n"
        f"• `/status` — Check Chrome port 9222 & active SuperLeap tab\n"
        f"• `/id` — Show your Telegram numeric ID for `.env`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_disp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Presents 1-tap buttons on Telegram to stage the exact disposition without typing or AI."""
    if not is_authorized(update):
        return
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📅 Follow-up 1 (Tmrw)", callback_data="QUICK_DISP:Follow-up 1"),
            InlineKeyboardButton("📅 Follow-up 2 (Tmrw)", callback_data="QUICK_DISP:Follow-up 2"),
        ],
        [
            InlineKeyboardButton("⭐ Qualified (VC)", callback_data="QUICK_DISP:Qualified"),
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
            InlineKeyboardButton("🚫 Not Interested", callback_data="QUICK_DISP:Not Interested"),
            InlineKeyboardButton("❌ Invalid", callback_data="QUICK_DISP:Invalid"),
            InlineKeyboardButton("🔇 DND", callback_data="QUICK_DISP:DND"),
        ],
    ])
    await update.message.reply_text(
        "⚡ **1-Tap Disposition Picker**\nTap to stage on the currently open SuperLeap lead (or type `<Disposition> | <Notes>` directly):",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


async def cmd_harvest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Crawls `Dashboards > Telephony Dashboard > Today > CRM_OWNER_NAME > Call Connected`,
    clicks each lead link, and harvests Lead 360 + Background + Your Human Comments + Call Audio
    into the gitignored `training_vault/` directory.
    """
    if not is_authorized(update):
        return
    msg = await update.message.reply_text(
        f"🧠 Opening `Dashboards > Telephony Dashboard > Today > {config.CRM_OWNER_NAME} > Call Connected` to harvest Lead 360, Comments & Call Audio..."
    )
    async with browser_lock:
        try:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(config.CDP_URL)
                b_context = browser.contexts[0]
                sl_pages = [
                    pg for pg in b_context.pages if config.SUPERLEAP_URL_MATCH in pg.url.lower()
                ]
                if not sl_pages:
                    await msg.edit_text("❌ No open SuperLeap tab found in Chrome.")
                    return

                page = sl_pages[0]
                leads = await telephony_harvester.navigate_to_telephony_dashboard_and_open_calls(
                    page, agent_name=config.CRM_OWNER_NAME, column_type="connected"
                )
                if not leads:
                    # Fallback: also harvest any connected leads visited in Chrome History today!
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
    msg = await update.message.reply_text(
        "🔍 Scanning Open Tabs + Work Device Synced Tabs (`chrome://history/syncedTabs`) + Chrome History..."
    )
    try:
        stats = await run_history_dnp_sweep(
            context, update.effective_chat.id, force_recheck=True
        )
        await msg.edit_text(
            f"✅ **Chrome History & Synced Tabs Sweep Complete**\n"
            f"• **Visited Leads Discovered:** `{stats['discovered']}`\n"
            f"• **Pages Inspected:** `{stats['inspected']}`\n"
            f"• **Auto-DNP Forms Staged/Logged:** `{stats['dnp_staged']}`\n"
            f"• **Other-Rep Leads Added to Target Acquirer:** `{stats['targets_added']}`",
            parse_mode="Markdown",
        )
    except Exception as e:
        await msg.edit_text(f"❌ History check failed: `{e}`", parse_mode="Markdown")


async def cmd_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "🎯 **Usage:** `/target https://app.superleap.com/leads/...`\n"
            "Adds a specific lead URL to your 15-minute Target Acquirer watchlist so the bot writes `TC` and claims ownership the moment its TAT expires!",
            parse_mode="Markdown",
        )
        return
    target_url = args[0].strip()
    state_db.add_targeted_lead(target_url, notes="Added via /target command")
    await update.message.reply_text(
        f"🎯 **Added to Target Acquirer Watchlist!**\n"
        f"• **URL:** {target_url}\n"
        f"• The 15-minute Lead Acquirer will check its TAT (`DNP >= 24h`, `Follow-up >= 7d`) and automatically write `{config.CAPTURE_COMMENT_TEXT}` + switch Owner to `{config.CRM_OWNER_NAME}` once eligible.",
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
        "STAGE_AND_SCREENSHOT": "📸 **STAGE_AND_SCREENSHOT** (Fills UI, highlights Submit Form, sends screenshot for 1-tap approval)",
        "FULL_AUTO": "🔥 **FULL_AUTO** (Automatically clicks Submit Form & logs to Sheets)",
    }
    await update.message.reply_text(
        f"Switched `RUN_MODE` to:\n{descriptions[RUNTIME_RUN_MODE]}", parse_mode="Markdown"
    )


async def cmd_sniper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global RUNTIME_SNIPER_AUTO_CLAIM
    if not is_authorized(update):
        return
    RUNTIME_SNIPER_AUTO_CLAIM = not RUNTIME_SNIPER_AUTO_CLAIM
    state = (
        f"🔥 **AUTO-CLAIM ON** (Switches out-of-TAT reactivated leads to `{config.CRM_OWNER_NAME}`)"
        if RUNTIME_SNIPER_AUTO_CLAIM
        else "👀 **WATCH-ONLY ON** (Alerts you on out-of-TAT & stolen leads without changing owner)"
    )
    await update.message.reply_text(state, parse_mode="Markdown")


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    msg = await update.message.reply_text(
        f"🕵️ Scanning SuperLeap `{config.REACTIVATED_FILTER_NAME}` filter & checking TAT rules..."
    )
    async with browser_lock:
        try:
            summary = await lead_sniper.run_reactivated_sniper_sweep(
                auto_claim=RUNTIME_SNIPER_AUTO_CLAIM
            )
            header = (
                f"✅ **Reactivated Leads TAT Sweep Complete**\n"
                f"• **Total Visible in Filter:** `{summary['scanned_count']}`\n"
                f"• **Auto-Captured by You:** `{len(summary['captured_leads'])}`\n"
                f"• **Out-of-TAT (Ready to Claim):** `{len(summary['eligible_to_claim'])}`\n"
                f"• **Stolen From You Alerts:** `{len(summary['stolen_alerts'])}`\n"
                f"• **Your Own Reactivated Leads:** `{len(summary['my_reactivated_leads'])}`\n"
                f"• **Protected Pipeline (Untouched):** `{summary['skipped_protected']}`\n"
                f"• **Still Within TAT (Skipped):** `{summary['skipped_within_tat']}`"
            )
            await msg.edit_text(header, parse_mode="Markdown")
            for note in summary["notifications"][:10]:
                await update.message.reply_text(
                    note, parse_mode="Markdown", disable_web_page_preview=True
                )
        except Exception as e:
            await msg.edit_text(f"❌ Sweep failed: `{e}`", parse_mode="Markdown")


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
        digits = "".join(ch for ch in (ld.get("lead_phone") or "") if ch.isdigit())[-10:]
        wa_link = f" | [💬 WA](https://wa.me/91{digits})" if len(digits) == 10 else ""
        phone_str = f"`{ld.get('lead_phone')}`" if ld.get("lead_phone") else ""
        lead_lines.append(
            f"• [{ld['lead_name']}]({ld.get('lead_url') or '#'}) — `{ld.get('disposition_tag')}` {phone_str}{wa_link}"
        )
    leads_block = "\n".join(lead_lines) if lead_lines else "_No leads recorded yet._"

    await update.message.reply_text(
        f"📊 **Lead Watchdog & Clean Follow-Up List**\n"
        f"• **Total Tracked:** `{stats['total_tracked']}`\n"
        f"• **Your Protected Leads:** `{stats['my_leads']}`\n"
        f"• **Captured By You:** `{stats['captured_count']}`\n"
        f"• **Stolen From You:** `{stats['stolen_count']}`\n\n"
        f"**Your Recent Leads (Call / 1-Tap WA):**\n{leads_block}\n\n"
        f"**Recent Ownership Events:**\n{events_block}",
        parse_mode="Markdown",
        disable_web_page_preview=True,
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    status_msg = await update.message.reply_text("🔍 Checking Chrome CDP connection...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
            sl_pages = [
                pg
                for ctx in browser.contexts
                for pg in ctx.pages
                if config.SUPERLEAP_URL_MATCH in pg.url.lower()
            ]
            if sl_pages:
                pg = sl_pages[0]
                await status_msg.edit_text(
                    f"✅ **Chrome Connected (`{config.CDP_URL}`)**\n"
                    f"• **Active Tab:** {pg.url}\n"
                    f"• **RUN_MODE:** `{RUNTIME_RUN_MODE}`\n"
                    f"• **Hourly Sniper:** `{'AUTO-CLAIM' if RUNTIME_SNIPER_AUTO_CLAIM else 'WATCH-ONLY'}`",
                    parse_mode="Markdown",
                )
            else:
                await status_msg.edit_text(
                    "⚠️ **Chrome Connected**, but no SuperLeap tab is open.",
                    parse_mode="Markdown",
                )
    except Exception as e:
        await status_msg.edit_text(
            f"❌ **Chrome Not Connected on `{config.CDP_URL}`**\nRun `launch_chrome.bat` first!\n`{e}`",
            parse_mode="Markdown",
        )


def main():
    state_db.init_db()

    if not config.TELEGRAM_BOT_TOKEN or "YOUR_TELEGRAM" in config.TELEGRAM_BOT_TOKEN:
        print("=" * 72)
        print("⚠️  TELEGRAM_BOT_TOKEN is not set in `.env` yet!")
        print("1. Open `.env` in this folder.")
        print("2. Paste your Telegram Bot Token (from @BotFather) and Gemini API Key.")
        print("3. Run `start_bot.bat` again.")
        print("=" * 72)
        return

    app = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).build()

    # Schedule Loop A: 15-minute Outbound Not Connected auto-DNP watcher
    if app.job_queue and config.DNP_WATCHER_ENABLED:
        app.job_queue.run_repeating(
            dnp_watcher_job, interval=config.POLL_INTERVAL_SECONDS, first=30
        )

    # Schedule Loop C: 60-minute Reactivated Lead TAT Sniper & Ownership Watchdog
    if app.job_queue and config.SNIPER_ENABLED:
        app.job_queue.run_repeating(
            reactivated_sniper_job,
            interval=max(60, config.SNIPER_INTERVAL_MINUTES * 60),
            first=90,
        )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("disp", cmd_disp))
    app.add_handler(CommandHandler("harvest", cmd_harvest))
    app.add_handler(CommandHandler("checkcalls", cmd_checkcalls))
    app.add_handler(CommandHandler("history", cmd_checkcalls))
    app.add_handler(CommandHandler("target", cmd_target))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CommandHandler("dryrun", cmd_mode))
    app.add_handler(CommandHandler("sniper", cmd_sniper))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("myleads", cmd_myleads))
    app.add_handler(CommandHandler("status", cmd_status))

    # Loop B: Voice Notes and Text Notes for Connected/Post-Call Updates
    app.add_handler(
        MessageHandler(
            filters.VOICE | filters.AUDIO | (filters.TEXT & ~filters.COMMAND),
            handle_connected_note,
        )
    )
    app.add_handler(CallbackQueryHandler(handle_button_click))

    logger.info("============================================================")
    logger.info(f"🚀 SuperLeap Daemon running in [{RUNTIME_RUN_MODE}] mode...")
    logger.info(f"   • Chrome CDP URL       : {config.CDP_URL}")
    logger.info(f"   • 15-Min DNP Watcher   : {config.DNP_WATCHER_ENABLED} ({config.POLL_INTERVAL_SECONDS}s)")
    logger.info(f"   • 60-Min Lead Sniper   : {config.SNIPER_ENABLED} (Auto-Claim={RUNTIME_SNIPER_AUTO_CLAIM})")
    logger.info("============================================================")
    app.run_polling()


if __name__ == "__main__":
    main()
