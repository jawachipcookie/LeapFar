r"""
Google Account SSO Session Recovery & Fail-Closed Auth Guard (`auth_manager.py`)
--------------------------------------------------------------------------------
Handles automatic Google Account Chooser click-through for SuperLeap and Dora
using the user's persistent Chrome profile (`ChromeSuperleapProfile`).

Security & Compliance Guarantees:
  - NEVER stores or types plaintext Google passwords.
  - NEVER bypasses 2FA/MFA, CAPTCHA, or security challenges.
  - If Google asks for password, 2FA, or CAPTCHA, fails closed immediately,
    pauses that portal's loop, and emits 1 compact deduplicated Telegram alert:
      `[AUTH NEEDED] Dora/SuperLeap session requires 1-time Google login on PC. Automation paused until signed in.`
  - Automatically clears the pause state once the session cookie becomes active again.
"""

import asyncio
import logging
import random
from datetime import datetime
from typing import Any, Callable, Optional

import audit_logger
import config
import state_db
import telegram_formatter

logger = logging.getLogger("LeapFar.AuthManager")

# Per-(rep, portal) auth pause state & consecutive failure counter for circuit breaker
_PORTAL_PAUSED: dict[tuple[str, str], dict[str, Any]] = {}
_CONSECUTIVE_AUTH_FAILS: dict[tuple[str, str], int] = {}


def is_portal_auth_paused(portal: str, rep_name: str = "") -> bool:
    key = ((rep_name or config.REP_NAME or "PrimaryRep").strip().lower(), portal.strip().lower())
    return bool(_PORTAL_PAUSED.get(key, {}).get("paused"))


def clear_portal_auth_pause(portal: str, rep_name: str = "") -> None:
    key = ((rep_name or config.REP_NAME or "PrimaryRep").strip().lower(), portal.strip().lower())
    _PORTAL_PAUSED.pop(key, None)
    _CONSECUTIVE_AUTH_FAILS[key] = 0


def record_portal_auth_failure(portal: str, rep_name: str = "", reason: str = "") -> dict[str, Any]:
    key = ((rep_name or config.REP_NAME or "PrimaryRep").strip().lower(), portal.strip().lower())
    cnt = _CONSECUTIVE_AUTH_FAILS.get(key, 0) + 1
    _CONSECUTIVE_AUTH_FAILS[key] = cnt
    _PORTAL_PAUSED[key] = {
        "paused": True,
        "reason": reason,
        "since": datetime.now().isoformat(timespec="seconds"),
        "failures": cnt,
    }
    return {"paused": True, "consecutive_failures": cnt, "circuit_tripped": cnt >= 3}


async def detect_google_challenge_screen(page) -> str:
    """
    Detects whether `page` is currently showing a Google password prompt, 2FA/MFA challenge,
    or CAPTCHA screen. Returns a short human-readable reason string if so, else empty string.
    """
    try:
        if page.is_closed():
            return ""
        url_low = (page.url or "").lower()
        if any(
            tok in url_low
            for tok in (
                "/challenge/",
                "signin/v2/challenge",
                "signin/challenge",
                "challenge/pwd",
                "challenge/totp",
                "challenge/dp",
                "challenge/ipp",
                "captcha",
            )
        ):
            return "Google 2FA/password challenge"

        reason = await page.evaluate(
            """() => {
                const isVis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const pwd = document.querySelector('input[type="password"]');
                if (isVis(pwd)) return 'Google password prompt';
                const otp = document.querySelector('input[name="totpPin"], input[id*="totp" i], input[aria-label*="code" i][type="tel"]');
                if (isVis(otp)) return 'Google 2FA verification prompt';
                const cap = document.querySelector('iframe[src*="recaptcha"], #captchaimg, [id*="captcha" i], [data-testid*="captcha" i]');
                if (isVis(cap)) return 'Google CAPTCHA prompt';
                const txt = (document.body ? document.body.innerText : '').toLowerCase();
                if (
                    txt.includes('2-step verification') ||
                    txt.includes('verify it’s you') ||
                    txt.includes("verify it's you") ||
                    txt.includes('enter your password') ||
                    txt.includes('check your phone')
                ) {
                    return 'Google 2FA/password verification required';
                }
                return '';
            }"""
        )
        return str(reason or "")
    except Exception:
        return ""


