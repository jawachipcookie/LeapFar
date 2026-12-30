r"""
Dora Notification Intelligence & Verifiable Mark-All-Read Engine (`dora_watcher.py`)
------------------------------------------------------------------------------------
Strict Read-Before-Clear Pipeline (Zero Lost Follow-Ups):
  Step A (Snapshot Before): Read `unread_before`, open Notifications / `Unread` filter,
          paginate/scroll with hard cap.
  Step B (Parse & Classify BEFORE Clearing): Compute deterministic SHA-256 `notif_hash`,
          classify into `FOLLOW_UP_DUE`, `FRESH_OR_REACTIVE_LEAD`, `ESCALATION_OR_ACTION`,
          or `INFO_ONLY`, and persist every notification into SQLite `dora_notifications`.
  Step C (Mark as Read): Skip if `DORA_DRY_RUN=true`. Otherwise click Dora's native
          `Mark all read` button if visible/enabled, or procedurally click each unread
          row's legitimate `button[aria-label="Mark as read"]` with adaptive 429 backoff.
  Step D (Reload & Verify): Reload/refresh panel to verify `unread_after == 0` (retry once
          if any remain) and emit exact verifiable metrics to `dora_sweep_runs` & `audit_logger`.
"""

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None  # type: ignore

import audit_logger
import auth_manager
import config
import state_db

logger = logging.getLogger("LeapFar.DoraWatcher")

IST_FIXED_TZ = timezone(timedelta(hours=5, minutes=30))


def to_ist_dt(now: Optional[datetime] = None) -> datetime:
    """Converts naive or aware datetime into IST (`Asia/Kolkata`, UTC+05:30)."""
    tz = IST_FIXED_TZ
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(getattr(config, "OFFICE_TZ_NAME", "Asia/Kolkata") or "Asia/Kolkata")
        except Exception:
            tz = IST_FIXED_TZ
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def is_dora_9pm_schedule_window_ist(now: Optional[datetime] = None) -> bool:
    """
    Returns True strictly on Monday–Saturday (`weekday() in 0..5`; Sunday=6 is skipped)
    during the configured 21:00 IST hour window.
    """
    ist_dt = to_ist_dt(now)
    allowed_days = tuple(getattr(config, "DORA_SCHEDULE_WEEKDAYS", (0, 1, 2, 3, 4, 5)))
    sched_hour = int(getattr(config, "DORA_SCHEDULE_HOUR_IST", 21))
    return (ist_dt.weekday() in allowed_days) and (ist_dt.hour == sched_hour)


def compute_next_dora_9pm_ist(now: Optional[datetime] = None) -> tuple[datetime, float]:
    """
    Computes the exact next scheduled Dora auto-clear timestamp (`21:00:00 IST`, Monday–Saturday,
    skipping Sunday) and returns `(target_ist_dt, delay_seconds)`.
    """
    ist_now = to_ist_dt(now)
    allowed_days = tuple(getattr(config, "DORA_SCHEDULE_WEEKDAYS", (0, 1, 2, 3, 4, 5)))
    sched_hour = int(getattr(config, "DORA_SCHEDULE_HOUR_IST", 21))
    sched_min = int(getattr(config, "DORA_SCHEDULE_MINUTE_IST", 0))

    candidate = ist_now.replace(hour=sched_hour, minute=sched_min, second=0, microsecond=0)
    if candidate <= ist_now:
        candidate = candidate + timedelta(days=1)
    for _ in range(8):
        if candidate.weekday() in allowed_days:
            break
        candidate = candidate + timedelta(days=1)
    delay_sec = max(1.0, (candidate - ist_now).total_seconds())
    return candidate, delay_sec

# Per-rep circuit breaker for repeated Dora failures
_DORA_FAIL_STREAK: dict[str, int] = {}
_DORA_BREAKER_OPEN: dict[str, bool] = {}


def compute_notif_hash(rep_name: str, timestamp_str: str, raw_text: str) -> str:
    """Deterministic SHA-256 hash (`rep_name + timestamp + normalized text`) for strict idempotency."""
    norm = " ".join((raw_text or "").strip().lower().split())
    ts_clean = " ".join((timestamp_str or "").strip().lower().split())
    payload = f"{(rep_name or '').strip().lower()}|{ts_clean}|{norm}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def classify_dora_notification(label: str, title: str, body: str, raw_text: str) -> tuple[str, int]:
    """
    Classifies a Dora notification into one of the 4 exact spec categories and `action_required` (0/1):
      - `FOLLOW_UP_DUE` (action_required=1): scheduled callback, missed follow-up, overdue, VC reminder, learner replied, missed call
      - `FRESH_OR_REACTIVE_LEAD` (action_required=1): new lead assigned, reactivated enquiry, SLA warning, lead transfer
      - `ESCALATION_OR_ACTION` (action_required=1): manager note, payment/registration/order update, refund, onboarding issue, task assigned
      - `INFO_ONLY` (action_required=0): general announcements, sync/system health, non-actionable updates
    """
    blob = " ".join(p for p in (label, title, body, raw_text) if p).lower()

    if any(
        kw in blob
        for kw in (
            "follow-up",
            "follow up",
            "followup",
            "callback",
            "call back",
            "overdue",
            "missed call",
            "vc reminder",
            "video call",
            "meeting reminder",
            "learner replied",
            "replied on whatsapp",
            "is interested (dnp whatsapp)",
            "dnp reply",
            "dnp interested",
            "whatsapp ready",
            "due today",
        )
    ):
        return "FOLLOW_UP_DUE", 1

    if any(
        kw in blob
        for kw in (
            "new lead",
            "fresh lead",
            "lead assigned",
            "reactivat",
            "sla warning",
            "out of tat",
            "tat breach",
            "lead transfer",
            "transferred to you",
        )
    ):
        return "FRESH_OR_REACTIVE_LEAD", 1

    if any(
        kw in blob
        for kw in (
            "escalat",
            "manager note",
            "payment",
            "registration",
            "order stuck",
            "refund",
            "onboarding",
            "task assigned",
            "approval",
            "action required",
        )
    ):
        return "ESCALATION_OR_ACTION", 1

    return "INFO_ONLY", 0


