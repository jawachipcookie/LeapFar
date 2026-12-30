# LeapFar — System Architecture & Security / DPDP Compliance

This document details the technical architecture of **LeapFar**, clearly separating the **production-ready client-side Manifest V3 Chrome Extension** from the **optional local Proof-of-Concept (PoC) automation engine**, alongside all corporate InfoSec and **Indian Digital Personal Data Protection (DPDP) Act (2023)** controls enforced in code.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    subgraph Client["Layer 1: Standalone Manifest V3 Chrome Extension (Zero Backend Required)"]
        HUD["Shadow DOM HUD\n(Live TAT Pill · Alt+T)"]
        CMD["Keyboard Command Bar\n(Alt+D · Scratchpad Alt+N)"]
        BRIDGE["Portal Switcher\n(SuperLeap <-> Dora · Alt+O)"]
        PANEL["Side Panel & Alarms\n(Follow-Up Queue · chrome.alarms)"]
        STORE["chrome.storage.local\n(Non-PII Timers & Preferences)"]
        HUD --> STORE
        CMD --> STORE
        BRIDGE --> STORE
        PANEL --> STORE
    end

    subgraph PoC["Layer 2: Optional Local Proof-of-Concept Engine (127.0.0.1 Only — Interim Until Native API)"]
        DAEMON["Local Orchestrator\n(superleap_daemon.py)"]
        HYGIENE["Call Hygiene & Dora Read-Before-Clear\n(telephony_harvester.py · dora_watcher.py)"]
        SQLITE["Local SQLite State\n(leapfar_state.db · Masked Phones)"]
        ANALYZER["Read-Only Cohort Analyzer\n(Empirical Bayes · Zero PII)"]
        DASH["Loopback Operations Dashboard\n(127.0.0.1 · CSRF Protected)"]
        DAEMON --> HYGIENE
        HYGIENE --> SQLITE
        DAEMON --> DASH
        ANALYZER --> SQLITE
    end

    subgraph Workspace["Authorized Organization Workspace Only"]
        CRM["SuperLeap CRM\n(<CRM_BASE_URL>)"]
        DORA["Dora Portal\n(<DORA_BASE_URL>)"]
        SHEETS["Google Workspace Sheet\n(Apps Script: Execute as Me)"]
    end

    Client -. "Standard User-Initiated DOM Actions" .-> CRM
    Client -. "Deterministic URL Hash Jump" .-> DORA
    PoC -. "Interim Local CDP Bridge\n(Replaced by Native API)" .-> CRM
    PoC -. "Interim Local CDP Bridge\n(Replaced by Native API)" .-> DORA
    PoC -. "Authenticated Webhook\n(WEBHOOK_SECRET)" .-> SHEETS
