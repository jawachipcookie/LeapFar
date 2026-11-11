r"""
SuperLeap Telephony Dashboard Crawler & Local ML Dataset Harvester (`telephony_harvester.py`)
---------------------------------------------------------------------------------------------
Implements the exact SuperLeap Telephony Dashboard flow:
  1. Navigates to `Dashboards` ➔ `Telephony Dashboard` ➔ selects `Today`
  2. Scrolls the agent stats table to find `config.CRM_OWNER_NAME`
  3. Clicks the `Call Connected` (or `Not Connected`) metric cell in your row
     to open the live list of every lead you dialed today
  4. Extracts all Lead Links (`/lead/records/...`) from that live drawer/table
  5. Opens each Lead Record and harvests the 4 Training Pillars into `training_vault/`
     (strictly gitignored, 100% local on your PC):
       - Pillar 1: Lead Background Details & Profile Metadata
       - Pillar 2: SuperLeap's "Lead 360" Summary (Naive Baseline AI Summary)
       - Pillar 3: Your Human Comments, Labels & Activity Timeline (Expert Ground Truth)
       - Pillar 4: Downloaded Call Recording Audio (`.mp3`/`.wav`) + Local CPU Transcript
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from typing import Optional
from playwright.async_api import async_playwright, BrowserContext, Page

import config

logger = logging.getLogger("LeapFar.TelephonyHarvester")


def ensure_vault_dirs(lead_id: str) -> str:
    base = os.path.abspath(config.TRAINING_VAULT_DIR)
    lead_dir = os.path.join(base, "leads", lead_id)
    os.makedirs(os.path.join(lead_dir, "audio"), exist_ok=True)
    return lead_dir


async def navigate_to_telephony_dashboard_and_open_calls(
    page: Page,
    agent_name: str,
    column_type: str = "connected",  # "connected" or "not_connected"
) -> list[dict]:
    """
    Navigates:
      Dashboards ➔ Telephony Dashboard ➔ Today ➔ Scrolls to `agent_name` row ➔
      Clicks the `Call Connected` (or `Not Connected`) numeric value ➔
      Returns the list of `{lead_name, lead_url}` from the live drill-down list!
    """
    await page.bring_to_front()

    # Step 1: Click "Dashboards" in sidebar/nav if not already on Telephony Dashboard
    if "telephony" not in page.url.lower():
        try:
            dash_nav = page.get_by_text("Dashboards", exact=False).first
            if await dash_nav.count() > 0:
                await dash_nav.click(timeout=3000)
                await page.wait_for_timeout(800)
            tel_nav = page.get_by_text("Telephony Dashboard", exact=False).first
            if await tel_nav.count() > 0:
                await tel_nav.click(timeout=3000)
                await page.wait_for_timeout(2000)
        except Exception as e:
            logger.debug(f"Sidebar navigation to Telephony Dashboard note: {e}")

    # Step 2: Ensure "Today" date filter is active
    try:
        today_btn = page.get_by_text("Today", exact=True).first
        if await today_btn.count() > 0 and await today_btn.is_visible():
            await today_btn.click(timeout=2000)
            await page.wait_for_timeout(1200)
    except Exception:
        pass

    # Step 3: Scroll to `agent_name` inside the stats table and locate the Call Connected column
    target_col_keywords = (
        ["call connected", "connected", "answered"]
        if column_type == "connected"
        else ["not connected", "unanswered", "missed", "failed", "dnp"]
    )

    clicked_stat = await page.evaluate(
        """({ agentName, colKeywords }) => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const lowerAgent = agentName.toLowerCase();

            // 1. Identify column index from table headers
            const headers = Array.from(
                document.querySelectorAll('thead th, [role="columnheader"], .table-header div, tr:first-child th')
            ).map(el => clean(el.innerText).toLowerCase());

            let targetColIdx = -1;
            for (let i = 0; i < headers.length; i++) {
                if (colKeywords.some(k => headers[i].includes(k))) {
                    targetColIdx = i;
                    break;
                }
            }

            // 2. Find the row containing `agentName`
            const rows = Array.from(document.querySelectorAll('tbody tr, [role="row"]'));
            for (const row of rows) {
                const rowText = clean(row.innerText).toLowerCase();
                if (!rowText.includes(lowerAgent)) continue;

                row.scrollIntoView({ behavior: 'smooth', block: 'center' });
                const cells = Array.from(row.querySelectorAll('td, [role="cell"], [role="gridcell"]'));

                // Click the specific column cell (or link/button inside it)
                if (targetColIdx >= 0 && targetColIdx < cells.length) {
                    const cell = cells[targetColIdx];
                    const clickable = cell.querySelector('a, button, span[class*="link" i], div') || cell;
                    clickable.click();
                    return { clicked: true, cellText: clean(cell.innerText), colIdx: targetColIdx };
                }

                // Fallback: click the first numeric link/button cell in the agent's row
                for (let j = 1; j < cells.length; j++) {
                    const txt = clean(cells[j].innerText);
                    if (/^\\d+$/.test(txt) && parseInt(txt, 10) > 0) {
                        const clickable = cells[j].querySelector('a, button, span') || cells[j];
                        clickable.click();
                        return { clicked: true, cellText: txt, colIdx: j };
                    }
                }
            }
            return { clicked: false };
        }""",
        {"agentName": agent_name, "colKeywords": target_col_keywords},
    )

    if clicked_stat.get("clicked"):
        logger.info(
            f"Clicked '{column_type}' stat cell (value={clicked_stat.get('cellText')}) for {agent_name}"
        )
        await page.wait_for_timeout(2000)

    # Step 4: Scrape all Lead Links that appear in the live drill-down list/drawer
    leads = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const anchors = Array.from(document.querySelectorAll('a[href*="/lead/records/"], a[href*="/leads/"]'));
            const seen = new Set();
            const results = [];
            for (const a of anchors) {
                const cleanUrl = a.href.split('#')[0].split('?')[0].replace(/\\/+$/, '');
                if (!cleanUrl || seen.has(cleanUrl)) continue;
                seen.add(cleanUrl);
                results.push({
                    lead_name: clean(a.innerText) || 'Lead',
                    lead_url: cleanUrl
                });
            }
            return results;
        }"""
    )
    logger.info(f"Found {len(leads)} lead link(s) in Telephony Dashboard live drill-down.")
    return leads