def extract_lead_info_from_notif(title: str, body: str, href: str, raw_text: str) -> tuple[str, str, str]:
    """Extracts `(lead_name, lead_id, lead_url)` from a Dora notification item."""
    lead_url = ""
    lead_id = ""
    if href:
        if href.startswith("http"):
            lead_url = href
        elif href.startswith("/"):
            lead_url = f"{config.DORA_BASE_URL}{href}"
        m_id = re.search(r"/(?:records|leads?)/([A-Za-z0-9_-]{4,})", lead_url)
        if m_id:
            lead_id = m_id.group(1)

    lead_name = ""
    patterns = (
        r"(?:follow[\s-]*up\s+with\s+|missed\s+follow[\s-]*up\s*:\s*|new\s+lead\s*:\s*|missed\s+call\s+from\s+|callback\s+for\s+|learner\s*:\s*|lead\s*:\s*)([A-Za-z\u00C0-\u024F][A-Za-z0-9\u00C0-\u024F .'\-]{1,46}?)(?:\s+at\s+\d|\s+[—\-|·]|$)",
        r"^([A-Za-z\u00C0-\u024F][A-Za-z0-9\u00C0-\u024F .'\-]{1,46}?)\s+(?:replied\s+on\s+whatsapp|is\s+interested\b|called\s+back\b)",
    )
    for src in (title, raw_text):
        if not src:
            continue
        for pat in patterns:
            m = re.search(pat, src.strip(), re.IGNORECASE)
            if m:
                cand = m.group(1).strip(" :-—|·")
                if cand and cand.lower() not in ("you", "crm", "dnp", "phone"):
                    lead_name = cand
                    break
        if lead_name:
            break
    if not lead_name and title:
        m2 = re.search(r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})", title)
        if m2 and m2.group(1).lower() not in (
            "follow up",
            "new lead",
            "system update",
            "general announcement",
            "missed call",
            "missed follow",
            "phone missed",
            "crm follow",
        ):
            lead_name = m2.group(1).strip()

    if not lead_id and lead_name:
        lead_id = "dora_" + re.sub(r"[^a-z0-9]+", "_", lead_name.lower()).strip("_")[:28]

    return lead_name, lead_id, lead_url


