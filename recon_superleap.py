r"""
SuperLeap Recon & Network Sniffer (`recon_superleap.py`)
--------------------------------------------------------
Run this script once while a Lead page is open in your CDP Chrome window:
    .\.venv\Scripts\python recon_superleap.py

What it does:
1. Connects to your open Chrome browser over port 9222.
2. Scans the active SuperLeap tab and dumps all headings, inputs, dropdowns, and buttons
   into `captured_superleap_dom.json` (so we have exact selectors).
3. Listens for 90 seconds while you manually fill & save ONE disposition in SuperLeap,
   capturing the exact outgoing POST/PUT/PATCH API call into `captured_superleap_request.json`!
"""

import asyncio
import json
from datetime import datetime
from playwright.async_api import async_playwright
import config


async def run_recon():
    print("=" * 72)
    print("🔍 LEAPFAR — SUPERLEAP DOM & NETWORK RECON TOOL")
    print("=" * 72)
    print(f"Connecting to Chrome over CDP at {config.CDP_URL} ...")

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(config.CDP_URL)
        except Exception as e:
            print(f"\n❌ Could not connect to Chrome on {config.CDP_URL}.")
            print("👉 Make sure you launched Chrome using `launch_chrome.bat` first!")
            print(f"   Error details: {e}")
            return

        # Find the open SuperLeap tab (or fallback to active page)
        target_page = None
        all_pages = []
        for ctx in browser.contexts:
            for page in ctx.pages:
                all_pages.append(page)
                if config.SUPERLEAP_URL_MATCH in page.url.lower():
                    target_page = page
                    break
            if target_page:
                break

        if not target_page:
            print(f"\n⚠️ No tab matching '{config.SUPERLEAP_URL_MATCH}' found.")
            print("Open tabs currently visible:")
            for idx, page in enumerate(all_pages):
                print(f"  [{idx + 1}] {page.url}")
            if all_pages:
                print("\n👉 Open a Lead inside SuperLeap in that Chrome window and run this script again.")
            return

        if getattr(config, "ALLOW_WINDOW_FOCUS", False):
            await target_page.bring_to_front()
        print(f"\n✅ Attached to SuperLeap tab: {target_page.url}")

        # --------------------------------------------------------------------
        # PART 1: Scrape DOM Elements (Headings, Inputs, Dropdowns, Buttons)
        # --------------------------------------------------------------------
        print("\n📸 Scanning page DOM for headings, form fields, dropdowns, and buttons...")
        dom_snapshot = await target_page.evaluate(
            """() => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
                const getAttrs = (el) => ({
                    tag: el.tagName.toLowerCase(),
                    text: clean(el.innerText || el.value),
                    id: el.id || null,
                    name: el.getAttribute('name'),
                    type: el.getAttribute('type'),
                    placeholder: el.getAttribute('placeholder'),
                    ariaLabel: el.getAttribute('aria-label'),
                    role: el.getAttribute('role'),
                    dataTestId: el.getAttribute('data-testid') || el.getAttribute('data-cy'),
                    className: clean(typeof el.className === 'string' ? el.className : '')
                });

                const headings = Array.from(document.querySelectorAll('h1, h2, h3, [class*="lead" i], [class*="name" i]'))
                    .map(getAttrs)
                    .filter(x => x.text && x.text.length > 1)
                    .slice(0, 30);

                const inputs = Array.from(document.querySelectorAll('input, textarea, select, [role="combobox"], [role="listbox"], [contenteditable="true"]'))
                    .map(getAttrs);

                const buttons = Array.from(document.querySelectorAll('button, [role="button"], input[type="submit"]'))
                    .map(getAttrs)
                    .filter(x => x.text || x.ariaLabel || x.dataTestId);

                const labels = Array.from(document.querySelectorAll('label'))
                    .map(el => ({
                        text: clean(el.innerText),
                        htmlFor: el.getAttribute('for'),
                        className: clean(el.className)
                    }))
                    .filter(x => x.text);

                return {
                    url: window.location.href,
                    title: document.title,
                    headings,
                    labels,
                    inputs,
                    buttons
                };
            }"""
        )

        dom_file = "captured_superleap_dom.json"
        with open(dom_file, "w", encoding="utf-8") as f:
            json.dump(dom_snapshot, f, indent=2, ensure_ascii=False)

        print(f"💾 Saved DOM structure to `{dom_file}`!")
        print(f"   • Headings found : {len(dom_snapshot['headings'])}")
        print(f"   • Labels found   : {len(dom_snapshot['labels'])}")
        print(f"   • Inputs/Fields  : {len(dom_snapshot['inputs'])}")
        print(f"   • Buttons found  : {len(dom_snapshot['buttons'])}")

        # --------------------------------------------------------------------
        # PART 2: Live Network Request Sniffer (Captures Disposition Save API)
        # --------------------------------------------------------------------
        captured_requests = []

        async def on_request(request):
            if request.method in ("POST", "PUT", "PATCH") and request.resource_type in ("fetch", "xhr"):
                # Skip noisy analytics/telemetry endpoints
                ignore_domains = ("google-analytics", "clarity.ms", "sentry.io", "mixpanel", "hotjar", "segment.io")
                if any(d in request.url.lower() for d in ignore_domains):
                    return

                post_data = request.post_data
                parsed_body = post_data
                if post_data:
                    try:
                        parsed_body = json.loads(post_data)
                    except Exception:
                        pass

                # SECURITY: Never capture Authorization, Cookie, CSRF tokens, or raw PII payloads to disk
                entry = {
                    "timestamp": datetime.now().isoformat(),
                    "method": request.method,
                    "url": request.url.split("?")[0],
                    "headers": {
                        k: v for k, v in request.headers.items()
                        if k.lower() in ("content-type", "accept")
                    },
                    "body_keys": list(parsed_body.keys()) if isinstance(parsed_body, dict) else [],
                }
                captured_requests.append(entry)
                print(f"\n🎯 CAPTURED [{request.method}] {request.url}")
                print(f"   Body: {json.dumps(parsed_body, ensure_ascii=False)[:300]}")

                with open("captured_superleap_request.json", "w", encoding="utf-8") as f:
                    json.dump(captured_requests, f, indent=2, ensure_ascii=False)
                print("   💾 Saved to `captured_superleap_request.json`!")

        target_page.on("request", on_request)

        print("\n" + "=" * 72)
        print("🎧 LISTENING FOR NETWORK REQUESTS (90 Seconds)")
        print("👉 Now switch to your SuperLeap tab in Chrome:")
        print("   1. Click the Disposition dropdown (so we see its options)")
        print("   2. Or submit 1 test disposition (e.g., RNR) to capture the exact API call!")
        print("   (Press Ctrl+C anytime to stop early)")
        print("=" * 72)

        try:
            for remaining in range(90, 0, -1):
                await asyncio.sleep(1)
        except KeyboardInterrupt:
            pass

        print("\n✅ Recon complete!")
        if captured_requests:
            print(f"🎉 Captured {len(captured_requests)} API request(s) in `captured_superleap_request.json`.")
        else:
            print("ℹ️ No POST/PUT requests captured during the window, but `captured_superleap_dom.json` is ready.")


if __name__ == "__main__":
    try:
        asyncio.run(run_recon())
    except KeyboardInterrupt:
        print("\nStopped by user.")