async def harvest_lead_360_and_calls(
    context: BrowserContext,
    page: Page,
    lead_url: str,
    transcribe_audio: bool = False,
) -> dict:
    """
    Opens a single Lead Record page and harvests all 4 Training Pillars into `training_vault/`:
      1. Lead Background Details (all profile key-value pairs)
      2. Lead 360 Summary (SuperLeap's built-in AI summary)
      3. Human Comments & Activity Log (your comments, labels, and disposition notes)
      4. Call Recordings (downloads `.mp3`/`.wav` audio files + optional local CPU transcription)
    """
    clean_url = lead_url.split("#")[0].split("?")[0].rstrip("/")
    lead_id = clean_url.split("/")[-1]
    lead_dir = ensure_vault_dirs(lead_id)

    # Intercept any audio file URLs requested by the page
    discovered_audio_urls: set[str] = set()

    def on_response(response):
        u = response.url
        ct = (response.headers.get("content-type") or "").lower()
        if any(ext in u.lower() for ext in (".mp3", ".wav", ".ogg", ".m4a")) or "audio/" in ct:
            discovered_audio_urls.add(u)

    page.on("response", on_response)

    try:
        await page.goto(clean_url, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(2500)

        # Click any "Play" or "Recording" expanders so lazy `<audio>` tags mount in DOM
        try:
            play_btns = page.locator("button[aria-label*='play' i], [data-testid*='recording' i], audio")
            if await play_btns.count() > 0:
                await page.wait_for_timeout(500)
        except Exception:
            pass

        scraped = await page.evaluate(
            """() => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

                // 1. Lead Name from Title
                const titleName = document.title.split('|')[0].trim();

                // 2. Extract "Lead 360" Summary card
                let lead360 = '';
                const allHeadings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, div, span'));
                for (const el of allHeadings) {
                    const txt = clean(el.innerText);
                    if (/^lead\\s*360/i.test(txt) || txt.toLowerCase() === 'lead 360 summary') {
                        const card = el.closest('.card, section, [class*="card" i], [class*="summary" i]') || el.parentElement?.parentElement;
                        if (card) {
                            lead360 = clean(card.innerText);
                            break;
                        }
                    }
                }

                // 3. Extract Lead Background Details (Key-Value fields on sidebar/profile)
                const backgroundFields = {};
                const labels = Array.from(document.querySelectorAll('label, [class*="label" i], dt'));
                for (const lbl of labels) {
                    const k = clean(lbl.innerText);
                    const nextEl = lbl.nextElementSibling;
                    if (k && k.length < 50 && nextEl) {
                        const v = clean(nextEl.innerText || nextEl.value || '');
                        if (v && v.length < 300) backgroundFields[k] = v;
                    }
                }

                // 4. Extract Human Comments, Notes & Activity Feed items
                const commentsAndNotes = Array.from(
                    document.querySelectorAll('[class*="comment" i], [class*="activity" i], [class*="timeline" i], [class*="note" i]')
                )
                    .map(el => clean(el.innerText))
                    .filter(t => t.length > 5 && t.length < 2000)
                    .slice(0, 40);

                // 5. Extract any <audio> or <source> or download links for call recordings
                const audioUrls = [];
                document.querySelectorAll('audio, audio source, a[href*=".mp3"], a[href*=".wav"], a[href*="recording" i]').forEach(el => {
                    const src = el.src || el.href || el.getAttribute('src');
                    if (src && src.startsWith('http')) audioUrls.push(src);
                });

                return {
                    lead_name: titleName || 'Unknown',
                    lead_360_summary: lead360,
                    background_details: backgroundFields,
                    human_comments_and_timeline: Array.from(new Set(commentsAndNotes)),
                    full_page_text: clean(document.body.innerText).slice(0, 15000),
                    dom_audio_urls: Array.from(new Set(audioUrls))
                };
            }"""
        )

        all_audio_urls = list(discovered_audio_urls.union(set(scraped.get("dom_audio_urls") or [])))
        downloaded_files = []
        transcripts = []

        # Download call recording audio files using the browser's authenticated request context
        for idx, audio_url in enumerate(all_audio_urls):
            try:
                ext = ".mp3"
                for candidate_ext in (".wav", ".ogg", ".m4a", ".mp3"):
                    if candidate_ext in audio_url.lower():
                        ext = candidate_ext
                        break
                audio_filename = f"call_{idx + 1}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
                local_audio_path = os.path.join(lead_dir, "audio", audio_filename)

                api_resp = await context.request.get(audio_url, timeout=30000)
                if api_resp.ok:
                    body_bytes = await api_resp.body()
                    with open(local_audio_path, "wb") as af:
                        af.write(body_bytes)
                    downloaded_files.append(local_audio_path)

                    # Optional lightweight local CPU transcription via faster-whisper (int8)
                    if transcribe_audio:
                        try:
                            from faster_whisper import WhisperModel
                            whisper = WhisperModel("base", device="cpu", compute_type="int8")
                            segments, info = whisper.transcribe(local_audio_path)
                            seg_list = [
                                {"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
                                for s in segments
                            ]
                            full_tx = " ".join(s["text"] for s in seg_list)
                            transcripts.append(
                                {
                                    "audio_file": local_audio_path,
                                    "language": info.language,
                                    "duration_sec": round(info.duration, 2),
                                    "transcript": full_tx,
                                    "segments": seg_list,
                                }
                            )
                        except ImportError:
                            logger.info("Install `faster-whisper` (`pip install faster-whisper`) to auto-transcribe downloaded calls on CPU.")
            except Exception as dl_err:
                logger.debug(f"Could not download audio {audio_url}: {dl_err}")

        record = {
            "harvested_at": datetime.now().isoformat(),
            "lead_id": lead_id,
            "lead_name": scraped["lead_name"],
            "lead_url": clean_url,
            "lead_360_summary": scraped["lead_360_summary"],
            "background_details": scraped["background_details"],
            "human_comments_and_timeline": scraped["human_comments_and_timeline"],
            "audio_urls_found": all_audio_urls,
            "local_audio_files": downloaded_files,
            "local_transcripts": transcripts,
        }

        # Save per-lead JSON snapshot
        lead_json_path = os.path.join(lead_dir, "lead_training_record.json")
        with open(lead_json_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, ensure_ascii=False)

        # Append to master JSONL dataset for future fine-tuning
        dataset_jsonl = os.path.join(os.path.abspath(config.TRAINING_VAULT_DIR), "sales_dataset.jsonl")
        with open(dataset_jsonl, "a", encoding="utf-8") as jf:
            jf.write(json.dumps(record, ensure_ascii=False) + "\n")

        # Run Forensic Telemetry & Bayesian SFT/DPO Smoothing Pipeline (MASTERPROMPT.md v4.0)
        try:
            import forensic_telemetry
            forensic_out = forensic_telemetry.build_masterprompt_payload_and_training_pairs(
                record, vault_dir=os.path.abspath(config.TRAINING_VAULT_DIR)
            )
            mp_input_path = os.path.join(lead_dir, "masterprompt_input.xml")
            with open(mp_input_path, "w", encoding="utf-8") as mf:
                mf.write(forensic_out["masterprompt_payload"])
        except Exception as ft_err:
            logger.debug(f"Forensic telemetry smoothing note: {ft_err}")

        return record
    finally:
        page.remove_listener("response", on_response)

