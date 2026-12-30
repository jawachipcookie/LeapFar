r"""
Dora Notification Panel DOM Recon Helper (`recon_dora.py`)
----------------------------------------------------------
Attaches to Chrome CDP (`localhost:9222`), opens or attaches to the Dora Notifications
tab (strictly reusing 1 worker tab), captures live DOM selectors & structure, and writes
a gitignored snapshot to `captured_dora_dom.json` for zero-guesswork maintenance.
"""

import asyncio
import json
import os
from datetime import datetime

from playwright.async_api import async_playwright

import config
import lead_sniper

OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captured_dora_dom.json")


async def run_dora_recon(cdp_url: str = "", dora_url: str = "") -> dict:
    cdp = cdp_url or config.CDP_URL
    url = dora_url or config.DORA_NOTIFICATIONS_URL

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp)
        ctx = browser.contexts[0]
        existing = next((pg for pg in ctx.pages if "zen-dora.guvilabs.com" in (pg.url or "").lower()), None)
        owned_worker = False
        page = existing
        if page is None:
            page = await lead_sniper.get_or_create_background_worker_page(browser)
            owned_worker = True

        try:
            if "notifications" not in (page.url or "").lower():
                await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(3000)

            captured = await page.evaluate(
                """() => {
                    const bell = document.querySelector('button[title="Notifications"]');
                    const navBtns = Array.from(document.querySelectorAll('nav[aria-label="Notification filters"] button')).map((b) => ({
                        text: (b.innerText || '').replace(/\\s+/g, ' ').trim(),
                        ariaCurrent: b.getAttribute('aria-current') || '',
                    }));
                    const markAll = Array.from(document.querySelectorAll('button')).find((b) =>
                        /mark all.*read/i.test((b.innerText || '').trim())
                    );
                    const perItemBtns = document.querySelectorAll('button[aria-label="Mark as read"]').length;
                    const rows = Array.from(document.querySelectorAll('li[role="link"], [data-testid="dora-notif-item"]')).slice(0, 10).map((li) => ({
                        ariaLabel: li.getAttribute('aria-label') || '',
                        text: (li.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 180),
                        hasMarkReadBtn: Boolean(li.querySelector('button[aria-label="Mark as read"]')),
                        href: li.querySelector('a[href]') ? li.querySelector('a[href]').getAttribute('href') : '',
                    }));
                    return {
                        url: window.location.href,
                        title: document.title,
                        bell_aria: bell ? bell.getAttribute('aria-label') : null,
                        nav_filters: navBtns,
                        has_native_mark_all_btn: Boolean(markAll),
                        per_item_mark_read_count: perItemBtns,
                        sample_rows: rows,
                    };
                }"""
            )
            payload = {
                "captured_at": datetime.now().isoformat(timespec="seconds"),
                "configured_selectors": config.DORA_SELECTORS,
                "live_dom": captured,
            }
            with open(OUT_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            return payload
        finally:
            if owned_worker:
                await lead_sniper.park_worker_page_safely(page)


if __name__ == "__main__":
    res = asyncio.run(run_dora_recon())
    print(f"Saved Dora DOM recon snapshot to {OUT_PATH}")
    print(json.dumps(res["live_dom"], indent=2, ensure_ascii=False))