async def complete_google_account_chooser(page, google_email: str) -> dict[str, Any]:
    """
    If `page` is on `accounts.google.com` (or a mock Google chooser page), automatically clicks
    the matching already-signed-in account tile for `google_email` and optional OAuth `Continue`.
    Immediately fails closed (`needs_manual_auth=True`) on any password/2FA/CAPTCHA challenge.
    """
    email = (google_email or "").strip()
    if not email:
        return {"ok": False, "needs_manual_auth": True, "reason": "GOOGLE_ACCOUNT_EMAIL not set"}

    for _ in range(4):
        if page.is_closed():
            return {"ok": True, "needs_manual_auth": False, "reason": "OAuth popup closed after auth"}

        challenge = await detect_google_challenge_screen(page)
        if challenge:
            logger.warning(f"Auth fail-closed: {challenge}")
            return {"ok": False, "needs_manual_auth": True, "reason": challenge}

        # Check if we already navigated back away from Google sign-in
        url_low = (page.url or "").lower()
        is_google_chooser_dom = await page.evaluate(
            """() => Boolean(
                document.querySelector('[data-identifier], [data-google-chooser="true"]')
                || /choose an account/i.test((document.body && document.body.innerText) || '')
            )"""
        )
        if "accounts.google.com" not in url_low and not is_google_chooser_dom:
            return {"ok": True, "needs_manual_auth": False, "reason": "Authenticated redirect complete"}

        # 1. Click matching signed-in Google account tile
        acct = page.locator(f'[data-identifier="{email}"]:visible').first
        if await acct.count() == 0:
            acct = page.locator('div[role="link"]:visible, li:visible, button:visible', has_text=email).first
        if await acct.count() > 0:
            await acct.click(timeout=4000)
            await asyncio.sleep(random.uniform(0.8, 1.4))
            continue

        # 2. Optional OAuth consent "Continue" button
        cont = page.locator("button:visible, span:visible", has_text="Continue").last
        if await cont.count() > 0:
            await cont.click(timeout=3500)
            await asyncio.sleep(random.uniform(0.8, 1.4))
            continue

        await asyncio.sleep(0.7)

    if page.is_closed():
        return {"ok": True, "needs_manual_auth": False, "reason": "OAuth popup closed"}
    challenge = await detect_google_challenge_screen(page)
    if challenge:
        return {"ok": False, "needs_manual_auth": True, "reason": challenge}
    still_google = "accounts.google.com" in (page.url or "").lower()
    return {
        "ok": not still_google,
        "needs_manual_auth": still_google,
        "reason": "Still on Google auth screen" if still_google else "Authenticated",
    }


async def emit_auth_needed_alert(
    *,
    portal: str,
    rep_name: str,
    reason: str,
    send_telegram_fn: Optional[Callable[[str], Any]] = None,
) -> bool:
    """
    Emits at most ONE deduplicated compact Telegram `[AUTH NEEDED]` alert per `(rep, portal, date)`
    and logs to `audit_logger` (`events.jsonl`).
    """
    rep = (rep_name or config.REP_NAME or "PrimaryRep").strip()
    today_tag = datetime.now().strftime("%Y-%m-%d")
    lead_key = f"auth_{rep.lower()}_{portal.lower()}"
    sess_key = f"auth_needed_{today_tag}"

    audit_logger.emit(
        "AUTH_MANAGER",
        "WARN",
        lead_key,
        "AUTH_NEEDED_PAUSED",
        f"{portal} paused for {rep}: {reason}",
    )

    msg = telegram_formatter.format_auth_needed_alert(portal=portal, rep_name=rep, reason=reason)
    if state_db.was_alert_already_sent(lead_key, sess_key, "AUTH_NEEDED"):
        return False

    sent = False
    if send_telegram_fn is not None:
        res = send_telegram_fn(msg)
        if asyncio.iscoroutine(res):
            await res
        sent = True
    state_db.record_alert_sent(
        lead_id=lead_key,
        session_id=sess_key,
        alert_type="AUTH_NEEDED",
        lead_name=f"{portal} ({rep})",
        message_preview=msg,
    )
    return sent


