# LeapFar — Voice/Text CRM Automation + 24/7 Reactivated Lead Sniper

Zero-click post-call workflow for SuperLeap CRM + Google Sheets, paired with a **24/7 Hourly Reactivated Lead Sniper & Anti-Theft Watchdog**.

> 📖 **Read the full guide:** See [**`DOCUMENTATION.md`**](DOCUMENTATION.md) for the complete architecture diagram, the exact checklist of private info to enter, the ₹0/$0 free-tier breakdown, security/PII protections, and real-world voice note examples.

## Folder Contents

| File | Purpose |
| :--- | :--- |
| [`.env`](.env) | Your secret keys (`TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `APPS_SCRIPT_WEBHOOK_URL`, `CRM_OWNER_NAME`) |
| [`config.py`](config.py) | SuperLeap dropdown options, DOM selectors, and **TAT rules** (`DNP = 24h`, `Follow-up = 7d`, protected pipeline tags) |
| [`automate_crm.py`](automate_crm.py) | Main 24/7 Telegram Bot daemon (Voice/Text form filler + hourly Reactivated Lead Sniper loop) |
| [`lead_sniper.py`](lead_sniper.py) | Hourly Reactivated filter scanner, TAT calculator, and stealth ownership changer |
| [`state_db.py`](state_db.py) | Local SQLite memory (`leapfar_state.db`) that deduplicates leads and detects if someone steals your leads |
| [`recon_superleap.py`](recon_superleap.py) | Auto-inspector that grabs SuperLeap's selectors & intercepts its internal `fetch()` API call |
| [`google_apps_script.js`](google_apps_script.js) | Google Apps Script webhook code so all Sheet updates appear under your own Google account |
| [`launch_chrome.bat`](launch_chrome.bat) | Launches Chrome with `--remote-debugging-port=9222` |
| [`run_recon.bat`](run_recon.bat) | Runs `recon_superleap.py` to capture your SuperLeap form selectors/API |
| [`start_bot.bat`](start_bot.bat) | Starts the 24/7 Telegram bot + hourly sniper daemon |

---

## How the 24/7 Hourly Reactivated Lead Sniper Works

Every **1 hour** (with `±15%` random human timing jitter so SuperLeap never detects a fixed cron pattern), [`lead_sniper.py`](lead_sniper.py) checks your pre-saved **`Reactivated`** filter in SuperLeap:

1. **TAT Eligibility Rules ([`config.py`](config.py))**:
   - **Pipelined / VC Scheduled / Enrolled (`PROTECTED_PIPELINE_TAGS`)**: **Never touched.**
   - **DNP / RNR / Switch Off / Busy (`DNP_TAGS`)**: **24-hour TAT** — eligible if untouched for `>= 24 hours`.
   - **Follow-Up / Callback (`FOLLOWUP_TAGS`)**: **7-day TAT** — eligible if untouched for `>= 168 hours`.
   - **Negative Labels (`NEGATIVE_TAGS`)**: Ignored on normal lists, but if the lead appears in the **Reactivated** filter and hasn't been worked within TAT, it is eligible to claim.
2. **Smart SQLite Memory ([`state_db.py`](state_db.py))**:
   - Because old names remain in the `Reactivated` filter while new ones get added, `leapfar_state.db` remembers every lead's state so you are never spammed twice for the same unchanged lead.
   - **Lead Theft Alert (`🚨 YOUR LEAD WAS CAPTURED BY SOMEONE ELSE!`)**: Every lead you disposition or own is marked `ever_owned_by_me = 1`. If an hourly scan sees its owner changed from you to another rep, you get an instant Telegram alert with the lead link and who took it.
   - **Auto-Capture Alert (`🎯 AUTO-CAPTURED REACTIVATED LEAD!`)**: When `SNIPER_AUTO_CLAIM=true` (or toggled via `/sniper`), the bot automatically switches out-of-TAT reactivated leads to `CRM_OWNER_NAME` and notifies you on Telegram.

---

## Telegram Bot Commands

- **Voice Note or Text Message** — Extracts disposition, notes, follow-up date/time, and VC status via Gemini 2.5 Flash, fills SuperLeap, registers the lead as yours in SQLite, and appends to your Personal Sheet (+ Team Master Sheet if VC is booked).
- `/scan` — Run an immediate Reactivated Leads TAT sweep right now.
- `/sniper` — Toggle the hourly sniper between **Auto-Claim** (changes ownership to you automatically) and **Watch-Only** (sends you 1-click Telegram alerts).
- `/myleads` — View your SQLite database stats (total leads tracked, your protected leads, leads captured, and stolen alerts).
- `/dryrun` — Toggle form-fill `DRY_RUN` mode (`ON` = fills form without clicking Save; `OFF` = auto-saves).
- `/status` — Check Chrome connection and the currently open SuperLeap tab.
- `/id` — Get your numeric Telegram User ID for [`.env`](.env).
