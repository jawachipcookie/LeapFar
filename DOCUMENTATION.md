# LeapFar — Complete System Documentation, Private Info Checklist & Security Guide

This document explains how **LeapFar** works end-to-end, the exact private information you need to enter locally, how the system runs at **₹0 / $0 cost forever**, and how it protects lead privacy while staying invisible to CRM/IT detection.

---

## 1. How the Entire System Works

LeapFar has **two automated engines** running inside a single lightweight Python process ([`automate_crm.py`](automate_crm.py)) on your personal laptop:

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ ENGINE 1: POST-CALL VOICE / TEXT ➔ CRM + GOOGLE SHEETS (On-Demand)         │
└────────────────────────────────────────────────────────────────────────────┘
  [Your Phone: Telegram Voice Note or Text]
         │
         ▼
  [Laptop: automate_crm.py]
         │
         ├──► 1. Sends ONLY your voice/text summary to Gemini 2.5 Flash (Free Tier)
         │       • Extracts: Disposition, CRM Note, Personal Note, Follow-Up Date/Time, VC Status
         │       • Immediately deletes the audio file from Gemini & local disk
         │       • ZERO Lead PII (phone, email, CRM URL) is ever sent to Gemini!
         │
         ├──► 2. Attaches to your open Chrome Window over Localhost Port 9222 (CDP)
         │       • Reads the Lead Name, Phone & URL locally from the active SuperLeap tab
         │       • Fills the Disposition dropdown, Call Notes & Follow-Up Date/Time
         │       • Saves the form (or pauses on screen if DRY_RUN=true)
         │
         ├──► 3. Registers Lead in Local SQLite Database (leapfar_state.db)
         │       • Marks `ever_owned_by_me = 1` so the Watchdog guards it against theft
         │
         └──► 4. Sends HTTPS POST (with WEBHOOK_SECRET) to Your Google Apps Script
                 • Appends full call context to your Personal Lead Tracker Sheet
                 • IF `is_vc_booked == true`: Appends [Name, Link, Disposition, VC Typing]
                   to the Official Team Master Sheet under YOUR Google account name!

┌────────────────────────────────────────────────────────────────────────────┐
│ ENGINE 2: 24/7 HOURLY REACTIVATED LEAD SNIPER & WATCHDOG (Background)      │
└────────────────────────────────────────────────────────────────────────────┘
  [Every ~60 mins ± 15% random human jitter (51–69 mins)]
         │
         ▼
  [Laptop: lead_sniper.py + state_db.py (100% Local — Zero AI API Calls)]
         │
         ├──► 1. Opens/switches to your pre-saved "Reactivated" filter in SuperLeap
         ├──► 2. Scrapes visible rows (Lead Name, URL, Owner, Tag/Stage, Last Activity)
         ├──► 3. Checks Local SQLite Memory (leapfar_state.db):
         │       • Was this lead previously owned by you, and now owned by someone else?
         │         ➔ Sends instant 🚨 STOLEN LEAD alert to your Telegram!
         │       • Did one of your own leads just pop into Reactivated?
         │         ➔ Sends 🔔 YOUR LEAD REACTIVATED alert so you call them first!
         │
         └──► 4. Evaluates TAT Rules on Other Associates' Reactivated Leads:
                 • Pipelined / VC Scheduled / Enrolled ➔ NEVER TOUCH (Protected)
                 • DNP / RNR / Switch Off / Busy       ➔ Eligible if idle >= 24 Hours
                 • Follow-Up / Callback                ➔ Eligible if idle >= 7 Days (168h)
                 • Negative Tag in Reactivated Filter  ➔ Eligible if idle >= 24 Hours
                 │
                 ├─► If SNIPER_AUTO_CLAIM=true: Changes Owner to you & alerts Telegram
                 └─► If SNIPER_AUTO_CLAIM=false: Sends 1-click alert to Telegram (once per lead)
```

---

## 2. Exact Private Info You Need to Enter (One-Time Setup)

All private credentials stay strictly on your local laptop inside [`.env`](.env) (which is blocked from Git by [`.gitignore`](.gitignore)) and inside your personal Google Apps Script project.

### A. Inside [`.env`](.env) on Your Laptop

| Variable in `.env` | What to Enter | How to Get It (Takes 2 Mins) |
| :--- | :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | Your bot token (e.g. `712345:AAH...`) | Open Telegram ➔ message `@BotFather` ➔ send `/newbot` ➔ copy the token. |
| `ALLOWED_USER_ID` | Your numeric Telegram ID (e.g. `987654321`) | Leave as `0` first, start the bot (`start_bot.bat`), send `/id` to your bot on Telegram, and paste the number it replies with into `.env`. |
| `GEMINI_API_KEY` | Your free Gemini API key (`AIzaSy...`) | Go to https://aistudio.google.com/apikey signed into your personal Google account ➔ click **Create API Key** (Free tier). |
| `APPS_SCRIPT_WEBHOOK_URL` | Your Google Apps Script Web App URL (`https://script.google.com/macros/s/.../exec`) | Created in Section B below. |
| `WEBHOOK_SECRET` | Random secret string (already generated in your `.env`) | Copy the exact `WEBHOOK_SECRET` string from your `.env` into [`google_apps_script.js`](google_apps_script.js). |
| `CRM_OWNER_NAME` | Your exact name as shown in SuperLeap's Owner dropdown | Already set to your name in your local `.env`. |
| `REACTIVATED_FILTER_NAME` | Exact name of your saved filter in SuperLeap | Defaults to `Reactivated`. (Optional: You can also paste the page URL into `REACTIVATED_FILTER_URL`). |

