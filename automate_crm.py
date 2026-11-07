r"""
LeapFar — Voice & Text to SuperLeap CRM + 24/7 Lead Sniper Daemon (`automate_crm.py`)
-------------------------------------------------------------------------------------
Run via:
    .\.venv\Scripts\python automate_crm.py
or double-click `start_bot.bat`.
"""

import os
import json
import random
import asyncio
import logging
from datetime import datetime
from typing import Optional
import requests
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from playwright.async_api import async_playwright
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

import config
import state_db
import lead_sniper

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("LeapFar")

# Runtime toggleable switches (initialized from .env / config.py)
RUNTIME_DRY_RUN = config.DRY_RUN
RUNTIME_SNIPER_AUTO_CLAIM = config.SNIPER_AUTO_CLAIM
LAST_ACTIVE_CHAT_ID: Optional[int] = config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None


# ============================================================================
# 1. STRUCTURED OUTPUT SCHEMA FOR GEMINI
# ============================================================================
class CallOutcome(BaseModel):
    disposition: config.DispositionType = Field(
        description="Exact disposition string matching the SuperLeap dropdown"
    )
    crm_notes: str = Field(
        description="Concise, professional summary to paste into SuperLeap CRM notes"
    )
    personal_notes: str = Field(
        description=(
            "Detailed raw context for personal tracking sheet "
            "(current role/college, CTC/budget, objections, course pitched, pain points)"
        )
    )
    follow_up_date: Optional[str] = Field(
        None, description="Follow-up date in YYYY-MM-DD format if mentioned, else null"
    )
    follow_up_time: Optional[str] = Field(
        None, description="Follow-up time in HH:MM (24-hour) format if mentioned, else null"
    )
    is_vc_booked: bool = Field(
        description="True ONLY if the lead agreed to, scheduled, or completed a Video Consultation (VC)"
    )
    vc_typing: Optional[str] = Field(
        None,
        description=(
            "Formatted VC typing summary for the official Team Master Sheet "
            "if is_vc_booked is True, else null"
        ),
    )
    lead_name_override: Optional[str] = Field(
        None,
        description="Lead name if explicitly spoken/typed by the user, else null",
    )


# ============================================================================
# 2. GEMINI 2.5 FLASH EXTRACTION (VOICE OR TEXT)
# ============================================================================
def get_gemini_client() -> genai.Client:
    if not config.GEMINI_API_KEY or "YOUR_GEMINI" in config.GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is not set in `.env`.")
    return genai.Client(api_key=config.GEMINI_API_KEY)


def build_system_prompt() -> str:
    now_str = datetime.now().strftime("%A, %Y-%m-%d %H:%M")
    return f"""
Current Date & Time: {now_str}.
You are an executive sales automation assistant for a sales associate.
Analyze the associate's post-call update (voice recording or text message) and extract the exact fields required by `CallOutcome`.

Rules:
1. `disposition` MUST be one of the allowed enum values. Map shorthand like "RNR" -> "RNR (Ring No Response)", "callback" -> "Follow Up / Callback", "VC done/booked" -> "VC Scheduled".
2. `crm_notes` should be clean, professional, and concise (suitable for official SuperLeap CRM notes).
3. `personal_notes` should preserve every useful personal detail for follow-up leverage (background, salary, objections, financial constraints, why they want to upskill, etc.).
4. Resolve relative dates/times ("tomorrow at 5pm", "next Tuesday morning") relative to {now_str}.
5. Set `is_vc_booked` to True ONLY if a VC (Video Consultation / Demo / Counselling session) was scheduled or pitched/completed on VC. If True, format `vc_typing` cleanly for the Team Master Sheet.
""".strip()


def parse_voice_note(audio_path: str) -> CallOutcome:
    client = get_gemini_client()
    uploaded_file = client.files.upload(file=audio_path)
    try:
        response = client.models.generate_content(
            model=config.GEMINI_MODEL,
            contents=[uploaded_file, build_system_prompt()],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CallOutcome,
                temperature=0.1,
            ),
        )
        return CallOutcome.model_validate_json(response.text)
    finally:
        try:
            client.files.delete(name=uploaded_file.name)
        except Exception:
            pass


