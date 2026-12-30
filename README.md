# LeapFar — Sales-Floor Productivity Suite & Native CRM Engineering Blueprint

**A field-tested BDA productivity layer and engineering blueprint that reclaims 72–95 minutes per rep every day—built directly from the calling floor to accelerate native SuperLeap API and Dora product velocity.**

> **Quick Navigation for Leadership & Engineering**
> - **[Executive Vision & 10-Initiative Native Roadmap (`docs/EXECUTIVE_SUMMARY_AND_ROADMAP.md`)](docs/EXECUTIVE_SUMMARY_AND_ROADMAP.md)** — How a Tech / Forward Deployed Engineer (FDE) can ship 10 high-ROI floor upgrades natively via the SuperLeap API and Dora codebase.
> - **[System Architecture & DPDP Security Controls (`docs/ARCHITECTURE_AND_SECURITY.md`)](docs/ARCHITECTURE_AND_SECURITY.md)** — Standalone Manifest V3 extension architecture, interim proof-of-concept engine design, and DPDP Act (2023) zero-PII safeguards.

---

## 1. Executive Summary & Quantified ROI

Inside-sales Business Development Associates (BDAs) spend a large share of every shift on **non-selling administrative drag**: clicking through multi-step disposition modals after unanswered calls, constantly switching tabs between **SuperLeap** and **Dora** to piece together learner history, manually checking SLA turnaround times, and tracking follow-up promises across scattered notes.

**LeapFar** was built to eliminate that friction. By replacing repetitive mouse navigation with keyboard-first workflows, unified portal linking, and automated call-hygiene checks, LeapFar reclaims **72 to 95 minutes per BDA per working day**:

| Daily Sales-Floor Workflow | Manual Effort | With LeapFar | Estimated Time Saved / BDA / Day (55–70 Calls) |
| :--- | :---: | :---: | :---: |
| Unanswered Call Hygiene (`DNP 1 → DNP 5` + Callback Date) | ~60 sec / call | Guided / 1-click verified | **35 – 45 min / day** |
| Connected Call Disposition (`Alt+D` / `Alt+N` / `Alt+V`) | ~85 sec / call | **< 5 sec** keyboard-first flow | **20 – 28 min / day** |
| Cross-Portal Context Switching (SuperLeap ↔ Dora) | ~50 sec / lead | **< 2 sec** 1-click jump (`Alt+O`) | **12 – 15 min / day** |
| Live SLA / TAT Window Monitoring (`Alt+T`) | Manual check | Passive on-page countdown | **5 – 7 min / day** |
| **Total Reclaimed Counseling Capacity** | — | — | **~72 – 95 minutes / BDA / day** |

> **Team-Scale Business Impact:** Across a **20-rep BDA team**, reclaiming 72–95 minutes per rep per day returns **24 to 31 hours of live learner-counseling capacity every single working day**—equivalent to adding **3 to 4 full-time BDAs** with zero additional headcount or third-party SaaS spend.

---

## 2. Layman Feature Set (What Reps Use Daily)

Every core daily workflow runs inside a lightweight, client-side **Manifest V3 Chrome Extension (`extension/`)** with zero external servers:

| Capability | Shortcut / Trigger | What It Does in Plain English | Floor Impact |
| :--- | :---: | :--- | :--- |
| **Keyboard-First & Voice-Assisted Dispositions** | `Alt+D` / `Alt+V` / `Alt+N` | Opens a fast command bar with fuzzy search across all CRM dispositions (`qual`, `wa`, `fu1`, `dnp1`), callback shorthands (`t2p` → Tomorrow 2:00 PM, `+3h`), optional local voice-to-note assist, and a persistent call scratchpad (`Alt+N`) that survives tab navigation. | Cuts post-call wrap-up from ~85s to under 5s without breaking rep flow. |
| **Live TAT / SLA Countdown HUD** | `Alt+T` | Displays a compact, collapsible green/amber/red badge directly on the lead page showing exact SLA time remaining (`IN TAT`) or overdue (`OUT OF TAT`) based on stage rules (`Follow-up 1` = 7 days; standard active stages = 24 hours). | Prevents missed SLA windows and duplicate effort across teammates. |
| **1-Click SuperLeap ↔ Dora Portal Bridge** | `Alt+O` | Deterministically maps shared lead IDs between `<CRM_BASE_URL>/lead/records/<ID>` and `<DORA_BASE_URL>/leads-tracker/lead/<ID>`, reusing a single tab instead of opening dozens of duplicate tabs. | Eliminates manual copy-paste searching between SuperLeap and Dora. |
| **Guided DNP Call Hygiene & Positive-Stage Protection** | Automatic / 1-Click | Tracks unanswered call attempts safely while strictly shielding positive/manual stages (`Qualified`, `Follow-up 1`, `Likely/Agreed to Enroll`, `Converted`) and human-edited leads from accidental overwrites—leaving zero automated comment clutter. | Keeps CRM pipeline data clean while guaranteeing zero overwritten rep work. |
| **Follow-Up Timers & Unified Daily Queue** | Side Panel / Alarms | Lets reps set 1-click follow-up timers (`+15m`, `+1h`, `Today 6 PM`, `Tomorrow 11 AM`) backed by native browser alarms and clickable desktop notifications, sorted automatically by **Overdue → Due Today → Upcoming**. | Stops high-intent callbacks from slipping through the cracks. |

---

## 3. Why Native Integration Matters (Prototype vs. Production)

