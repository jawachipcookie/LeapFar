# LeapFar — DPDP-Compliant SuperLeap Daemon + 24/7 Lead Sniper

Unified event-driven Python daemon ([`superleap_daemon.py`](superleap_daemon.py)) with a **3-Stage Safe Testing Switch**, **15-Minute Auto-DNP Incrementer**, **Voice/Text Connected Call Filler**, and **60-Minute Reactivated Lead TAT Sniper**.

> 📖 **Read the full guide:** See [**`DOCUMENTATION.md`**](DOCUMENTATION.md) for the complete architecture, DPDP Act (2023) zero-PII compliance, the exact checklist of private info to enter, the ₹0/$0 free-tier breakdown, and 3-Stage safe testing instructions.

## Folder Contents

| File | Purpose |
| :--- | :--- |
| [`.env`](.env) | Your local secret keys (`TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `APPS_SCRIPT_WEBHOOK_URL`, `RUN_MODE`, `CRM_OWNER_NAME`) |
| [`superleap_daemon.py`](superleap_daemon.py) | **Unified 3-Loop Orchestrator** (15-min Auto-DNP Watcher + Instant Voice/Text Connected Handler + 60-min Reactivated Sniper) |
| [`config.py`](config.py) | Exact 23 `ConnectedSubDisposition` options, 8 `NotConnectedSubDisposition` (`DNP 1..5`), 5 `NotConnectedReason` options, and TAT rules |
| [`lead_sniper.py`](lead_sniper.py) | Hourly `Reactivated` filter scanner, TAT calculator (`DNP = 24h`, `Follow-up = 7d`), and stealth ownership changer |
| [`state_db.py`](state_db.py) | Local SQLite memory (`leapfar_state.db`) that deduplicates leads and alerts if anyone steals your leads |
| [`setup_and_test.py`](setup_and_test.py) | Pre-flight diagnostic & end-to-end tester (run via [`run_diagnostics.bat`](run_diagnostics.bat)) |
| [`recon_superleap.py`](recon_superleap.py) | DOM & network sniffer for SuperLeap (run via [`run_recon.bat`](run_recon.bat)) |
| [`google_apps_script.js`](google_apps_script.js) | Authenticated Google Apps Script webhook (`WEBHOOK_SECRET`) so all Sheet edits show your own Google account |
| [`launch_chrome.bat`](launch_chrome.bat) | Launches Chrome with `--remote-debugging-port=9222` |
| [`start_bot.bat`](start_bot.bat) | Starts [`superleap_daemon.py`](superleap_daemon.py) |

---

## 3-Stage Safe Testing Switch (`RUN_MODE`)

Switch modes anytime in [`.env`](.env) or live from Telegram via `/mode`:
1. **`NETWORK_BLOCKED`**: Attaches to SuperLeap, fills all dropdowns/modals, and clicks `Submit Form`, but **aborts all outgoing `POST`/`PUT`/`PATCH` requests** at the browser level so nothing is saved to the server.
2. **`STAGE_AND_SCREENSHOT` (Default)**: Fills the entire SuperLeap form on screen, highlights `Submit Form` in red, and sends a screenshot to your Telegram with `[✅ Confirm & Submit Form]` and 1-tap DNP reason override buttons (`[📴 Switched Off]`, `[📞 Number Busy]`, `[🚫 Rejected]`).
3. **`FULL_AUTO`**: Automatically submits DNPs and connected call forms and logs to your Personal & Team Master Google Sheets.