async def _snapshot_dora_panel(page) -> dict[str, Any]:
    """Reads unread badge count, current page items, pagination availability, and native Mark-All button."""
    sels = config.DORA_SELECTORS
    return await page.evaluate(
        """(sels) => {
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            // 1. Unread badge count
            let badgeCount = null;
            const badgeEl = document.querySelector('[data-testid="dora-unread-badge"]');
            if (badgeEl && isVis(badgeEl)) {
                const m = (badgeEl.innerText || '').match(/(\\d+)/);
                if (m) badgeCount = parseInt(m[1], 10);
            }
            if (badgeCount === null) {
                const bell = document.querySelector('button[title="Notifications"], [data-testid="dora-notif-bell"]');
                const aria = bell ? (bell.getAttribute('aria-label') || '') : '';
                const mBell = aria.match(/(\\d+)\\s*unread/i);
                if (mBell) badgeCount = parseInt(mBell[1], 10);
            }
            const rangeSpan = Array.from(document.querySelectorAll('span')).find((s) =>
                /^\\d+[–-]\\d+\\s+of\\s+\\d+$/.test((s.innerText || '').trim())
            );
            let listTotal = null;
            if (rangeSpan) {
                const mt = (rangeSpan.innerText || '').match(/of\\s+(\\d+)/i);
                if (mt) listTotal = parseInt(mt[1], 10);
            }

            // 2. Extract notification rows currently rendered
            const rowNodes = Array.from(document.querySelectorAll(sels.any_item));
            const items = [];
            for (const row of rowNodes) {
                const aria = row.getAttribute('aria-label') || '';
                const dataRead = row.getAttribute('data-read');
                const hasUnreadBtn = Boolean(row.querySelector('button[aria-label="Mark as read"], button[title="Mark read"], [data-testid="dora-item-mark-read"]'));
                const isUnread = dataRead === 'false' || /,\\s*unread$/i.test(aria) || hasUnreadBtn;

                const labelEl = row.querySelector(sels.item_label || '[data-testid="dora-item-label"], span.rounded-full.border');
                const titleEl = row.querySelector(sels.item_title || '[data-testid="dora-item-title"], span.font-bold');
                const bodyEl = row.querySelector(sels.item_body || '[data-testid="dora-item-body"]');
                const timeEl = row.querySelector(sels.item_time || '[data-testid="dora-item-time"], time, span[title]');
                const linkEl = row.querySelector('a[href]');
                const fiberKey = Object.keys(row).find((k) => k.startsWith('__reactFiber$'));
                const reactId = (fiberKey && row[fiberKey] && row[fiberKey].key) ? String(row[fiberKey].key) : '';

                const label = labelEl ? (labelEl.innerText || '').trim() : '';
                const title = titleEl ? (titleEl.innerText || '').trim() : '';
                const body = bodyEl ? (bodyEl.innerText || '').replace(/^\\s*[—\\-]\\s*/, '').trim() : '';
                const tsText = timeEl ? ((timeEl.getAttribute('title') || timeEl.innerText || '').trim()) : '';
                const href = (linkEl && linkEl.getAttribute('href')) || row.getAttribute('data-href') || '';
                const rawText = (row.innerText || '').replace(/\\s+/g, ' ').trim();
                const notifId = row.getAttribute('data-notif-id') || reactId || '';

                if (rawText) {
                    items.push({ notif_id: notifId, is_unread: isUnread, label, title, body, ts_text: tsText, href, raw_text: rawText });
                }
            }

            // 3. Check native "Mark all read" button visibility
            const markAllBtn = Array.from(document.querySelectorAll('button')).find((b) =>
                isVis(b) && !b.disabled && /^\\s*(?:mark\\s+all(?:\\s+as)?\\s+read|all\\s+read)\\s*$/i.test((b.innerText || '').trim())
            );
            const olderBtn = document.querySelector('button[aria-label="Older"], [data-testid="dora-page-next"]');
            const hasMorePages = Boolean(olderBtn && !olderBtn.disabled && isVis(olderBtn));

            const unreadItemsOnDom = items.filter((i) => i.is_unread).length;
            const bodyLow = (document.body ? document.body.innerText : '').toLowerCase();
            const isAllCaughtUp = bodyLow.includes('all caught up') || bodyLow.includes('no unread notifications');

            const effectiveUnread = badgeCount !== null
                ? badgeCount
                : (listTotal !== null ? listTotal : unreadItemsOnDom);

            return {
                unread_count: effectiveUnread,
                badge_count: badgeCount,
                list_total: listTotal,
                items,
                unread_items_on_dom: unreadItemsOnDom,
                has_native_mark_all: Boolean(markAllBtn),
                has_more_pages: hasMorePages,
                is_all_caught_up: isAllCaughtUp,
            };
        }""",
        sels,
    )


async def _ensure_unread_tab_active(page) -> None:
    await page.evaluate(
        """() => {
            const navBtns = Array.from(document.querySelectorAll('nav[aria-label="Notification filters"] button'));
            const unreadBtn = navBtns.find((b) => /^unread\\b/i.test((b.innerText || '').trim()));
            if (unreadBtn && unreadBtn.getAttribute('aria-current') !== 'page') {
                unreadBtn.click();
            }
        }"""
    )


def classify_dora_account_identity(name: str = "", email: str = "", ui_name: str = "", fallback_rep: str = "") -> str:
    """
    Classifies a detected Dora UI account identity into the configured primary rep, secondary rep, or `'Other'`.
    Falls back to `fallback_rep` ONLY when the DOM rendered no explicit user identity string.
    """
    primary_rep = (getattr(config, "REP_NAME", "PrimaryRep") or "PrimaryRep").strip()
    secondary_rep = (getattr(config, "SECONDARY_REP_NAME", "SecondaryRep") or "SecondaryRep").strip()
    ident = " ".join(p.strip() for p in (name, email, ui_name) if p and p.strip()).lower()
    if not ident:
        return (fallback_rep or primary_rep).strip()

    sec_email = (getattr(config, "SECONDARY_REP_EMAIL", "") or "").strip().lower()
    prim_emails = [
        e.strip().lower()
        for e in (getattr(config, "CRM_OWNER_EMAIL", ""), getattr(config, "GOOGLE_ACCOUNT_EMAIL", ""))
        if e and e.strip() and "your_" not in e.lower() and "<rep_" not in e.lower()
    ]
    if secondary_rep.lower() in ident or (sec_email and sec_email in ident):
        return secondary_rep
    if primary_rep.lower() in ident or any(pe in ident for pe in prim_emails):
        return primary_rep
    return "Other"