---

### B. Inside Google Sheets (`Extensions ➔ Apps Script`)

1. Open your **Personal Lead Sheet** in Google Sheets ➔ click **Extensions ➔ Apps Script**.
2. Paste the contents of [`google_apps_script.js`](google_apps_script.js) and replace these **3 constants** at the top:
   - `PERSONAL_SHEET_ID`: Copy from your Personal Sheet's URL (`https://docs.google.com/spreadsheets/d/THIS_LONG_ID_HERE/edit`).
   - `TEAM_MASTER_SHEET_ID`: Copy from the Team Master Sheet's URL (`https://docs.google.com/spreadsheets/d/THIS_LONG_ID_HERE/edit`).
   - `WEBHOOK_SECRET`: Paste the exact same `WEBHOOK_SECRET` value from your local [`.env`](.env) file.
3. Click **Deploy (top right) ➔ New deployment**:
   - **Select type**: `Web app`
   - **Execute as**: `Me` *(Critical: this makes every edit to the Team Master Sheet show your own Google account name, with zero bots visible to the team!)*
   - **Who has access**: `Anyone` *(Safe because `doPost` verifies your `WEBHOOK_SECRET` before touching any sheet).*
4. Copy the resulting **Web app URL** and paste it into `APPS_SCRIPT_WEBHOOK_URL=` in your [`.env`](.env).

---

### C. Plugging in SuperLeap's Exact Selectors ([`config.py`](config.py))

1. Double-click [`launch_chrome.bat`](launch_chrome.bat). A dedicated Chrome window will open. Log into SuperLeap once inside this window (your login stays saved in `%USERPROFILE%\ChromeSuperleapProfile`).
2. Open any lead in SuperLeap and double-click [`run_recon.bat`](run_recon.bat).
   - It automatically scans the SuperLeap page and saves all headings, input boxes, dropdowns, and buttons into `captured_superleap_dom.json`.
   - Submit **1 disposition manually** while `run_recon.bat` is listening—it will capture the exact outgoing network request into `captured_superleap_request.json`.
3. Update [`DispositionType`](config.py) and [`SUPERLEAP_SELECTORS`](config.py) in [`config.py`](config.py) to match your exact dropdown strings (or share the generated JSON here and let the assistant wire [`config.py`](config.py) for you).

---

## 3. Why This Setup is 100% Free Forever (₹0 / $0 Cost)

Nothing in this pipeline requires a paid subscription, cloud server, or credit card:

| Component | Service / Resource Used | Free Quota / Limit | Your Actual Usage |
| :--- | :--- | :--- | :--- |
| **Voice & Text Bot** | Telegram Bot API (`@BotFather`) | Unlimited & 100% Free | ~30–150 messages/day |
| **Voice/Text Parsing** | Google AI Studio (`gemini-2.5-flash` Free Tier) | **1,500 requests / day** & 15 requests / min free | ~30–100 calls/day (< 7% of free limit) |
| **24/7 Hourly Sniper** | Local Python + Playwright + SQLite (`leapfar_state.db`) | Runs 100% on your PC CPU/RAM (**0 API calls**) | 24 sweeps/day locally |
| **Sheets Automation** | Google Apps Script (`script.google.com`) | **20,000 webhook calls / day** free on personal Google account | ~30–100 rows/day |
| **Storage & Runtime** | Your Laptop Disk (`leapfar_state.db` < 5 MB) | Local SSD | Temporary `.ogg` voice notes are deleted immediately after each call |

---

## 4. Security, Data Privacy & Anti-Detection Architecture