def parse_text_note(text_input: str) -> CallOutcome:
    # Privacy safeguard: scrub any 10-digit phone numbers or email addresses before sending to LLM
    import re
    sanitized_text = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", "[EMAIL_REDACTED]", text_input)
    sanitized_text = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", sanitized_text)

    client = get_gemini_client()
    response = client.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=[f"{build_system_prompt()}\n\nAssociate Update:\n{sanitized_text}"],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=CallOutcome,
            temperature=0.1,
        ),
    )
    return CallOutcome.model_validate_json(response.text)


# ============================================================================
# 3. PLAYWRIGHT CDP AUTOMATION (SUPERLEAP)
# ============================================================================
async def inspect_active_superleap_tab() -> dict:
    """Quick health-check helper for `/status` command."""
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(config.CDP_URL)
        for ctx in browser.contexts:
            for page in ctx.pages:
                if config.SUPERLEAP_URL_MATCH in page.url.lower():
                    lead_name = "Unknown"
                    try:
                        loc = page.locator(config.SUPERLEAP_SELECTORS["lead_name_header"]).first
                        if await loc.count() > 0:
                            lead_name = (await loc.inner_text(timeout=1500)).strip()
                    except Exception:
                        pass
                    return {
                        "connected": True,
                        "superleap_open": True,
                        "lead_name": lead_name,
                        "lead_url": page.url,
                    }
        return {"connected": True, "superleap_open": False}