async def ensure_portal_authenticated(
    page,
    *,
    portal: str,
    rep_name: str = "",
    google_email: str = "",
    send_telegram_fn: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """
    Unified Google SSO recovery for both `Dora` and `SuperLeap`.
    Detects login screens or `accounts.google.com`, clicks "Sign in / Continue with Google",
    selects `google_email` from the persistent Chrome profile's Account Chooser, and fails closed
    with a 1-time Telegram `[AUTH NEEDED]` alert if password/2FA/CAPTCHA is required.
    """
    prof = config.get_rep_profile(rep_name)
    rep = prof["rep_name"]
    email = (google_email or prof.get("google_email") or config.GOOGLE_ACCOUNT_EMAIL or "").strip()
    portal_low = portal.strip().lower()

    # Check if already authenticated (no login indicators & not on accounts.google.com)
    async def _is_on_login_or_google() -> bool:
        try:
            u = (page.url or "").lower()
            if "/login" in u or "accounts.google.com" in u:
                return True
            return await page.evaluate(
                """() => {
                    if (document.querySelector('[data-identifier], [data-google-chooser="true"], iframe[src*="accounts.google.com/gsi/button"]')) {
                        return true;
                    }
                    const pwd = document.querySelector('input[type="password"]');
                    if (pwd && pwd.getBoundingClientRect().width > 0) return true;
                    const btns = Array.from(document.querySelectorAll('button, a')).some((b) => {
                        const r = b.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && /(?:sign in|continue) with google/i.test((b.innerText || '').trim());
                    });
                    return btns;
                }"""
            )
        except Exception:
            return False

    # 1. Fail-closed FIRST if any password, 2FA/MFA, or CAPTCHA challenge is present
    pre_chal = await detect_google_challenge_screen(page)
    if pre_chal:
        st = record_portal_auth_failure(portal, rep, pre_chal)
        await emit_auth_needed_alert(portal=portal, rep_name=rep, reason=pre_chal, send_telegram_fn=send_telegram_fn)
        return {"ok": False, "renewed": False, "needs_manual_auth": True, "reason": pre_chal, **st}

    if not await _is_on_login_or_google():
        clear_portal_auth_pause(portal, rep)
        return {"ok": True, "renewed": False, "needs_manual_auth": False, "reason": "Session active"}

    try:
        # SuperLeap email step before "Sign in with Google"
        if portal_low == "superleap" and "/login" in (page.url or "").lower():
            email_inp = page.locator('input[type="email"]:visible, input[placeholder*="email" i]:visible').first
            if await email_inp.count() > 0 and email:
                await email_inp.fill(email)
                cont_btn = page.locator("button:visible", has_text="Continue").first
                if await cont_btn.count() > 0:
                    await cont_btn.click(timeout=3500)
                    await asyncio.sleep(1.5)

        # Click "Sign in with Google" / "Continue with Google" OR Google GIS iframe
        sso_btn = page.locator(
            'button:visible:has-text("Sign in with Google"), button:visible:has-text("Continue with Google"), a:visible:has-text("Sign in with Google"), a:visible:has-text("Continue with Google")'
        ).first
        gsi_iframe = page.locator('iframe[src*="accounts.google.com/gsi/button"]').first

        popup_pg = None
        if await sso_btn.count() > 0:
            try:
                async with page.context.expect_page(timeout=3000) as pop_info:
                    await sso_btn.click(timeout=4000)
                popup_pg = await pop_info.value
            except Exception:
                await asyncio.sleep(1.2)
        elif await gsi_iframe.count() > 0:
            try:
                async with page.context.expect_page(timeout=6000) as pop_info:
                    frame = page.frame_locator('iframe[src*="accounts.google.com/gsi/button"]').first
                    await frame.locator('[role="button"], button, div[tabindex="0"]').first.click(timeout=4000)
                popup_pg = await pop_info.value
            except Exception:
                await asyncio.sleep(1.2)

        if popup_pg is not None:
            try:
                await popup_pg.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            g_res = await complete_google_account_chooser(popup_pg, email)
        else:
            g_res = await complete_google_account_chooser(page, email)

        if g_res.get("needs_manual_auth") or not g_res.get("ok"):
            reason = g_res.get("reason") or "Google sign-in requires manual completion"
            st = record_portal_auth_failure(portal, rep, reason)
            await emit_auth_needed_alert(portal=portal, rep_name=rep, reason=reason, send_telegram_fn=send_telegram_fn)
            return {"ok": False, "renewed": False, "needs_manual_auth": True, "reason": reason, **st}

        await asyncio.sleep(1.0)
        if await _is_on_login_or_google():
            reason = f"{portal} still on login screen after Google SSO"
            st = record_portal_auth_failure(portal, rep, reason)
            await emit_auth_needed_alert(portal=portal, rep_name=rep, reason=reason, send_telegram_fn=send_telegram_fn)
            return {"ok": False, "renewed": False, "needs_manual_auth": True, "reason": reason, **st}

        clear_portal_auth_pause(portal, rep)
        audit_logger.emit("AUTH_MANAGER", "INFO", f"auth_{rep.lower()}_{portal_low}", "SSO_RENEWED", f"{portal} Google SSO active for {rep}")
        return {"ok": True, "renewed": True, "needs_manual_auth": False, "reason": "Google SSO renewed"}
    except Exception as exc:
        reason = f"SSO check error: {exc}"
        st = record_portal_auth_failure(portal, rep, reason)
        await emit_auth_needed_alert(portal=portal, rep_name=rep, reason=reason, send_telegram_fn=send_telegram_fn)
        return {"ok": False, "renewed": False, "needs_manual_auth": True, "reason": reason, **st}
