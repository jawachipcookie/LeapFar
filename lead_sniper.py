r"""
24/7 Every-5-Minute Reactivated Lead Sniper & Ownership Watchdog (`lead_sniper.py`)
-----------------------------------------------------------------------------------
Calibrated 1-to-1 against Live SuperLeap DOM (`captured_superleap_controls.json` & `captured_superleap_modals.json`):

1. Scrapes your pre-built `Reactive` Smartboard (`PREVIOUS STAGE` column + `OWNER` + `NAME` link)
   inside a dedicated background worker tab (never touching your open Lead tabs or extra filters!).
2. Exact Reactive TAT Rules (evaluated on `Previous Stage` BEFORE `Reactivated` + last human disposition/call age):
   - **Already Mine (`CRM_OWNER_NAME`):** Marks `TC` in `Comments` tab (12h cooldown) & reload-verifies!
   - **Already Claimed Today by Another Rep** (`Owner updated - by <Human>` today or human call/TC today):
     **HANDS OFF (`ALREADY_CLAIMED_TODAY`)** — never steals a lead another rep already took today!
   - **Previous Stage == `Converted` / `Enrolled` (or Protected Pipeline when not in Reactive):**
     **HANDS OFF (`PROTECTED`)** — never touch!
   - **Previous Stage == `Follow-up 1`:**
     **7-Day (`168h`) TAT** since last disposition/call activity! Eligible if `idle_hours >= 168h`.
   - **Any Other Previous Stage (e.g. `DNP 1..5`, `Follow-up 2`, `Not Interested`, `Dormant`, `Exploring`, etc.):**
     **1-Day (`24h`) TAT** since last disposition/call activity! Eligible if `idle_hours >= 24h`.
3. Exact Live SuperLeap Snipe Sequence (capped at `MAX_SNIPES_PER_SWEEP` per sweep for safety):
   - **Step 1 (Transfer Owner FIRST):** Clicks visible `Transfer Ownership` button ➔ opens `Owner *`
     combobox ➔ types `CRM_OWNER_NAME` into `Search User` ➔ clicks `[role="option"]` ➔ clicks `Submit Form`!
     Verifies `OwnerName` changed to `CRM_OWNER_NAME` BEFORE touching comments!
   - **Step 2 (Mark `TC` SECOND):** Clicks `Comments` tab ➔ posts `TC`!
   - **Step 3 (3-Layer Double-Check):** Reloads page (`page.reload`) ➔ verifies persisted `OwnerName` == You
     AND `TC` in `Comments` + captures `verified_snipe_proof.png`!
"""

import asyncio
import contextlib
import logging
import os
import random
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Callable, Optional
from playwright.async_api import async_playwright, Page

import config
import state_db
import audit_logger
import telegram_formatter
import structured_logger

logger = logging.getLogger("LeapFar.Sniper")

# 45-minute in-memory cache of ineligible reactive lead timelines keyed by (lead_url, owner, updated_at)
# Prevents robotically re-opening the exact same already-claimed/within-TAT lead 100x overnight!
_TIMELINE_INSPECTION_CACHE: dict[tuple[str, str, str], tuple[float, dict]] = {}
TIMELINE_CACHE_TTL_SECONDS = 45 * 60.0


def clean_cell_value(val: str) -> str:
    """Normalizes empty SuperLeap table placeholders ('-', '--', 'N/A') to empty string."""
    s = " ".join((val or "").split()).strip()
    return "" if s in ("-", "--", "—", "n/a", "N/A", "null", "None") else s


def clean_owner_name(raw_owner: str) -> str:
    """Strips SuperLeap's single-letter avatar prefix (e.g. 'R Rep Name' -> 'Rep Name')."""
    s = " ".join((raw_owner or "").split()).strip()
    return re.sub(r"^[A-Z]\s+(?=[A-Z][a-zA-Z])", "", s)


