r"""
24/7 Hourly Reactivated Lead Sniper & Ownership Watchdog (`lead_sniper.py`)
---------------------------------------------------------------------------
What this module does every hour (with human-like random timing jitter):
1. Opens/attaches to the SuperLeap Leads view and activates your pre-saved
   "Reactivated" filter (or applies the filter automatically).
2. Scrapes all leads currently visible in the Reactivated filter (even as old names
   stay and new names get added).
3. Compares every lead against `state_db.py` (SQLite) to:
   - Alert you IMMEDIATELY if someone captured/stole a lead that belonged to you!
   - Alert you if one of your own leads just reactivated!
4. Evaluates TAT rules on other owners' reactivated leads:
   - Pipelined / VC Scheduled / Enrolled -> NEVER TOUCH.
   - DNP / RNR / Switch Off / Busy       -> 24 hours TAT.
   - Follow-Up / Callback                -> 7 days (168 hours) TAT.
   - Negative Labels                     -> Ignored unless in Reactivated filter & out of TAT.
5. If a lead is OUT OF TAT:
   - When `SNIPER_AUTO_CLAIM=True`, stealthily changes ownership to `CRM_OWNER_NAME`
     with human-like delays and notifies you on Telegram + logs to your Personal Sheet.
   - When `SNIPER_AUTO_CLAIM=False` (Watch-Only mode), sends you a one-time Telegram
     alert with the lead link and exact TAT breakdown so you can claim it with 1 click.
"""

import asyncio
import json
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Optional
from playwright.async_api import async_playwright, Page

import config
import state_db

logger = logging.getLogger("LeapFar.Sniper")