Because this prototype was built from the sales floor **without official API credentials or backend repository access**, parts of the proof-of-concept engine rely on **Playwright browser automation** and a **local Telegram status bridge**. Those components exist **strictly as an interim proof-of-concept workaround**.

Moving these capabilities natively into the **SuperLeap API** or the **Dora codebase** eliminates browser automation and Telegram bots completely:

| Capability | Current Local PoC (Without API Access) | Native Production Build (SuperLeap API / Dora Engineering) | Why Native Wins |
| :--- | :--- | :--- | :--- |
| **Disposition & Call Hygiene** | Local Playwright worker reading Telephony UI + MV3 DOM helper | Native SuperLeap disposition webhook / keyboard command palette | Zero DOM selector fragility, instant execution, company-wide rollout in 1 release. |
| **Cross-Portal Context (SuperLeap ↔ Dora)** | Tab-reusing URL jump (`Alt+O`) + local storage cache | Embedded Dora Lead Summary panel fetched via internal API inside SuperLeap | Zero tab switching; every BDA sees learner history in 1 view. |
| **Alerts & Follow-Up Reminders** | Local Telegram status bot (zero-PII sanitized) + Chrome alarms | Native Dora priority notification sounds + unified in-app calendar | Zero third-party messaging dependency; rich in-context alerts. |
| **Overnight Reactive Fairness** | Retired from prototype (demonstrated need for SLA fairness) | Server-side round-robin routing + automated SLA escalation rules | 100% fair, auditable, platform-enforced allocation with zero manual monitoring. |
| **Analytics & Cohort Scoring** | On-demand local cohort script (`lead_performance_analyzer.py`) | Live warehouse / BI pipeline feeding CRM lead-priority scores | Real-time pitch recommendations across every rep and campaign. |

*See [docs/EXECUTIVE_SUMMARY_AND_ROADMAP.md](docs/EXECUTIVE_SUMMARY_AND_ROADMAP.md) for the complete 10-initiative native engineering roadmap.*

---

## 4. Repository Structure

```text
LeapFar/
├── README.md                              # Executive overview, ROI & native migration pitch
├── docs/
│   ├── EXECUTIVE_SUMMARY_AND_ROADMAP.md   # 10 floor-efficiency initiatives for native FDE delivery
│   └── ARCHITECTURE_AND_SECURITY.md       # MV3 + PoC architecture & DPDP Act (2023) security controls
├── extension/                             # Standalone Manifest V3 Chrome Extension (zero backend needed)
│   ├── manifest.json                      # Strict MV3 permissions (storage, sidePanel, alarms, notifications)
│   ├── content.js                         # Shadow DOM HUD (Alt+T), Disposition Bar (Alt+D), Scratchpad (Alt+N)
│   ├── dora_content.js                    # Reverse Dora <-> SuperLeap pill & cached status badge
│   ├── background.js                      # Tab-reusing portal switcher (Alt+O) & follow-up alarm router
│   ├── sidepanel.html / sidepanel.js      # Unified Follow-Up Queue & Tracked Leads side panel
│   ├── popup.html / popup.js              # Settings, TAT rules, Colleague Directory & JSON setup portability
│   └── dashboard.html / dashboard.js      # Local operational health & time-saved overview
├── config.py                              # Environment-driven configuration & safety switches
├── superleap_daemon.py                    # Optional local PoC orchestrator (DNP hygiene + Dora scheduler)
├── telephony_harvester.py                 # Local PoC call-attempt reader (replaced by native Telephony API)
├── dora_watcher.py                        # Read-before-clear Dora notification hygiene engine
├── sheets_sync.py / google_apps_script.js # Optional Google Workspace Follow-Up Sheet mirror (Execute as: Me)
├── hourly_radar_sync.py                   # Office-hours pipeline sync & formula-safe sheet payload builders
├── lead_performance_analyzer.py           # Read-only Empirical Bayes cohort lift analyzer (zero PII)
├── state_db.py                            # Local SQLite operational state & deduplication store
├── telegram_formatter.py / audit_logger.py# Zero-PII outbound sanitizer & structured JSONL audit log
├── scripts/
│   ├── package_extension.py               # Security-gated MV3 extension packager (zero innerHTML/eval/secrets)
│   ├── test_sheet_sync.py                 # Offline schema & webhook connectivity verifier
│   └── audit_logs.py                      # Structured telemetry auditor CLI
└── tests/
    ├── test_acceptance_suite.py           # 19-test end-to-end acceptance, MV3, security & hygiene suite
    ├── test_dora_multirep_suite.py        # 4-test Dora read-before-clear, SSO & multi-rep isolation suite
    └── ../test_e2e_local_sandbox.py       # Full offline CRM sandbox verification suite
```

---

## 5. Verification & Local Testing

All verification runs 100% offline against isolated local mock servers and temporary SQLite databases (zero production CRM writes required):

```powershell
# 1. Run 19-test Acceptance, MV3 Extension, Analyzer & Security Hardening Suite
.\.venv\Scripts\python.exe tests/test_acceptance_suite.py

# 2. Run Offline Local CRM Sandbox End-to-End Suite
.\.venv\Scripts\python.exe test_e2e_local_sandbox.py

# 3. Run Dora Read-Before-Clear & Multi-Rep Isolation Suite
.\.venv\Scripts\python.exe tests/test_dora_multirep_suite.py

# 4. Run Security-Gated MV3 Extension Packager (verifies 0 innerHTML / 0 eval / 0 secrets)
.\.venv\Scripts\python.exe scripts/package_extension.py
```