async def update_superleap_and_scrape_lead(outcome: CallOutcome, dry_run: bool = True) -> dict:
    """
    Attaches to the running Chrome instance on port 9222, locates the active SuperLeap tab,
    scrapes the Lead Name/Phone/URL, and fills (or submits) the Disposition form.
    """
    sel = config.SUPERLEAP_SELECTORS

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to Chrome at {config.CDP_URL}. "
                f"Did you launch Chrome via `launch_chrome.bat`? ({e})"
            )

        superleap_page = None
        for ctx in browser.contexts:
            for page in ctx.pages:
                if config.SUPERLEAP_URL_MATCH in page.url.lower():
                    superleap_page = page
                    break
            if superleap_page:
                break

        if not superleap_page:
            raise RuntimeError(
                f"No open tab matching '{config.SUPERLEAP_URL_MATCH}' found in Chrome."
            )

        await superleap_page.bring_to_front()
        lead_url = superleap_page.url

        # 1. Scrape Lead Name from DOM (fallback to voice-extracted name)
        lead_name = outcome.lead_name_override or "Unknown Lead"
        try:
            name_loc = superleap_page.locator(sel["lead_name_header"]).first
            if await name_loc.count() > 0:
                scraped_name = (await name_loc.inner_text(timeout=2000)).strip()
                if scraped_name:
                    lead_name = scraped_name
        except Exception as e:
            logger.warning(f"Could not scrape lead name from DOM, using fallback '{lead_name}': {e}")

        # 2. Scrape Lead Phone if visible on screen
        lead_phone = ""
        try:
            phone_loc = superleap_page.locator(sel["lead_phone"]).first
            if await phone_loc.count() > 0:
                lead_phone = (await phone_loc.inner_text(timeout=1500)).strip()
        except Exception:
            pass

        # --------------------------------------------------------------------
        # MODE A: INTERNAL FETCH REPLAY (Zero-UI API Submission)
        # --------------------------------------------------------------------
        if config.AUTOMATION_MODE == "fetch":
            f_cfg = config.SUPERLEAP_FETCH_CONFIG
            f_map = f_cfg["field_mapping"]
            follow_up_iso = (
                f"{outcome.follow_up_date} {outcome.follow_up_time or '10:00'}".strip()
                if outcome.follow_up_date
                else None
            )
            body_payload = {
                f_map["disposition"]: outcome.disposition,
                f_map["notes"]: outcome.crm_notes,
                f_map["follow_up_date"]: follow_up_iso,
            }

            if not dry_run:
                await superleap_page.evaluate(
                    """async ({ url, method, payload }) => {
                        const res = await fetch(url, {
                            method: method,
                            headers: { "Content-Type": "application/json" },
                            credentials: "include",
                            body: JSON.stringify(payload)
                        });
                        if (!res.ok) {
                            throw new Error(`SuperLeap API HTTP ${res.status}: ${await res.text()}`);
                        }
                    }""",
                    {
                        "url": f_cfg["url_template"],
                        "method": f_cfg["method"],
                        "payload": body_payload,
                    },
                )
                await superleap_page.reload()

            return {
                "lead_name": lead_name,
                "lead_phone": lead_phone,
                "lead_url": lead_url,
                "mode": "fetch",
                "saved": not dry_run,
            }

        # --------------------------------------------------------------------
        # MODE B: DOM FORM FILLING (Playwright Selectors)
        # --------------------------------------------------------------------
        # Step 1: Select Disposition Dropdown
        try:
            disp_trigger = superleap_page.get_by_label(sel["disposition_label"])
            if await disp_trigger.count() > 0:
                await disp_trigger.first.click(timeout=3000)
            else:
                await superleap_page.locator(sel["disposition_fallback_selector"]).first.click(timeout=3000)

            option_loc = superleap_page.get_by_role("option", name=outcome.disposition, exact=False)
            if await option_loc.count() > 0:
                await option_loc.first.click(timeout=3000)
            else:
                await superleap_page.get_by_text(outcome.disposition, exact=False).first.click(timeout=3000)
        except Exception as e:
            logger.warning(f"Disposition selector needs adjustment in config.py: {e}")

        # Step 2: Fill Call Notes
        try:
            notes_loc = superleap_page.get_by_placeholder(sel["notes_placeholder"])
            if await notes_loc.count() > 0:
                await notes_loc.first.fill(outcome.crm_notes, timeout=3000)
            else:
                await superleap_page.locator(sel["notes_fallback_selector"]).first.fill(
                    outcome.crm_notes, timeout=3000
                )
        except Exception as e:
            logger.warning(f"Notes selector needs adjustment in config.py: {e}")

        # Step 3: Fill Follow-Up Date / Time if applicable
        if outcome.follow_up_date:
            try:
                date_loc = superleap_page.locator(sel["followup_date_selector"])
                if await date_loc.count() > 0:
                    await date_loc.first.fill(outcome.follow_up_date, timeout=2000)
            except Exception as e:
                logger.warning(f"Follow-up date selector warning: {e}")

        if outcome.follow_up_time:
            try:
                time_loc = superleap_page.locator(sel["followup_time_selector"])
                if await time_loc.count() > 0:
                    await time_loc.first.fill(outcome.follow_up_time, timeout=2000)
            except Exception as e:
                logger.warning(f"Follow-up time selector warning: {e}")

        # Step 4: Submit Form (Unless DRY_RUN is True!)
        saved = False
        if not dry_run:
            save_btn = superleap_page.get_by_role("button", name=sel["save_button_text"])
            if await save_btn.count() > 0:
                await save_btn.first.click(timeout=3000)
            else:
                await superleap_page.locator(sel["save_button_fallback_selector"]).first.click(
                    timeout=3000
                )
            saved = True

        return {
            "lead_name": lead_name,
            "lead_phone": lead_phone,
            "lead_url": lead_url,
            "mode": "dom",
            "saved": saved,
        }


