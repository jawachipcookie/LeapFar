# LeapFar — Voice/Text to SuperLeap CRM + Google Sheets Automation

Zero-click post-call workflow for SuperLeap CRM + Personal & Team Master Google Sheets.

## Folder Contents

| File | Purpose |
| :--- | :--- |
| [`.env`](.env) | Your secret keys (`TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `APPS_SCRIPT_WEBHOOK_URL`, `DRY_RUN`) |
| [`config.py`](config.py) | SuperLeap dropdown options, DOM selectors, and optional `fetch()` API config |
| [`automate_crm.py`](automate_crm.py) | Main Telegram Bot daemon (handles both **Voice Notes** and **Text Messages**) |
| [`recon_superleap.py`](recon_superleap.py) | Auto-inspector that grabs SuperLeap's selectors & intercepts its internal `fetch()` API call |
| [`google_apps_script.js`](google_apps_script.js) | Google Apps Script webhook code so all Sheet updates appear under your own Google account |
| [`launch_chrome.bat`](launch_chrome.bat) | Launches Chrome with `--remote-debugging-port=9222` |
| [`run_recon.bat`](run_recon.bat) | Runs `recon_superleap.py` to capture your SuperLeap form selectors/API |
| [`start_bot.bat`](start_bot.bat) | Starts the Telegram bot daemon |

---

## 3-Step Setup Checklist

### Step 1: Fill in `.env` (Telegram + Gemini + Google Sheets)
1. **Telegram Bot Token**: Message `@BotFather` on Telegram → `/newbot` → copy the token into `.env` (`TELEGRAM_BOT_TOKEN=...`).
2. **Gemini API Key**: Grab a free key at https://aistudio.google.com/apikey → paste into `.env` (`GEMINI_API_KEY=...`).
3. **Google Sheets Webhook**:
   - Open your Personal Google Sheet → **Extensions → Apps Script**.
   - Paste the contents of [`google_apps_script.js`](google_apps_script.js) and fill in `PERSONAL_SHEET_ID` and `TEAM_MASTER_SHEET_ID`.
   - Click **Deploy → New deployment → Web app** (`Execute as: Me`, `Who has access: Anyone`).
   - Paste the Web App URL into `.env` (`APPS_SCRIPT_WEBHOOK_URL=...`).

### Step 2: Capture SuperLeap Selectors / API Automatically
1. Double-click [`launch_chrome.bat`](launch_chrome.bat) and log into SuperLeap once in that Chrome window.
2. Open any lead page in SuperLeap.
3. Double-click [`run_recon.bat`](run_recon.bat) (or run `.\.venv\Scripts\python recon_superleap.py`).
   - It automatically saves all page headings, inputs, and buttons to `captured_superleap_dom.json`.
   - While it listens for 90 seconds, manually save **one** disposition in SuperLeap—it will intercept the exact outgoing `POST`/`PUT` request and save it to `captured_superleap_request.json`!
   - Update [`config.py`](config.py) (or share those JSON files here in chat and I will wire [`config.py`](config.py) for you automatically).

### Step 3: Run the Bot
1. Double-click [`start_bot.bat`](start_bot.bat).
2. Send `/id` to your bot on Telegram to get your numeric User ID and set `ALLOWED_USER_ID` in [`.env`](.env).
3. Send `/status` to verify it sees your open SuperLeap tab.
4. Send a **Voice Note** or **Text Message** after a call!
   - While `DRY_RUN=true` (or toggled via `/dryrun` on Telegram), it fills the SuperLeap form on screen without clicking Save so you can verify it before going full auto.
