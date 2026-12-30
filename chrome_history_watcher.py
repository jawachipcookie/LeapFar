r"""
Chrome History & Work-Device Synced Tabs Watcher (`chrome_history_watcher.py`)
------------------------------------------------------------------------------
Discovers the exact SuperLeap leads you visited across:
  1. Currently Open Tabs in Chrome (`browser.contexts[0].pages`)
  2. Work Device Synced Tabs (`chrome://history/syncedTabs`) — pierced via Shadow DOM
  3. Local Chrome History SQLite DB (`History` file copied safely to OS temp dir with closed handles)
  4. Optional `SUPERLEAP_FILTER_URL` (`DNP1` Smartboard)

Includes timeline-age comparison so old, already-dispositioned `Outbound Not Connected`
calls never trigger false-positive Auto-DNPs when revisiting an older lead profile!
"""

import contextlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta
from typing import Optional
from playwright.async_api import BrowserContext, Page

import config
import lead_sniper
import audit_logger

logger = logging.getLogger("LeapFar.HistoryWatcher")

# WebKit epoch offset (seconds between 1601-01-01 and 1970-01-01)
WEBKIT_EPOCH_OFFSET = 11644473600


def normalize_superleap_record_url(url: str) -> str:
    """Strips #hash and ?query so `/lead/records/ID#uuid` normalizes to `/lead/records/ID`."""
    if not url:
        return ""
    return url.split("#")[0].split("?")[0].rstrip("/")


def is_superleap_lead_url(url: str) -> bool:
    """Returns True ONLY if the URL points to an individual SuperLeap lead record page (`/lead/records/...`)."""
    if not url:
        return False
    u = url.lower()
    if "google.com/url" in u or "/lead/smartboards/" in u:
        return False
    if config.SUPERLEAP_URL_MATCH not in u:
        return False
    return bool(re.search(r"superleap(?:\.com)?/leads?/(?:records/)?[a-zA-Z0-9_-]{4,}", u))