# ============================================================================
# 4. GOOGLE SHEETS WEBHOOK PUSH
# ============================================================================
def push_to_sheets(lead_meta: dict, outcome: CallOutcome) -> dict:
    if not config.APPS_SCRIPT_WEBHOOK_URL or "YOUR_APPS_SCRIPT" in config.APPS_SCRIPT_WEBHOOK_URL:
        logger.warning("APPS_SCRIPT_WEBHOOK_URL not configured yet — skipping Google Sheets push.")
        return {"skipped": True}

    follow_up_combined = f"{outcome.follow_up_date or ''} {outcome.follow_up_time or ''}".strip()
    payload = {
        "secret": config.WEBHOOK_SECRET,
        "lead_name": lead_meta.get("lead_name", outcome.lead_name_override or "Unknown Lead"),
        "lead_phone": lead_meta.get("lead_phone", ""),
        "lead_url": lead_meta.get("lead_url", ""),
        "disposition": outcome.disposition,
        "follow_up_date": follow_up_combined,
        "crm_notes": outcome.crm_notes,
        "personal_notes": outcome.personal_notes,
        "is_vc_booked": outcome.is_vc_booked,
        "vc_typing": outcome.vc_typing or outcome.crm_notes,
    }

    resp = requests.post(config.APPS_SCRIPT_WEBHOOK_URL, json=payload, timeout=15)
    resp.raise_for_status()
    try:
        return resp.json()
    except Exception:
        return {"status": "ok", "raw": resp.text[:200]}


# ============================================================================
# 5. 24/7 HOURLY SNIPER BACKGROUND TASK (WITH HUMAN JITTER)
# ============================================================================
async def hourly_sniper_loop(app: Application):
    """
    Runs 24/7 in the background.
    Every `SNIPER_INTERVAL_MINUTES` (+/- 15% random human jitter so SuperLeap never detects
    a fixed cron signature), it scans the Reactivated filter, checks TAT rules, claims
    out-of-TAT leads (if `RUNTIME_SNIPER_AUTO_CLAIM=True`), and alerts you if anyone captures
    your leads or you capture theirs!
    """
    await asyncio.sleep(5)
    logger.info(
        f"🕵️ 24/7 Reactivated Lead Sniper loop started (Base interval: {config.SNIPER_INTERVAL_MINUTES}m, "
        f"Auto-Claim: {RUNTIME_SNIPER_AUTO_CLAIM}, Owner: '{config.CRM_OWNER_NAME}')"
    )

    while True:
        # Calculate next sleep with +/- 15% human jitter
        base_sec = max(60, config.SNIPER_INTERVAL_MINUTES * 60)
        jitter_sec = random.uniform(-0.15 * base_sec, 0.15 * base_sec)
        wait_seconds = int(base_sec + jitter_sec)

        try:
            summary = await lead_sniper.run_reactivated_sniper_sweep(
                auto_claim=RUNTIME_SNIPER_AUTO_CLAIM
            )
            logger.info(
                f"Hourly sweep finished: scanned={summary['scanned_count']}, "
                f"captured={len(summary['captured_leads'])}, "
                f"stolen={len(summary['stolen_alerts'])}, "
                f"eligible={len(summary['eligible_to_claim'])}"
            )

            target_chat = LAST_ACTIVE_CHAT_ID or (
                config.ALLOWED_USER_ID if config.ALLOWED_USER_ID != 0 else None
            )
            if target_chat and summary["notifications"]:
                for note in summary["notifications"]:
                    try:
                        await app.bot.send_message(
                            chat_id=target_chat,
                            text=note,
                            parse_mode="Markdown",
                            disable_web_page_preview=True,
                        )
                    except Exception as send_err:
                        logger.warning(f"Failed to send sniper Telegram alert: {send_err}")

        except Exception as e:
            logger.warning(f"Hourly sniper sweep skipped/warning: {e}")

        logger.info(f"Next Reactivated Lead sweep in {wait_seconds / 60:.1f} minutes (jittered)...")
        await asyncio.sleep(wait_seconds)


async def post_init_hook(app: Application):
    state_db.init_db()
    if config.SNIPER_ENABLED:
        asyncio.create_task(hourly_sniper_loop(app))