def ensure_chrome_cdp_running() -> bool:
    """
    24/7 Self-Healing Chrome Launcher:
    Checks if `127.0.0.1:9222` is open; if closed, relaunches isolated `ChromeSuperleapProfile`
    with lock-screen anti-throttling flags automatically.
    """
    if "9222" not in config.CDP_URL or sys.platform != "win32":
        return True

    def _port_open() -> bool:
        s = socket.socket()
        s.settimeout(0.8)
        try:
            s.connect(("127.0.0.1", 9222))
            return True
        except Exception:
            return False
        finally:
            s.close()

    if _port_open():
        return True

    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    chrome_exe = next((p for p in candidates if os.path.exists(p)), None)
    if not chrome_exe:
        return False

    prof_dir = os.path.join(os.environ.get("USERPROFILE", ""), "ChromeSuperleapProfile")
    start_url = config.REACTIVATED_FILTER_URL or "https://app.superleap.com"
    base_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway_flag = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB so Chrome survives parent shell exit

    chrome_cmd = [
        chrome_exe,
        "--start-minimized",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=9222",
        f"--user-data-dir={prof_dir}",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWindowOcclusion,IntensiveWakeUpThrottling",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]

    startupinfo = None
    if hasattr(subprocess, "STARTUPINFO"):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE: launch minimized without stealing OS focus

    logger.info("Chrome CDP (127.0.0.1:9222) was closed — auto-relaunching minimized SuperLeap Chrome...")
    try:
        subprocess.Popen(chrome_cmd, close_fds=True, creationflags=base_flags | breakaway_flag, startupinfo=startupinfo)
    except OSError:
        subprocess.Popen(chrome_cmd, close_fds=True, creationflags=base_flags, startupinfo=startupinfo)

    for _ in range(18):
        time.sleep(0.5)
        if _port_open():
            time.sleep(2.5)
            return True
    return False


@contextlib.asynccontextmanager
async def lock_screen_focus_guard(page: Page):
    if getattr(config, "ALLOW_WINDOW_FOCUS", False):
        try:
            await page.bring_to_front()
        except Exception:
            pass

    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
    except Exception:
        cdp = None

    try:
        yield
    finally:
        if cdp:
            try:
                await cdp.detach()
            except Exception:
                pass


async def select_signed_in_google_account(target_page: Page, sso_email: str) -> dict:
    """
    Completes Google Account Chooser + optional OAuth `Continue` screen using the user's
    already-authenticated session inside `ChromeSuperleapProfile`.
    NEVER enters passwords, NEVER bypasses 2FA/MFA or CAPTCHA — returns `needs_manual_auth=True`
    immediately if Google presents a password, 2FA challenge, or CAPTCHA screen.
    """
    sso_email = (sso_email or "").strip()
    if not sso_email:
        return {"ok": False, "needs_manual_auth": False, "reason": "CRM_OWNER_EMAIL not configured"}

    async def _is_challenge_screen(pg: Page) -> str:
        try:
            u = (pg.url or "").lower()
            if any(k in u for k in ("/challenge/", "signin/v2/challenge", "signin/challenge", "captcha")):
                return "Google 2FA/password challenge"
            has_pwd_or_cap = await pg.evaluate(
                """() => {
                    const pwd = document.querySelector('input[type="password"]');
                    if (pwd && pwd.getBoundingClientRect().width > 0) return 'Google password prompt';
                    const cap = document.querySelector('iframe[src*="recaptcha"], #captchaimg, [id*="captcha" i]');
                    if (cap && cap.getBoundingClientRect().width > 0) return 'Google CAPTCHA';
                    return '';
                }"""
            )
            return has_pwd_or_cap or ""
        except Exception:
            return ""

    for _ in range(3):
        if target_page.is_closed():
            return {"ok": True, "needs_manual_auth": False, "reason": "Popup closed after auth"}
        cur = (target_page.url or "").lower()
        if "accounts.google.com" not in cur:
            return {"ok": True, "needs_manual_auth": False, "reason": "Returned to app"}

        challenge = await _is_challenge_screen(target_page)
        if challenge:
            logger.warning(f"Google SSO paused — {challenge} requires manual user completion in Chrome.")
            return {"ok": False, "needs_manual_auth": True, "reason": challenge}

        # 1. Click matching signed-in Google account tile
        acct = target_page.locator(f'[data-identifier="{sso_email}"]:visible').first
        if await acct.count() == 0:
            acct = target_page.locator('div[role="link"]:visible, li:visible', has_text=sso_email).first
        if await acct.count() > 0:
            await acct.click(timeout=4000)
            await asyncio.sleep(random.uniform(3.0, 4.2))
            continue

        # 2. Optional Google OAuth "Continue" / "Allow" consent confirmation
        oauth_cont = target_page.locator("button:visible, span:visible", has_text="Continue").last
        if await oauth_cont.count() > 0:
            await oauth_cont.click(timeout=3500)
            await asyncio.sleep(random.uniform(3.0, 4.2))
            continue

        await asyncio.sleep(1.2)

    if target_page.is_closed():
        return {"ok": True, "needs_manual_auth": False, "reason": "Popup closed"}
    challenge = await _is_challenge_screen(target_page)
    if challenge:
        return {"ok": False, "needs_manual_auth": True, "reason": challenge}
    return {
        "ok": "accounts.google.com" not in (target_page.url or "").lower(),
        "needs_manual_auth": False,
        "reason": f"Final URL: {target_page.url}",
    }


async def auto_renew_superleap_sso(page: Page) -> bool:
    """
    Hands-Free 24h JWT Session Renewal (Strictly inside isolated `ChromeSuperleapProfile`):
    If SuperLeap redirected `page` to `/login`, enters `CRM_OWNER_EMAIL` -> clicks `Continue` ->
    clicks `Sign in with Google` -> selects your already-signed-in Google account tile if prompted.
    Never touches your personal/work Chrome profile and never bypasses 2FA/password/CAPTCHA.
    Returns True if `page` is now authenticated inside `app.superleap.com` (not `/login`).
    """
    cur_url = page.url.lower()
    if "/login" not in cur_url and "accounts.google.com" not in cur_url:
        return True

    sso_email = (config.CRM_OWNER_EMAIL or os.getenv("CRM_OWNER_EMAIL", "")).strip()
    if not sso_email:
        return False

    logger.info("SuperLeap session expired (/login) — attempting hands-free Google SSO renewal...")
    async with lock_screen_focus_guard(page):
        try:
            # Step 1: Enter email on SuperLeap `/login` if visible
            if "/login" in page.url.lower():
                email_inp = page.locator(
                    'input[type="email"]:visible, input[placeholder*="email" i]:visible'
                ).first
                if await email_inp.count() > 0:
                    await email_inp.click(timeout=3000)
                    await asyncio.sleep(random.uniform(0.3, 0.6))
                    await email_inp.fill(sso_email)
                    await asyncio.sleep(random.uniform(0.5, 0.9))
                    cont_btn = page.locator("button:visible", has_text="Continue").first
                    if await cont_btn.count() > 0:
                        await cont_btn.click(timeout=3000)
                        await asyncio.sleep(random.uniform(3.2, 4.5))

            # Step 2: Click `Sign in with Google` on SuperLeap SSO prompt (supports redirect or popup)
            if "/login" in page.url.lower():
                g_btn = page.locator("button:visible, a:visible", has_text="Sign in with Google").last
                if await g_btn.count() > 0:
                    popup_pg = None
                    try:
                        async with page.context.expect_page(timeout=4500) as pop_info:
                            await g_btn.click(timeout=3500)
                        popup_pg = await pop_info.value
                    except Exception:
                        await asyncio.sleep(random.uniform(3.5, 4.8))
                    if popup_pg is not None:
                        await popup_pg.wait_for_load_state("domcontentloaded", timeout=10000)
                        await asyncio.sleep(1.5)
                        await select_signed_in_google_account(popup_pg, sso_email)
                        await asyncio.sleep(3.0)

            # Step 3: If Google Account Chooser (`accounts.google.com`) opened in same tab
            if "accounts.google.com" in page.url.lower():
                res_g = await select_signed_in_google_account(page, sso_email)
                if res_g.get("needs_manual_auth"):
                    return False

            ok = config.SUPERLEAP_URL_MATCH in page.url.lower() and "/login" not in page.url.lower()
            if ok:
                logger.info(f"SuperLeap Google SSO renewed automatically -> {page.url}")
            return ok
        except Exception as e:
            logger.debug(f"Auto SSO renewal note: {e}")
            return False
def parse_activity_age_hours(raw_text: str, now: Optional[datetime] = None) -> Optional[float]:
    """
    Converts CRM activity timestamps into elapsed idle hours.
    Supports:
      - "Just now", "26 hours ago", "3 days ago", "Yesterday", "Today, 25 November"
      - SuperLeap Timeline Dates: "Tuesday, 03 November", "Monday, 18 October"
      - SuperLeap Table Dates: "25 Nov 2026, 12:20 AM", "09 Apr 2023, 02:50 AM"
    """
    if not raw_text:
        return None



    now = now or datetime.now()
    text = " ".join(raw_text.strip().lower().split())

    if any(w in text for w in ("just now", "few seconds", "a moment")):
        return 0.02

    # Exact sub-hour math when "Today ... HH:MM AM/PM" or "Yesterday ... HH:MM AM/PM" is present!
    tm_m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", text, re.IGNORECASE)
    if text.startswith("today"):
        if tm_m:
            hr, mn, ap = int(tm_m.group(1)), int(tm_m.group(2)), tm_m.group(3).lower()
            if ap == "pm" and hr < 12:
                hr += 12
            elif ap == "am" and hr == 12:
                hr = 0
            dt_t = now.replace(hour=hr, minute=mn, second=0, microsecond=0)
            return round(max(0.02, (now - dt_t).total_seconds() / 3600.0), 2)
        return 1.0
    if text.startswith("yesterday") or text == "yesterday":
        if tm_m:
            hr, mn, ap = int(tm_m.group(1)), int(tm_m.group(2)), tm_m.group(3).lower()
            if ap == "pm" and hr < 12:
                hr += 12
            elif ap == "am" and hr == 12:
                hr = 0
            dt_y = (now - timedelta(days=1)).replace(hour=hr, minute=mn, second=0, microsecond=0)
            return round(max(0.1, (now - dt_y).total_seconds() / 3600.0), 2)
        return 28.0

    total_hours = 0.0
    matched_relative = False
    patterns = [
        (r"(\d+(?:\.\d+)?)\s*(?:w|wk|wks|week|weeks)\b", 24.0 * 7),
        (r"(\d+(?:\.\d+)?)\s*(?:mo|month|months)\b", 24.0 * 30),
        (r"(\d+(?:\.\d+)?)\s*(?:d|day|days)\b", 24.0),
        (r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b", 1.0),
        (r"(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes)\b", 1.0 / 60.0),
    ]
    for regex, multiplier in patterns:
        m = re.search(regex, text)
        if m:
            total_hours += float(m.group(1)) * multiplier
            matched_relative = True
    if matched_relative:
        return round(total_hours, 2)

    # Strip leading weekday name if present (e.g. "Tuesday, 03 November" -> "03 November")
    clean_date = re.sub(
        r"^(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday),?\s*",
        "",
        raw_text.strip(),
        flags=re.IGNORECASE,
    )
    clean_date = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", clean_date, flags=re.IGNORECASE)

    date_formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d %b %Y, %I:%M %p",
        "%d %b %Y %I:%M %p",
        "%d %B %Y, %I:%M %p",
        "%d %b %Y, %H:%M",
        "%d %b %Y",
        "%d %B %Y",
        "%b %d, %Y, %I:%M %p",
        "%b %d %Y",
        "%b %d, %Y",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
    ]
    for fmt in date_formats:
        try:
            dt = datetime.strptime(clean_date, fmt)
            diff = (now - dt).total_seconds() / 3600.0
            if diff >= 0:
                return round(diff, 2)
        except ValueError:
            continue

    short_formats = [
        "%d %B, %I:%M %p",
        "%d %B %I:%M %p",
        "%d %B",
        "%d %b, %I:%M %p",
        "%d %b %I:%M %p",
        "%d %b",
        "%b %d, %I:%M %p",
        "%b %d",
    ]
    for fmt in short_formats:
        try:
            dt = datetime.strptime(clean_date, fmt).replace(year=now.year)
            if dt > now + timedelta(days=1):
                dt = dt.replace(year=now.year - 1)
            diff = (now - dt).total_seconds() / 3600.0
            if diff >= 0:
                return round(diff, 2)
        except ValueError:
            continue

    return None


# ============================================================================
# 1B. FAIL-CLOSED PRE-CLAIM RACE-CONDITION & ANTI-COLLISION AUDIT ENGINE
# ============================================================================
def parse_datetime_from_crm(raw_text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """
    Converts CRM timestamps (ISO, absolute dates, 'Today, 10:14 AM', 'Yesterday, 6:20 PM',
    or relative strings like '2 mins ago' / '42 seconds ago') into exact `datetime` objects.
    """
    if not raw_text:
        return None
    now = now or datetime.now()
    s = " ".join(str(raw_text).strip().split())
    low = s.lower()

    # 1. Exact ISO-8601 first
    try:
        iso_clean = s.replace("Z", "")
        if re.match(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}", iso_clean):
            return datetime.fromisoformat(iso_clean[:19])
    except Exception:
        pass

    # 2. Sub-minute relative strings ("Just now", "42 seconds ago")
    if any(w in low for w in ("just now", "a moment")):
        return now
    m_sec = re.search(r"(\d+)\s*(?:s|sec|secs|second|seconds)\s*ago\b", low)
    if m_sec:
        return now - timedelta(seconds=int(m_sec.group(1)))

    # 3. Delegate remaining relative / Today / Yesterday / absolute formats to `parse_activity_age_hours`
    age_h = parse_activity_age_hours(s, now=now)
    if age_h is not None:
        return now - timedelta(seconds=int(round(age_h * 3600.0)))
    return None


def evaluate_pre_claim_conflict_data(
    reactivated_at: Optional[datetime],
    comments: list[dict],
    ownership_events: list[dict],
    live_owner: str,
    expected_stale_owner: str = "",
    comments_loaded: bool = True,
    now: Optional[datetime] = None,
) -> dict:
    """
    Pure, deterministic, fail-closed Pre-Claim Conflict Evaluator:
      - Returns `ABORT_AMBIGUOUS_TIMELINE` if `comments_loaded` is False or `reactivated_at` is missing
        (or if a non-self claim comment / non-system owner change lacks a readable timestamp).
      - Returns `ABORT_OWNER_CHANGED` if live owner changed from `expected_stale_owner` OR a non-system
        ownership transfer occurred at or after `reactivated_at - buffer`.
      - Returns `ABORT_TC_EXISTS` if any user other than `CRM_OWNER_NAME` posted a claim comment
        matching `config.CLAIM_COMMENT_REGEX` at or after `reactivated_at - buffer`.
      - Stale pre-reactivation `"TC"` comments (`ts < reactivated_at - buffer`) do NOT trigger a false abort!
    """
    if state_db.is_me(live_owner):
        return {
            "allowed": False,
            "abort_code": "SKIP_ALREADY_MINE",
            "detail": "Lead is already owned by you",
            "actor": live_owner,
            "delta_seconds": None,
        }

    if not comments_loaded or reactivated_at is None:
        return {
            "allowed": False,
            "abort_code": "ABORT_AMBIGUOUS_TIMELINE",
            "detail": "Missing reactivation timestamp or unreadable comment DOM; fail-closed abort",
            "actor": "",
            "delta_seconds": None,
        }

    buf_sec = max(0, int(config.PRE_CLAIM_CLOCK_SKEW_BUFFER_SECONDS))
    cutoff = reactivated_at - timedelta(seconds=buf_sec)

    # 1. Live owner already diverged from stale Smartboard owner?
    if (
        expected_stale_owner
        and live_owner
        and clean_owner_name(live_owner).lower() != clean_owner_name(expected_stale_owner).lower()
        and not state_db.is_me(live_owner)
    ):
        return {
            "allowed": False,
            "abort_code": "ABORT_OWNER_CHANGED",
            "detail": f"Live owner changed ({clean_owner_name(expected_stale_owner)} -> {clean_owner_name(live_owner)}) before claim",
            "actor": clean_owner_name(live_owner),
            "delta_seconds": 0,
        }

    # 2. Audit post-reactivation ownership transfer events
    for ev in ownership_events or []:
        actor = clean_owner_name(str(ev.get("actor") or ""))
        to_own = clean_owner_name(str(ev.get("to_owner") or ""))
        if "system automation" in actor.lower():
            continue
        if state_db.is_me(actor) or state_db.is_me(to_own):
            continue
        ev_ts = ev.get("ts")
        if isinstance(ev_ts, str):
            ev_ts = parse_datetime_from_crm(ev_ts, now=now)
        if ev_ts is None:
            return {
                "allowed": False,
                "abort_code": "ABORT_AMBIGUOUS_TIMELINE",
                "detail": "Ownership transfer event found without readable timestamp; fail-closed abort",
                "actor": actor or to_own,
                "delta_seconds": None,
            }
        if ev_ts >= cutoff:
            delta_s = int((ev_ts - reactivated_at).total_seconds())
            return {
                "allowed": False,
                "abort_code": "ABORT_OWNER_CHANGED",
                "detail": f"Owner transferred ({delta_s:+d}s vs reactivation) before claim",
                "actor": actor or to_own,
                "delta_seconds": delta_s,
            }

    # 3. Audit post-reactivation claim comments (`TC`, `taking care`, `claimed`, etc.)
    claim_re = re.compile(config.CLAIM_COMMENT_REGEX)
    for c in comments or []:
        txt = str(c.get("text") or "").strip()
        if not txt or not claim_re.search(txt):
            continue
        author = clean_owner_name(str(c.get("author") or ""))
        if author and state_db.is_me(author):
            continue
        c_ts = c.get("ts")
        if isinstance(c_ts, str):
            c_ts = parse_datetime_from_crm(c_ts, now=now)
        if c_ts is None:
            return {
                "allowed": False,
                "abort_code": "ABORT_AMBIGUOUS_TIMELINE",
                "detail": "Claim comment found without readable timestamp; fail-closed abort",
                "actor": author,
                "delta_seconds": None,
            }
        if c_ts >= cutoff:
            delta_s = int((c_ts - reactivated_at).total_seconds())
            return {
                "allowed": False,
                "abort_code": "ABORT_TC_EXISTS",
                "detail": f"Other rep posted claim comment ({delta_s:+d}s vs reactivation); skipped",
                "actor": author,
                "delta_seconds": delta_s,
            }
        # Otherwise `c_ts < cutoff`: stale pre-reactivation TC (e.g., 10 days ago) -> allowed!

    return {
        "allowed": True,
        "abort_code": "CLEAR",
        "detail": f"Pre-claim audit clear (reactivated_at={reactivated_at.strftime('%Y-%m-%d %H:%M:%S')})",
        "actor": "",
        "delta_seconds": None,
    }


async def extract_pre_claim_dom_snapshot(page: Page, lead: dict) -> dict:
    """
    Extracts structured live DOM state for the Pre-Claim Conflict Audit:
      - `live_owner`
      - `reactivated_at` (parsed `datetime` of latest reactivation event)
      - `ownership_events` (`[{actor, to_owner, ts}]`)
      - `comments` (`[{author, text, ts}]`) & `comments_loaded`
    """
    now = datetime.now()
    sel_cfg = config.PRE_CLAIM_SELECTORS

    # Step 1: Read Activities timeline + live owner before switching right-side panel to Comments
    act_raw = await page.evaluate(
        """(cfg) => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const isSandbox = Boolean(document.querySelector('#posted-comments, #owner-display'));
            let owner = '';
            const mockOwner = document.querySelector(cfg.mock_owner_selector);
            if (mockOwner) {
                owner = clean(mockOwner.innerText);
            } else {
                for (const el of document.querySelectorAll('div, span')) {
                    const t = clean(el.innerText);
                    if (cfg.owner_label_texts.includes(t) && el.nextElementSibling) {
                        owner = clean(el.nextElementSibling.innerText);
                        break;
                    }
                }
            }
            const explicitReact = document.querySelector('[data-reactivated-at]')?.getAttribute('data-reactivated-at') || '';
            const sec = Array.from(document.querySelectorAll('section, div'))
                .find(el => el.offsetParent !== null && (el.innerText || '').includes('Reset filters'));
            const lines = sec
                ? sec.innerText.split('\\n').map(s => s.trim()).filter(Boolean).slice(0, 260)
                : (document.body ? document.body.innerText : '').split('\\n').map(s => s.trim()).filter(Boolean).slice(0, 260);
            const actItems = [];
            for (const sel of cfg.activity_item_selectors) {
                for (const el of document.querySelectorAll(sel)) {
                    actItems.push({
                        text: clean(el.innerText),
                        ts: el.getAttribute('data-ts') || clean(el.querySelector('time, small')?.innerText || ''),
                        actor: el.getAttribute('data-actor') || '',
                        type: el.getAttribute('data-type') || ''
                    });
                }
            }
            return { isSandbox, owner, explicitReact, lines, actItems };
        }""",
        sel_cfg,
    )

    live_owner = clean_owner_name(act_raw.get("owner") or "")
    lines: list[str] = act_raw.get("lines") or []
    is_sandbox = bool(act_raw.get("isSandbox"))

    reactivated_at: Optional[datetime] = None
    if act_raw.get("explicitReact"):
        reactivated_at = parse_datetime_from_crm(act_raw["explicitReact"], now=now)

    ownership_events: list[dict] = []
    for item in act_raw.get("actItems") or []:
        t_low = (item.get("text") or "").lower()
        ev_type = (item.get("type") or "").lower()
        ev_ts = parse_datetime_from_crm(item.get("ts") or "", now=now)
        if not reactivated_at and ("reactivat" in t_low or ev_type == "reactivated"):
            reactivated_at = ev_ts
        if "owner" in t_low or ev_type == "owner_updated":
            ownership_events.append({"actor": item.get("actor") or "", "to_owner": "", "ts": ev_ts})

    # Parse SuperLeap Activities feed lines (Date Header + Time + Event)
    date_hdr_re = re.compile(
        r"^(?:Today|Yesterday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
        re.IGNORECASE,
    )
    time_re = re.compile(r"\b\d{1,2}:\d{2}\s*(?:am|pm)\b", re.IGNORECASE)
    cur_bucket = ""
    for i, ln in enumerate(lines):
        if date_hdr_re.match(ln):
            cur_bucket = ln
            continue
        low = ln.lower()
        t_hint = lines[i - 1] if (i > 0 and time_re.search(lines[i - 1])) else ""
        comb_ts_str = f"{cur_bucket}, {t_hint}".strip(", ")

        # Latest Reactivation anchor (`Stage updated -> Reactivated`, `Reallocation Activity`, `Lead Form Filled Activity`, `Lead Reactivated`)
        if reactivated_at is None:
            if any(k in low for k in ("lead reactivated", "reallocation activity", "lead form filled activity")):
                reactivated_at = parse_datetime_from_crm(comb_ts_str or cur_bucket, now=now)
            elif low == "stage updated":
                nxt_win = " ".join(lines[i : i + 6]).lower()
                if "reactivated" in nxt_win:
                    reactivated_at = parse_datetime_from_crm(comb_ts_str or cur_bucket, now=now)

        # Ownership transfer events in timeline
        if low.startswith("owner updated") or low == "owner updated":
            win_txt = " ".join(lines[i : i + 5])
            m_by = re.search(r"by\s+([A-Za-z][A-Za-z ._-]{1,40})", win_txt, re.IGNORECASE)
            actor = m_by.group(1).strip() if m_by else ""
            ev_ts = parse_datetime_from_crm(comb_ts_str or cur_bucket, now=now)
            ownership_events.append({"actor": actor, "to_owner": live_owner, "ts": ev_ts})

    # Fallback anchor from Smartboard `UPDATED AT` row metadata ONLY if it explicitly contains today's form-fill date
    if reactivated_at is None and lead.get("updated_at_raw"):
        reactivated_at = parse_datetime_from_crm(lead["updated_at_raw"], now=now)
    # In local mock sandbox (127.0.0.1), default to 10 minutes ago if page has no activity feed element
    if reactivated_at is None and is_sandbox and not act_raw.get("actItems"):
        reactivated_at = now - timedelta(minutes=10)

    # Step 2: Open `Comments` tab and extract all visible comments with author & timestamp
    await _open_comments_tab_if_present(page)
    comm_raw = await page.evaluate(
        """(cfg) => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const out = [];
            let loaded = false;

            // 1. Structured comment items (sandbox or DOM nodes with classes/testids)
            for (const sel of cfg.comment_item_selectors) {
                const nodes = Array.from(document.querySelectorAll(sel));
                if (nodes.length > 0) {
                    loaded = true;
                    for (const n of nodes) {
                        const author = n.getAttribute('data-author') ||
                            clean(n.querySelector(cfg.comment_author_selectors.join(','))?.innerText || '');
                        const ts = n.getAttribute('data-ts') ||
                            clean(n.querySelector(cfg.comment_time_selectors.join(','))?.innerText || '');
                        out.push({ author, text: clean(n.innerText), ts });
                    }
                    return { loaded, comments: out, panelText: '' };
                }
            }

            // 2. Live SuperLeap Comments `[role="tabpanel"]` (`All comments` / `No comments`)
            const visPanels = Array.from(document.querySelectorAll('[role="tabpanel"]'))
                .filter(e => e.offsetParent !== null);
            const commPanel = visPanels.find(e => /all comments|no comments/i.test(e.innerText || ''))
                || visPanels.find(e => !(e.innerText || '').includes('Reset filters'));
            if (commPanel) {
                loaded = true;
                return { loaded, comments: out, panelText: commPanel.innerText || '' };
            }

            const panels = Array.from(document.querySelectorAll('aside, section, div'))
                .filter(e => e.offsetParent !== null && (e.innerText || '').includes('All comments'));
            if (panels.length > 0) {
                loaded = true;
                return { loaded, comments: out, panelText: panels[panels.length - 1].innerText || '' };
            }

            // If #posted-comments container exists (even when empty), comments loaded cleanly
            if (document.querySelector('#posted-comments')) {
                loaded = true;
            }
            return { loaded, comments: out, panelText: '' };
        }""",
        sel_cfg,
    )

    comments_loaded = bool(comm_raw.get("loaded"))
    parsed_comments: list[dict] = []

    if comm_raw.get("comments"):
        for c in comm_raw["comments"]:
            c_ts = parse_datetime_from_crm(c.get("ts") or "", now=now)
            if c_ts is None and is_sandbox and not c.get("ts"):
                c_ts = now
            raw_auth = clean_owner_name(c.get("author") or "")
            if raw_auth.lower() == "you" and config.CRM_OWNER_NAME:
                raw_auth = config.CRM_OWNER_NAME
            parsed_comments.append(
                {"author": raw_auth, "text": c.get("text") or "", "ts": c_ts}
            )
    elif comm_raw.get("panelText"):
        # Parse SuperLeap `All comments` tabpanel (`Today`, `<Initial>`, `<Author / You>`, `HH:MM AM/PM`, `<Text>`)
        p_lines = [ln.strip() for ln in comm_raw["panelText"].splitlines() if ln.strip()]
        claim_re = re.compile(config.CLAIM_COMMENT_REGEX)
        cur_day_hdr = "Today"
        for idx, pln in enumerate(p_lines):
            low_p = pln.lower()
            if low_p in ("comments", "details", "all leads data", "all comments", "no comments", "no comments yet", "unread messages", "all"):
                continue
            if date_hdr_re.match(pln):
                cur_day_hdr = pln
                continue
            if claim_re.search(pln):
                found_ts: Optional[datetime] = None
                found_author = ""
                for offset in (-1, -2, -3, 1, 2):
                    j = idx + offset
                    if 0 <= j < len(p_lines):
                        cand_ln = p_lines[j]
                        if time_re.search(cand_ln) and found_ts is None:
                            found_ts = parse_datetime_from_crm(f"{cur_day_hdr}, {cand_ln}", now=now)
                        else:
                            cand_dt = parse_datetime_from_crm(cand_ln, now=now)
                            if cand_dt is not None and found_ts is None:
                                found_ts = cand_dt
                            elif (
                                not found_author
                                and offset < 0
                                and (cand_ln.lower() == "you" or (2 <= len(cand_ln) <= 45 and not cand_ln.isdigit()))
                                and not re.search(r"\d{1,2}:\d{2}|ago|comments|details|today|yesterday", cand_ln, re.IGNORECASE)
                            ):
                                found_author = config.CRM_OWNER_NAME if (cand_ln.lower() == "you" and config.CRM_OWNER_NAME) else clean_owner_name(cand_ln)
                parsed_comments.append({"author": found_author, "text": pln, "ts": found_ts})

    return {
        "live_owner": live_owner,
        "reactivated_at": reactivated_at,
        "ownership_events": ownership_events,
        "comments": parsed_comments,
        "comments_loaded": comments_loaded,
    }


async def audit_pre_claim_conflicts(
    page: Page,
    lead: dict,
    expected_stale_owner: str = "",
) -> dict:
    """
    Executes the full live Pre-Claim Conflict Audit on `page` and emits structured
    `audit_logger` telemetry (`TIMELINE_CHECK`, `ABORT_TC_EXISTS`, `ABORT_OWNER_CHANGED`,
    `ABORT_AMBIGUOUS_TIMELINE`).
    """
    t0 = time.perf_counter()
    lead_id = audit_logger.normalize_lead_id(lead.get("lead_url") or "")
    snap = await extract_pre_claim_dom_snapshot(page, lead)
    res = evaluate_pre_claim_conflict_data(
        reactivated_at=snap["reactivated_at"],
        comments=snap["comments"],
        ownership_events=snap["ownership_events"],
        live_owner=snap["live_owner"],
        expected_stale_owner=expected_stale_owner,
        comments_loaded=snap["comments_loaded"],
    )
    res["reactivated_at"] = snap["reactivated_at"]
    res["live_owner"] = snap["live_owner"]
    dur_ms = int((time.perf_counter() - t0) * 1000)

    if res["allowed"]:
        audit_logger.emit("LOOP_C_SNIPER", "INFO", lead_id, "TIMELINE_CHECK", res["detail"], duration_ms=dur_ms)
    else:
        lvl = "SKIP" if res["abort_code"] == "SKIP_ALREADY_MINE" else "ABORT"
        audit_logger.emit("LOOP_C_SNIPER", lvl, lead_id, res["abort_code"], res["detail"], duration_ms=dur_ms)
    return res


# ============================================================================
# 2. EXACT TAT RULE EVALUATION ENGINE (Previous Stage Driven!)
# ============================================================================
def evaluate_tat_eligibility(
    disposition_tag: str,
    idle_hours: Optional[float],
    current_owner: str,
    in_reactivated_filter: bool = True,
) -> dict:
    """
    Evaluates TAT eligibility based on `disposition_tag` (which for Reactivated leads MUST be
    the **Previous Stage** before becoming Reactivated!):
      - Owned by me -> `ALREADY_MINE` (not a snipe target; own-lead TC protector handles it).
      - `Converted` / `Enrolled` (or Protected Pipeline stages like `Qualified` / `Agreed to Enroll`
        when NOT explicitly overridden): NEVER TOUCH (`PROTECTED_PIPELINE`).
      - `Follow-up 1` -> **7 days (`168.0h`)** TAT since last disposition/call activity!
      - Inside Reactive filter, **ANY other stage** (`DNP 1..5`, `Follow-up 2`, `Not Interested`,
        `Dormant`, `Invalid`, `Exploring Courses`, `WhatsApp Follow up`, `New`, etc.) ->
        **1 day (`24.0h`)** TAT since last disposition/call activity!
    """
    tag_clean = (disposition_tag or "").strip().lower()

    if state_db.is_me(current_owner):
        return {
            "eligible": False,
            "category": "ALREADY_MINE",
            "required_tat_hours": None,
            "reason": "Already owned by you",
        }

    # Inside `Reactive` (`in_reactivated_filter=True`), ONLY `Converted`/`Enrolled` is protected!
    # Outside `Reactive` (e.g. manual `/target` watchlist), `PROTECTED_PIPELINE_TAGS` also apply.
    always_protected = ("converted", "enrolled", "payment link", "vc done", "vc completed")
    if any(p in tag_clean for p in always_protected) or (
        not in_reactivated_filter and any(p in tag_clean for p in config.PROTECTED_PIPELINE_TAGS)
    ):
        return {
            "eligible": False,
            "category": "PROTECTED_PIPELINE",
            "required_tat_hours": None,
            "reason": f"Protected stage ('{disposition_tag}') — never touch",
        }

    # Exact Reactive TAT Matrix:
    #   - Positive Follow-up stages (`Follow-up 1`, `Follow-up 2`, `WhatsApp Follow up`, `Agreed to Enroll`,
    #     `Likely to Enroll`, `Pipeline`, `Exploring Courses`, `Pocket Courses`, `Enroll Later`, etc.) -> 7 days (168h) since last call!
    #   - `Qualified` AND ALL other non-Converted stages (`DNP 1..5`, `Not Interested`, `Dormant`, `New`, etc.) -> 1 day (24h) since last call!
    positive_7d_followup_cues = (
        "follow-up", "follow up", "whatsapp follow", "agreed to enroll",
        "likely to enroll", "pipeline", "exploring courses", "pocket courses",
        "enroll later", "classroom lead", "financial issues",
    )
    if any(k in tag_clean for k in positive_7d_followup_cues):
        category = "FOLLOW_UP_7D_TAT"
        required_tat = 7 * 24.0  # 168.0 hours
    elif not in_reactivated_filter and any(k in tag_clean for k in config.NEGATIVE_TAGS):
        return {
            "eligible": False,
            "category": "NEGATIVE_IGNORED",
            "required_tat_hours": None,
            "reason": f"Negative tag ('{disposition_tag}') outside reactivated filter",
        }
    else:
        category = "QUALIFIED_1D_TAT" if "qualified" in tag_clean else (
            "DNP_1D_TAT" if any(k in tag_clean for k in config.DNP_TAGS) else "OTHER_STAGE_1D_TAT"
        )
        required_tat = 24.0  # 1 day TAT for Qualified & all other non-Converted reactive leads!

    if idle_hours is None:
        return {
            "eligible": False,
            "category": f"{category}_UNKNOWN_TIME",
            "required_tat_hours": required_tat,
            "reason": f"Previous stage '{disposition_tag}' requires {required_tat:g}h TAT, checking detail timeline...",
        }

    is_out_of_tat = idle_hours >= required_tat
    idle_str = f"{idle_hours:.1f}h ({idle_hours / 24:.1f}d)" if idle_hours >= 48 else f"{idle_hours:.1f}h"
    tat_str = f"{required_tat / 24:g}d ({required_tat:g}h)" if required_tat >= 48 else f"{required_tat:g}h"

    if is_out_of_tat:
        return {
            "eligible": True,
            "category": category,
            "required_tat_hours": required_tat,
            "reason": f"Prev Stage '{disposition_tag}': Last activity {idle_str} ago (exceeds {tat_str} TAT)",
        }
    return {
        "eligible": False,
        "category": f"{category}_WITHIN_TAT",
        "required_tat_hours": required_tat,
        "reason": f"Prev Stage '{disposition_tag}': Last activity {idle_str} ago (within {tat_str} TAT)",
    }


# ============================================================================
# 3. DEDICATED WORKER TAB & LIVE `Reactive` SMARTBOARD SCRAPER
# ============================================================================
_ACTIVE_WORKER_PAGE: Optional[Page] = None


def normalize_canonical_tab_url(url: str) -> str:
    """Normalizes any URL (stripping `?right_tab=comments` & `#hash`) for duplicate-tab detection."""
    if not url:
        return ""
    return url.split("#")[0].split("?")[0].rstrip("/").lower()


async def _tag_worker_page(page: Page) -> None:
    try:
        await page.evaluate("() => { window.__LEAPFAR_WORKER_TAB = true; }")
    except Exception:
        pass


async def _is_tagged_worker_page(page: Page) -> bool:
    try:
        if page.is_closed():
            return False
        return bool(await page.evaluate("() => Boolean(window.__LEAPFAR_WORKER_TAB)"))
    except Exception:
        return False


async def find_existing_tab_for_lead(browser, lead_url: str) -> Optional[Page]:
    """Queries `browser.contexts[0].pages` and returns an existing open tab matching `lead_url`."""
    want = normalize_canonical_tab_url(lead_url)
    if not want or not browser.contexts:
        return None
    for pg in browser.contexts[0].pages:
        if pg.is_closed():
            continue
        if normalize_canonical_tab_url(pg.url) == want:
            structured_logger.log_event(
                "TAB_REUSED",
                lead_id=audit_logger.normalize_lead_id(lead_url),
                tab_id=f"tab_{id(pg) % 10000}",
                details={"url": want, "reason": "matched_canonical_lead_url"},
            )
            return pg
    return None


async def close_duplicate_lead_tabs(browser) -> int:
    """Closes duplicate tabs opened to the exact same canonical `/lead/records/...` URL."""
    if not browser.contexts:
        return 0
    seen_canonical: dict[str, Page] = {}
    closed_count = 0
    for pg in list(browser.contexts[0].pages):
        try:
            if pg.is_closed():
                continue
            canon = normalize_canonical_tab_url(pg.url)
            if "/lead/records/" not in canon and "/leads/records/" not in canon:
                continue
            if canon in seen_canonical:
                await pg.close()
                closed_count += 1
            else:
                seen_canonical[canon] = pg
        except Exception:
            pass
    return closed_count


async def park_worker_page_safely(page: Optional[Page]) -> None:
    """
    Parks the single automation worker tab back to `about:blank` in `finally:` blocks so it
    NEVER remains parked on `/lead/records/...?right_tab=comments` looking like a human tab!
    """
    if page is None:
        return
    try:
        if not page.is_closed() and ("/lead/records/" in page.url.lower() or "/leads/records/" in page.url.lower()):
            await asyncio.wait_for(page.goto("about:blank", wait_until="domcontentloaded"), timeout=6.0)
            await _tag_worker_page(page)
    except Exception:
        pass


async def get_or_create_background_worker_page(browser, target_lead_url: str = "") -> Page:
    """
    Strict Single-Worker-Tab Manager (`MAX_AUTOMATION_WORKER_TABS = 1`):
      1. Deduplicates any orphaned duplicate lead tabs first.
      2. Reuses an existing tab if `target_lead_url` is already open.
      3. Reuses `_ACTIVE_WORKER_PAGE` or any page tagged `window.__LEAPFAR_WORKER_TAB === true`
         (even if its URL temporarily holds `/lead/records/...`!).
      4. Reuses `about:blank` / `chrome://newtab` / non-record SuperLeap tab before ever calling `new_page()`.
      5. Enforces the rolling 10-minute tab-creation Circuit Breaker on `new_page()`.
    """
    global _ACTIVE_WORKER_PAGE
    b_context = browser.contexts[0]
    await close_duplicate_lead_tabs(browser)

    if target_lead_url:
        matched = await find_existing_tab_for_lead(browser, target_lead_url)
        if matched is not None:
            return matched

    if _ACTIVE_WORKER_PAGE is not None and not _ACTIVE_WORKER_PAGE.is_closed() and _ACTIVE_WORKER_PAGE in b_context.pages:
        await _tag_worker_page(_ACTIVE_WORKER_PAGE)
        structured_logger.log_event(
            "TAB_REUSED",
            lead_id=audit_logger.normalize_lead_id(target_lead_url) if target_lead_url else "-",
            tab_id=f"worker_{id(_ACTIVE_WORKER_PAGE) % 10000}",
            details={"reason": "cached_worker_ref"},
        )
        return _ACTIVE_WORKER_PAGE

    for pg in b_context.pages:
        if await _is_tagged_worker_page(pg):
            _ACTIVE_WORKER_PAGE = pg
            structured_logger.log_event(
                "TAB_REUSED",
                lead_id=audit_logger.normalize_lead_id(target_lead_url) if target_lead_url else "-",
                tab_id=f"worker_{id(pg) % 10000}",
                details={"reason": "window_worker_tag"},
            )
            return pg

    reactive_clean = normalize_canonical_tab_url(config.REACTIVATED_FILTER_URL or "")
    fallback_pg: Optional[Page] = None

    for pg in b_context.pages:
        if pg.is_closed():
            continue
        u = pg.url.lower()
        if u in ("about:blank", "chrome://newtab/", "chrome://newtab"):
            _ACTIVE_WORKER_PAGE = pg
            await _tag_worker_page(pg)
            structured_logger.log_event("TAB_REUSED", tab_id=f"worker_{id(pg) % 10000}", details={"reason": "blank_tab"})
            return pg
        if config.SUPERLEAP_URL_MATCH in u and "/lead/records/" not in u and "/leads/records/" not in u:
            if reactive_clean and reactive_clean in u:
                fallback_pg = pg
                continue
            _ACTIVE_WORKER_PAGE = pg
            await _tag_worker_page(pg)
            structured_logger.log_event("TAB_REUSED", tab_id=f"worker_{id(pg) % 10000}", details={"reason": "non_record_crm_tab"})
            return pg

    if fallback_pg is not None and len(b_context.pages) >= 3:
        return fallback_pg

    cb_res = state_db.record_tab_open_event(
        lead_id=audit_logger.normalize_lead_id(target_lead_url) if target_lead_url else "worker_init",
        tab_id="worker_new",
    )
    if not cb_res.get("allowed", True) and b_context.pages:
        # Circuit breaker tripped — refuse spawning new tab and return existing safe fallback!
        return fallback_pg or b_context.pages[0]

    new_pg = await b_context.new_page()
    _ACTIVE_WORKER_PAGE = new_pg
    await _tag_worker_page(new_pg)
    return new_pg


async def get_or_create_reactive_sniper_page(browser) -> Page:
    """Returns the dedicated tab parked on `REACTIVATED_FILTER_URL` without spawning duplicates."""
    b_context = browser.contexts[0]
    await close_duplicate_lead_tabs(browser)
    reactive_clean = normalize_canonical_tab_url(config.REACTIVATED_FILTER_URL or "")
    if reactive_clean:
        for pg in b_context.pages:
            if not pg.is_closed() and reactive_clean in pg.url.lower():
                structured_logger.log_event("TAB_REUSED", tab_id=f"sniper_{id(pg) % 10000}", details={"reason": "reactive_board_tab"})
                return pg
    for pg in b_context.pages:
        if pg.is_closed():
            continue
        u = pg.url.lower()
        if u in ("about:blank", "chrome://newtab/", "chrome://newtab") or (
            config.SUPERLEAP_URL_MATCH in u and "/lead/records/" not in u and "/leads/records/" not in u
        ):
            structured_logger.log_event("TAB_REUSED", tab_id=f"sniper_{id(pg) % 10000}", details={"reason": "reused_for_reactive"})
            return pg
    state_db.record_tab_open_event(lead_id="reactive_board", tab_id="sniper_new")
    return await b_context.new_page()


async def wait_for_smartboard_table_ready(page: Page, timeout_sec: float = 8.0) -> None:
    """
    Waits until SuperLeap's React Smartboard table has finished mounting headers (`thead th`)
    and rendering rows (`a[href*='/lead/records/']`) or settling on an empty board.
    """
    if "superleap.com" not in page.url.lower():
        return
    deadline = time.time() + timeout_sec
    saw_headers = False
    headers_at = 0.0
    while time.time() < deadline:
        state = await page.evaluate(
            """() => {
                const ths = document.querySelectorAll('thead th, [role="columnheader"]').length;
                const links = document.querySelectorAll('tbody a[href*="/lead/records/"]').length;
                const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
                const emptyHint = bodyTxt.includes('no records') || bodyTxt.includes('no data') || bodyTxt.includes('no results');
                return { ths, links, emptyHint };
            }"""
        )
        if state.get("links", 0) > 0:
            await asyncio.sleep(0.4)
            return
        if state.get("emptyHint"):
            return
        if state.get("ths", 0) >= 4:
            if not saw_headers:
                saw_headers = True
                headers_at = time.time()
            elif time.time() - headers_at >= 2.6:
                return
        await asyncio.sleep(0.45)


async def soft_refresh_smartboard_table(page: Page) -> bool:
    """
    Clicks SuperLeap's native top-right `⟳` Smartboard refresh icon (`POST /api/v1/org/objects/lead/filter`)
    and waits for the filter API response + React table render!
    """
    try:
        async with page.expect_response(
            lambda r: "lead/filter" in r.url.lower() and r.status == 200,
            timeout=8000,
        ):
            clicked = await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll('button')).filter(b => {
                        if (b.offsetParent === null || b.disabled) return false;
                        const rect = b.getBoundingClientRect();
                        return rect.top >= 4 && rect.top <= 44 && rect.left > window.innerWidth - 130 && !b.innerText.trim() && b.querySelector('svg');
                    });
                    if (btns.length > 0) {
                        btns[btns.length - 1].click();
                        return true;
                    }
                    return false;
                }"""
            )
            if not clicked:
                return False
        await asyncio.sleep(random.uniform(0.9, 1.5))
        await wait_for_smartboard_table_ready(page, timeout_sec=5.0)
        return True
    except Exception as e:
        logger.debug(f"Soft refresh note: {e}")
        await asyncio.sleep(1.5)
        return False


async def ensure_reactivated_filter_view(page: Page, refresh_if_already_open: bool = False) -> bool:
    async with lock_screen_focus_guard(page):
        if "/login" in page.url.lower() or "accounts.google.com" in page.url.lower():
            await auto_renew_superleap_sso(page)

        if config.REACTIVATED_FILTER_URL:
            target_clean = config.REACTIVATED_FILTER_URL.split("?")[0].rstrip("/").lower()
            if target_clean not in page.url.lower():
                await page.goto(config.REACTIVATED_FILTER_URL, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(random.uniform(2.2, 3.4))
                if "/login" in page.url.lower():
                    if await auto_renew_superleap_sso(page) and target_clean not in page.url.lower():
                        await page.goto(config.REACTIVATED_FILTER_URL, wait_until="domcontentloaded", timeout=20000)
                        await asyncio.sleep(random.uniform(2.0, 3.0))
                await wait_for_smartboard_table_ready(page, timeout_sec=8.0)
            elif refresh_if_already_open:
                # Always perform a full page reload on Reactive sweeps so 100% latest server data loads!
                await page.reload(wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(random.uniform(1.8, 2.8))
                if "/login" in page.url.lower():
                    if await auto_renew_superleap_sso(page) and target_clean not in page.url.lower():
                        await page.goto(config.REACTIVATED_FILTER_URL, wait_until="domcontentloaded", timeout=20000)
                await wait_for_smartboard_table_ready(page, timeout_sec=8.0)
            else:
                await wait_for_smartboard_table_ready(page, timeout_sec=5.0)
            return True

        filter_name = config.REACTIVATED_FILTER_NAME or "Reactive"
        try:
            direct_tab = page.locator("button:visible", has_text=filter_name).first
            if await direct_tab.count() > 0:
                await direct_tab.click(timeout=2500)
                await asyncio.sleep(random.uniform(1.5, 2.5))
                return True
        except Exception as e:
            logger.debug(f"Could not switch Smartboard to '{filter_name}': {e}")

    return False


async def scrape_reactivated_leads_from_page(page: Page) -> list[dict]:
    """
    Scrapes the SuperLeap `Reactive` Smartboard table, prioritizing `PREVIOUS STAGE`
    over `STAGE` (since `STAGE` is always 'Reactivated' on this board!).
    """
    raw_rows = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const headers = Array.from(
                document.querySelectorAll('thead th, [role="columnheader"], .table-header > div')
            ).map(h => clean(h.innerText).toLowerCase());

            const rowEls = Array.from(
                document.querySelectorAll('tbody tr, [role="row"]:not(:first-child), [data-testid*="lead-row" i], .lead-row')
            );

            return rowEls.map((row, idx) => {
                const cells = Array.from(
                    row.querySelectorAll('td, [role="cell"], [role="gridcell"], .lead-cell')
                ).map(c => clean(c.innerText));

                const linkEl = row.querySelector('a[href*="/lead/records/"], a[href*="lead" i], a[href]');
                const href = linkEl ? linkEl.href.split('#')[0].split('?')[0].replace(/\\/+$/, '') : '';
                const linkText = linkEl ? clean(linkEl.innerText) : '';

                return {
                    rowIndex: idx,
                    href,
                    linkText,
                    cells,
                    fullText: clean(row.innerText),
                    headers
                };
            }).filter(r => r.fullText && r.fullText.length > 3);
        }"""
    )

    parsed_leads = []
    now = datetime.now()

    for r in raw_rows:
        headers = r.get("headers") or []
        cells = r.get("cells") or []
        if not cells and r.get("fullText"):
            cells = [part.strip() for part in r["fullText"].split("\n") if part.strip()]

        lead_name = r.get("linkText") or ""
        lead_url = r.get("href") or ""
        lead_phone = ""
        owner = ""
        current_stage = ""
        previous_stage = ""
        last_activity_raw = ""
        created_at_raw = ""

        for idx, h in enumerate(headers):
            if idx >= len(cells):
                break
            val = clean_cell_value(cells[idx])
            if not val:
                continue
            if h in ("name", "lead name", "prospect", "student") and not lead_name:
                lead_name = val
            elif "phone" in h or "mobile" in h:
                lead_phone = val
            elif h in ("owner", "assigned", "assignee", "ownername"):
                owner = clean_owner_name(val)
            elif "previous stage" in h or "prev stage" in h:
                previous_stage = val
            elif h in ("stage", "disposition", "status", "sub-disposition"):
                current_stage = val
            elif "created at" in h:
                created_at_raw = val
            elif any(k in h for k in ("last activity", "last disposition", "called", "tat")):
                last_activity_raw = val
            elif "updated at" in h and not last_activity_raw:
                last_activity_raw = val

        # Fallback heuristics for mock / non-header tables
        for cell in cells:
            if not cell:
                continue
            digits = "".join(ch for ch in cell if ch.isdigit())
            if not lead_phone and 10 <= len(digits) <= 13:
                lead_phone = cell
            if not last_activity_raw and parse_activity_age_hours(cell, now) is not None:
                last_activity_raw = cell

        if not lead_name and cells:
            lead_name = cells[0]
        if not lead_name or lead_name.lower() in ("name", "lead name", "no leads found", "loading..."):
            continue

        effective_stage = previous_stage or current_stage or "Reactivated"
        # CRITICAL: If row's current_stage is literally 'Reactivated' on live SuperLeap,
        # `UPDATED AT` is today's form-fill timestamp (0h), NOT last disposition age!
        # Set idle_hours = None on the table pass so `inspect_reactive_lead_timeline_on_page`
        # reads the TRUE `Previous Stage` + `Call Disposition Activity` age from the Lead detail page!
        if current_stage.strip().lower() == "reactivated" and "superleap.com" in lead_url.lower():
            idle_hours = None
        else:
            idle_hours = parse_activity_age_hours(last_activity_raw, now)

        parsed_leads.append(
            {
                "row_index": r["rowIndex"],
                "lead_name": lead_name,
                "lead_phone": lead_phone,
                "lead_url": lead_url,
                "current_owner": owner,
                "current_stage": current_stage,
                "previous_stage": previous_stage,
                "disposition_tag": effective_stage,
                "last_activity_raw": last_activity_raw or created_at_raw,
                "updated_at_raw": last_activity_raw,
                "created_at_raw": created_at_raw,
                "idle_hours": idle_hours,
            }
        )

    return parsed_leads