```

### Layer 1: Standalone Manifest V3 Chrome Extension (`extension/`)
Designed to run 100% standalone on any standard laptop with **zero Python backend, zero administrator rights, and zero external servers**:
- **Strict Permission Minimization:** Requests only `storage`, `sidePanel`, `tabs`, `activeTab`, `alarms`, and `notifications`—never `<all_urls>`, `cookies`, `history`, or `webRequestBlocking`.
- **Shadow DOM Isolation (`content.js`, `dora_content.js`):** All HUD pills, modals, and scratchpads mount inside a CSS-isolated Shadow DOM host with `pointer-events: none` on the outer container so native CRM controls are never obstructed.
- **Deterministic Tab-Reusing Switcher (`background.js`):** Maps `<CRM_BASE_URL>/lead/records/<HASH>` ↔ `<DORA_BASE_URL>/leads-tracker/lead/<HASH>` by reusing a single existing target tab rather than spawning duplicate tabs.
- **Zero-Comment Disposition Assist (`Alt+D`):** Supports fuzzy search and callback shorthand expansion while **never** injecting synthetic bot tags or placeholder comments into CRM notes.
- **Offline Resilience:** Operates cleanly with zero console errors and zero unprompted background network requests when no local daemon is running.

### Layer 2: Optional Local Proof-of-Concept Engine (Interim Prototype)
Built exclusively to validate workflow ROI before official SuperLeap API / Dora codebase access:
- **Single Minimized Window & Tab Cap (`MAX_AUTOMATION_WORKER_TABS = 1`):** Connects over loopback `127.0.0.1:9222` to an isolated profile (`ChromeSuperleapProfile`) with `ALLOW_WINDOW_FOCUS=false` so it never touches personal browser profiles or steals OS focus.
- **Strict Human-Edit & Positive-Stage Lock:** Before any call-hygiene update, verifies the live lead header and timeline—hard-skipping positive/manual stages (`Qualified`, `Follow-up 1`, `Likely/Agreed to Enroll`, `Converted`), hard-skipping any lead with post-call human dispositions or comments, failing closed if the DOM has not hydrated, and leaving **zero automated comments**.
- **Read-Before-Clear Dora Hygiene (`dora_watcher.py`):** Scheduled strictly once daily at `21:00 IST` (Mon–Sat, skipping Sunday). Captures and classifies actionable follow-ups before marking notifications read, verifies `unread_after == 0`, detects the active logged-in session without force-switching accounts, and isolates sheet writes per rep.
- **Read-Only Empirical Bayes Cohort Analyzer (`lead_performance_analyzer.py`):** Evaluates rolling 30-day cohort conversion lift (`m = 10` prior smoothing) strictly on non-PII categorical attributes (`source`, `product`, `webinar_duration`, `stage`, `age_bucket`).

---

## 2. DPDP Act (2023) & Corporate InfoSec Compliance Matrix

| Security / Privacy Control | Enforcement Mechanism | Verification |
| :--- | :--- | :--- |
| **Zero External Cloud PII Storage** | No third-party backend servers or SaaS databases exist. `ALLOW_CLOUD_LLM=false` and `VOICE_CAPTURE_ENABLED=false` by default; zero lead notes or audio leave the machine to external AI or speech APIs. | Enforced in `config.py`, `voice_ai_providers.py`, and `extension/content.js`. |
| **Zero-PII Outbound Messaging Guard** | Optional PoC Telegram status alerts pass through `sanitize_telegram_outbound()` and a frozen-bot class guard (`install_zero_pii_telegram_guard`), stripping 100% of customer names, phone numbers, emails, raw notes, and full CRM URLs (`-> ref:<hash>`). `TELEGRAM_SEND_SCREENSHOTS=false` permanently blocks CRM screenshots. | Automated verification in `tests/test_acceptance_suite.py` (Test 19). |
| **Zero DOM XSS / Code Injection Surface** | `extension/` and local dashboard HTML contain **zero** `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `eval()`, or `new Function()`. Every UI element is constructed strictly with `document.createElement()` and `.textContent`. | Hard-enforced by `scripts/package_extension.py` security gate + acceptance tests. |
| **Human-in-the-Loop & Zero Comment Footprint** | Default execution mode is `STAGE_AND_SCREENSHOT` + `DISP_DRY_RUN_LOG_ONLY=true`. Automated dispositions write **zero** comments (`DISP_AUTO_COMMENT_TEXT=""`, `POST_AUTO_COMMENTS_ENABLED=False`). Human notes and positive stages are permanently shielded from overwrites. | Automated verification in `tests/test_acceptance_suite.py` & `test_e2e_local_sandbox.py`. |
| **Zero EDR / Endpoint Policy Triggers** | No PowerShell Base64 decoders, no `.bat` registry/clipboard installers, no browser history SQLite copying (`ENABLE_CHROME_SQLITE_HISTORY_COPY=false`), no bulk audio downloads (`ALLOW_BULK_AUDIO_HARVEST=false`), and no UI-hiding/bypass scripts. Extension distributes strictly as plain, human-auditable MV3 files. | Enforced by `scripts/package_extension.py` & code audit. |
| **Loopback Network & Secret Hygiene** | Local web dashboards bind strictly to `127.0.0.1` (never `0.0.0.0`) with `Host` DNS-rebinding checks, per-session cryptographic CSRF tokens, CSP/frame-deny headers, and log secret redaction. `.env`, `*.db`, `*.log`, `*.png`, `logs/`, `reports/`, and `captured_*.json` are strictly gitignored. | Enforced in `dashboard_server.py`, `.gitignore`, and automated repo scans. |
| **Authorized Google Workspace Boundary** | Optional Follow-Up Sheet sync deploys strictly via the organization's Google Apps Script (`Execute as: Me`) protected by `WEBHOOK_SECRET`, preserving manual rep notes, protecting spreadsheet formulas, and blocking cross-rep tab writes. | Verified by `scripts/test_sheet_sync.py --self-test` & Test 17. |

---

## 3. Clean Path to Native Production

When migrated to native **SuperLeap API** endpoints and the **Dora** codebase:
1. **`telephony_harvester.py` & `superleap_daemon.py`** are retired in favor of native server-side disposition events and Telephony webhooks.
2. **`telegram_formatter.py`** is retired in favor of native in-app Dora priority alerts and the Unified Daily Calendar.
3. **`extension/`** keyboard shortcuts (`Alt+D`, `Alt+T`, `Alt+N`), Dora Context Overlay, and Cohort Lift indicators compile directly into the core web application—delivering the full productivity gain with **zero browser extensions to install or maintain**.