def read_local_chrome_history_sqlite(lookback_hours: int = 12, max_results: int = 40) -> list[dict]:
    """
    Copies Chrome's locked SQLite `History` file into the OS temp folder, queries visited
    SuperLeap lead URLs using `contextlib.closing` (so Windows releases the file handle
    immediately), and deletes the temporary copy cleanly without leaving 50 MB files behind.
    """
    if not config.ENABLE_CHROME_SQLITE_HISTORY_COPY:
        return []
    user_profile = os.environ.get("USERPROFILE", "")

    # SECURITY & DEFENDER BOUNDARY: Strictly read ONLY the isolated ChromeSuperleapProfile.
    # NEVER access %LOCALAPPDATA%\Google\Chrome\User Data (personal browser profile).
    candidate_paths = [
        os.path.join(user_profile, "ChromeSuperleapProfile", "Default", "History"),
    ]

    cutoff_dt = datetime.now() - timedelta(hours=lookback_hours)
    cutoff_webkit = int((cutoff_dt.timestamp() + WEBKIT_EPOCH_OFFSET) * 1_000_000)

    discovered: dict[str, dict] = {}

    for hist_path in candidate_paths:
        if not os.path.exists(hist_path):
            continue
        temp_db = os.path.join(
            tempfile.gettempdir(), f"leapfar_hist_{uuid.uuid4().hex[:8]}.db"
        )
        try:
            shutil.copy2(hist_path, temp_db)
            with contextlib.closing(sqlite3.connect(temp_db, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT url, title, last_visit_time
                    FROM urls
                    WHERE url LIKE ?
                      AND last_visit_time >= ?
                    ORDER BY last_visit_time DESC
                    LIMIT ?
                    """,
                    (f"%{config.SUPERLEAP_URL_MATCH}%", cutoff_webkit, max_results * 2),
                ).fetchall()

                for r in rows:
                    url = r["url"]
                    if not is_superleap_lead_url(url):
                        continue
                    clean_url = normalize_superleap_record_url(url)
                    raw_title = (r["title"] or "").split("|")[0].strip()
                    visit_ts = (r["last_visit_time"] / 1_000_000.0) - WEBKIT_EPOCH_OFFSET
                    visit_iso = datetime.fromtimestamp(visit_ts).isoformat()

                    if clean_url not in discovered or visit_iso > discovered[clean_url]["visited_at"]:
                        discovered[clean_url] = {
                            "lead_url": clean_url,
                            "title": raw_title if raw_title.lower() != "superleap" else "",
                            "visited_at": visit_iso,
                            "source": "chrome_history_db",
                        }
        except Exception as e:
            logger.debug(f"Could not read Chrome History SQLite at {hist_path}: {e}")
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                p = temp_db + suffix
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

    results = sorted(discovered.values(), key=lambda x: x["visited_at"], reverse=True)
    return results[:max_results]


async def scrape_synced_tabs_and_history_ui(context: BrowserContext, max_results: int = 30) -> list[dict]:
    """
    Opens `chrome://history/syncedTabs` and `chrome://history` in a temporary background tab,
    pierces Chrome's WebUI Shadow DOM, and extracts all SuperLeap lead URLs.
    """
    discovered: dict[str, dict] = {}
    now_iso = datetime.now().isoformat()
    helper_page: Optional[Page] = None

    shadow_dom_js = """
    () => {
        const links = [];
        function collectLinks(root) {
            if (!root) return;
            const anchors = root.querySelectorAll ? root.querySelectorAll('a[href]') : [];
            for (const a of anchors) {
                links.push({
                    href: a.href,
                    text: (a.innerText || a.textContent || a.title || '').trim()
                });
            }
            const allEls = root.querySelectorAll ? root.querySelectorAll('*') : [];
            for (const el of allEls) {
                if (el.shadowRoot) {
                    collectLinks(el.shadowRoot);
                }
            }
        }
        collectLinks(document);
        return links;
    }
    """

    try:
        helper_page = await context.new_page()
        for chrome_url, src_label in (
            ("chrome://history/syncedTabs", "work_device_synced_tabs"),
            ("chrome://history", "chrome_history_ui"),
        ):
            try:
                await helper_page.goto(chrome_url, wait_until="domcontentloaded", timeout=5000)
                await helper_page.wait_for_timeout(1200)
                raw_links = await helper_page.evaluate(shadow_dom_js)
                for item in raw_links:
                    href = item.get("href") or ""
                    if is_superleap_lead_url(href):
                        clean_url = normalize_superleap_record_url(href)
                        raw_title = (item.get("text") or "").split("|")[0].strip()
                        if clean_url not in discovered:
                            discovered[clean_url] = {
                                "lead_url": clean_url,
                                "title": raw_title if raw_title.lower() != "superleap" else "",
                                "visited_at": now_iso,
                                "source": src_label,
                            }
            except Exception as inner_e:
                logger.debug(f"Could not scrape {chrome_url}: {inner_e}")
    except Exception as e:
        logger.debug(f"Synced tabs scrape warning: {e}")
    finally:
        if helper_page:
            try:
                await helper_page.close()
            except Exception:
                pass

    return list(discovered.values())[:max_results]


async def discover_all_visited_superleap_leads(
    context: BrowserContext, lookback_hours: int = 12, max_leads: int = 30
) -> list[dict]:
    """
    Combines visited SuperLeap lead URLs across Open Tabs, Local Chrome History SQLite,
    and Work Device Synced Tabs.
    """
    combined: dict[str, dict] = {}
    now_iso = datetime.now().isoformat()

    for pg in context.pages:
        if pg.is_closed():
            continue
        if await lead_sniper._is_tagged_worker_page(pg):
            continue
        if is_superleap_lead_url(pg.url):
            clean_url = normalize_superleap_record_url(pg.url)
            combined[clean_url] = {
                "lead_url": clean_url,
                "title": "Open Tab",
                "visited_at": now_iso,
                "source": "open_tab",
            }

    if config.ENABLE_CHROME_SQLITE_HISTORY_COPY:
        for item in read_local_chrome_history_sqlite(lookback_hours=lookback_hours, max_results=max_leads):
            u = item["lead_url"]
            if u not in combined:
                combined[u] = item

        synced_items = await scrape_synced_tabs_and_history_ui(context, max_results=max_leads)
        for item in synced_items:
            u = item["lead_url"]
            if u not in combined:
                combined[u] = item

    results = list(combined.values())
    logger.info(
        f"Discovered {len(results)} open SuperLeap lead tab(s)."
    )
    audit_logger.emit(
        "LOOP_A_DNP",
        "INFO",
        "-",
        "OPEN_TABS_SCAN",
        f"Discovered {len(results)} open CRM lead tab(s)",
    )
    return results[:max_leads]


def is_outbound_not_connected_pending_disposition(page_text: str) -> bool:
    """
    Determines if an `Outbound Not Connected` call on `page_text` is genuinely un-dispositioned,
    preventing false positives when revisiting an older lead that already has a logged DNP:
      1. Must contain `Outbound Not Connected`.
      2. If `Call Connected` appears *before* (higher/newer in the activity feed than) the first
         `Outbound Not Connected`, the latest call connected -> False.
      3. Compares parsed age right around `Outbound Not Connected` vs `Last Disposition Details`:
         - If the call itself is older than 3 hours AND `Last Disposition Details` has an equal or
           fresher timestamp (`disp_age <= call_age + 0.1`), that call was already dispositioned -> False.
    """
    if not page_text or "outbound not connected" not in page_text.lower():
        return False

    lower = page_text.lower()
    idx_nc = lower.find("outbound not connected")
    idx_conn = lower.find("outbound connected")
    if idx_conn == -1:
        idx_conn = lower.find("call connected")
    if 0 <= idx_conn < idx_nc:
        return False

    now = datetime.now()

    # Extract timestamp snippet immediately near the first "Outbound Not Connected"
    nc_window = page_text[idx_nc : idx_nc + 140].splitlines()
    call_age: Optional[float] = None
    for ln in nc_window[:2]:
        age = lead_sniper.parse_activity_age_hours(ln, now)
        if age is not None:
            call_age = age
            break

    # Extract timestamp from "Last Disposition Details" block if present
    disp_age: Optional[float] = None
    m_disp = re.search(r"Last Disposition Details([\s\S]{0,200})", page_text, re.IGNORECASE)
    if m_disp:
        for ln in m_disp.group(1).splitlines():
            age = lead_sniper.parse_activity_age_hours(ln.strip(), now)
            if age is not None:
                disp_age = age
                break

    if call_age is not None and disp_age is not None:
        # If last disposition is newer than the unconnected call, or both happened together >2h ago
        if disp_age + 0.08 < call_age:
            return False
        if call_age > 2.0 and abs(call_age - disp_age) <= 0.25:
            return False

    # If the unconnected call happened > 12h ago (outside today's calling session), don't auto-DNP stale calls
    if call_age is not None and call_age > 12.0:
        return False

    return True


async def inspect_lead_page_for_pending_dnp_or_target(page: Page, lead_url: str) -> dict:
    """
    Visits a specific lead URL and checks:
      1. Current Owner (auto-targets if owned by another rep)
      2. Whether a fresh, un-dispositioned `Outbound Not Connected` call needs Auto-DNP.
    """
    if page.url.split("?")[0].rstrip("/") != lead_url.split("?")[0].rstrip("/"):
        await page.goto(lead_url, wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(1800)

    page_text = await page.inner_text("body")

    lead_name = "Unknown Lead"
    try:
        title_str = (await page.title()).split("|")[0].strip()
        if title_str and title_str.lower() != "superleap":
            lead_name = title_str
        else:
            loc = page.locator(config.SUPERLEAP_SELECTORS["lead_name_header"]).first
            if await loc.count() > 0:
                lead_name = (await loc.inner_text(timeout=1500)).strip()
    except Exception:
        pass

    lead_phone = ""
    try:
        p_loc = page.locator(config.SUPERLEAP_SELECTORS["lead_phone"]).first
        if await p_loc.count() > 0:
            lead_phone = (await p_loc.inner_text(timeout=1500)).strip()
    except Exception:
        pass

    current_owner = ""
    try:
        owner_loc = page.locator(config.SNIPER_SELECTORS["lead_page_owner_trigger"]).first
        if await owner_loc.count() > 0:
            current_owner = (await owner_loc.inner_text(timeout=1500)).strip()
    except Exception:
        pass

    has_pending_nc = is_outbound_not_connected_pending_disposition(page_text)
    submit_btn = page.get_by_role("button", name=config.SUPERLEAP_SELECTORS["submit_button_name"])
    form_ready = await submit_btn.count() > 0

    return {
        "lead_url": lead_url,
        "lead_name": lead_name,
        "lead_phone": lead_phone,
        "current_owner": current_owner,
        "page_text": page_text,
        "needs_auto_dnp": bool(has_pending_nc and form_ready),
    }