async def detect_active_dora_account(page, fallback_rep: str = "") -> dict[str, Any]:
    """
    Detects the currently logged-in Dora account directly from the live DOM / localStorage
    WITHOUT clicking any Google SSO button or switching sessions.
    """
    info = await page.evaluate(
        """() => {
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const urlLow = (location.href || '').toLowerCase();
            const hasGoogleChooser = Boolean(
                document.querySelector('[data-identifier], [data-google-chooser="true"], iframe[src*="accounts.google.com/gsi/button"]')
            );
            const hasSsoBtn = Array.from(document.querySelectorAll('button, a')).some(
                (b) => isVis(b) && /(?:sign in|continue) with google/i.test((b.innerText || '').trim())
            );
            const isLoginScreen = urlLow.includes('/login') || urlLow.includes('accounts.google.com') || hasGoogleChooser || hasSsoBtn;

            const acctEl = document.querySelector(
                'button[aria-label="Account menu"], [data-testid="dora-account-name"], [data-testid="dora-account-email"], [data-account-email]'
            );
            const uiName = acctEl ? ((acctEl.getAttribute('data-account-email') || acctEl.innerText || '').replace(/\\s+/g, ' ').trim()) : '';
            let lsName = '';
            let lsEmail = '';
            let hasAuthTok = false;
            try {
                const u = JSON.parse(localStorage.getItem('user') || '{}');
                lsName = String(u.name || '');
                lsEmail = String(u.email || '');
                hasAuthTok = Boolean(localStorage.getItem('authToken'));
            } catch (e) {}

            const hasNotifPanel = Boolean(
                document.querySelector('nav[aria-label="Notification filters"], [data-testid="dora-notif-panel"], button[title="Notifications"]')
            );
            const hasSession = !isLoginScreen && Boolean(uiName || lsEmail || lsName || hasAuthTok || hasNotifPanel);
            return {
                is_login_screen: isLoginScreen,
                has_session: hasSession,
                ui_name: uiName,
                name: lsName || uiName,
                email: lsEmail
            };
        }"""
    )
    detected_rep = classify_dora_account_identity(
        name=info.get("name") or "",
        email=info.get("email") or "",
        ui_name=info.get("ui_name") or "",
        fallback_rep=fallback_rep,
    )
    return {
        "ok": bool(info.get("has_session")),
        "detected_rep": detected_rep,
        **info,
    }


async def verify_active_dora_account(page, expected_rep: str = "") -> dict[str, Any]:
    """Reads the currently signed-in Dora account from UI + localStorage without clicking SSO controls."""
    info = await detect_active_dora_account(page, fallback_rep=expected_rep)
    if not info.get("has_session"):
        return {**info, "ok": False, "reason": "Dora is not signed in on this Chrome tab"}

    primary_low = (getattr(config, "REP_NAME", "PrimaryRep") or "PrimaryRep").strip().lower()
    secondary_low = (getattr(config, "SECONDARY_REP_NAME", "SecondaryRep") or "SecondaryRep").strip().lower()
    exp = (expected_rep or "").strip().lower()
    det = (info.get("detected_rep") or "").strip().lower()
    if exp == secondary_low and det == primary_low:
        return {**info, "ok": False, "reason": f"Cross-account guard: expected {expected_rep}, found {info.get('name')} ({info.get('email')})"}
    if exp == primary_low and det == secondary_low:
        return {**info, "ok": False, "reason": f"Cross-account guard: expected {expected_rep}, found {info.get('name')} ({info.get('email')})"}
    return {**info, "ok": True}