# ============================================================================
# 1. TIMESTAMP / IDLE TIME PARSER
# ============================================================================
def parse_activity_age_hours(raw_text: str, now: Optional[datetime] = None) -> Optional[float]:
    """
    Converts CRM activity timestamps (relative or absolute) into elapsed idle hours.
    Examples supported:
      - "Just now", "5 mins ago", "2 hours ago", "26 hrs ago", "3 days ago", "2w ago", "Yesterday"
      - "2026-11-05 14:30", "05 Nov 2026, 02:30 PM", "05/11/2026", "Nov 5, 2026"
    """
    if not raw_text:
        return None
    now = now or datetime.now()
    text = " ".join(raw_text.strip().lower().split())

    if any(w in text for w in ("just now", "few seconds", "a moment")):
        return 0.02
    if "yesterday" in text:
        return 28.0

    # Relative patterns: e.g. "2d 5h ago", "26 hours ago", "3 days", "45 mins"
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

    # Try common absolute date/time formats
    clean_date = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", raw_text.strip(), flags=re.IGNORECASE)
    date_formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d %b %Y, %I:%M %p",
        "%d %b %Y %I:%M %p",
        "%d %b %Y, %H:%M",
        "%d %b %Y",
        "%b %d, %Y, %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%b %d, %Y",
        "%d/%m/%Y %I:%M %p",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M",
        "%d-%m-%Y",
    ]
    for fmt in date_formats:
        try:
            dt = datetime.strptime(clean_date, fmt)
            diff = (now - dt).total_seconds() / 3600.0
            if diff >= 0:
                return round(diff, 2)
        except ValueError:
            continue

    # Try without year (e.g., "05 Nov, 02:30 PM" or "Nov 05")
    short_formats = ["%d %b, %I:%M %p", "%d %b %I:%M %p", "%d %b", "%b %d, %I:%M %p", "%b %d"]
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
# 2. TAT RULE EVALUATION ENGINE
# ============================================================================
def evaluate_tat_eligibility(
    disposition_tag: str,
    idle_hours: Optional[float],
    current_owner: str,
    in_reactivated_filter: bool = True,
) -> dict:
    """
    Applies the exact TAT rules:
    1. If already owned by `CRM_OWNER_NAME` -> Not a capture target (watched for theft).
    2. If Pipelined / VC Scheduled / Enrolled -> NEVER TOUCH (`PROTECTED_PIPELINE`).
    3. If DNP / RNR / Switch Off / Busy -> 24h TAT (`config.DNP_TAT_HOURS`).
    4. If Follow-Up / Callback -> 7d / 168h TAT (`config.FOLLOWUP_TAT_HOURS`).
    5. If Negative label -> Only eligible because it is in the Reactivated filter AND idle >= TAT.
    6. Any other tag -> Checks `config.CUSTOM_TAG_TAT_HOURS` (defaults to 24h on reactivated leads).
    """
    tag_clean = (disposition_tag or "").strip().lower()

    # 1. Already owned by you
    if state_db.is_me(current_owner):
        return {
            "eligible": False,
            "category": "ALREADY_MINE",
            "required_tat_hours": None,
            "reason": "Already owned by you",
        }

    # 2. Protected Pipeline Leads -> DO NOT TOUCH
    for prot in config.PROTECTED_PIPELINE_TAGS:
        if prot in tag_clean:
            return {
                "eligible": False,
                "category": "PROTECTED_PIPELINE",
                "required_tat_hours": None,
                "reason": f"Pipelined lead ('{disposition_tag}') — protected, never touch",
            }

    # Determine required TAT hours based on tag category
    category = "OTHER_REACTIVATED"
    required_tat = 24.0

    if any(k in tag_clean for k in config.DNP_TAGS):
        category = "DNP"
        required_tat = config.DNP_TAT_HOURS  # 24 hours
    elif any(k in tag_clean for k in config.FOLLOWUP_TAGS):
        category = "FOLLOW_UP"
        required_tat = config.FOLLOWUP_TAT_HOURS  # 7 days (168 hours)
    elif any(k in tag_clean for k in config.NEGATIVE_TAGS):
        if not in_reactivated_filter:
            return {
                "eligible": False,
                "category": "NEGATIVE_IGNORED",
                "required_tat_hours": None,
                "reason": f"Negative tag ('{disposition_tag}') outside reactivated filter",
            }
        category = "REACTIVATED_FROM_NEGATIVE"
        required_tat = config.REACTIVATED_NEGATIVE_TAT_HOURS
    else:
        for custom_key, custom_hours in config.CUSTOM_TAG_TAT_HOURS.items():
            if custom_key in tag_clean:
                category = f"CUSTOM_{custom_key.upper()}"
                required_tat = custom_hours
                break

    # If we couldn't parse idle_hours from the row text
    if idle_hours is None:
        return {
            "eligible": False,
            "category": f"{category}_UNKNOWN_TIME",
            "required_tat_hours": required_tat,
            "reason": f"Tag '{disposition_tag}' requires {required_tat:g}h TAT, but last activity time wasn't visible",
        }

    is_out_of_tat = idle_hours >= required_tat
    idle_str = f"{idle_hours:.1f}h ({idle_hours / 24:.1f}d)" if idle_hours >= 48 else f"{idle_hours:.1f}h"
    tat_str = f"{required_tat / 24:g}d ({required_tat:g}h)" if required_tat >= 48 else f"{required_tat:g}h"

    if is_out_of_tat:
        return {
            "eligible": True,
            "category": category,
            "required_tat_hours": required_tat,
            "reason": f"{category}: Idle for {idle_str} (exceeds {tat_str} TAT)",
        }
    else:
        return {
            "eligible": False,
            "category": f"{category}_WITHIN_TAT",
            "required_tat_hours": required_tat,
            "reason": f"{category}: Idle for {idle_str} (within {tat_str} TAT)",
        }


# ============================================================================
# 3. BROWSER FILTER APPLICATION & TABLE SCRAPER
# ============================================================================
async def ensure_reactivated_filter_view(page: Page) -> bool:
    """
    Ensures the watchdog page is viewing the pre-saved 'Reactivated' filter in SuperLeap.
    1. If `REACTIVATED_FILTER_URL` is set in `.env`, navigates there if not already on it.
    2. Otherwise, looks for a saved filter tab/pill/dropdown matching `REACTIVATED_FILTER_NAME`
       (default: "Reactivated") and clicks it with a human-like pause.
    """
    if config.REACTIVATED_FILTER_URL:
        if config.REACTIVATED_FILTER_URL.lower() not in page.url.lower():
            await page.goto(config.REACTIVATED_FILTER_URL, wait_until="domcontentloaded")
            await asyncio.sleep(random.uniform(2.0, 3.5))
        return True

    filter_name = config.REACTIVATED_FILTER_NAME or "Reactivated"

    # Try clicking a visible button/tab/chip with the filter name (e.g. "Reactivated")
    try:
        direct_tab = page.get_by_text(filter_name, exact=False)
        if await direct_tab.count() > 0:
            await direct_tab.first.click(timeout=2500)
            await asyncio.sleep(random.uniform(1.8, 3.0))
            return True
    except Exception:
        pass

    # Try opening the Saved Filters menu first, then clicking "Reactivated"
    try:
        trigger = page.locator(config.SNIPER_SELECTORS["saved_filter_trigger"]).first
        if await trigger.count() > 0:
            await trigger.click(timeout=2500)
            await asyncio.sleep(random.uniform(0.8, 1.5))
            option = page.get_by_text(filter_name, exact=False).first
            if await option.count() > 0:
                await option.click(timeout=2500)
                await asyncio.sleep(random.uniform(1.8, 3.0))
                return True
    except Exception as e:
        logger.debug(f"Could not auto-click filter '{filter_name}': {e}")

    return False