async def dismiss_superleap_non_action_overlays(page: Page) -> None:
    """
    Safe UI readiness hook before interacting with standard CRM forms.
    Preserves all native CRM modals and application controls untouched.
    """
    return None


# ============================================================================
# 4. LIVE TIMELINE INSPECTOR + REAL `Transfer Ownership` & `Comments` MODALS
# ============================================================================
async def inspect_reactive_lead_timeline_on_page(page: Page, lead: dict) -> dict:
    """
    Opens a `Reactivated` lead's detail page on SuperLeap and extracts from the `Activities` feed:
      1. `detail_owner`: Live `OwnerName` on the record
      2. `still_reactivated`: True ONLY if the lead's live stage badge is currently `Reactivated`
      3. `claimed_today_by_other`: True if another human rep ALREADY ran `Owner updated` or
         called/disposed this lead TODAY (prevents touching leads already worked today)
      4. `true_previous_stage`: Exact `Previous Stage` from `Reallocation Activity` / `Stage updated`
      5. `last_human_activity_hours`: Hours since the last human `Call Disposition Activity` or `Outbound Call`!
    """
    lead_url = lead.get("lead_url") or ""
    if not lead_url or lead_url.startswith("file:") or "127.0.0.1" in lead_url:
        # Local mock sandbox: use row metadata directly
        owner_dom, _ = await _read_posted_comments_and_owner(page)
        return {
            "detail_owner": owner_dom or lead.get("current_owner") or "",
            "claimed_today_by_other": False,
            "true_previous_stage": lead.get("previous_stage") or lead.get("disposition_tag") or "DNP 1",
            "last_human_activity_hours": lead.get("idle_hours"),
            "last_human_activity_raw": lead.get("last_activity_raw") or "",
        }

    if page.url.split("#")[0].split("?")[0].rstrip("/") != lead_url.split("#")[0].split("?")[0].rstrip("/"):
        await page.goto(lead_url, wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(random.uniform(1.1, 1.6))

    raw = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            // 1. Live Owner (`Owner > Name` OR `OwnerName`)
            let owner = '';
            const allDivs = Array.from(document.querySelectorAll('div, span'));
            for (const el of allDivs) {
                const t = clean(el.innerText);
                if ((t === 'OwnerName' || t === 'Owner > Name') && el.nextElementSibling) {
                    owner = clean(el.nextElementSibling.innerText);
                    break;
                }
            }
            // 2. Live Stage Badge sits IMMEDIATELY before `Disposition Form` in bodyLines!
            let stageBadge = '';
            const bodyLines = (document.body ? document.body.innerText : '').split('\\n').map(s => s.trim()).filter(Boolean);
            const dispIdx = bodyLines.findIndex(l => l.toLowerCase() === 'disposition form');
            if (dispIdx > 0) {
                stageBadge = bodyLines[dispIdx - 1] || '';
            }
            // 3. Main Activity Timeline lines
            const sec = Array.from(document.querySelectorAll('section, div'))
                .find(el => el.offsetParent !== null && (el.innerText || '').includes('Reset filters'));
            const lines = sec
                ? sec.innerText.split('\\n').map(s => s.trim()).filter(Boolean).slice(0, 260)
                : bodyLines.slice(0, 260);
            return { owner, stageBadge, lines };
        }"""
    )

    detail_owner = clean_owner_name(raw.get("owner") or lead.get("current_owner") or "")
    stage_badge_txt = (raw.get("stageBadge") or "").strip().lower()
    lines: list[str] = raw.get("lines") or []
    now = datetime.now()

    # Lead is still Reactivated ONLY if the live stage badge right above `Disposition Form` is `reactivated`!
    still_reactivated = True
    if stage_badge_txt:
        still_reactivated = "reactivated" in stage_badge_txt

    # Check structured Comments tabpanel for `TC` (distinguishing YOUR `TC` vs a Colleague's `TC`!)
    snap = await extract_pre_claim_dom_snapshot(page, lead)
    _, posted_comments_txt = await _read_posted_comments_and_owner(page)
    tc_rx = re.compile(getattr(config, "TC_REGEX", r"\bTC\b"), re.IGNORECASE)
    my_tc_written = False
    colleague_tc_written = False
    colleague_tc_author = ""
    for c_item in snap.get("comments") or []:
        if tc_rx.search(str(c_item.get("text") or "")):
            c_auth = str(c_item.get("author") or "")
            if c_auth and state_db.is_my_bda_name(c_auth):
                my_tc_written = True
            else:
                colleague_tc_written = True
                colleague_tc_author = c_auth or detail_owner
    if not my_tc_written and not colleague_tc_written and _comment_contains_tc(posted_comments_txt, config.CAPTURE_COMMENT_TEXT or "TC"):
        if "\nyou\n" in f"\n{posted_comments_txt.lower()}\n":
            my_tc_written = True
        else:
            colleague_tc_written = True
            colleague_tc_author = detail_owner
    tc_already_written = colleague_tc_written

    claimed_today_by_other = False
    true_prev_stage = clean_cell_value(lead.get("previous_stage") or "")
    last_human_hours: Optional[float] = None
    last_human_raw = ""

    current_date_bucket = ""
    is_today_bucket = False
    date_header_re = re.compile(
        r"^(?:Today|Yesterday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
        re.IGNORECASE,
    )

    human_call_markers = (
        "call disposition activity",
        "outbound call",
        "had a phone call activity",
        "inbound call",
    )

    for i, ln in enumerate(lines):
        if date_header_re.match(ln):
            current_date_bucket = ln
            is_today_bucket = ln.lower().startswith("today")
            continue

        # Extract true Previous Stage from EITHER `Reallocation Activity -> Previous Stage`
        # OR `Stage updated - by System Automation User -> <PrevStage> -> Reactivated`!
        if not true_prev_stage and ln.lower() == "previous stage" and i + 1 < len(lines):
            cand_st = clean_cell_value(lines[i + 1])
            if cand_st and cand_st.lower() != "reactivated":
                true_prev_stage = cand_st
        elif not true_prev_stage and ln.lower() == "stage updated":
            for j in range(i + 1, min(i + 7, len(lines))):
                if lines[j].strip().lower() == "reactivated" and j - 1 > i:
                    prev_cand = clean_cell_value(lines[j - 1])
                    if prev_cand and "system automation" not in prev_cand.lower():
                        true_prev_stage = prev_cand
                        break

        # Check if another human rep ALREADY took ownership or called/disposed TODAY!
        if is_today_bucket:
            window_3 = " ".join(lines[i : i + 4])
            if ln.lower() == "owner updated" and "system automation" not in window_3.lower():
                if not state_db.is_me(window_3):
                    claimed_today_by_other = True
            if any(m in ln.lower() for m in human_call_markers) and "system automation" not in window_3.lower():
                if not state_db.is_me(window_3):
                    claimed_today_by_other = True

        # Find most recent human Call Disposition Activity, Outbound Call, or Had a phone call Activity!
        if last_human_hours is None and any(m in ln.lower() for m in human_call_markers):
            # Combine date header + exact time line (lines[i-1]) if available for sub-day accuracy!
            time_hint = lines[i - 1] if i > 0 and re.search(r"\d{1,2}:\d{2}\s*(?:am|pm)", lines[i - 1], re.IGNORECASE) else ""
            combined_ts = f"{current_date_bucket}, {time_hint}".strip(", ")
            age_h = parse_activity_age_hours(combined_ts, now)
            if age_h is None:
                age_h = parse_activity_age_hours(current_date_bucket, now)
            if age_h is not None:
                last_human_hours = age_h
                last_human_raw = f"{combined_ts} ({ln})"

    # If lead NEVER had a human call/disposition in visible feed, fall back to Created At age (from row OR page text),
    # and if still unknown on an untouched reactive lead with 0 calls today, treat as >=168h untouched!
    if last_human_hours is None and lead.get("created_at_raw"):
        c_age = parse_activity_age_hours(lead["created_at_raw"], now)
        if c_age is not None:
            last_human_hours = c_age
            last_human_raw = f"Created {lead['created_at_raw']} (no prior calls)"
    if last_human_hours is None and not claimed_today_by_other:
        last_human_hours = 240.0
        last_human_raw = "No prior human calls in activity feed"

    return {
        "detail_owner": detail_owner,
        "still_reactivated": still_reactivated,
        "tc_already_written": tc_already_written,
        "my_tc_written": my_tc_written,
        "colleague_tc_author": colleague_tc_author,
        "claimed_today_by_other": claimed_today_by_other,
        "true_previous_stage": true_prev_stage or lead.get("disposition_tag") or "DNP 1",
        "last_human_activity_hours": last_human_hours,
        "last_human_activity_raw": last_human_raw,
    }


async def _open_comments_tab_if_present(page: Page) -> None:
    """Opens SuperLeap's right-panel `Comments` tab so activity entries mount cleanly."""
    await dismiss_superleap_non_action_overlays(page)
    try:
        ctabs = page.locator("button:visible, [role='tab']:visible", has_text="Comments")
        cnt = await ctabs.count()
        for idx in range(cnt):
            tab_el = ctabs.nth(idx)
            txt = (await tab_el.inner_text(timeout=800)).strip()
            if txt == "Comments":
                if (await tab_el.get_attribute("aria-selected")) == "true":
                    return
                try:
                    await tab_el.click(timeout=2000)
                except Exception:
                    await dismiss_superleap_non_action_overlays(page)
                    await tab_el.evaluate(
                        """el => {
                            for (const ev of ['pointerdown', 'mousedown', 'mouseup', 'click']) {
                                el.dispatchEvent(new MouseEvent(ev, { bubbles: true, cancelable: true, view: window }));
                            }
                        }"""
                    )
                await asyncio.sleep(0.75)
                break
    except Exception:
        pass


