r"""
SuperLeap Telephony Dashboard Crawler & Local ML Dataset Harvester (`telephony_harvester.py`)
---------------------------------------------------------------------------------------------
Mapped 1-to-1 to Live SuperLeap DOM (`https://app.superleap.com/dashboard?dashboardId=...`):
  1. Opens `Telephony Dashboard` directly via `TELEPHONY_DASHBOARD_URL` (or `Reports & Analytics -> Dashboards -> Telephony Dashboard`).
  2. Clicks `Today` by default (never `Yesterday` unless explicitly requested via `/checkcalls yesterday`).
  3. Matches your agent row in `Telephony Analytics - User Level` (`EMAIL` column, derived automatically from `CRM_OWNER_NAME` / `CRM_OWNER_EMAIL`).
  4. Clicks the numeric **`TOTAL ATTEMPT`** cell (`cells[2]`, e.g. `38`) to open the live `Call Analytics` drill-down table (`tableIdx: 2`).
  5. Extracts every call row (`ID | CALL_LOG_LEADNAME | FINAL STATUS | CALL_LOG_LEADSTAGE | ... | DURATION | START TIME`), parses exact `duration_seconds`, and deduplicates by `lead_url` keeping the **latest call** per lead!
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from typing import Optional
from playwright.async_api import BrowserContext, Page

import config
import audit_logger

logger = logging.getLogger("LeapFar.TelephonyHarvester")


def ensure_vault_dirs(lead_id: str) -> str:
    base = os.path.abspath(config.TRAINING_VAULT_DIR)
    lead_dir = os.path.join(base, "leads", lead_id)
    os.makedirs(os.path.join(lead_dir, "audio"), exist_ok=True)
    return lead_dir


def parse_call_duration_seconds(duration_str: str) -> int:
    """
    Parses SuperLeap call duration strings into total seconds.
    Examples: "11m: 57s" -> 717, "18m: 46s" -> 1126, "00s" -> 0, "36s" -> 36, "1h:2m:5s" -> 3725.
    """
    if not duration_str:
        return 0
    s = duration_str.lower().strip()
    total = 0
    h_m = re.search(r"(\d+)\s*h", s)
    m_m = re.search(r"(\d+)\s*m", s)
    s_m = re.search(r"(\d+)\s*s", s)
    if h_m:
        total += int(h_m.group(1)) * 3600
    if m_m:
        total += int(m_m.group(1)) * 60
    if s_m:
        total += int(s_m.group(1))
    return total


def build_agent_match_tokens(agent_name: str) -> list[str]:
    """
    Builds case-insensitive tokens to match your row in `Telephony Analytics - User Level`
    where Column 0 is your work email while `CRM_OWNER_NAME` is your full display name.
    """
    tokens = []
    env_email = os.getenv("CRM_OWNER_EMAIL", "").strip().lower()
    if env_email:
        tokens.append(env_email)
    clean = (agent_name or "").strip().lower()
    if clean and "your_crm_owner" not in clean:
        tokens.append(clean)
        parts = [p for p in clean.split() if len(p) >= 2]
        if len(parts) >= 2:
            tokens.append(f"{parts[0]}.{parts[-1][0]}")
            tokens.append(parts[0])
        elif parts:
            tokens.append(parts[0])
    return list(dict.fromkeys(t for t in tokens if t))


async def navigate_to_telephony_dashboard_and_open_calls(
    page: Page,
    agent_name: str,
    column_type: str = "all",  # "all" (TOTAL ATTEMPT), "connected", or "not_connected"
    date_tab: str = "Today",   # Always "Today" by default! ("Yesterday" only on explicit manual command)
) -> list[dict]:
    """
    Opens SuperLeap's `Telephony Dashboard`, selects `date_tab` (`Today` default),
    clicks your `TOTAL ATTEMPT` figure (e.g. `38`) in `Telephony Analytics - User Level`,
    and returns the deduplicated list of leads you called (most recent call first), with:
      `{lead_name, lead_url, final_status, is_connected, duration_raw, duration_seconds, lead_stage, start_time}`
    """
    if getattr(config, "ALLOW_WINDOW_FOCUS", False):
        try:
            await page.bring_to_front()
        except Exception:
            pass

    # Close any stale Call Analytics dialog left open on the worker tab from an earlier sweep
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(250)
    except Exception:
        pass

    import lead_sniper

    async def _ensure_dashboard_loaded(force_reload: bool = False) -> None:
        if config.TELEPHONY_DASHBOARD_URL:
            need_goto = (
                force_reload
                or "dashboard" not in page.url.lower()
                or (
                    "dashboardid=" in config.TELEPHONY_DASHBOARD_URL.lower()
                    and config.TELEPHONY_DASHBOARD_URL.split("=")[-1].lower() not in page.url.lower()
                )
            )
            if need_goto:
                await page.goto(config.TELEPHONY_DASHBOARD_URL, wait_until="domcontentloaded", timeout=25000)
            else:
                # Click `Refresh dashboard` if already mounted so fresh 1-minute calls appear immediately
                try:
                    ref_btn = page.locator("button:visible", has_text="Refresh dashboard").first
                    if await ref_btn.count() > 0:
                        await ref_btn.click(timeout=2000)
                except Exception:
                    pass
            for _ in range(20):
                await page.wait_for_timeout(450)
                has_tbl = await page.evaluate(
                    "() => Array.from(document.querySelectorAll('table th')).some(th => /TOTAL ATTEMPT/i.test(th.innerText || ''))"
                )
                if has_tbl:
                    break
        elif "dashboard" not in page.url.lower():
            try:
                rep_nav = page.locator("button:visible, a:visible", has_text="Reports & Analytics").first
                if await rep_nav.count() > 0:
                    await rep_nav.click(timeout=2500)
                    await page.wait_for_timeout(700)
                dash_nav = page.locator("button:visible, a:visible", has_text="Dashboards").first
                if await dash_nav.count() > 0:
                    await dash_nav.click(timeout=3000)
                    await page.wait_for_timeout(2000)
                tel_tab = page.locator("button:visible, a:visible, div:visible", has_text="Telephony Dashboard").first
                if await tel_tab.count() > 0:
                    await tel_tab.click(timeout=3000)
                    await page.wait_for_timeout(2500)
            except Exception as e:
                logger.debug(f"Sidebar navigation to Telephony Dashboard note: {e}")

        await lead_sniper.dismiss_superleap_non_action_overlays(page)

    await _ensure_dashboard_loaded(force_reload=False)

    # HARD GUARD: Never click "Today" if we are still on `/lead/` or `/smartboards/`!
    cur_url = page.url.lower()
    if "/lead" in cur_url or "login" in cur_url:
        logger.debug(f"Not on Telephony Dashboard (url={page.url}); skipping without touching filters.")
        return []

    wanted_date = date_tab if date_tab in ("Today", "Yesterday", "This Week") else "Today"

    async def _select_date_and_click_attempts() -> dict:
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
        except Exception:
            pass
        await lead_sniper.dismiss_superleap_non_action_overlays(page)
        try:
            for _ in range(10):
                has_date_btn = await page.evaluate(
                    """(lbl) => {
                        const els = Array.from(document.querySelectorAll('button, [role="tab"], span, div'));
                        for (const el of els) {
                            if (el.offsetParent === null) continue;
                            if ((el.innerText || '').trim() === lbl) {
                                const clickable = el.closest('button, [role="tab"]') || el;
                                clickable.click();
                                return true;
                            }
                        }
                        return false;
                    }""",
                    wanted_date,
                )
                if has_date_btn:
                    break
                await page.wait_for_timeout(450)
            await page.wait_for_timeout(2000)
        except Exception:
            pass

        # Reset scroll container to top before scanning rows so the configured rep row is always found
        try:
            await page.evaluate(
                """() => {
                    for (const tbl of document.querySelectorAll('table')) {
                        const headers = Array.from(tbl.querySelectorAll('th')).map(h => (h.innerText || '').toUpperCase());
                        if (!headers.some(h => h.includes('TOTAL ATTEMPT'))) continue;
                        let sc = tbl.parentElement;
                        while (sc && sc !== document.body) {
                            if (sc.scrollHeight > sc.clientHeight + 10) {
                                sc.scrollTop = 0;
                                break;
                            }
                            sc = sc.parentElement;
                        }
                    }
                }"""
            )
        except Exception:
            pass

        stat: dict = {"clicked": False, "zeroCalls": False}
        for _ in range(8):
            stat = await page.evaluate(
                """({ tokens }) => {
                    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                    const tables = Array.from(document.querySelectorAll('table'));
                    for (const tbl of tables) {
                        const headers = Array.from(tbl.querySelectorAll('th')).map(h => clean(h.innerText).toUpperCase());
                        const attemptIdx = headers.findIndex(h => h.includes('TOTAL ATTEMPT'));
                        if (attemptIdx < 0) continue;

                        const rows = Array.from(tbl.querySelectorAll('tbody tr'));
                        for (const row of rows) {
                            const rowLower = clean(row.innerText).toLowerCase();
                            if (!tokens.some(t => rowLower.includes(t))) continue;

                            const cells = Array.from(row.querySelectorAll('td'));
                            if (attemptIdx < cells.length) {
                                const valTxt = clean(cells[attemptIdx].innerText);
                                const num = parseInt(valTxt.replace(/[^0-9]/g, ''), 10) || 0;
                                if (num === 0) {
                                    return { clicked: false, zeroCalls: true, matchedRow: clean(cells[0]?.innerText) };
                                }
                                row.scrollIntoView({ behavior: 'instant', block: 'center' });
                                const inner = cells[attemptIdx].querySelector('div, span, a, button') || cells[attemptIdx];
                                inner.click();
                                return { clicked: true, attempts: num, matchedRow: clean(cells[0]?.innerText) };
                            }
                        }
                        let sc = tbl.parentElement;
                        while (sc && sc !== document.body) {
                            if (sc.scrollHeight > sc.clientHeight + 10) {
                                sc.scrollTop = sc.scrollTop + 400;
                                break;
                            }
                            sc = sc.parentElement;
                        }
                    }
                    return { clicked: false, zeroCalls: false };
                }""",
                {"tokens": match_tokens},
            )
            if stat.get("clicked") or stat.get("zeroCalls"):
                break
            await page.wait_for_timeout(550)
        return stat

    match_tokens = build_agent_match_tokens(agent_name)
    if not match_tokens:
        return []

    clicked_stat = await _select_date_and_click_attempts()
    # Self-heal stale dashboard state: if agent row was not found at all, force-reload dashboard once and retry!
    if not clicked_stat.get("clicked") and not clicked_stat.get("zeroCalls"):
        logger.info("Telephony Dashboard row not found on cached view — force-reloading dashboard and retrying...")
        await _ensure_dashboard_loaded(force_reload=True)
        clicked_stat = await _select_date_and_click_attempts()

    if not clicked_stat.get("clicked"):
        logger.info(
            f"Telephony Dashboard ({wanted_date}): 0 calls to drill into ({clicked_stat})."
        )
        return []

    logger.info(
        f"Clicked TOTAL ATTEMPT ({clicked_stat.get('attempts')}) for {clicked_stat.get('matchedRow')} ({wanted_date})"
    )
    for _ in range(16):
        await page.wait_for_timeout(500)
        drill_ready = await page.evaluate(
            """() => Array.from(document.querySelectorAll('table')).some(tbl => {
                const hdrs = Array.from(tbl.querySelectorAll('th')).map(h => (h.innerText || '').toUpperCase());
                return hdrs.some(h => h.includes('LEADNAME') || h.includes('DURATION')) && tbl.querySelectorAll('tbody tr').length > 0;
            })"""
        )
        if drill_ready:
            break

    # Step 4: Scrape the live `Call Analytics` drill-down table (`CALL_LOG_LEADNAME`, `FINAL STATUS`, `DURATION`, `START TIME`)
    raw_calls = await page.evaluate(
        """() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const tables = Array.from(document.querySelectorAll('table'));
            for (const tbl of tables) {
                const headers = Array.from(tbl.querySelectorAll('th')).map(h => clean(h.innerText).toUpperCase());
                const nameIdx = headers.findIndex(h => h.includes('LEADNAME') || h === 'NAME');
                const statusIdx = headers.findIndex(h => h.includes('FINAL STATUS') || h === 'STATUS');
                const stageIdx = headers.findIndex(h => h.includes('LEADSTAGE') || h === 'STAGE');
                const durIdx = headers.findIndex(h => h.includes('DURATION'));
                const startIdx = headers.findIndex(h => h.includes('START TIME'));
                if (nameIdx < 0) continue;

                const out = [];
                for (const tr of Array.from(tbl.querySelectorAll('tbody tr'))) {
                    const cells = Array.from(tr.querySelectorAll('td')).map(td => clean(td.innerText));
                    const leadAnchor = Array.from(tr.querySelectorAll('a[href*="/lead/records/"], a[href*="/leads/"]'))[0];
                    if (!leadAnchor) continue;
                    const cleanUrl = leadAnchor.href.split('#')[0].split('?')[0].replace(/\\/+$/, '');
                    out.push({
                        call_id: cells[0] || '',
                        lead_name: (nameIdx >= 0 && cells[nameIdx]) ? cells[nameIdx] : clean(leadAnchor.innerText),
                        lead_url: cleanUrl,
                        final_status: (statusIdx >= 0 && cells[statusIdx]) ? cells[statusIdx] : '',
                        lead_stage: (stageIdx >= 0 && cells[stageIdx]) ? cells[stageIdx] : '',
                        duration_raw: (durIdx >= 0 && cells[durIdx]) ? cells[durIdx] : '00s',
                        start_time: (startIdx >= 0 && cells[startIdx]) ? cells[startIdx] : ''
                    });
                }
                return out;
            }
            return [];
        }"""
    )

    # Deduplicate by `lead_url`: table is ordered newest-first (`START TIME` DESC),
    # so the first row seen for a `lead_url` is the LATEST call! Also track max connected duration if they spoke earlier today.
    by_lead: dict[str, dict] = {}
    for c in raw_calls:
        u = c["lead_url"]
        dur_sec = parse_call_duration_seconds(c.get("duration_raw") or "")
        st_low = (c.get("final_status") or "").lower()
        is_explicit_dnp = any(
            k in st_low for k in ("customer canceled", "customer cancelled", "no answer", "busy", "failed", "not connected")
        )
        is_conn = (not is_explicit_dnp) and ("completed" in st_low or dur_sec > 0)
        if u not in by_lead:
            by_lead[u] = {
                "lead_name": c["lead_name"] or "Lead",
                "lead_url": u,
                "call_id": c.get("call_id", ""),
                "final_status": c.get("final_status", ""),
                "is_connected": is_conn,
                "lead_stage": c.get("lead_stage", ""),
                "duration_raw": c.get("duration_raw", "00s"),
                "duration_seconds": dur_sec,
                "start_time": c.get("start_time", ""),
                "attempts_count": 1,
                "unanswered_attempts_count": 0 if is_conn else 1,
                "connected_attempts_count": 1 if is_conn else 0,
            }
        else:
            by_lead[u]["attempts_count"] += 1
            if is_conn:
                by_lead[u]["connected_attempts_count"] += 1
            else:
                by_lead[u]["unanswered_attempts_count"] += 1
            # If an earlier attempt today actually connected while the latest attempt was a 0s callback, preserve connected info!
            if is_conn and not by_lead[u]["is_connected"]:
                by_lead[u]["is_connected"] = True
                by_lead[u]["final_status"] = c.get("final_status", "Completed")
                by_lead[u]["duration_raw"] = c.get("duration_raw", "")
                by_lead[u]["duration_seconds"] = max(by_lead[u]["duration_seconds"], dur_sec)

    results = list(by_lead.values())
    if column_type == "connected":
        results = [r for r in results if r["is_connected"]]
    elif column_type == "not_connected":
        results = [r for r in results if not r["is_connected"]]

    # Close the Call Analytics drill-down dialog cleanly so the next 1-minute sweep starts uncluttered
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass

    logger.info(
        f"Extracted {len(results)} unique called lead(s) from Telephony Dashboard ({wanted_date}, filter={column_type})."
    )
    audit_logger.emit(
        "LOOP_A_DNP",
        "INFO",
        "-",
        "TELEPHONY_EXTRACTED",
        f"Extracted {len(results)} unique lead(s) from Telephony ({wanted_date})",
    )
    return results


async def harvest_lead_360_and_calls(
    context: BrowserContext,
    page: Page,
    lead_url: str,
    transcribe_audio: bool = False,
) -> dict:
    if not config.ALLOW_BULK_AUDIO_HARVEST:
        raise PermissionError(
            "Bulk CRM audio/profile harvesting is disabled by default (ALLOW_BULK_AUDIO_HARVEST=false) "
            "to enforce corporate data-protection and DPDP Act (2023) compliance."
        )
    clean_url = lead_url.split("#")[0].split("?")[0].rstrip("/")
    lead_id = clean_url.split("/")[-1]
    lead_dir = ensure_vault_dirs(lead_id)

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

        try:
            play_btns = page.locator(
                "button[aria-label*='play' i], button:has-text('Play'), [data-testid*='recording' i], [class*='play' i][role='button']"
            )
            btn_count = min(await play_btns.count(), 5)
            for b_idx in range(btn_count):
                try:
                    btn = play_btns.nth(b_idx)
                    if await btn.is_visible():
                        await btn.click(timeout=1500)
                        await page.wait_for_timeout(450)
                        await page.evaluate(
                            "() => document.querySelectorAll('audio, video').forEach(el => { el.muted = true; try { el.pause(); } catch(e) {} })"
                        )
                except Exception:
                    pass
        except Exception:
            pass

        scraped = await page.evaluate(
            """() => {
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                const titleName = document.title.split('|')[0].trim();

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

                const commentsAndNotes = Array.from(
                    document.querySelectorAll('[class*="comment" i], [class*="activity" i], [class*="timeline" i], [class*="note" i]')
                )
                    .map(el => clean(el.innerText))
                    .filter(t => t.length > 5 && t.length < 2000)
                    .slice(0, 40);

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
                            logger.info("Install `faster-whisper` to auto-transcribe downloaded calls on CPU.")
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

        lead_json_path = os.path.join(lead_dir, "lead_training_record.json")
        with open(lead_json_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, ensure_ascii=False)

        dataset_jsonl = os.path.join(os.path.abspath(config.TRAINING_VAULT_DIR), "sales_dataset.jsonl")
        with open(dataset_jsonl, "a", encoding="utf-8") as jf:
            jf.write(json.dumps(record, ensure_ascii=False) + "\n")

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