async def scrape_reactivated_leads_from_page(page: Page) -> list[dict]:
    """
    Extracts lead rows from the active SuperLeap list view.
    Works with both standard HTML `<table>` rows and custom React `[role='row']` / card lists
    by mapping table column headers (`Name`, `Owner`, `Stage/Disposition/Tag`, `Updated/Last Activity`)
    or using smart pattern matching per cell.
    """
    raw_rows = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

            // 1. Read column headers if present so we know exact column indices
            const headers = Array.from(
                document.querySelectorAll('thead th, [role="columnheader"], .table-header > div')
            ).map(h => clean(h.innerText).toLowerCase());

            // 2. Grab all candidate lead rows
            const rowEls = Array.from(
                document.querySelectorAll('tbody tr, [role="row"]:not(:first-child), [data-testid*="lead-row" i], .lead-row')
            );

            return rowEls.map((row, idx) => {
                const cells = Array.from(
                    row.querySelectorAll('td, [role="cell"], [role="gridcell"], .lead-cell')
                ).map(c => clean(c.innerText));

                const linkEl = row.querySelector('a[href*="lead" i], a[href]');
                const href = linkEl ? linkEl.href : '';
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
        disposition_tag = ""
        last_activity_raw = ""

        # Map via table headers first if headers align with cells
        for idx, h in enumerate(headers):
            if idx >= len(cells):
                break
            val = cells[idx]
            if not val:
                continue
            if any(k in h for k in ("name", "lead", "prospect", "student")) and not lead_name:
                lead_name = val
            elif any(k in h for k in ("phone", "mobile", "contact", "number")):
                lead_phone = val
            elif any(k in h for k in ("owner", "assigned", "assignee", "counsellor", "bda", "agent")):
                owner = val
            elif any(k in h for k in ("disposition", "stage", "status", "tag", "sub-disposition", "label")):
                disposition_tag = f"{disposition_tag} {val}".strip() if disposition_tag else val
            elif any(k in h for k in ("last", "updated", "activity", "modified", "called", "tat", "time", "date")):
                if parse_activity_age_hours(val, now) is not None or not last_activity_raw:
                    last_activity_raw = val

        # Heuristic fallback for cells if headers didn't match (e.g. React div cards)
        for cell in cells:
            if not cell:
                continue
            # Phone detection
            digits = "".join(ch for ch in cell if ch.isdigit())
            if not lead_phone and 10 <= len(digits) <= 13:
                lead_phone = cell
                continue
            # Timestamp / relative age detection
            if not last_activity_raw and parse_activity_age_hours(cell, now) is not None:
                last_activity_raw = cell
                continue
            # Known disposition/tag detection
            cell_lower = cell.lower()
            all_known_tags = (
                config.PROTECTED_PIPELINE_TAGS
                + config.DNP_TAGS
                + config.FOLLOWUP_TAGS
                + config.NEGATIVE_TAGS
                + list(config.CUSTOM_TAG_TAT_HOURS.keys())
            )
            if not disposition_tag and any(t in cell_lower for t in all_known_tags):
                disposition_tag = cell
                continue

        if not lead_name and cells:
            lead_name = cells[0]

        # Skip header-like or empty rows
        if not lead_name or lead_name.lower() in ("name", "lead name", "no leads found", "loading..."):
            continue

        idle_hours = parse_activity_age_hours(last_activity_raw, now)
        parsed_leads.append(
            {
                "row_index": r["rowIndex"],
                "lead_name": lead_name,
                "lead_phone": lead_phone,
                "lead_url": lead_url,
                "current_owner": owner,
                "disposition_tag": disposition_tag or "Reactivated",
                "last_activity_raw": last_activity_raw,
                "idle_hours": idle_hours,
            }
        )

    return parsed_leads


# ============================================================================
# 4. STEALTH OWNERSHIP CHANGER
# ============================================================================
async def change_lead_owner_on_superleap(page: Page, lead: dict, new_owner_name: str) -> bool:
    """
    Captures an eligible out-of-TAT reactivated lead by:
      1. Opening the lead detail page
      2. Writing `TC` (`config.CAPTURE_COMMENT_TEXT`) in the comments of the lead & posting it
      3. Changing the Owner of the lead to `new_owner_name`
    """
    sel = config.SNIPER_SELECTORS
    comment_text = config.CAPTURE_COMMENT_TEXT or "TC"
    await asyncio.sleep(random.uniform(1.2, 2.5))

    # Navigate to lead detail page so we can both write "TC" in comments and change Owner
    if lead.get("lead_url"):
        prev_url = page.url
        try:
            await page.goto(lead["lead_url"], wait_until="domcontentloaded")
            await asyncio.sleep(random.uniform(1.8, 3.0))

            # Step 1: Write "TC" in the lead's comments / activity notes
            try:
                comment_box = page.locator(sel["lead_comment_input"]).first
                if await comment_box.count() > 0:
                    await comment_box.click(timeout=2000)
                    await comment_box.fill(comment_text)
                    await asyncio.sleep(random.uniform(0.4, 0.9))
                    post_btn = page.locator(sel["lead_comment_submit"]).first
                    if await post_btn.count() > 0 and await post_btn.is_visible():
                        await post_btn.click(timeout=2000)
                    else:
                        await comment_box.press("Enter")
                    await asyncio.sleep(random.uniform(0.8, 1.5))
                    logger.info(f"Posted '{comment_text}' comment on lead {lead['lead_name']}")
            except Exception as comm_err:
                logger.warning(f"Could not post '{comment_text}' comment on {lead['lead_name']}: {comm_err}")

            # Step 2: Change Owner dropdown to `new_owner_name`
            owner_trigger = page.locator(sel["lead_page_owner_trigger"]).first
            if await owner_trigger.count() > 0:
                await owner_trigger.click(timeout=3000)
                await asyncio.sleep(random.uniform(0.7, 1.4))
                search_in = page.get_by_placeholder("Search here")
                if await search_in.count() > 0 and await search_in.first.is_visible():
                    await search_in.first.fill(new_owner_name)
                    await asyncio.sleep(0.3)
                opt = page.get_by_role("option", name=new_owner_name, exact=False)
                if await opt.count() > 0:
                    await opt.first.click(timeout=2500)
                else:
                    await page.get_by_text(new_owner_name, exact=False).last.click(timeout=2500)
                await asyncio.sleep(random.uniform(1.2, 2.2))
                return True
        except Exception as e:
            logger.warning(f"Could not capture lead on detail page for {lead['lead_name']}: {e}")
        finally:
            try:
                await page.goto(prev_url, wait_until="domcontentloaded")
                await asyncio.sleep(random.uniform(1.5, 2.5))
            except Exception:
                pass

    # Fallback: Inline table row owner dropdown if row doesn't have a separate detail URL
    try:
        rows = page.locator(sel["lead_row"])
        row_idx = lead.get("row_index", -1)
        if 0 <= row_idx < await rows.count():
            target_row = rows.nth(row_idx)
            owner_cell = target_row.locator(sel["owner_dropdown_trigger"]).first
            if await owner_cell.count() > 0:
                await owner_cell.click(timeout=2500)
                await asyncio.sleep(random.uniform(0.6, 1.2))
                opt = page.get_by_role("option", name=new_owner_name, exact=False)
                if await opt.count() > 0:
                    await opt.first.click(timeout=2500)
                    return True
                text_opt = page.get_by_text(new_owner_name, exact=False)
                if await text_opt.count() > 0:
                    await text_opt.last.click(timeout=2500)
                    return True
    except Exception as e:
        logger.debug(f"Inline owner change failed: {e}")

    return False


async def inspect_single_targeted_lead_page(page: Page, lead_url: str) -> Optional[dict]:
    """
    Opens a specific Targeted or Reassigned lead URL directly, scrapes its current Owner,
    Last Disposition tag, and Last Activity timestamp so we can check if it has gone out of TAT.
    """
    try:
        await page.goto(lead_url, wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(random.uniform(1.5, 2.5))

        page_text = await page.inner_text("body")
        now = datetime.now()

        # 1. Lead Name
        lead_name = "Targeted Lead"
        try:
            loc = page.locator(config.SUPERLEAP_SELECTORS["lead_name_header"]).first
            if await loc.count() > 0:
                lead_name = (await loc.inner_text(timeout=1500)).strip()
        except Exception:
            pass

        # 2. Lead Phone
        lead_phone = ""
        try:
            p_loc = page.locator(config.SUPERLEAP_SELECTORS["lead_phone"]).first
            if await p_loc.count() > 0:
                lead_phone = (await p_loc.inner_text(timeout=1500)).strip()
        except Exception:
            pass

        # 3. Current Owner
        current_owner = ""
        try:
            owner_loc = page.locator(config.SNIPER_SELECTORS["lead_page_owner_trigger"]).first
            if await owner_loc.count() > 0:
                current_owner = (await owner_loc.inner_text(timeout=1500)).strip()
        except Exception:
            pass

        # 4. Last Disposition Tag & Last Activity Time from page text
        disposition_tag = "Targeted"
        all_known_tags = (
            config.PROTECTED_PIPELINE_TAGS
            + config.DNP_TAGS
            + config.FOLLOWUP_TAGS
            + config.NEGATIVE_TAGS
        )
        text_lower = page_text.lower()
        for t in all_known_tags:
            if t in text_lower:
                disposition_tag = t
                break

        # Find relative or absolute time after "Last Disposition Details" or in activity feed
        last_activity_raw = ""
        idle_hours = None
        for line in page_text.splitlines():
            line_clean = line.strip()
            age = parse_activity_age_hours(line_clean, now)
            if age is not None:
                last_activity_raw = line_clean
                idle_hours = age
                break

        return {
            "row_index": -1,
            "lead_name": lead_name,
            "lead_phone": lead_phone,
            "lead_url": lead_url,
            "current_owner": current_owner,
            "disposition_tag": disposition_tag,
            "last_activity_raw": last_activity_raw,
            "idle_hours": idle_hours,
        }
    except Exception as e:
        logger.debug(f"Could not inspect targeted lead {lead_url}: {e}")
        return None


# ============================================================================
# 5. MAIN 15-MINUTE ACQUIRER SWEEP ORCHESTRATOR
# ============================================================================
async def run_reactivated_sniper_sweep(auto_claim: bool = False) -> dict:
    """
    Connects to Chrome over CDP and checks BOTH:
      1. Your Targeted & Reassigned Leads Watchlist (`state_db.get_targeted_and_reassigned_leads()`)
      2. The SuperLeap 'Reactivated' filter list
    Evaluates TAT rules (`DNP >= 24h`, `Follow-up >= 7d`, `Pipelined = Never touch`),
    writes `TC` in comments + changes Owner to `CRM_OWNER_NAME` when out of TAT,
    and returns structured notifications for Telegram.
    """
    state_db.init_db()
    notifications = []
    summary = {
        "scanned_count": 0,
        "targeted_checked": 0,
        "stolen_alerts": [],
        "captured_leads": [],
        "eligible_to_claim": [],
        "my_reactivated_leads": [],
        "skipped_protected": 0,
        "skipped_within_tat": 0,
        "notifications": notifications,
    }

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(config.CDP_URL)

        # Find a SuperLeap tab
        list_page = None
        fallback_page = None
        for ctx in browser.contexts:
            for page in ctx.pages:
                url_lower = page.url.lower()
                if config.SUPERLEAP_URL_MATCH in url_lower:
                    if not fallback_page:
                        fallback_page = page
                    if any(k in url_lower for k in ("filter", "list", "reactivated", "leads")):
                        list_page = page
                        break
            if list_page:
                break

        target_page = list_page or fallback_page
        if not target_page:
            raise RuntimeError("No open SuperLeap tab found in Chrome for the 15-min Lead Acquirer sweep.")

        # --------------------------------------------------------------------
        # PART A: Check Targeted & Reassigned Leads Watchlist First
        # --------------------------------------------------------------------
        targeted_rows = state_db.get_targeted_and_reassigned_leads()
        targeted_leads = []
        for t_row in targeted_rows[:15]:
            t_url = t_row.get("lead_url")
            if t_url:
                inspected = await inspect_single_targeted_lead_page(target_page, t_url)
                if inspected:
                    targeted_leads.append(inspected)
        summary["targeted_checked"] = len(targeted_leads)

        # --------------------------------------------------------------------
        # PART B: Activate & Scrape Pre-Saved "Reactivated" Filter View
        # --------------------------------------------------------------------
        await ensure_reactivated_filter_view(target_page)
        filter_leads = await scrape_reactivated_leads_from_page(target_page)

        # Combine Targeted/Reassigned leads + Reactivated filter leads (deduplicated by URL/name)
        seen_urls = set()
        leads = []
        for item in targeted_leads + filter_leads:
            key = (item.get("lead_url") or item.get("lead_name") or "").lower()
            if key and key not in seen_urls:
                seen_urls.add(key)
                leads.append(item)

        summary["scanned_count"] = len(leads)

        for lead in leads:
            lead_name = lead["lead_name"]
            lead_url = lead["lead_url"]
            lead_phone = lead["lead_phone"]
            owner = lead["current_owner"]
            tag = lead["disposition_tag"]
            raw_time = lead["last_activity_raw"]
            idle_hrs = lead["idle_hours"]

            # 1. Compare with SQLite state to detect stolen leads or newly reactivated own leads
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

            # ALERT TYPE A: Someone captured/stole your lead!
            if state_res["transition"] == "STOLEN_FROM_ME":
                alert_msg = (
                    f"🚨 **YOUR LEAD WAS CAPTURED BY SOMEONE ELSE!**\n"
                    f"• **Lead:** [{lead_name}]({lead_url or '#'})\n"
                    f"• **Previous Owner:** `{state_res['previous_owner']}` (You)\n"
                    f"• **New Owner:** `{owner}`\n"
                    f"• **Tag / Stage:** `{tag}`\n"
                    f"• **Last Activity:** `{raw_time or 'Unknown'}`"
                )
                summary["stolen_alerts"].append(lead)
                notifications.append(alert_msg)
                continue

            # ALERT TYPE B: One of your own leads just appeared in the Reactivated filter!
            if state_res["transition"] == "NEW_MY_REACTIVATED":
                alert_msg = (
                    f"🔔 **YOUR LEAD JUST REACTIVATED!**\n"
                    f"• **Lead:** [{lead_name}]({lead_url or '#'})\n"
                    f"• **Owner:** `{owner}` (You)\n"
                    f"• **Previous Tag:** `{tag}`\n"
                    f"• **Last Activity:** `{raw_time or 'Unknown'}`\n"
                    f"⚡ _Call them before your TAT expires so nobody else snipes it!_"
                )
                summary["my_reactivated_leads"].append(lead)
                notifications.append(alert_msg)
                continue

            # 2. Evaluate TAT rules for leads owned by other reps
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

            # 3. Lead is OUT OF TAT and eligible to capture!
            if auto_claim and config.CRM_OWNER_NAME and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME:
                claimed_ok = await change_lead_owner_on_superleap(
                    target_page, lead, config.CRM_OWNER_NAME
                )
                if claimed_ok:
                    state_db.log_capture_event(
                        lead_key=lead_key,
                        lead_name=lead_name,
                        lead_url=lead_url,
                        from_owner=owner,
                        to_owner=config.CRM_OWNER_NAME,
                        disposition_tag=tag,
                        reason=tat_eval["reason"],
                    )
                    summary["captured_leads"].append(lead)
                    notifications.append(
                        f"🎯 **AUTO-CAPTURED REACTIVATED LEAD!**\n"
                        f"• **Lead:** [{lead_name}]({lead_url or '#'})\n"
                        f"• **Action:** Wrote `{config.CAPTURE_COMMENT_TEXT}` in comments & changed Owner\n"
                        f"• **Previous Owner:** `{owner or 'Unassigned'}` ➔ **`{config.CRM_OWNER_NAME}`**\n"
                        f"• **Tag:** `{tag}`\n"
                        f"• **Why Eligible:** {tat_eval['reason']}"
                    )
                    continue

            # Watch-Only Mode (or if auto-claim selector needs adjustment): Notify once per lead/owner/tag
            eligible_sig = f"eligible:{(owner or '').lower()}:{tag.lower()}"
            if state_res["last_notified_event"] != eligible_sig:
                state_db.mark_notified(lead_key, eligible_sig)
                summary["eligible_to_claim"].append(lead)
                notifications.append(
                    f"👀 **REACTIVATED LEAD OUT OF TAT (Ready to Claim)**\n"
                    f"• **Lead:** [{lead_name}]({lead_url or '#'})\n"
                    f"• **Current Owner:** `{owner or 'Unknown'}`\n"
                    f"• **Tag:** `{tag}`\n"
                    f"• **TAT Check:** {tat_eval['reason']}\n"
                    f"💡 _Tap the link above to claim, or turn on `/sniper` for automatic ownership change._"
                )

    return summary