async def _read_posted_comments_and_owner(page: Page) -> tuple[str, str]:
    """
    Reads persisted `OwnerName` and posted `Comments` on both live SuperLeap and local sandbox.
    Waits briefly if the SPA is still hydrating after `page.reload()`, and reads the actual
    Comments tabpanel content (never the 'Details Comments All Leads Data' tab bar header!).
    """
    await _open_comments_tab_if_present(page)

    for attempt in range(4):
        res = await page.evaluate(
            """() => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                // 1. Owner: check sandbox `#owner-display` first, then live SuperLeap `Owner > Name` / `OwnerName`
                let owner = '';
                const mockOwner = document.querySelector('#owner-display, [data-testid="owner-select"]');
                if (mockOwner) {
                    owner = clean(mockOwner.innerText);
                } else {
                    for (const el of document.querySelectorAll('div, span')) {
                        const t = clean(el.innerText);
                        if ((t === 'OwnerName' || t === 'Owner > Name') && el.nextElementSibling) {
                            owner = clean(el.nextElementSibling.innerText);
                            break;
                        }
                    }
                }

                // 2. Posted comments text from active `All comments` `[role="tabpanel"]` (never the tablist header!)
                const mockComments = document.querySelector('#posted-comments');
                if (mockComments) {
                    return { owner, comments: mockComments.innerText || '' };
                }

                const visTabPanels = Array.from(document.querySelectorAll('[role="tabpanel"]'))
                    .filter(e => e.offsetParent !== null);
                const commPanel = visTabPanels.find(e => /all comments|no comments/i.test(e.innerText || ''))
                    || visTabPanels.find(e => !(e.innerText || '').includes('Reset filters'));
                if (commPanel) {
                    const stripped = (commPanel.innerText || '')
                        .split('\\n')
                        .map(l => l.trim())
                        .filter(l => l && !/^(all comments|no comments|no comments yet|filter comments|all|unread messages|\\d+)$/i.test(l))
                        .join('\\n');
                    return { owner, comments: stripped };
                }
                return { owner, comments: '' };
            }"""
        )
        owner_val = clean_owner_name(res.get("owner") or "")
        comments_val = res.get("comments") or ""
        if owner_val or "superleap.com" not in page.url.lower() or attempt == 3:
            if not owner_val and attempt < 3:
                await asyncio.sleep(0.9)
                await _open_comments_tab_if_present(page)
                continue
            return owner_val, comments_val
        await asyncio.sleep(0.9)
    return "", ""


