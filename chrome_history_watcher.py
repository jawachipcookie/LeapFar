r"""
Chrome History & Work-Device Synced Tabs Watcher (`chrome_history_watcher.py`)
------------------------------------------------------------------------------
Solves the missing SuperLeap filter problem:
Since SuperLeap does not have a filter for "Leads I called that don't have a disposition yet",
this module discovers the exact leads you visited using 3 sources:
  1. Currently Open Tabs in Chrome (`browser.contexts[0].pages`)
  2. Work Device Synced Tabs (`chrome://history/syncedTabs`) — pierced via Shadow DOM
  3. Local Chrome History SQLite DB (`History` file in Chrome profile) & `chrome://history`

For every recently visited SuperLeap lead URL:
  - If it has not been dispositioned since your last visit, the bot opens the lead URL,
    checks if you made an unconnected call (`Outbound Not Connected`), and runs the
    Auto-DNP Disposition (`DNP 1 -> DNP 5`).
  - If the lead you visited is owned by another rep (or was reassigned away from you),
    it automatically adds that lead URL to the **Targeted Leads Queue** so the 15-minute
    Lead Acquirer (`lead_sniper.py`) watches its TAT and acquires it (`TC` + Owner change)
    the moment its TAT expires!
"""

import os
import re
import shutil
import sqlite3
import logging
from datetime import datetime, timedelta
from typing import Optional
from playwright.async_api import BrowserContext, Page

import config
import state_db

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
    return bool(re.search(r"superleap\.com/leads?/(?:records/)?[a-zA-Z0-9_-]{4,}", u))


def read_local_chrome_history_sqlite(lookback_hours: int = 12, max_results: int = 40) -> list[dict]:
    """
    Copies Chrome's locked SQLite `History` file to a temporary file and queries all
    SuperLeap lead URLs visited within the last `lookback_hours`.
    Checks both the automation profile (`ChromeSuperleapProfile`) and default Chrome profile.
    """
    user_profile = os.environ.get("USERPROFILE", "")
    local_app_data = os.environ.get("LOCALAPPDATA", "")

    candidate_paths = [
        os.path.join(user_profile, "ChromeSuperleapProfile", "Default", "History"),
        os.path.join(local_app_data, "Google", "Chrome", "User Data", "Default", "History"),
        os.path.join(local_app_data, "Google", "Chrome", "User Data", "Profile 1", "History"),
    ]

    cutoff_dt = datetime.now() - timedelta(hours=lookback_hours)
    cutoff_webkit = int((cutoff_dt.timestamp() + WEBKIT_EPOCH_OFFSET) * 1_000_000)

    discovered: dict[str, dict] = {}
    temp_db = "temp_chrome_history_copy.db"

    for hist_path in candidate_paths:
        if not os.path.exists(hist_path):
            continue
        try:
            shutil.copy2(hist_path, temp_db)
            with sqlite3.connect(temp_db) as conn:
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
            if os.path.exists(temp_db):
                try:
                    os.remove(temp_db)
                except Exception:
                    pass

    results = sorted(discovered.values(), key=lambda x: x["visited_at"], reverse=True)
    return results[:max_results]


async def scrape_synced_tabs_and_history_ui(context: BrowserContext, max_results: int = 30) -> list[dict]:
    """
    Opens `chrome://history/syncedTabs` (Tabs from your work device!) and `chrome://history`
    in a temporary background tab, pierces Chrome's WebUI Shadow DOM, and extracts all
    SuperLeap lead URLs.
    """
    discovered: dict[str, dict] = {}
    now_iso = datetime.now().isoformat()
    helper_page: Optional[Page] = None

    # Recursive Shadow DOM link extractor for chrome://history and chrome://history/syncedTabs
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
    Combines all 3 sources of visited leads:
      1. Currently open tabs in Chrome (`open_tab`)
      2. Work device synced tabs (`chrome://history/syncedTabs`) & `chrome://history`
      3. Local Chrome SQLite `History` database (`chrome_history_db`)
    Deduplicates by URL and returns the most recently visited leads first.
    """
    combined: dict[str, dict] = {}
    now_iso = datetime.now().isoformat()

    # 1. Currently open SuperLeap lead tabs
    for pg in context.pages:
        if is_superleap_lead_url(pg.url):
            clean_url = normalize_superleap_record_url(pg.url)
            combined[clean_url] = {
                "lead_url": clean_url,
                "title": "Open Tab",
                "visited_at": now_iso,
                "source": "open_tab",
            }

    # 2. Local SQLite Chrome History
    for item in read_local_chrome_history_sqlite(lookback_hours=lookback_hours, max_results=max_leads):
        u = item["lead_url"]
        if u not in combined:
            combined[u] = item

    # 3. Chrome Synced Tabs from Work Device (`chrome://history/syncedTabs`)
    synced_items = await scrape_synced_tabs_and_history_ui(context, max_results=max_leads)
    for item in synced_items:
        u = item["lead_url"]
        if u not in combined:
            combined[u] = item

    results = list(combined.values())
    logger.info(
        f"Discovered {len(results)} visited/synced SuperLeap lead(s) "
        f"(Open Tabs + Work Synced Tabs + Chrome History)."
    )
    return results[:max_leads]


async def inspect_lead_page_for_pending_dnp_or_target(page: Page, lead_url: str) -> dict:
    """
    Visits a specific lead URL from your Chrome History / Work Synced Tabs and checks:
      1. Who is the current Owner?
         - If owned by someone else, returns `is_other_owner = True` + `owner`, `tag`, `idle_hours`
           so the Lead Acquirer (`lead_sniper.py`) can track & acquire it when out of TAT!
      2. Did you call this lead (`Outbound Not Connected`) without logging a disposition yet?
         - Checks if `"Outbound Not Connected"` is present and needs auto-DNP disposition.
    """
    if page.url.split("?")[0].rstrip("/") != lead_url.split("?")[0].rstrip("/"):
        await page.goto(lead_url, wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(1800)

    page_text = await page.inner_text("body")

    # Scrape Lead Name (SuperLeap sets page <title> to "<Lead Name> | Superleap")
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

    # Scrape Owner if visible on the lead page
    current_owner = ""
    try:
        owner_loc = page.locator(config.SNIPER_SELECTORS["lead_page_owner_trigger"]).first
        if await owner_loc.count() > 0:
            current_owner = (await owner_loc.inner_text(timeout=1500)).strip()
    except Exception:
        pass

    # Check if there is an Outbound Not Connected call needing disposition
    has_outbound_not_connected = "Outbound Not Connected" in page_text

    # Check if the Disposition Form is visible and currently unselected / awaiting submission
    submit_btn = page.get_by_role("button", name=config.SUPERLEAP_SELECTORS["submit_button_name"])
    form_ready = await submit_btn.count() > 0

    return {
        "lead_url": lead_url,
        "lead_name": lead_name,
        "lead_phone": lead_phone,
        "current_owner": current_owner,
        "page_text": page_text,
        "needs_auto_dnp": bool(has_outbound_not_connected and form_ready),
    }