async def _click_mark_all_or_items(
    page,
    *,
    max_items: int = 3000,
    max_duration_sec: float = 180.0,
    on_before_batch_click: Optional[Callable[[], Any]] = None,
) -> dict[str, Any]:
    """
    Step C: Clicks Dora's native `Mark all read` button if visible & enabled;
    otherwise procedurally clicks each unread row's legitimate `button[aria-label="Mark as read"]`
    with adaptive 429 backoff (invoking `on_before_batch_click` before each batch so every newly
    loaded page of unread items is parsed & saved to SQLite BEFORE being marked read!).
    """
    t0 = time.perf_counter()
    if on_before_batch_click is not None:
        r0 = on_before_batch_click()
        if asyncio.iscoroutine(r0):
            await r0

    # 1. Try native Mark All Read button first (when available for the account / mock DOM)
    clicked_native = await page.evaluate(
        """() => {
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const btn = Array.from(document.querySelectorAll('button')).find((b) =>
                isVis(b) && !b.disabled && /^\\s*(?:mark\\s+all(?:\\s+as)?\\s+read|all\\s+read)\\s*$/i.test((b.innerText || '').trim())
            );
            if (!btn) return false;
            btn.click();
            return true;
        }"""
    )
    if clicked_native:
        await page.wait_for_timeout(800)
        return {"method": "native_mark_all", "clicked_count": -1, "rate_limits": 0}

    # 2. Procedural per-row Mark-as-Read clicking (BDA accounts where bulk toolbar is disabled)
    rate_limits = 0

    def _on_resp(resp):
        nonlocal rate_limits
        if "/api/notifications/read" in resp.url and resp.status == 429:
            rate_limits += 1

    page.on("response", _on_resp)
    total_clicked = 0
    cur_batch = 12
    cur_gap_ms = 35
    idle_rounds = 0
    last_log_t = t0
    try:
        await page.evaluate("() => { window.__lfWatcherClicked = new WeakSet(); }")
        while total_clicked < max_items and (time.perf_counter() - t0) < max_duration_sec:
            if on_before_batch_click is not None:
                rb = on_before_batch_click()
                if asyncio.iscoroutine(rb):
                    await rb

            prev_rl = rate_limits
            clicked_now = await page.evaluate(
                """async ({ limit, gapMs }) => {
                    const seen = window.__lfWatcherClicked || (window.__lfWatcherClicked = new WeakSet());
                    const btns = Array.from(
                        document.querySelectorAll('button[aria-label="Mark as read"], button[title="Mark read"], [data-testid="dora-item-mark-read"]')
                    ).filter((b) => !seen.has(b) && !b.disabled);
                    const slice = btns.slice(0, limit);
                    let cnt = 0;
                    for (const b of slice) {
                        if (!b.isConnected) continue;
                        seen.add(b);
                        b.click();
                        cnt += 1;
                        if (gapMs > 0 && cnt < slice.length) {
                            await new Promise((r) => setTimeout(r, gapMs));
                        }
                    }
                    return cnt;
                }""",
                {"limit": cur_batch, "gapMs": cur_gap_ms},
            )
            if clicked_now > 0:
                total_clicked += clicked_now
                idle_rounds = 0
                await page.wait_for_timeout(520)
                if rate_limits > prev_rl:
                    cur_batch = max(2, cur_batch // 2)
                    cur_gap_ms = min(350, cur_gap_ms + 75)
                    await page.wait_for_timeout(2000)
                now_t = time.perf_counter()
                if (now_t - last_log_t) >= 10.0:
                    last_log_t = now_t
                    logger.info(f"[Dora Clear] clicked={total_clicked} elapsed={now_t - t0:.1f}s")
            else:
                idle_rounds += 1
                snap = await _snapshot_dora_panel(page)
                if snap["is_all_caught_up"] or snap["unread_count"] == 0:
                    break
                if idle_rounds == 2:
                    await page.evaluate(
                        """() => {
                            window.__lfWatcherClicked = new WeakSet();
                            const rf = document.querySelector('button[aria-label="Refresh"], [data-testid="dora-refresh"]');
                            if (rf) rf.click();
                        }"""
                    )
                    await page.wait_for_timeout(1000)
                elif idle_rounds >= 5:
                    break
                else:
                    await page.wait_for_timeout(500)
    finally:
        try:
            page.remove_listener("response", _on_resp)
        except Exception:
            pass
    return {"method": "per_row_click", "clicked_count": total_clicked, "rate_limits": rate_limits}


async def run_dora_sweep_on_page(
    page,
    *,
    rep_name: str = "",
    dora_url: str = "",
    dry_run: Optional[bool] = None,
    allow_auto_sso: bool = True,
    max_pages: int = 20,
    max_items: int = 2500,
    max_duration_sec: float = 420.0,
    send_telegram_fn: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """
    Executes the full 4-step Read-Before-Clear Dora Notification pipeline on `page`
    and returns exact verifiable metrics.
    """
    prof = config.get_rep_profile(rep_name)
    rep = prof["rep_name"]
    rep_key = rep.lower()
    url = dora_url or config.DORA_NOTIFICATIONS_URL
    is_dry = config.DORA_DRY_RUN if dry_run is None else bool(dry_run)
    run_ts = datetime.now().isoformat(timespec="seconds")
    t_start = time.perf_counter()

    # Check circuit breaker
    if _DORA_BREAKER_OPEN.get(rep_key):
        return {
            "rep_name": rep,
            "run_ts": run_ts,
            "unread_before": 0,
            "parsed_count": 0,
            "actionable_followups_extracted": 0,
            "marked_read_count": 0,
            "unread_after": 0,
            "verified_zero_unread": False,
            "duration_ms": 0,
            "status": "CIRCUIT_OPEN",
            "parsed_items": [],
        }

    # Passively index `/api/notifications/list` JSON payloads so we capture exact `link` & `createdAt`
    api_meta_by_id: dict[str, dict[str, Any]] = {}

    async def _on_list_resp(resp):
        if "/api/notifications/list" in resp.url and resp.status == 200:
            try:
                data = await resp.json()
                for row in data.get("items") or []:
                    rid = str(row.get("id") or "")
                    if rid:
                        api_meta_by_id[rid] = row
            except Exception:
                pass

    page.on("response", _on_list_resp)
    try:
        # Navigate to Dora notifications if not already there
        cur_url = (page.url or "").lower()
        if url and url.lower() not in cur_url and "notifications" not in cur_url:
            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
            await page.wait_for_timeout(1200)

        # Step 0: Detect active logged-in Dora account FIRST — NEVER force-switch Google SSO over an active session!
        active_acct = await detect_active_dora_account(page, fallback_rep=rep)
        verified_account = active_acct
        if active_acct.get("has_session"):
            # Active Dora session found (Primary, Secondary, or Other) -> adopt detected rep, zero SSO clicks!
            rep = active_acct["detected_rep"]
            rep_key = rep.lower()
        elif not allow_auto_sso:
            dur_ms = int((time.perf_counter() - t_start) * 1000)
            metrics = {
                "rep_name": rep,
                "detected_account": active_acct.get("detected_rep") or rep,
                "should_sync_primary_sheet": False,
                "run_ts": run_ts,
                "verified_account": active_acct,
                "unread_before": 0,
                "parsed_count": 0,
                "actionable_followups_extracted": 0,
                "marked_read_count": 0,
                "unread_after": 0,
                "verified_zero_unread": False,
                "duration_ms": dur_ms,
                "status": "AUTH_ABORTED",
                "error": "Dora is not signed in on this Chrome tab",
                "parsed_items": [],
            }
            state_db.record_dora_sweep_run(metrics)
            return metrics
        else:
            auth_res = await auth_manager.ensure_portal_authenticated(
                page,
                portal="Dora",
                rep_name=rep,
                google_email=prof.get("google_email") or "",
                send_telegram_fn=send_telegram_fn,
            )
            if not auth_res.get("ok"):
                _DORA_FAIL_STREAK[rep_key] = _DORA_FAIL_STREAK.get(rep_key, 0) + 1
                if _DORA_FAIL_STREAK[rep_key] >= 3:
                    _DORA_BREAKER_OPEN[rep_key] = True
                    audit_logger.emit("LOOP_D_DORA", "ERROR", f"dora_{rep_key}", "DORA_CIRCUIT_TRIPPED", f"3 consecutive Dora auth failures for {rep}")
                dur_ms = int((time.perf_counter() - t_start) * 1000)
                metrics = {
                    "rep_name": rep,
                    "detected_account": rep,
                    "should_sync_primary_sheet": False,
                    "run_ts": run_ts,
                    "unread_before": 0,
                    "parsed_count": 0,
                    "actionable_followups_extracted": 0,
                    "marked_read_count": 0,
                    "unread_after": 0,
                    "verified_zero_unread": False,
                    "duration_ms": dur_ms,
                    "status": "AUTH_PAUSED",
                    "error": auth_res.get("reason") or "Auth required",
                    "parsed_items": [],
                }
                state_db.record_dora_sweep_run(metrics)
                return metrics
            post_auth_acct = await detect_active_dora_account(page, fallback_rep=rep)
            verified_account = post_auth_acct
            if post_auth_acct.get("has_session"):
                rep = post_auth_acct["detected_rep"]
                rep_key = rep.lower()

        _DORA_FAIL_STREAK[rep_key] = 0

        # Step A & B: Snapshot `unread_before` & helper to parse + persist items BEFORE clearing
        await _ensure_unread_tab_active(page)
        await page.wait_for_timeout(450)
        # Trigger 1 lightweight Refresh on Unread tab if api_meta_by_id is empty so Page 1 links populate
        if "guvilabs.com" in (page.url or "").lower() and not api_meta_by_id:
            await page.evaluate(
                """() => {
                    const rf = document.querySelector('button[aria-label="Refresh"]');
                    if (rf) rf.click();
                }"""
            )
            await page.wait_for_timeout(700)

        first_snap = await _snapshot_dora_panel(page)
        unread_before = int(first_snap["unread_count"] or 0)

        seen_hashes_this_run: set[str] = set()
        parsed_records: list[dict[str, Any]] = []
        actionable_count = 0

        def _parse_and_persist_items(items_list: list[dict[str, Any]]) -> int:
            nonlocal actionable_count
            added = 0
            for it in items_list:
                if not it.get("is_unread"):
                    continue
                nid = str(it.get("notif_id") or "")
                api_row = api_meta_by_id.get(nid) or {}
                href = it.get("href") or str(api_row.get("link") or "")
                title = it.get("title") or str(api_row.get("title") or "")
                body = it.get("body") or str(api_row.get("body") or "")
                label = it.get("label") or str(api_row.get("label") or "")
                ts_str = it.get("ts_text") or str(api_row.get("createdAt") or run_ts)
                raw_txt = it.get("raw_text") or f"{label} {title} {body}".strip()
                h = compute_notif_hash(rep, nid or ts_str, raw_txt)
                if h in seen_hashes_this_run:
                    continue
                seen_hashes_this_run.add(h)

                cat, action_req = classify_dora_notification(label, title, body, raw_txt)
                lead_name, lead_id, lead_url = extract_lead_info_from_notif(title, body, href, raw_txt)
                summary = " — ".join(p for p in (title, body) if p).strip() or raw_txt
                summary = summary[:280]
                state_db.upsert_dora_notification(
                    notif_hash=h,
                    rep_name=rep,
                    ts_iso=ts_str,
                    category=cat,
                    action_required=action_req,
                    lead_id=lead_id,
                    lead_name=lead_name,
                    lead_url=lead_url,
                    summary=summary,
                    marked_read=0,
                    synced_to_sheet=0,
                )
                if action_req:
                    actionable_count += 1
                parsed_records.append(
                    {
                        "notif_hash": h,
                        "notif_id": nid,
                        "rep_name": rep,
                        "ts_iso": ts_str,
                        "label": label,
                        "category": cat,
                        "action_required": action_req,
                        "lead_id": lead_id,
                        "lead_name": lead_name,
                        "lead_url": lead_url,
                        "summary": summary,
                    }
                )
                added += 1
            return added

        _parse_and_persist_items(first_snap["items"])

        # Pre-paginate in dry-run mode (or when native bulk Mark-All button is present)
        # When clearing per-row on BDA accounts (`has_native_mark_all == False` and `not is_dry`),
        # Page 1 automatically refills with the next 25 unread items as each batch is marked read,
        # and `_harvest_current_page` captures 100% of items BEFORE clicking any button in each batch!
        if is_dry or first_snap.get("has_native_mark_all"):
            pages_walked = 1
            cap_pages = max(1, min(int(max_pages), int(config.DORA_MAX_SCROLL_PAGES)))
            cur_has_more = bool(first_snap.get("has_more_pages"))
            while cur_has_more and pages_walked < cap_pages and len(parsed_records) < max_items:
                clicked_next = await page.evaluate(
                    """() => {
                        const btn = document.querySelector('button[aria-label="Older"], [data-testid="dora-page-next"]');
                        if (!btn || btn.disabled) return false;
                        btn.click();
                        return true;
                    }"""
                )
                if not clicked_next:
                    break
                await page.wait_for_timeout(500)
                next_snap = await _snapshot_dora_panel(page)
                pages_walked += 1
                if _parse_and_persist_items(next_snap["items"]) == 0:
                    break
                cur_has_more = bool(next_snap.get("has_more_pages"))

            if pages_walked > 1:
                await page.evaluate(
                    """() => {
                        const navBtns = Array.from(document.querySelectorAll('nav[aria-label="Notification filters"] button'));
                        const unreadBtn = navBtns.find((b) => /^unread\\b/i.test((b.innerText || '').trim()));
                        if (unreadBtn) unreadBtn.click();
                    }"""
                )
                await page.wait_for_timeout(500)

        # Step C: Mark as Read (unless DORA_DRY_RUN=true), harvesting each newly loaded page BEFORE clicking
        marked_read_count = 0
        unread_after = unread_before
        verified_zero = unread_before == 0
        status = "DRY_RUN" if is_dry else "OK"

        async def _harvest_before_click():
            snap_cur = await _snapshot_dora_panel(page)
            _parse_and_persist_items(snap_cur["items"])

        if not is_dry and unread_before > 0:
            clear_res = await _click_mark_all_or_items(
                page,
                max_items=max_items,
                max_duration_sec=max_duration_sec,
                on_before_batch_click=_harvest_before_click,
            )
            # Step D: Reload / Refresh and verify `unread_after == 0` (loop up to 3 verification passes if needed)
            for attempt in range(3):
                refreshed = await page.evaluate(
                    """() => {
                        const rf = document.querySelector('button[aria-label="Refresh"], [data-testid="dora-refresh"]');
                        if (rf) { rf.click(); return true; }
                        return false;
                    }"""
                )
                if refreshed:
                    await page.wait_for_timeout(900)
                else:
                    await page.reload(wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_timeout(800)
                after_snap = await _snapshot_dora_panel(page)
                unread_after = int(after_snap["unread_count"] or 0)
                if unread_after == 0 or attempt == 2:
                    break
                retry_res = await _click_mark_all_or_items(
                    page,
                    max_items=max_items,
                    max_duration_sec=60.0,
                    on_before_batch_click=_harvest_before_click,
                )
                if clear_res["method"] != "native_mark_all":
                    clear_res["clicked_count"] += retry_res["clicked_count"]

            verified_zero = unread_after == 0
            if clear_res["method"] == "native_mark_all":
                marked_read_count = max(0, unread_before - unread_after)
            else:
                marked_read_count = max(clear_res["clicked_count"], max(0, unread_before - unread_after))

            if verified_zero or marked_read_count > 0:
                state_db.mark_dora_notifications_read([r["notif_hash"] for r in parsed_records])
            if not verified_zero:
                status = "PARTIAL"

        dur_ms = int((time.perf_counter() - t_start) * 1000)
        metrics = {
            "rep_name": rep,
            "detected_account": rep,
            "should_sync_primary_sheet": rep.lower() == (getattr(config, "REP_NAME", "PrimaryRep") or "PrimaryRep").strip().lower(),
            "should_sync_personal_sheet": rep.lower() == (getattr(config, "REP_NAME", "PrimaryRep") or "PrimaryRep").strip().lower(),
            "run_ts": run_ts,
            "verified_account": verified_account,
            "unread_before": unread_before,
            "parsed_count": len(parsed_records),
            "actionable_followups_extracted": actionable_count,
            "marked_read_count": marked_read_count,
            "unread_after": unread_after,
            "verified_zero_unread": verified_zero,
            "duration_ms": dur_ms,
            "status": status,
            "parsed_items": parsed_records,
        }
        state_db.record_dora_sweep_run(metrics)
        audit_logger.emit(
            "LOOP_D_DORA",
            "ACTION" if (marked_read_count > 0 or actionable_count > 0) else "INFO",
            f"dora_{rep_key}",
            "DORA_SWEEP_VERIFIED" if verified_zero else f"DORA_SWEEP_{status}",
            (
                f"[{rep}] before={unread_before} parsed={len(parsed_records)} "
                f"actionable={actionable_count} marked={marked_read_count} after={unread_after}"
            ),
            duration_ms=dur_ms,
        )
        return metrics
    finally:
        try:
            page.remove_listener("response", _on_list_resp)
        except Exception:
            pass


def reset_dora_circuit_breaker(rep_name: str = "") -> None:
    if rep_name:
        k = rep_name.strip().lower()
        _DORA_FAIL_STREAK[k] = 0
        _DORA_BREAKER_OPEN[k] = False
    else:
        _DORA_FAIL_STREAK.clear()
        _DORA_BREAKER_OPEN.clear()


async def _run_cli(
    rep_name: str,
    dry_run: bool,
    sync_sheets: bool,
    cdp_url: str = "",
    allow_auto_sso: bool = True,
    max_pages: int = 20,
    max_items: int = 2500,
    max_duration_sec: float = 480.0,
    export_json_path: str = "",
) -> dict[str, Any]:
    import json
    import os
    from playwright.async_api import async_playwright
    import lead_sniper
    import sheets_sync

    prof = config.get_rep_profile(rep_name)
    effective_cdp = (cdp_url or prof.get("cdp_url") or config.CDP_URL).strip()
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(effective_cdp)
        ctx = browser.contexts[0]
        existing = next((pg for pg in ctx.pages if "zen-dora.guvilabs.com/notifications" in (pg.url or "").lower()), None)
        if existing is None:
            existing = next((pg for pg in ctx.pages if "guvilabs.com" in (pg.url or "").lower()), None)
        owned = False
        page = existing
        if page is None:
            page = await lead_sniper.get_or_create_background_worker_page(browser)
            owned = True
        try:
            metrics = await run_dora_sweep_on_page(
                page,
                rep_name=prof["rep_name"],
                dry_run=dry_run,
                allow_auto_sso=allow_auto_sso,
                max_pages=max_pages,
                max_items=max_items,
                max_duration_sec=max_duration_sec,
            )
        finally:
            if owned:
                await lead_sniper.park_worker_page_safely(page)

    if export_json_path:
        os.makedirs(os.path.dirname(os.path.abspath(export_json_path)), exist_ok=True)
        actionable_only = [r for r in metrics.get("parsed_items", []) if int(r.get("action_required") or 0) == 1]
        backup_doc = {
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "rep_name": prof["rep_name"],
            "verified_account": metrics.get("verified_account"),
            "summary_metrics": {k: v for k, v in metrics.items() if k != "parsed_items"},
            "actionable_count": len(actionable_only),
            "actionable_items": actionable_only,
            "all_parsed_items": metrics.get("parsed_items", []),
        }
        with open(export_json_path, "w", encoding="utf-8") as f:
            json.dump(backup_doc, f, indent=2, ensure_ascii=False)

    sh_res = None
    if sync_sheets and metrics.get("status") not in ("AUTH_PAUSED", "AUTH_ABORTED", "CIRCUIT_OPEN"):
        sh_res = sheets_sync.sync_rep_to_follow_ups_sheet(prof["rep_name"], sweep_metrics=metrics)

    # Keep stdout summary compact without dumping 1,800 items raw if exported
    summary_out = {k: v for k, v in metrics.items() if k != "parsed_items"}
    summary_out["sample_parsed_items"] = metrics.get("parsed_items", [])[:8]
    return {"metrics": summary_out, "exported_to": export_json_path or None, "sheets_sync": sh_res}


if __name__ == "__main__":
    import argparse
    import json

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s")
    parser = argparse.ArgumentParser(description="Run LeapFar x Dora Read-Before-Clear Watcher")
    parser.add_argument("--rep", default=config.REP_NAME, help="Rep profile name (configured in .env)")
    parser.add_argument("--cdp-url", default="", help="Override Chrome CDP URL (e.g. http://127.0.0.1:9222)")
    parser.add_argument("--no-auto-sso", action="store_true", help="Never click Google SSO; abort if not logged in as --rep")
    parser.add_argument("--dry-run", action="store_true", help="Parse & save to SQLite without clicking Mark Read")
    parser.add_argument("--max-pages", type=int, default=20, help="Max pagination pages in dry-run/bulk mode")
    parser.add_argument("--max-items", type=int, default=2500, help="Hard cap on unread items processed")
    parser.add_argument("--max-duration", type=float, default=480.0, help="Max runtime seconds")
    parser.add_argument("--export-json", default="", help="Export parsed & actionable items JSON backup")
    parser.add_argument("--sync-sheets", action="store_true", help="Sync extracted items & stats to Follow Ups sheet")
    args = parser.parse_args()
    out = asyncio.run(
        _run_cli(
            rep_name=args.rep,
            dry_run=args.dry_run,
            sync_sheets=args.sync_sheets,
            cdp_url=args.cdp_url,
            allow_auto_sso=not args.no_auto_sso,
            max_pages=args.max_pages,
            max_items=args.max_items,
            max_duration_sec=args.max_duration,
            export_json_path=args.export_json,
        )
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))