def _comment_contains_tc(comments_text: str, tc_token: str) -> bool:
    if not comments_text or not tc_token:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(tc_token)}(?![A-Za-z0-9])", comments_text, re.IGNORECASE))


def evaluate_comments_for_colleague_tc(
    comments: list[dict],
    raw_comments_text: str = "",
    live_owner: str = "",
    action_intent: str = "CLAIM_REACTIVE",
    lead_id: str = "-",
    lead_url: str = "",
    lead_name: str = "-",
    log_path: Optional[str] = None,
) -> dict:
    """
    Deterministic Colleague `"TC"` Pre-Check Guard:
      - Checks active Comments tabpanel entries (`[{author, text, ts}]` + `raw_comments_text`) against `config.TC_REGEX`.
      - Triggers collision if ANY entry matching `TC_REGEX` was posted by an author not in `MY_BDA_NAMES`
        (or any prior unattributed `TC` entry when claiming/posting `TC` or when lead owner is not me).
      - Transitions `lead_states` -> `CLAIMED_BY_OTHER_TC` and logs `TC_COLLISION_SKIPPED` to `logs/events.jsonl`!
    """
    tc_rx = re.compile(getattr(config, "TC_REGEX", r"\bTC\b"), re.IGNORECASE)
    owner_is_me = state_db.is_my_bda_name(live_owner)

    matched_author = ""
    matched_snippet = ""
    collision = False

    for entry in comments or []:
        txt = " ".join(str(entry.get("text") or "").split()).strip()
        if not txt or not tc_rx.search(txt):
            continue
        author = clean_owner_name(str(entry.get("author") or ""))
        if author:
            if not state_db.is_my_bda_name(author):
                collision = True
                matched_author = author
                matched_snippet = txt[:90]
                break
            elif action_intent in ("POST_TC",):
                # Already has our own TC -> avoid posting duplicate TC
                return {"collision": False, "already_my_tc": True, "author": author, "snippet": txt[:90]}
        else:
            # Unattributed prior TC entry: block whenever claiming/posting TC or when lead is owned by another rep
            if action_intent in ("POST_TC", "CLAIM_REACTIVE", "MARK_LEAD") or not owner_is_me:
                collision = True
                matched_author = clean_owner_name(live_owner) if (live_owner and not owner_is_me) else "Colleague"
                matched_snippet = txt[:90]
                break

    if not collision and raw_comments_text and tc_rx.search(raw_comments_text):
        if action_intent in ("POST_TC", "CLAIM_REACTIVE", "MARK_LEAD") or not owner_is_me:
            for ln in raw_comments_text.splitlines():
                s_ln = " ".join(ln.split()).strip()
                if s_ln and tc_rx.search(s_ln):
                    # Check if my own name is explicitly in the same line during STAGE_DISPOSITION
                    if action_intent == "STAGE_DISPOSITION" and owner_is_me:
                        break
                    collision = True
                    matched_author = clean_owner_name(live_owner) if (live_owner and not owner_is_me) else "Colleague"
                    matched_snippet = s_ln[:90]
                    break

    if collision:
        norm_id = lead_id if (lead_id and lead_id != "-") else audit_logger.normalize_lead_id(lead_url)
        state_db.transition_lead_state(
            lead_id=norm_id,
            new_state="CLAIMED_BY_OTHER_TC",
            lead_url=lead_url,
            lead_name=lead_name,
            log_path=log_path,
        )
        structured_logger.log_event(
            event_type="TC_COLLISION_SKIPPED",
            level="WARN",
            lead_id=norm_id,
            lead_name=lead_name,
            state_to="CLAIMED_BY_OTHER_TC",
            details={
                "colleague_author": matched_author or "Colleague",
                "snippet_redacted": structured_logger.redact_pii_text(matched_snippet),
                "action_intent": action_intent,
            },
            log_path=log_path,
        )
        audit_logger.emit(
            "LOOP_C_SNIPER",
            "ABORT",
            norm_id,
            "TC_COLLISION_SKIPPED",
            f"Colleague TC detected (author={matched_author or 'Colleague'}) — aborted {action_intent}",
        )
        return {
            "collision": True,
            "already_my_tc": False,
            "author": matched_author or "Colleague",
            "snippet": matched_snippet,
        }

    return {"collision": False, "already_my_tc": False, "author": "", "snippet": ""}


async def check_colleague_tc_on_page(
    page: Page,
    lead_url: str = "",
    lead_name: str = "-",
    action_intent: str = "CLAIM_REACTIVE",
) -> dict:
    """Live DOM wrapper: reads active Comments tabpanel + structured entries and runs `evaluate_comments_for_colleague_tc`."""
    live_owner, raw_comments = await _read_posted_comments_and_owner(page)
    snap = await extract_pre_claim_dom_snapshot(page, {"lead_url": lead_url or page.url})
    return evaluate_comments_for_colleague_tc(
        comments=snap.get("comments") or [],
        raw_comments_text=raw_comments,
        live_owner=live_owner or snap.get("live_owner") or "",
        action_intent=action_intent,
        lead_id=audit_logger.normalize_lead_id(lead_url or page.url),
        lead_url=lead_url or page.url,
        lead_name=lead_name,
    )