# ============================================================================
# 6. TELEGRAM BOT HANDLERS
# ============================================================================
def is_authorized(update: Update) -> bool:
    global LAST_ACTIVE_CHAT_ID
    user_id = update.effective_user.id if update.effective_user else 0
    if config.ALLOWED_USER_ID == 0:
        LAST_ACTIVE_CHAT_ID = user_id
        logger.info(
            f"Incoming message from Telegram User ID: {user_id} (ALLOWED_USER_ID=0 allows all for initial setup)"
        )
        return True
    if user_id == config.ALLOWED_USER_ID:
        LAST_ACTIVE_CHAT_ID = user_id
        return True
    return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global LAST_ACTIVE_CHAT_ID
    user_id = update.effective_user.id
    LAST_ACTIVE_CHAT_ID = user_id
    dry_status = "ON (Fills form, pauses before Save)" if RUNTIME_DRY_RUN else "OFF (Auto-submits form)"
    sniper_status = (
        f"🔥 AUTO-CLAIM (Changes owner to `{config.CRM_OWNER_NAME}`)"
        if RUNTIME_SNIPER_AUTO_CLAIM
        else "👀 WATCH-ONLY (Alerts you on out-of-TAT & stolen leads)"
    )
    msg = (
        f"🚀 **LeapFar 24/7 Sales & Lead Sniper Bot**\n\n"
        f"• **Your Telegram User ID:** `{user_id}`\n"
        f"• **CRM Owner Identity:** `{config.CRM_OWNER_NAME or 'Not set'}`\n"
        f"• **Form Mode:** `{config.AUTOMATION_MODE.upper()}` (`DRY_RUN`: {dry_status})\n"
        f"• **Hourly Sniper:** {sniper_status}\n\n"
        f"**How to use:**\n"
        f"🎙️ Send a **Voice Note** or **Text Message** after any call to auto-fill SuperLeap & update your Personal + Master Sheets.\n\n"
        f"**Commands:**\n"
        f"• `/scan` — Run an immediate Reactivated Leads TAT sweep now\n"
        f"• `/sniper` — Toggle Auto-Claim vs Watch-Only mode\n"
        f"• `/myleads` — View tracked leads, captured count & stolen alerts\n"
        f"• `/status` — Check Chrome connection & active SuperLeap tab\n"
        f"• `/dryrun` — Toggle form-fill Dry-Run safety switch\n"
        f"• `/id` — Show your Telegram numeric ID for `.env`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(
        f"🔑 Your Telegram numeric User ID is:\n`{user_id}`\n\n"
        f"Paste `ALLOWED_USER_ID={user_id}` into your `.env` file to lock this bot exclusively to you.",
        parse_mode="Markdown",
    )