### 1. Zero Customer PII Sent to External AI
- **Lead PII stays on your laptop**: When you record a voice note on Telegram, **do not read out the lead's phone number or email**. Simply state what happened on the call (e.g., *"Connected, he's a 3rd year CSE student, interested in ML, call back Thursday 5 PM"*).
- **Local Scraping**: Playwright reads the Lead's Name, Phone Number, and SuperLeap URL **locally from your Chrome tab** *after* Gemini parses your voice note, and merges them on your laptop.
- **Automatic Redaction**: If you ever accidentally type a phone number or email in a Telegram text note, [`parse_text_note()`](automate_crm.py) automatically scrubs Indian mobile numbers and emails (`[PHONE_REDACTED]`, `[EMAIL_REDACTED]`) before the text reaches Gemini.
- **Immediate Audio Deletion**: Inside [`parse_voice_note()`](automate_crm.py), the `finally` block immediately calls `client.files.delete()` on Gemini's server and `os.remove()` on your laptop so zero voice files accumulate anywhere.
- **100% Local Hourly Sniper**: The 24/7 Reactivated Lead Sniper ([`lead_sniper.py`](lead_sniper.py)) does **not** use Gemini or any cloud API—it parses the SuperLeap table and calculates TATs 100% locally on your PC using Python and SQLite.

### 2. Locked-Down Bot & Webhook Access
- **Telegram User ID Lock (`ALLOWED_USER_ID`)**: Even if someone finds your Telegram bot's username, [`is_authorized()`](automate_crm.py) rejects every command, voice note, or text message from any Telegram User ID other than yours.
- **Google Sheets Shared Secret (`WEBHOOK_SECRET`)**: Every POST request from [`automate_crm.py`](automate_crm.py) to your Google Apps Script includes your secret token (`WEBHOOK_SECRET`). Any request without that exact token is rejected before touching your spreadsheets.
- **Git Privacy Protection ([`.gitignore`](.gitignore))**: Your [`.env`](.env), `leapfar_state.db`, `captured_superleap_*.json`, temporary audio files, and `ChromeSuperleapProfile/` are permanently excluded from Git.

### 3. Stealth Against SuperLeap & Corporate Detection
- **No Headless Browser Fingerprints**: Standard Playwright (`launch()`) spawns a headless Chromium instance with `navigator.webdriver = true` that anti-bot systems flag. LeapFar uses `connect_over_cdp("http://localhost:9222")` to piggyback on your genuine, normal Google Chrome window and real human session cookies.
- **Randomized Human Jitter**: The hourly watchdog never runs on a robotic `:00:00` schedule. It sleeps for `60 minutes ± 15% random jitter` (between 51 and 69 minutes) and inserts randomized `1.2s–3.2s` human pauses between clicks.
- **Safety Switches (`/dryrun` & `/sniper`)**:
  - Start with `DRY_RUN=true`: Playwright fills the entire SuperLeap form on screen and stops right before clicking **Save** so you can visually verify it.
  - Start with `SNIPER_AUTO_CLAIM=false` (Watch-Only): The hourly watchdog alerts you on Telegram with a clickable link whenever a reactivated lead is out of TAT or if someone steals your lead, without changing ownership until you toggle `/sniper` ON.

---

## 5. Daily Workflow & Voice Note Examples

### Morning Startup (Takes 10 Seconds)
1. Double-click [`launch_chrome.bat`](launch_chrome.bat) (keep SuperLeap open in this Chrome window).
2. Double-click [`start_bot.bat`](start_bot.bat) (starts the Telegram listener + 24/7 hourly Reactivated Lead Sniper).

### What to Say into Your Telegram Bot After a Call

| Call Scenario | What You Say in Your Voice Note (or Type) | What LeapFar Does Automatically |
| :--- | :--- | :--- |
| **Did Not Pick (RNR)** | *"RNR, didn't pick up, call back tomorrow at 11 AM."* | • **SuperLeap**: Selects `RNR (Ring No Response)`, sets follow-up to tomorrow `11:00`, adds note.<br>• **Personal Sheet**: Logs timestamp, lead name, link, `RNR`, follow-up.<br>• **SQLite Watchdog**: Marks lead as yours (`24h` DNP protection). |
| **Connected — Follow-Up** | *"Connected, interested in the AI ML program. He is a mechanical engineer earning 6 LPA, wants to transition to data science, needs to discuss finances with family. Follow up this Thursday at 6 PM."* | • **SuperLeap**: Selects `Follow Up / Callback`, sets Thursday `18:00`, writes concise professional CRM note.<br>• **Personal Sheet**: Saves full personal context (*mechanical engineer, 6 LPA, discussing finances with family*) for your next call.<br>• **SQLite Watchdog**: Marks lead as yours (`7-day` Follow-up TAT). |
| **VC Scheduled / Completed** | *"VC booked for today 7 PM! Pitched the Zen Class AI ML program, very high intent, ready for counselling session."* | • **SuperLeap**: Selects `VC Scheduled`, fills notes.<br>• **Personal Sheet**: Logs full row with `VC Booked = YES`.<br>• **Team Master Sheet**: Automatically appends `[Lead Name, Lead Link, VC Scheduled, VC Typing]` under your Google account! |