async def post_comment_on_lead_page(page: Page, comment_text: str) -> bool:
    """
    Posts `comment_text` in the lead's Comments tab on live SuperLeap when explicitly invoked
    (with fallback to `#comment-box` on the local HTML sandbox).
    """
    # 1. Local sandbox fast-path
    mock_box = page.locator("#comment-box")
    if await mock_box.count() > 0:
        await mock_box.fill(comment_text)
        post_b = page.locator("button:has-text('Post')").first
        if await post_b.count() > 0:
            await post_b.click(timeout=2000)
        else:
            await mock_box.press("Enter")
        await asyncio.sleep(0.5)
        return True

    # 2. Live SuperLeap: Open `Comments` tab -> type into TipTap `div.ProseMirror[contenteditable="true"]` -> click `button[aria-label="Post comment"]`!
    await _open_comments_tab_if_present(page)

    prosemirror = page.locator('div.ProseMirror[contenteditable="true"]:visible, [contenteditable="true"]:visible').last
    if await prosemirror.count() == 0:
        await asyncio.sleep(0.7)
        await _open_comments_tab_if_present(page)
    if await prosemirror.count() > 0:
        try:
            await prosemirror.click(timeout=2500)
        except Exception:
            await dismiss_superleap_non_action_overlays(page)
            await prosemirror.evaluate("el => el.focus()")
        await asyncio.sleep(0.2)
        await page.keyboard.type(comment_text, delay=30)
        await asyncio.sleep(0.4)
        post_btn = page.locator('button[aria-label="Post comment"]:visible').last
        if await post_btn.count() > 0:
            try:
                await post_btn.click(timeout=2500)
            except Exception:
                await post_btn.evaluate("el => el.click()")
            await asyncio.sleep(1.2)
            return True

    # Fallback for non-ProseMirror textarea comment boxes
    composer = await page.evaluate_handle(
        """() => {
            const vis = e => e.offsetParent !== null || e.getClientRects().length > 0;
            const skipPh = /search by name|quick search|search smartboards|search fields|search user/i;
            const candidates = Array.from(
                document.querySelectorAll('textarea, [contenteditable="true"], input[type="text"], input:not([type])')
            ).filter(e => vis(e) && !e.disabled && !e.readOnly && !skipPh.test(e.getAttribute('placeholder') || ''));
            return candidates.length > 0 ? candidates[candidates.length - 1] : null;
        }"""
    )
    el = composer.as_element()
    if not el:
        return False

    await el.click(timeout=2500)
    await page.keyboard.type(comment_text, delay=30)
    await asyncio.sleep(0.4)
    post_btn = page.locator('button[aria-label*="Post comment" i]:visible, button:visible:has-text("Post")').last
    if await post_btn.count() > 0:
        await post_btn.evaluate("el => el.click()")
    else:
        await page.keyboard.press("Enter")
    await asyncio.sleep(1.1)
    return True


async def _select_owner_on_current_page(page: Page, new_owner_name: str) -> bool:
    """
    Transfers Lead Ownership to `new_owner_name`:
      - Live SuperLeap: Clicks visible `Transfer Ownership` button ➔ opens `[role="dialog"]`
        combobox ➔ types `new_owner_name` via `keyboard.type` into `input[placeholder*="Search User" i]:visible`
        (filtering Radix `cmdk` so names starting with S..Z mount into DOM!) ➔ clicks `[role="option"]` ➔
        clicks `Submit Form` (with JS fallback against floating dialer bar)!
      - Local HTML Sandbox fallback: Clicks `[data-testid="owner-select"]` ➔ clicks `[role="option"]`.
    """
    # 1. Local sandbox fast-path
    mock_trigger = page.locator("#owner-display, [data-testid='owner-select']")
    if await mock_trigger.count() > 0:
        await mock_trigger.first.click(timeout=2500)
        await asyncio.sleep(0.3)
        opt = page.get_by_role("option", name=new_owner_name, exact=False)
        if await opt.count() > 0:
            await opt.first.click(timeout=2500)
        else:
            await page.get_by_text(new_owner_name, exact=False).last.click(timeout=2500)
        await asyncio.sleep(0.5)
        return True

    # 2. Live SuperLeap `Transfer Ownership` Modal Flow
    to_btns = page.locator("button:visible", has_text="Transfer Ownership")
    if await to_btns.count() == 0:
        logger.warning("[Transfer Ownership] No visible 'Transfer Ownership' button found on page.")
        return False
    try:
        await to_btns.first.click(timeout=3500)
    except Exception:
        await to_btns.first.evaluate("el => el.click()")
    await asyncio.sleep(0.9)

    dialog = page.locator('[role="dialog"]:visible').filter(has_text="Transfer Ownership").last
    combo = dialog.locator('button[role="combobox"]').first
    if await combo.count() == 0:
        await page.keyboard.press("Escape")
        return False

    await combo.click(timeout=3000)
    await asyncio.sleep(0.6)

    # Strictly target `input[placeholder*="Search User" i]:visible` inside the Radix listbox!
    search_user = page.locator('input[placeholder*="Search User" i]:visible').first
    if await search_user.count() > 0:
        await search_user.click(timeout=2000)
        await search_user.fill("")
        await page.keyboard.type(new_owner_name, delay=35)
        await asyncio.sleep(0.7)

    opt = page.locator('[role="option"]:visible', has_text=new_owner_name).first
    if await opt.count() == 0 and config.CRM_OWNER_EMAIL:
        opt = page.locator('[role="option"]:visible', has_text=config.CRM_OWNER_EMAIL).first
    if await opt.count() == 0:
        first_tok = new_owner_name.split()[0]
        opt = page.locator('[role="option"]:visible', has_text=first_tok).first
    if await opt.count() == 0:
        logger.warning(f"[Transfer Ownership] Could not find option matching '{new_owner_name}' in Search User dropdown.")
        await page.keyboard.press("Escape")
        await page.keyboard.press("Escape")
        return False

    await opt.click(timeout=2500)
    await asyncio.sleep(0.5)

    submit_btn = dialog.get_by_role("button", name="Submit Form")
    if await submit_btn.count() > 0:
        try:
            await submit_btn.first.click(timeout=3000)
        except Exception:
            await submit_btn.first.evaluate("el => el.click()")
        # Poll up to 4.5s for React header `Owner > Name` to reflect `new_owner_name`!
        for _ in range(7):
            await asyncio.sleep(0.65)
            cur_own, _ = await _read_posted_comments_and_owner(page)
            if state_db.is_me(cur_own) or cur_own.strip().lower() == new_owner_name.strip().lower():
                return True
        return True

    await page.keyboard.press("Escape")
    return False