async def cmd_dryrun(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global RUNTIME_DRY_RUN
    if not is_authorized(update):
        return
    RUNTIME_DRY_RUN = not RUNTIME_DRY_RUN
    state = (
        "🟢 ON (Fills SuperLeap form WITHOUT clicking Save)"
        if RUNTIME_DRY_RUN
        else "🔥 OFF (Will automatically click Save)"
    )
    await update.message.reply_text(
        f"Safety Switch `DRY_RUN` is now: **{state}**", parse_mode="Markdown"
    )


async def cmd_sniper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global RUNTIME_SNIPER_AUTO_CLAIM
    if not is_authorized(update):
        return
    RUNTIME_SNIPER_AUTO_CLAIM = not RUNTIME_SNIPER_AUTO_CLAIM
    state = (
        f"🔥 **AUTO-CLAIM ON** — Out-of-TAT reactivated leads (DNP > 24h, Follow-up > 7d) "
        f"will automatically have their owner changed to `{config.CRM_OWNER_NAME}`!"
        if RUNTIME_SNIPER_AUTO_CLAIM
        else "👀 **WATCH-ONLY ON** — Will notify you when leads are out of TAT or if someone captures yours, without changing ownership automatically."
    )
    await update.message.reply_text(state, parse_mode="Markdown")


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    msg = await update.message.reply_text(
        f"🕵️ Scanning SuperLeap `{config.REACTIVATED_FILTER_NAME}` filter & checking TAT rules..."
    )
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
    events_lines = []
    for ev in stats["recent_events"]:
        icon = "🚨" if ev["event_type"] == "STOLEN_FROM_ME" else "🎯"
        events_lines.append(
            f"{icon} **{ev['lead_name']}**: `{ev['from_owner']}` ➔ `{ev['to_owner']}` ({ev['disposition_tag']})"
        )
    events_block = "\n".join(events_lines) if events_lines else "_No ownership transfers logged yet._"

    text = (
        f"📊 **Lead Watchdog Database (`{config.STATE_DB_PATH}`)**\n"
        f"• **Total Leads Remembered:** `{stats['total_tracked']}`\n"
        f"• **Your Protected Leads:** `{stats['my_leads']}`\n"
        f"• **Total Captured By You:** `{stats['captured_count']}`\n"
        f"• **Total Stolen From You:** `{stats['stolen_count']}`\n\n"
        f"**Recent Ownership Events:**\n{events_block}"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    status_msg = await update.message.reply_text("🔍 Checking Chrome CDP connection...")
    try:
        info = await inspect_active_superleap_tab()
        if info.get("superleap_open"):
            await status_msg.edit_text(
                f"✅ **Chrome Connected (`{config.CDP_URL}`)**\n"
                f"• **SuperLeap Tab:** Active\n"
                f"• **Current Lead:** `{info['lead_name']}`\n"
                f"• **Lead URL:** {info['lead_url']}\n"
                f"• **Dry-Run Mode:** `{'ON' if RUNTIME_DRY_RUN else 'OFF'}`\n"
                f"• **Hourly Sniper:** `{'AUTO-CLAIM' if RUNTIME_SNIPER_AUTO_CLAIM else 'WATCH-ONLY'}`",
                parse_mode="Markdown",
            )
        else:
            await status_msg.edit_text(
                f"⚠️ **Chrome Connected**, but no open tab matching `{config.SUPERLEAP_URL_MATCH}` was found.\n"
                f"Open SuperLeap inside the debug Chrome window.",
                parse_mode="Markdown",
            )
    except Exception as e:
        await status_msg.edit_text(
            f"❌ **Chrome Not Connected on `{config.CDP_URL}`**\n"
            f"Run `launch_chrome.bat` first!\n\nDetails: `{e}`",
            parse_mode="Markdown",
        )


async def process_outcome_pipeline(update: Update, status_msg, outcome: CallOutcome):
    """Runs Step B (SuperLeap CDP), records lead as yours in SQLite, and runs Step C (Google Sheets)."""
    try:
        lead_meta = await update_superleap_and_scrape_lead(outcome, dry_run=RUNTIME_DRY_RUN)
        crm_status = (
            "🟡 Filled on screen (DRY_RUN=True, press Save)"
            if RUNTIME_DRY_RUN
            else "✅ Saved in SuperLeap"
        )
    except Exception as crm_err:
        logger.warning(f"SuperLeap browser step failed: {crm_err}")
        lead_meta = {
            "lead_name": outcome.lead_name_override or "Unknown Lead (No Tab Open)",
            "lead_phone": "",
            "lead_url": "",
        }
        crm_status = f"⚠️ Skipped ({crm_err})"

    # Permanently register this lead in SQLite as YOUR lead so we detect if anyone steals it later
    try:
        state_db.record_my_active_lead(
            lead_name=lead_meta.get("lead_name", ""),
            lead_url=lead_meta.get("lead_url", ""),
            lead_phone=lead_meta.get("lead_phone", ""),
            disposition=outcome.disposition,
        )
    except Exception as db_err:
        logger.warning(f"State DB record warning: {db_err}")

    # Step C: Push to Personal Sheet & Conditional Team Master Sheet
    sheet_status = "✅ Logged to Personal Sheet"
    try:
        sheet_res = await asyncio.to_thread(push_to_sheets, lead_meta, outcome)
        if sheet_res.get("skipped"):
            sheet_status = "⚠️ Webhook URL not set in `.env` yet"
        elif sheet_res.get("status") == "error":
            sheet_status = f"❌ Sheet Error: {sheet_res.get('message')}"
        elif outcome.is_vc_booked:
            sheet_status = "✅ Logged to Personal Sheet + **Team Master Sheet (VC Booked!)**"
    except Exception as sheet_err:
        sheet_status = f"❌ Webhook Failed: {sheet_err}"

    follow_up_str = f"{outcome.follow_up_date or ''} {outcome.follow_up_time or ''}".strip() or "None"
    summary = (
        f"🎯 **Lead: {lead_meta['lead_name']}**\n"
        f"• **Disposition:** `{outcome.disposition}`\n"
        f"• **Follow-up:** `{follow_up_str}`\n"
        f"• **CRM Note:** {outcome.crm_notes}\n"
        f"• **Personal Note:** _{outcome.personal_notes}_\n"
        + (f"• **VC Typing:** `{outcome.vc_typing}`\n" if outcome.is_vc_booked else "")
        + f"\n**SuperLeap:** {crm_status}\n"
        f"**Sheets:** {sheet_status}"
    )
    await status_msg.edit_text(summary, parse_mode="Markdown")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("⛔ Unauthorized user ID. Send `/id` to check your ID.")
        return

    status_msg = await update.message.reply_text(
        "🎙️ Downloading & parsing voice note with Gemini..."
    )
    voice_obj = update.message.voice or update.message.audio
    voice_file = await voice_obj.get_file()
    ogg_path = f"temp_voice_{update.message.message_id}.ogg"
    await voice_file.download_to_drive(ogg_path)

    try:
        outcome = await asyncio.to_thread(parse_voice_note, ogg_path)
        await status_msg.edit_text(
            f"🤖 Extracted `{outcome.disposition}` — updating SuperLeap & Google Sheets...",
            parse_mode="Markdown",
        )
        await process_outcome_pipeline(update, status_msg, outcome)
    except Exception as e:
        logger.exception("Error handling voice note")
        await status_msg.edit_text(f"❌ Error: `{e}`", parse_mode="Markdown")
    finally:
        if os.path.exists(ogg_path):
            try:
                os.remove(ogg_path)
            except Exception:
                pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    text_body = (update.message.text or "").strip()
    if not text_body or text_body.startswith("/"):
        return

    status_msg = await update.message.reply_text("💬 Parsing text update with Gemini...")
    try:
        outcome = await asyncio.to_thread(parse_text_note, text_body)
        await process_outcome_pipeline(update, status_msg, outcome)
    except Exception as e:
        logger.exception("Error handling text note")
        await status_msg.edit_text(f"❌ Error: `{e}`", parse_mode="Markdown")


# ============================================================================
# 7. MAIN ENTRYPOINT
# ============================================================================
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

    app = (
        ApplicationBuilder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .post_init(post_init_hook)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("dryrun", cmd_dryrun))
    app.add_handler(CommandHandler("sniper", cmd_sniper))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("myleads", cmd_myleads))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("============================================================")
    logger.info("🚀 LeapFar 24/7 Bot + Reactivated Lead Sniper is LIVE!")
    logger.info(f"   • Chrome CDP URL  : {config.CDP_URL}")
    logger.info(f"   • CRM Owner Name  : {config.CRM_OWNER_NAME}")
    logger.info(f"   • Automation Mode : {config.AUTOMATION_MODE.upper()}")
    logger.info(f"   • Safety DRY_RUN  : {RUNTIME_DRY_RUN}")
    logger.info(f"   • Hourly Sniper   : {'ENABLED' if config.SNIPER_ENABLED else 'DISABLED'} (Auto-Claim={RUNTIME_SNIPER_AUTO_CLAIM})")
    logger.info("============================================================")
    app.run_polling()


if __name__ == "__main__":
    main()