async def mark_tc_on_own_reactivated_lead(
    page: Page,
    lead: dict,
    run_mode: str = "FULL_AUTO",
) -> dict:
    comment_text = config.CAPTURE_COMMENT_TEXT or "TC"
    lead_url = lead.get("lead_url") or ""
    lead_name = lead.get("lead_name") or "My Lead"
    prev_url = page.url
    screenshot_path = "verified_own_tc_proof.png"

    mutation_codes: list[int] = []

    def on_resp(resp):
        if resp.request.method in ("POST", "PUT", "PATCH"):
            mutation_codes.append(resp.status)

    if not lead_url:
        return {"ok": False, "verified": False, "proof": "No direct lead URL.", "screenshot_path": ""}

    async with lock_screen_focus_guard(page):
        page.on("response", on_resp)
        try:
            if page.url.split("#")[0].split("?")[0].rstrip("/") != lead_url.split("#")[0].split("?")[0].rstrip("/"):
                await page.goto(lead_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(random.uniform(1.8, 2.6))

            await dismiss_superleap_non_action_overlays(page)
            # Colleague TC Pre-Check Guard before marking own lead
            tc_guard = await check_colleague_tc_on_page(page, lead_url=lead_url, lead_name=lead_name, action_intent="POST_TC")
            if tc_guard.get("already_my_tc"):
                return {
                    "ok": True,
                    "already_my_tc": True,
                    "verified": True,
                    "tc_verified": True,
                    "owner_verified": True,
                    "proof": f"Own '{comment_text}' already persisted in Comments",
                    "screenshot_path": "",
                }
            if tc_guard.get("collision"):
                return {
                    "ok": False,
                    "verified": False,
                    "tc_collision": True,
                    "colleague_author": tc_guard.get("author"),
                    "proof": f"TC_COLLISION_SKIPPED: Prior TC by {tc_guard.get('author')}",
                    "screenshot_path": "",
                }

            if run_mode == "NETWORK_BLOCKED":
                async def block_writes(route):
                    if route.request.method in ("POST", "PUT", "PATCH") and "superleap" in route.request.url.lower():
                        await route.abort()
                    else:
                        await route.continue_()
                await page.route("**/*", block_writes)

            posted = await post_comment_on_lead_page(page, comment_text)
            if not posted:
                return {"ok": False, "verified": False, "proof": "Could not locate Comments composer.", "screenshot_path": ""}

            await page.reload(wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(1.5)
            reloaded_owner, reloaded_comments = await _read_posted_comments_and_owner(page)
            tc_verified = _comment_contains_tc(reloaded_comments, comment_text)
            owner_ok = (not reloaded_owner) or state_db.is_me(reloaded_owner)
            http_err = any(code >= 400 for code in mutation_codes)

            if config.SAVE_LOCAL_PROOF_SCREENSHOTS:
                await page.screenshot(path=screenshot_path, full_page=False)

            api_note = telegram_formatter.summarize_http_codes(mutation_codes)
            verified = bool(tc_verified and owner_ok and not http_err and run_mode != "NETWORK_BLOCKED")
            proof = (
                f"Reload Readback: Comment '{comment_text}'={'PERSISTED' if tc_verified else 'NOT FOUND'} | "
                f"Owner='{reloaded_owner or config.CRM_OWNER_NAME}' | {api_note}"
            )
            logger.info(f"[Own Lead TC] {lead_name} -> verified={verified} ({proof})")
            return {
                "ok": True,
                "verified": verified,
                "tc_verified": tc_verified,
                "owner_verified": owner_ok,
                "proof": proof,
                "screenshot_path": screenshot_path if os.path.exists(screenshot_path) else "",
            }
        except Exception as e:
            logger.warning(f"Failed marking TC on own lead {lead_name}: {e}")
            return {"ok": False, "verified": False, "proof": f"Exception: {e}", "screenshot_path": ""}
        finally:
            page.remove_listener("response", on_resp)
            if prev_url and prev_url != page.url:
                try:
                    await page.goto(prev_url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(0.8)
                except Exception:
                    pass


async def snipe_lead_transfer_then_tc(
    page: Page,
    lead: dict,
    new_owner_name: str,
    run_mode: str = "FULL_AUTO",
    verify_tat_on_page: bool = True,
) -> dict:
    """
    Executes the exact live SuperLeap Sniping Sequence:
      1. Opens lead detail page & verifies `Previous Stage` TAT + `claimed_today_by_other == False`.
      2. Transfers Owner FIRST (`Transfer Ownership` modal -> `Search User` -> `Submit Form`)
         and verifies owner updated BEFORE posting `TC`!
      3. Posts `TC` in `Comments` tab SECOND.
      4. Reloads page (`page.reload`) to double-check BOTH persisted `OwnerName` & `TC` comment!
    """
    comment_text = config.CAPTURE_COMMENT_TEXT or "TC"
    lead_name = lead.get("lead_name") or "Target Lead"
    lead_url = lead.get("lead_url") or ""
    prev_url = page.url
    screenshot_path = "verified_snipe_proof.png"

    mutation_codes: list[int] = []

    def on_resp(resp):
        if resp.request.method in ("POST", "PUT", "PATCH"):
            mutation_codes.append(resp.status)

    if not lead_url:
        return {"ok": False, "verified": False, "proof": "No lead URL to snipe.", "screenshot_path": ""}

    async with lock_screen_focus_guard(page):
        page.on("response", on_resp)
        try:
            if page.url.split("#")[0].split("?")[0].rstrip("/") != lead_url.split("#")[0].split("?")[0].rstrip("/"):
                await page.goto(lead_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(random.uniform(2.0, 3.0))

            if verify_tat_on_page:
                tl = await inspect_reactive_lead_timeline_on_page(page, lead)
                if not tl.get("still_reactivated", True):
                    return {
                        "ok": False,
                        "verified": False,
                        "aborted_within_tat": True,
                        "proof": "Skipped: Lead stage is no longer 'Reactivated'.",
                        "screenshot_path": "",
                    }
                if tl["claimed_today_by_other"]:
                    return {
                        "ok": False,
                        "verified": False,
                        "aborted_within_tat": True,
                        "proof": f"Skipped: Another rep ({tl['detail_owner']}) already claimed/worked this lead today.",
                        "screenshot_path": "",
                    }
                recheck = evaluate_tat_eligibility(
                    disposition_tag=tl["true_previous_stage"],
                    idle_hours=tl["last_human_activity_hours"],
                    current_owner=tl["detail_owner"] or lead.get("current_owner") or "Other",
                    in_reactivated_filter=True,
                )
                if not recheck["eligible"]:
                    return {
                        "ok": False,
                        "verified": False,
                        "aborted_protected": recheck["category"] == "PROTECTED_PIPELINE",
                        "aborted_within_tat": recheck["category"] != "PROTECTED_PIPELINE",
                        "proof": f"Skipped on detail timeline check: {recheck['reason']}",
                        "screenshot_path": "",
                    }

            # MANDATORY COLLEAGUE TC PRE-CHECK + FAIL-CLOSED PRE-CLAIM CONFLICT AUDIT
            lead_id = audit_logger.normalize_lead_id(lead_url)
            tc_guard = await check_colleague_tc_on_page(
                page, lead_url=lead_url, lead_name=lead_name, action_intent="CLAIM_REACTIVE"
            )
            if tc_guard.get("collision"):
                return {
                    "ok": False,
                    "verified": False,
                    "aborted_within_tat": True,
                    "tc_collision": True,
                    "colleague_author": tc_guard.get("author"),
                    "abort_code": "TC_COLLISION_SKIPPED",
                    "proof": f"TC_COLLISION_SKIPPED: Colleague '{tc_guard.get('author')}' already posted TC",
                    "screenshot_path": "",
                }
            expected_stale_owner = lead.get("current_owner") or ""
            pre_audit = await audit_pre_claim_conflicts(page, lead, expected_stale_owner=expected_stale_owner)
            if not pre_audit["allowed"]:
                return {
                    "ok": False,
                    "verified": False,
                    "aborted_within_tat": True,
                    "abort_code": pre_audit["abort_code"],
                    "proof": f"{pre_audit['abort_code']}: {pre_audit['detail']}",
                    "screenshot_path": "",
                }

            if run_mode == "NETWORK_BLOCKED":
                async def block_writes(route):
                    if route.request.method in ("POST", "PUT", "PATCH") and "superleap" in route.request.url.lower():
                        await route.abort()
                    else:
                        await route.continue_()
                await page.route("**/*", block_writes)

            # TOCTOU Fast Double-Check right before Transfer Ownership write!
            toctou_owner, _ = await _read_posted_comments_and_owner(page)
            if (
                expected_stale_owner
                and toctou_owner
                and toctou_owner.lower() != clean_owner_name(expected_stale_owner).lower()
                and not state_db.is_me(toctou_owner)
            ):
                audit_logger.emit(
                    "LOOP_C_SNIPER",
                    "ABORT",
                    lead_id,
                    "ABORT_OWNER_CHANGED",
                    f"TOCTOU pre-write owner changed to {toctou_owner}",
                )
                return {
                    "ok": False,
                    "verified": False,
                    "aborted_within_tat": True,
                    "abort_code": "ABORT_OWNER_CHANGED",
                    "proof": f"ABORT_OWNER_CHANGED: Owner changed to {toctou_owner} right before transfer",
                    "screenshot_path": "",
                }

            # Step 1: Transfer Owner FIRST
            owner_clicked = await _select_owner_on_current_page(page, new_owner_name)
            if not owner_clicked:
                return {
                    "ok": False,
                    "verified": False,
                    "proof": "Could not complete 'Transfer Ownership' modal.",
                    "screenshot_path": "",
                }
            audit_logger.emit("LOOP_C_SNIPER", "ACTION", lead_id, "OWNER_TRANSFER", f"Transferred owner to {new_owner_name}")

            if run_mode != "NETWORK_BLOCKED":
                immediate_owner, _ = await _read_posted_comments_and_owner(page)
                if immediate_owner and not state_db.is_me(immediate_owner) and immediate_owner.lower() != new_owner_name.lower():
                    return {
                        "ok": False,
                        "verified": False,
                        "proof": (
                            f"Owner transfer did not stick (still '{immediate_owner}'). "
                            f"Aborted BEFORE posting '{comment_text}' so other rep's TAT is untouched."
                        ),
                        "screenshot_path": "",
                    }

            # TOCTOU Fast Final Comment Check right before posting `TC`!
            post_check = await extract_pre_claim_dom_snapshot(page, lead)
            tc_race = evaluate_pre_claim_conflict_data(
                reactivated_at=pre_audit.get("reactivated_at") or post_check.get("reactivated_at"),
                comments=post_check.get("comments") or [],
                ownership_events=[],
                live_owner=expected_stale_owner or "Other",
                expected_stale_owner="",
                comments_loaded=post_check.get("comments_loaded", True),
            )
            if not tc_race["allowed"] and tc_race["abort_code"] == "ABORT_TC_EXISTS":
                audit_logger.emit("LOOP_C_SNIPER", "ABORT", lead_id, "ABORT_TC_EXISTS", f"TOCTOU pre-comment race: {tc_race['detail']}")
                return {
                    "ok": False,
                    "verified": False,
                    "aborted_within_tat": True,
                    "abort_code": "ABORT_TC_EXISTS",
                    "proof": f"ABORT_TC_EXISTS: {tc_race['detail']}",
                    "screenshot_path": "",
                }

            # Step 2: Mark `TC` in `Comments` AFTER taking over the lead!
            tc_clicked = await post_comment_on_lead_page(page, comment_text)
            if tc_clicked:
                audit_logger.emit("LOOP_C_SNIPER", "ACTION", lead_id, "COMMENT_TC", f"Posted '{comment_text}' comment")

            # Step 3: DOUBLE-CHECK via Page Reload + Fresh DOM Readback + Screenshot
            await page.reload(wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(1.5)
            persisted_owner, persisted_comments = await _read_posted_comments_and_owner(page)

            owner_verified = (
                state_db.is_me(persisted_owner)
                or persisted_owner.strip().lower() == new_owner_name.strip().lower()
            )
            tc_verified = _comment_contains_tc(persisted_comments, comment_text)
            http_err = any(code >= 400 for code in mutation_codes)

            if config.SAVE_LOCAL_PROOF_SCREENSHOTS:
                await page.screenshot(path=screenshot_path, full_page=False)

            api_note = telegram_formatter.summarize_http_codes(mutation_codes)
            verified = bool(owner_verified and tc_verified and not http_err and run_mode != "NETWORK_BLOCKED")
            proof = (
                f"Reload Readback: Owner='{persisted_owner}' ({'OK' if owner_verified else 'MISMATCH'}) | "
                f"Comment '{comment_text}'={'PERSISTED' if tc_verified else ('POSTED_UNVERIFIED' if tc_clicked else 'MISSING')} | {api_note}"
            )
            logger.info(f"[Lead Snipe] {lead_name} -> verified={verified} ({proof})")
            audit_logger.emit(
                "LOOP_C_SNIPER",
                "ACTION" if verified else "WARN",
                lead_id,
                "SNIPE_VERIFIED" if verified else "SNIPE_UNVERIFIED",
                proof,
            )
            return {
                "ok": bool(owner_clicked and tc_clicked),
                "verified": verified,
                "owner_verified": owner_verified,
                "tc_verified": tc_verified,
                "persisted_owner": persisted_owner,
                "proof": proof,
                "screenshot_path": screenshot_path if os.path.exists(screenshot_path) else "",
            }
        except Exception as e:
            logger.warning(f"Could not snipe lead on detail page for {lead_name}: {e}")
            return {"ok": False, "verified": False, "proof": f"Detail snipe error: {e}", "screenshot_path": ""}
        finally:
            page.remove_listener("response", on_resp)
            if prev_url and prev_url != page.url:
                try:
                    await page.goto(prev_url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(random.uniform(1.0, 1.8))
                except Exception:
                    pass


async def change_lead_owner_on_superleap(page: Page, lead: dict, new_owner_name: str) -> bool:
    res = await snipe_lead_transfer_then_tc(
        page, lead, new_owner_name, run_mode="FULL_AUTO", verify_tat_on_page=False
    )
    return bool(res.get("ok"))


async def inspect_single_targeted_lead_page(page: Page, lead_url: str) -> Optional[dict]:
    try:
        tl = await inspect_reactive_lead_timeline_on_page(page, {"lead_url": lead_url})
        lead_name = (await page.title()).split("|")[0].strip() or "Targeted Lead"
        return {
            "row_index": -1,
            "lead_name": lead_name,
            "lead_phone": "",
            "lead_url": lead_url,
            "current_owner": tl["detail_owner"],
            "previous_stage": tl["true_previous_stage"],
            "disposition_tag": tl["true_previous_stage"],
            "last_activity_raw": tl["last_human_activity_raw"],
            "idle_hours": tl["last_human_activity_hours"],
            "claimed_today_by_other": tl["claimed_today_by_other"],
        }
    except Exception as e:
        logger.debug(f"Could not inspect targeted lead {lead_url}: {e}")
        return None





# ============================================================================
# 5. MAIN 5-MINUTE REACTIVE ACQUIRER SWEEP ORCHESTRATOR
# ============================================================================
async def run_reactivated_sniper_sweep(
    auto_claim: bool = False,
    auto_tc_own: Optional[bool] = None,
    run_mode: str = "STAGE_AND_SCREENSHOT",
    sheets_pusher: Optional[Callable[[dict], dict]] = None,
) -> dict:
    state_db.init_db()
    if auto_tc_own is None:
        auto_tc_own = bool(auto_claim and config.AUTO_TC_OWN_REACTIVATED)

    notifications: list[str] = []
    action_receipts: list[dict] = []

    summary = {
        "scanned_count": 0,
        "targeted_checked": 0,
        "stolen_alerts": [],
        "captured_leads": [],
        "own_tc_marked": [],
        "eligible_to_claim": [],
        "my_reactivated_leads": [],
        "reactive_pick_alerts": [],
        "skipped_protected": 0,
        "skipped_within_tat": 0,
        "notifications": notifications,
        "action_receipts": action_receipts,
    }

    await asyncio.to_thread(ensure_chrome_cdp_running)
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(config.CDP_URL)

        all_sl_pages = [
            pg for ctx in browser.contexts for pg in ctx.pages
            if config.SUPERLEAP_URL_MATCH in pg.url.lower() or "accounts.google.com" in pg.url.lower()
        ]
        if all_sl_pages and all(
            ("/login" in pg.url.lower() or "accounts.google.com" in pg.url.lower()) for pg in all_sl_pages
        ):
            renewed = await auto_renew_superleap_sso(all_sl_pages[0])
            if not renewed:
                summary["needs_login"] = True
                return summary
        if not all_sl_pages:
            # Open Reactive Smartboard directly in isolated Chrome and sign in if needed
            init_pg = browser.contexts[0].pages[0] if browser.contexts[0].pages else await browser.contexts[0].new_page()
            await init_pg.goto(config.REACTIVATED_FILTER_URL or "https://app.superleap.com", wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(2.5)
            if "/login" in init_pg.url.lower():
                if not await auto_renew_superleap_sso(init_pg):
                    summary["needs_login"] = True
                    return summary

        target_page = await get_or_create_reactive_sniper_page(browser)

        # Reload & Scrape ONLY the Pre-Built `Reactive` Smartboard (never snipe off-board leads!)
        sweep_t0 = time.perf_counter()
        audit_logger.audit_log.set_activity_state("RUNNING: Loop C", "Scanning Reactive Smartboard")
        audit_logger.emit("LOOP_C_SNIPER", "INFO", "-", "SWEEP_START", "Reloading Reactive Smartboard")
        await ensure_reactivated_filter_view(target_page, refresh_if_already_open=True)
        filter_leads = await scrape_reactivated_leads_from_page(target_page)
        summary["targeted_checked"] = 0
        audit_logger.emit(
            "LOOP_C_SNIPER",
            "INFO",
            "-",
            "BOARD_SCRAPED",
            f"Found {len(filter_leads)} row(s) on Reactive Smartboard",
            duration_ms=int((time.perf_counter() - sweep_t0) * 1000),
        )

        seen_urls = set()
        leads = []
        for item in filter_leads:
            key = (item.get("lead_url") or item.get("lead_name") or "").lower()
            if key and key not in seen_urls:
                seen_urls.add(key)
                leads.append(item)

        summary["scanned_count"] = len(leads)
        snipes_this_sweep = 0

        for lead in leads:
            lead_name = lead["lead_name"]
            lead_url = lead["lead_url"]
            lead_phone = lead["lead_phone"]
            owner = lead["current_owner"]
            row_stage = (lead.get("current_stage") or "").strip()
            tag = lead["disposition_tag"]
            board_updated_sig = lead.get("updated_at_raw") or lead["last_activity_raw"]
            raw_time = lead["last_activity_raw"]
            idle_hrs = lead["idle_hours"]
            is_live_superleap = "superleap.com" in (lead_url or "").lower()

            # Check state & ownership transition first for the configured CRM_OWNER_NAME
            pre_state = state_db.evaluate_and_update_lead_state(
                lead_name=lead_name,
                lead_url=lead_url,
                lead_phone=lead_phone,
                current_owner=owner,
                disposition_tag=tag,
                last_activity_raw=raw_time,
                idle_hours=idle_hrs,
            )
            if pre_state["transition"] == "STOLEN_FROM_ME":
                if state_db.is_me(pre_state.get("previous_owner")) and owner and not state_db.is_me(owner):
                    # Check if thief actually called or posted TC; if YOUR TC is already on the lead and thief didn't call/TC, AUTO-RECLAIM!
                    reclaimed_ok = False
                    if is_live_superleap and auto_claim and row_stage.lower() == "reactivated" and lead_url:
                        tl_stolen = await inspect_reactive_lead_timeline_on_page(target_page, lead)
                        await ensure_reactivated_filter_view(target_page, refresh_if_already_open=False)
                        if tl_stolen.get("my_tc_written") and not tl_stolen.get("tc_already_written"):
                            # Direct owner transfer back to you (your TC is already posted!)
                            await target_page.goto(lead_url, wait_until="domcontentloaded", timeout=20000)
                            await asyncio.sleep(1.2)
                            if await _select_owner_on_current_page(target_page, config.CRM_OWNER_NAME):
                                reclaimed_ok = True
                                state_db.record_my_active_lead(lead_name=lead_name, lead_url=lead_url, actual_owner=config.CRM_OWNER_NAME)
                            await ensure_reactivated_filter_view(target_page, refresh_if_already_open=False)

                    stolen_lid = audit_logger.normalize_lead_id(lead_url, pre_state["lead_key"])
                    summary["stolen_alerts"].append(lead)
                    audit_logger.emit(
                        "LOOP_C_SNIPER",
                        "ACTION" if reclaimed_ok else "WARN",
                        stolen_lid,
                        "STOLEN_RECLAIMED" if reclaimed_ok else "STOLEN_ALERT",
                        f"Owner changed from {config.CRM_OWNER_NAME} to {owner} ({'Auto-Reclaimed' if reclaimed_ok else 'Alerted'})",
                    )
                    msg_stolen = (
                        f"[STOLEN -> AUTO-RECLAIMED] {lead_name}\n"
                        f"{owner} took your TC-protected lead; ownership restored to {config.CRM_OWNER_NAME}.\n"
                        f"Link: {telegram_formatter.short_url(lead_url)}"
                        if reclaimed_ok
                        else telegram_formatter.format_stolen_alert(
                            lead_name=lead_name,
                            my_name=config.CRM_OWNER_NAME,
                            new_owner=owner,
                            prev_stage=tag,
                            lead_url=lead_url,
                        )
                    )
                    notifications.append(msg_stolen)
                    summary.setdefault("stolen_receipts", []).append(
                        {
                            "lead_id": stolen_lid,
                            "lead_name": lead_name,
                            "lead_url": lead_url,
                            "text": msg_stolen,
                        }
                    )
                continue

            # On live SuperLeap, skip rows whose `STAGE` column already moved out of `Reactivated`
            # (e.g., already dispositioned to `Follow-up 1`, `Qualified`, `DNP 1`, `New`) in 0ms!
            if is_live_superleap and row_stage and row_stage.lower() != "reactivated":
                summary["skipped_within_tat"] += 1
                continue

            # Permanent Today-Exclusion check keyed by `board_updated_sig` (0ms skip on subsequent 60s sweeps!)
            excl_reason = state_db.is_reactive_lead_excluded_today(lead_url, board_updated_sig)
            if excl_reason and not state_db.is_me(owner):
                summary["skipped_within_tat"] += 1
                continue

            # On live SuperLeap Reactive board, inspect detail timeline (checking status, TC, owner, & latest call!)
            if not state_db.is_me(owner) and idle_hrs is None and lead_url:
                tl_info = await inspect_reactive_lead_timeline_on_page(target_page, lead)
                await ensure_reactivated_filter_view(target_page, refresh_if_already_open=False)

                owner = tl_info["detail_owner"] or owner
                tag = tl_info["true_previous_stage"] or tag
                idle_hrs = tl_info["last_human_activity_hours"]
                raw_time = tl_info["last_human_activity_raw"] or raw_time
                lead["current_owner"] = owner
                lead["disposition_tag"] = tag
                lead["idle_hours"] = idle_hrs
                lead["last_activity_raw"] = raw_time
                lead["claimed_today_by_other"] = tl_info["claimed_today_by_other"]
                lead["still_reactivated"] = tl_info.get("still_reactivated", True)
                lead["tc_already_written"] = tl_info.get("tc_already_written", False)

                # Permanently exclude for the rest of today using `board_updated_sig` so it NEVER re-opens every 60s!
                norm_lid = audit_logger.normalize_lead_id(lead_url)
                ts_now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                if not lead["still_reactivated"]:
                    state_db.exclude_reactive_lead_today(lead_url, "Stage already progressed out of Reactivated", board_updated_sig)
                    summary["skipped_within_tat"] += 1
                    continue
                if lead["tc_already_written"]:
                    col_name = tl_info.get("colleague_tc_author") or owner or "Colleague"
                    state_db.transition_lead_state(norm_lid, "CLAIMED_BY_OTHER_TC", lead_url=lead_url, lead_name=lead_name)
                    structured_logger.log_event(
                        "TC_COLLISION_SKIPPED",
                        level="WARN",
                        lead_id=norm_lid,
                        lead_name=lead_name,
                        state_to="CLAIMED_BY_OTHER_TC",
                        details={"colleague_author": col_name, "action_intent": "REACTIVE_SCAN"},
                    )
                    # Only send colleague reactive-pick visibility during overnight hours so daytime stays clutter-free!
                    if state_db.is_in_disp_bot_quiet_hours():
                        ev_hash = f"colleague_tc_{datetime.now().strftime('%Y-%m-%d')}_{col_name.lower().replace(' ', '_')}"
                        summary["reactive_pick_alerts"].append(
                            {
                                "lead_id": norm_lid,
                                "lead_name": lead_name,
                                "reactive_event_hash": ev_hash,
                                "text": telegram_formatter.format_reactive_pick_visibility(
                                    lead_name=lead_name,
                                    lead_id=norm_lid,
                                    picked_by=f"Colleague ({col_name})",
                                    action_detail="TC posted in Comments",
                                    ts_str=ts_now_str,
                                    lead_url=lead_url,
                                ),
                            }
                        )
                    state_db.exclude_reactive_lead_today(lead_url, "TC already written in comments", board_updated_sig)
                    summary["skipped_within_tat"] += 1
                    continue
                if lead["claimed_today_by_other"]:
                    if state_db.is_in_disp_bot_quiet_hours():
                        ev_hash = f"colleague_claim_{datetime.now().strftime('%Y-%m-%d')}_{(owner or 'colleague').lower().replace(' ', '_')}"
                        summary["reactive_pick_alerts"].append(
                            {
                                "lead_id": norm_lid,
                                "lead_name": lead_name,
                                "reactive_event_hash": ev_hash,
                                "text": telegram_formatter.format_reactive_pick_visibility(
                                    lead_name=lead_name,
                                    lead_id=norm_lid,
                                    picked_by=f"Colleague ({owner or 'Other'})",
                                    action_detail="Claimed/worked today",
                                    ts_str=ts_now_str,
                                    lead_url=lead_url,
                                ),
                            }
                        )
                    state_db.exclude_reactive_lead_today(lead_url, f"Claimed/called today by {owner}", board_updated_sig)
                    summary["skipped_within_tat"] += 1
                    continue
                chk = evaluate_tat_eligibility(tag, idle_hrs, owner or "Other", in_reactivated_filter=True)
                if not chk["eligible"]:
                    state_db.exclude_reactive_lead_today(lead_url, chk["reason"], board_updated_sig)
                    if chk["category"] == "PROTECTED_PIPELINE":
                        summary["skipped_protected"] += 1
                    else:
                        summary["skipped_within_tat"] += 1
                    continue

            state_res = state_db.evaluate_and_update_lead_state(
                lead_name=lead_name,
                lead_url=lead_url,
                lead_phone=lead_phone,
                current_owner=owner,
                disposition_tag=tag,
                last_activity_raw=raw_time,
                idle_hours=idle_hrs,
            )
            lead_key = state_res["lead_key"]
            short_id = state_res["short_id"]

            # CASE 2: Your own lead is Reactive -> Automatically Mark `TC` in Comments (Never ask user to tap manually when auto_tc_own is ON!)
            if state_res["owned_by_me_now"]:
                if state_db.should_mark_tc_on_own_lead(lead_key, cooldown_hours=12.0):
                    summary["my_reactivated_leads"].append(lead)
                    if auto_tc_own and lead_url:
                        tc_res = await mark_tc_on_own_reactivated_lead(target_page, lead, run_mode=run_mode)
                        if not tc_res.get("ok") and not tc_res.get("tc_collision"):
                            await asyncio.sleep(1.2)
                            tc_res = await mark_tc_on_own_reactivated_lead(target_page, lead, run_mode=run_mode)
                        if tc_res.get("already_my_tc"):
                            state_db.mark_own_lead_tc_done(lead_key)
                            continue
                        if tc_res.get("ok"):
                            state_db.mark_own_lead_tc_done(lead_key)
                            v_status = (
                                "BLOCKED_DRYRUN"
                                if run_mode == "NETWORK_BLOCKED"
                                else ("VERIFIED" if tc_res.get("verified") else "MISMATCH")
                            )
                            state_db.log_bot_action(
                                loop_source="LOOP_C_OWN_TC",
                                action_type="OWN_REACTIVATED_TC",
                                lead_name=lead_name,
                                lead_url=lead_url,
                                lead_phone=lead_phone,
                                summary=f"Own lead reactive -> Marked '{config.CAPTURE_COMMENT_TEXT}'",
                                run_mode=run_mode,
                                verified_status=v_status,
                                verification_proof=tc_res.get("proof", ""),
                                sheets_status="SKIPPED",
                            )
                            summary["own_tc_marked"].append(lead)
                            action_receipts.append(
                                {
                                    "type": "OWN_TC",
                                    "lead_name": lead_name,
                                    "lead_url": lead_url,
                                    "short_id": short_id,
                                    "verified": tc_res.get("verified", False),
                                    "screenshot_path": tc_res.get("screenshot_path", ""),
                                    "caption": telegram_formatter.format_own_tc_receipt(
                                        lead_name=lead_name,
                                        prev_stage=tag,
                                        verified=bool(tc_res.get("verified")),
                                        tc_token=config.CAPTURE_COMMENT_TEXT,
                                        lead_url=lead_url,
                                    ),
                                }
                            )
                            continue
                        if tc_res.get("tc_collision"):
                            state_db.exclude_reactive_lead_today(lead_url, tc_res.get("proof") or "Colleague TC", board_updated_sig)
                            continue
                        # Transient UI hiccup with auto_tc_own=True: log silently and let next 60s sweep auto-retry (never nag user with manual TC prompt!)
                        logger.warning(f"[Own Lead TC] Will auto-retry {lead_name} on next 60s tick ({tc_res.get('proof')})")
                        continue

                    own_sig = f"own_reactive:{datetime.now().strftime('%Y-%m-%d')}"
                    if state_res["last_notified_event"] != own_sig:
                        state_db.mark_notified(lead_key, own_sig)
                        action_receipts.append(
                            {
                                "type": "OWN_TC_PROMPT",
                                "lead_name": lead_name,
                                "lead_url": lead_url,
                                "short_id": short_id,
                                "verified": False,
                                "screenshot_path": "",
                                "button_callback": f"OWN_TC:{short_id}",
                                "button_label": f"⚡ Mark {config.CAPTURE_COMMENT_TEXT} on My Lead Now",
                                "caption": (
                                    f"🔔 **YOUR LEAD IS REACTIVE!**\n"
                                    f"• **Lead:** [{lead_name}]({lead_url or '#'})\n"
                                    f"• **Previous Stage:** `{tag}`\n"
                                    f"👇 _Tap below to mark `{config.CAPTURE_COMMENT_TEXT}` & verify._"
                                ),
                            }
                        )
                continue

            # CASE 3: Skip if another rep ALREADY claimed/worked this lead today!
            if lead.get("claimed_today_by_other"):
                summary["skipped_within_tat"] += 1
                continue

            # CASE 4: Evaluate TAT rules (`Follow-up 1` = 7d, all other non-Converted = 1d!)
            tat_eval = evaluate_tat_eligibility(
                disposition_tag=tag,
                idle_hours=idle_hrs,
                current_owner=owner,
                in_reactivated_filter=True,
            )

            if tat_eval["category"] == "PROTECTED_PIPELINE":
                summary["skipped_protected"] += 1
                continue

            if not tat_eval["eligible"]:
                summary["skipped_within_tat"] += 1
                continue

            # Out-of-TAT -> Snipe AUTOMATICALLY (Transfer Owner FIRST -> Mark TC SECOND -> Reload Verify)
            if (
                auto_claim
                and snipes_this_sweep < config.MAX_SNIPES_PER_SWEEP
                and config.CRM_OWNER_NAME
                and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME
            ):
                snipe_res = await snipe_lead_transfer_then_tc(
                    target_page,
                    lead,
                    config.CRM_OWNER_NAME,
                    run_mode=run_mode,
                    verify_tat_on_page=False,  # already verified above if live!
                )
                # Automatic 1x retry if transient UI lag occurred:
                # If Step 1 already transferred ownership to us and only Step 2 (`TC`) missed, complete `TC` directly!
                if not snipe_res.get("ok") and not snipe_res.get("aborted_within_tat") and not snipe_res.get("aborted_protected"):
                    logger.info(f"[Lead Snipe] Retrying {lead_name} once after UI hiccup ({snipe_res.get('proof')})...")
                    await asyncio.sleep(1.5)
                    if snipe_res.get("owner_verified") or state_db.is_me(snipe_res.get("persisted_owner") or ""):
                        tc_followup = await mark_tc_on_own_reactivated_lead(target_page, lead, run_mode=run_mode)
                        if tc_followup.get("ok"):
                            snipe_res = {
                                "ok": True,
                                "verified": bool(tc_followup.get("verified")),
                                "owner_verified": True,
                                "tc_verified": bool(tc_followup.get("tc_verified")),
                                "persisted_owner": config.CRM_OWNER_NAME,
                                "proof": tc_followup.get("proof") or "Owner + TC verified on retry",
                                "screenshot_path": tc_followup.get("screenshot_path") or "",
                            }
                    else:
                        snipe_res = await snipe_lead_transfer_then_tc(
                            target_page,
                            lead,
                            config.CRM_OWNER_NAME,
                            run_mode=run_mode,
                            verify_tat_on_page=True,
                        )

                if snipe_res.get("ok"):
                    snipes_this_sweep += 1
                    state_db.log_capture_event(
                        lead_key=lead_key,
                        lead_name=lead_name,
                        lead_url=lead_url,
                        from_owner=owner,
                        to_owner=config.CRM_OWNER_NAME,
                        disposition_tag=tag,
                        reason=tat_eval["reason"],
                    )

                    sheets_status = "SKIPPED"
                    if sheets_pusher and run_mode != "NETWORK_BLOCKED":
                        try:
                            sh_res = await asyncio.to_thread(
                                sheets_pusher,
                                {
                                    "lead_name": lead_name,
                                    "lead_phone": lead_phone,
                                    "lead_url": lead_url,
                                    "disposition": f"Sniped ({tag})",
                                    "follow_up_date": "Today",
                                    "crm_notes": config.CAPTURE_COMMENT_TEXT,
                                    "personal_notes": f"Auto-sniped from {owner or 'Unassigned'} ({tat_eval['reason']})",
                                    "is_vc_booked": False,
                                    "vc_time": "",
                                },
                            )
                            sheets_status = "SKIPPED" if sh_res.get("skipped") else "LOGGED"
                        except Exception as sh_err:
                            sheets_status = f"ERROR ({sh_err})"

                    v_status = (
                        "BLOCKED_DRYRUN"
                        if run_mode == "NETWORK_BLOCKED"
                        else ("VERIFIED" if snipe_res.get("verified") else "MISMATCH")
                    )
                    state_db.log_bot_action(
                        loop_source="LOOP_C_SNIPE",
                        action_type="LEAD_SNIPED",
                        lead_name=lead_name,
                        lead_url=lead_url,
                        lead_phone=lead_phone,
                        summary=f"Owner ({owner} -> {config.CRM_OWNER_NAME}) + '{config.CAPTURE_COMMENT_TEXT}'",
                        run_mode=run_mode,
                        verified_status=v_status,
                        verification_proof=snipe_res.get("proof", ""),
                        sheets_status=sheets_status,
                    )
                    summary["captured_leads"].append(lead)
                    action_receipts.append(
                        {
                            "type": "SNIPED",
                            "lead_name": lead_name,
                            "lead_url": lead_url,
                            "short_id": short_id,
                            "verified": snipe_res.get("verified", False),
                            "screenshot_path": snipe_res.get("screenshot_path", ""),
                            "caption": telegram_formatter.format_snipe_receipt(
                                lead_name=lead_name,
                                from_owner=owner or "Other",
                                prev_stage=tag,
                                idle_label=f"{idle_hrs:.1f}h" if idle_hrs is not None else "out-of-TAT",
                                verified=bool(snipe_res.get("verified")),
                                tc_token=config.CAPTURE_COMMENT_TEXT,
                                lead_url=lead_url,
                            ),
                        }
                    )
                    continue
                else:
                    # NEVER send human-approval prompt when `auto_claim=True`! Log diagnostic & continue cleanly.
                    logger.warning(f"[Lead Snipe] Auto-snipe skipped/failed for {lead_name}: {snipe_res.get('proof')}")
                    continue

            # Watch-Only Mode (`auto_claim=False` ONLY): send 1-tap prompt
            eligible_sig = f"eligible:{(owner or '').lower()}:{tag.lower()}"
            if state_res["last_notified_event"] != eligible_sig:
                state_db.mark_notified(lead_key, eligible_sig)
                summary["eligible_to_claim"].append(lead)
                action_receipts.append(
                    {
                        "type": "ELIGIBLE_PROMPT",
                        "lead_name": lead_name,
                        "lead_url": lead_url,
                        "short_id": short_id,
                        "verified": False,
                        "screenshot_path": "",
                        "button_callback": f"SNIPE_NOW:{short_id}",
                        "button_label": f"🎯 Snipe Now (Transfer Owner + {config.CAPTURE_COMMENT_TEXT})",
                        "caption": telegram_formatter.enforce_compact_limit(
                            f"[ELIGIBLE] {lead_name} ({tag})\n"
                            f"Owner: {owner or 'Other'} | {tat_eval['reason']}\n"
                            f"Link: {telegram_formatter.short_url(lead_url)}",
                            max_lines=3,
                        ),
                    }
                )

    audit_logger.emit(
        "LOOP_C_SNIPER",
        "INFO",
        "-",
        "SWEEP_DONE",
        f"Scanned {summary['scanned_count']} | Sniped {len(summary['captured_leads'])} | OwnTC {len(summary['own_tc_marked'])} | Skipped {summary['skipped_within_tat'] + summary['skipped_protected']}",
        duration_ms=int((time.perf_counter() - sweep_t0) * 1000),
    )
    audit_logger.audit_log.set_activity_state("IDLE", "Reactive sweep complete")
    return summary
