r"""
LeapFar — Transferable Local Operations Dashboard, System Info & Notification Tuner (`dashboard_server.py`)
-----------------------------------------------------------------------------------------------------------
Serves a zero-dependency, loopback-only (`http://127.0.0.1:8787`) web interface providing:
  1. Live Operations Dashboard: Real-time daemon heartbeat, Chrome CDP status, executive scorecard,
     filterable chronological action & reload-verification ledger, `#1..#N` active queue, and latest proof image.
  2. Proper System Information Page: Visual & plain-English breakdown of all 4 automation loops,
     Reactive TAT rules (`Follow-up 1` = 7d vs other stages = 1d), Call-Duration rules (`<3m` vs `>=3m`),
     zero-collision voice routing, and 3-Stage safety controls.
  3. Notification Tuning Center: Persisted per-event delivery modes (`INSTANT`, `DIGEST_BATCH`,
     `SILENT_LOG_ONLY`), screenshot toggles, and Quiet Hours configuration.
  4. Transferable Setup & Readiness Page: Zero-PII `.env` readiness checklist for anyone cloning the repo.

Can run embedded inside `superleap_daemon.py` OR standalone via `python dashboard_server.py` / `launch_dashboard.bat`.
"""

import importlib.util
import json
import logging
import os
import secrets
import select
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional, get_args

import config
import state_db

logger = logging.getLogger("LeapFar.Dashboard")

_SERVER_INSTANCE: Optional[ThreadingHTTPServer] = None
_RUNTIME_STATE_GETTER: Optional[Callable[[], dict]] = None
_DASHBOARD_CSRF_TOKEN: str = secrets.token_hex(24)
_CDP_PROBE_CACHE: dict[str, Any] = {"ts": 0.0, "url": "", "data": None}


def _fast_tcp_reachable(host: str, port: int, timeout_sec: float = 0.12) -> bool:
    """Non-blocking TCP check that returns in <=120ms on Windows instead of 2.0s loopback SYN retry."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        err = sock.connect_ex((host, port))
        if err == 0:
            return True
        _, writable, exceptional = select.select([], [sock], [sock], timeout_sec)
        if exceptional or not writable:
            return False
        return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    except Exception:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


def probe_chrome_cdp() -> dict:
    """Fast cached (<120ms worst-case, <1ms cached) HTTP check against `127.0.0.1:9222/json/list`."""
    base = config.CDP_URL.rstrip("/")
    now_mono = time.monotonic()
    if (
        _CDP_PROBE_CACHE["data"] is not None
        and _CDP_PROBE_CACHE["url"] == base
        and (now_mono - float(_CDP_PROBE_CACHE["ts"])) < 3.0
    ):
        return dict(_CDP_PROBE_CACHE["data"])

    offline_res = {
        "online": False,
        "cdp_url": config.CDP_URL,
        "total_pages": 0,
        "crm_tabs": 0,
        "open_lead_tabs": 0,
        "needs_login": False,
    }
    parsed = urllib.parse.urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port or 9222)
    if not _fast_tcp_reachable(host, port, timeout_sec=0.12):
        _CDP_PROBE_CACHE.update({"ts": now_mono, "url": base, "data": offline_res})
        return dict(offline_res)

    try:
        with urllib.request.urlopen(f"{base}/json/list", timeout=0.45) as resp:
            tabs = json.loads(resp.read().decode("utf-8", errors="replace"))
        pages = [t for t in tabs if t.get("type") == "page"]
        crm_pages = [
            t for t in pages if config.SUPERLEAP_URL_MATCH in (t.get("url") or "").lower()
        ]
        lead_pages = [
            t for t in crm_pages if "/lead/records/" in (t.get("url") or "").lower()
        ]
        needs_login = bool(crm_pages) and all(
            "/login" in (t.get("url") or "").lower() for t in crm_pages
        )
        online_res = {
            "online": True,
            "cdp_url": config.CDP_URL,
            "total_pages": len(pages),
            "crm_tabs": len(crm_pages),
            "open_lead_tabs": len(lead_pages),
            "needs_login": needs_login,
        }
        _CDP_PROBE_CACHE.update({"ts": now_mono, "url": base, "data": online_res})
        return dict(online_res)
    except Exception:
        _CDP_PROBE_CACHE.update({"ts": now_mono, "url": base, "data": offline_res})
        return dict(offline_res)


def build_setup_readiness() -> list[dict]:
    """Builds a zero-PII readiness checklist so any new user sees what is configured vs optional."""
    has_token = bool(
        config.TELEGRAM_BOT_TOKEN and "YOUR_TELEGRAM" not in config.TELEGRAM_BOT_TOKEN
    )
    has_uid = config.ALLOWED_USER_ID != 0
    has_owner = bool(
        config.CRM_OWNER_NAME and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME
    )
    has_reactive_url = bool(config.REACTIVATED_FILTER_URL)
    has_tel_url = bool(config.TELEPHONY_DASHBOARD_URL)
    has_sheets = bool(
        config.APPS_SCRIPT_WEBHOOK_URL
        and config.APPS_SCRIPT_WEBHOOK_URL.startswith("http")
        and "YOUR_APPS_SCRIPT" not in config.APPS_SCRIPT_WEBHOOK_URL
    )
    has_whisper = importlib.util.find_spec("faster_whisper") is not None

    return [
        {
            "key": "TELEGRAM_BOT_TOKEN",
            "label": "Telegram Bot Token (@BotFather)",
            "ok": has_token,
            "required": True,
            "detail": "Configured (secret hidden)" if has_token else "Set TELEGRAM_BOT_TOKEN in .env",
        },
        {
            "key": "ALLOWED_USER_ID",
            "label": "Fail-Closed Telegram User ID Lock",
            "ok": has_uid,
            "required": True,
            "detail": "Locked to authorized ID" if has_uid else "Send /id to your bot & set ALLOWED_USER_ID",
        },
        {
            "key": "CRM_OWNER_NAME",
            "label": "CRM Rep Identity (Owner Matching)",
            "ok": has_owner,
            "required": True,
            "detail": "Configured in .env" if has_owner else "Set CRM_OWNER_NAME to your exact CRM display name",
        },
        {
            "key": "REACTIVATED_FILTER_URL",
            "label": "Pre-Built Reactive Smartboard URL",
            "ok": has_reactive_url,
            "required": True,
            "detail": "Direct Smartboard URL configured" if has_reactive_url else f"Using fallback tab name '{config.REACTIVATED_FILTER_NAME}'",
        },
        {
            "key": "TELEPHONY_DASHBOARD_URL",
            "label": "Telephony Dashboard Direct URL",
            "ok": has_tel_url,
            "required": True,
            "detail": "Direct Dashboard URL configured" if has_tel_url else "Using sidebar navigation fallback",
        },
        {
            "key": "faster_whisper",
            "label": "Offline CPU Voice Engine (faster-whisper)",
            "ok": has_whisper,
            "required": True,
            "detail": "Installed (100% local .ogg transcription)" if has_whisper else "Run: .venv\\Scripts\\pip install faster-whisper",
        },
        {
            "key": "APPS_SCRIPT_WEBHOOK_URL",
            "label": "Google Sheets Webhook (Optional)",
            "ok": has_sheets,
            "required": False,
            "detail": "Connected" if has_sheets else "Optional — skipped cleanly until configured",
        },
    ]


def find_latest_proof_image() -> Optional[str]:
    candidates = [
        "verified_snipe_proof.png",
        "verified_own_tc_proof.png",
        "verified_submit_proof.png",
        "staged_form_preview.png",
    ]
    existing = [p for p in candidates if os.path.exists(p)]
    if not existing:
        return None
    existing.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return existing[0]


def build_overview_payload(date_str: Optional[str] = None) -> dict:
    snap = state_db.get_dashboard_snapshot(date_str=date_str, limit_actions=150)
    chrome_info = probe_chrome_cdp()

    rt = _RUNTIME_STATE_GETTER() if _RUNTIME_STATE_GETTER else {}
    run_mode = rt.get("run_mode") or config.RUN_MODE
    sniper_auto = (
        rt["sniper_auto_claim"]
        if "sniper_auto_claim" in rt
        else config.SNIPER_AUTO_CLAIM
    )
    next_sniper_iso = rt.get("next_sniper_at") or ""
    next_sniper_in = ""
    if next_sniper_iso:
        try:
            rem = max(0, int((datetime.fromisoformat(next_sniper_iso) - datetime.now()).total_seconds()))
            next_sniper_in = state_db.format_duration_hms(rem)
        except Exception:
            pass

    if rt.get("in_process"):
        snap["daemon_health"]["online"] = True
        snap["daemon_health"]["sleep_lock_active"] = bool(rt.get("sleep_lock_active"))

    latest_img = find_latest_proof_image()
    img_meta = None
    if latest_img:
        img_meta = {
            "filename": latest_img,
            "updated_at": datetime.fromtimestamp(os.path.getmtime(latest_img)).strftime("%I:%M:%S %p"),
            "url": f"/api/latest_proof_image?ts={int(os.path.getmtime(latest_img))}",
        }

    snap["chrome"] = chrome_info
    snap["runtime"] = {
        "run_mode": run_mode,
        "sniper_enabled": config.SNIPER_ENABLED,
        "sniper_auto_claim": sniper_auto,
        "sniper_interval_minutes": config.SNIPER_INTERVAL_MINUTES,
        "sniper_jitter_pct": int(config.SNIPER_JITTER_PCT * 100),
        "max_snipes_per_sweep": config.MAX_SNIPES_PER_SWEEP,
        "dnp_watcher_enabled": config.DNP_WATCHER_ENABLED,
        "dnp_poll_minutes": max(1, int(config.POLL_INTERVAL_SECONDS // 60)),
        "capture_comment_text": config.CAPTURE_COMMENT_TEXT,
        "autodisp_comment_text": config.AUTODISP_COMMENT_TEXT,
        "ai_provider": config.AI_PROVIDER,
        "next_sniper_in": next_sniper_in,
        "owner_configured": bool(config.CRM_OWNER_NAME and "YOUR_CRM_OWNER" not in config.CRM_OWNER_NAME),
        "connected_sub_dispositions": list(get_args(config.ConnectedSubDisposition)),
        "not_connected_sub_dispositions": list(get_args(config.NotConnectedSubDisposition)),
        "not_connected_reasons": list(get_args(config.NotConnectedReason)),
    }
    snap["setup_readiness"] = build_setup_readiness()
    snap["latest_proof_image"] = img_meta
    snap["abort_state"] = state_db.get_mission_abort_state()
    return snap


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>LeapFar — Operations Dashboard & System Reference</title>
  <style>
    :root {
      --bg: #0b1120;
      --panel: #111827;
      --card: #1e293b;
      --card-hover: #263449;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --primary: #3b82f6;
      --ok: #10b981;
      --warn: #f59e0b;
      --err: #ef4444;
      --purple: #a855f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .topbar {
      position: sticky; top: 0; z-index: 40;
      background: rgba(15, 23, 42, 0.92);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 12px 24px;
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 1.15rem; }
    .brand-sub { font-size: 0.78rem; color: var(--muted); font-weight: 400; }
    .nav-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
    .tab-btn {
      background: transparent; color: var(--muted); border: 1px solid transparent;
      padding: 8px 14px; border-radius: 8px; cursor: pointer; font-weight: 600; font-size: 0.88rem;
    }
    .tab-btn:hover { color: var(--text); background: var(--card); }
    .tab-btn.active { color: #fff; background: var(--primary); border-color: #60a5fa; }
    .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .pill-btn, select, input[type="text"], input[type="time"], input[type="number"] {
      background: var(--card); color: var(--text); border: 1px solid var(--border);
      padding: 7px 11px; border-radius: 8px; font-size: 0.83rem;
    }
    .pill-btn { cursor: pointer; font-weight: 600; }
    .pill-btn.active { border-color: var(--ok); color: #6ee7b7; }
    .pill-btn.mask-on { border-color: var(--warn); color: #fcd34d; }
    .container { max-width: 1320px; margin: 0 auto; padding: 20px 24px 60px; }
    .status-strip {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(215px, 1fr));
      gap: 12px; margin-bottom: 18px;
    }
    .health-box {
      background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
    }
    .health-lbl { font-size: 0.74rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }
    .health-val { font-size: 0.98rem; font-weight: 700; margin-top: 4px; display: flex; align-items: center; gap: 7px; }
    .health-sub { font-size: 0.78rem; color: var(--muted); margin-top: 2px; }
    .dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
    .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
    .dot.warn { background: var(--warn); box-shadow: 0 0 8px var(--warn); }
    .dot.err { background: var(--err); box-shadow: 0 0 8px var(--err); }
    .kpi-grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
      gap: 12px; margin-bottom: 20px;
    }
    .kpi-card {
      background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px;
    }
    .kpi-num { font-size: 1.75rem; font-weight: 800; line-height: 1.1; margin: 6px 0 4px; }
    .kpi-title { font-size: 0.82rem; color: var(--muted); font-weight: 600; }
    .kpi-foot { font-size: 0.75rem; color: var(--muted); }
    .section-card {
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 18px; margin-bottom: 18px;
    }
    .section-hdr {
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap;
      gap: 10px; margin-bottom: 12px;
    }
    .section-hdr h2 { margin: 0; font-size: 1.05rem; }
    .two-col { display: grid; grid-template-columns: 1.55fr 1fr; gap: 18px; }
    @media (max-width: 980px) { .two-col { grid-template-columns: 1fr; } }
    table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
    th, td { text-align: left; padding: 10px 10px; border-bottom: 1px solid rgba(51, 65, 85, 0.65); vertical-align: top; }
    th { color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em; }
    tr:hover td { background: rgba(30, 41, 59, 0.55); }
    .badge {
      display: inline-block; padding: 2px 8px; border-radius: 999px;
      font-size: 0.72rem; font-weight: 700; white-space: nowrap;
    }
    .b-ok { background: rgba(16, 185, 129, 0.18); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.4); }
    .b-warn { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); }
    .b-err { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
    .b-info { background: rgba(56, 189, 248, 0.16); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.35); }
    .b-purple { background: rgba(168, 85, 247, 0.18); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.4); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.79rem; }
    .proof-img { width: 100%; border-radius: 8px; border: 1px solid var(--border); margin-top: 8px; }
    .tab-pane { display: none; }
    .tab-pane.active { display: block; }
    .info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px; }
    .info-box { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 15px; }
    .info-box h3 { margin: 0 0 8px; font-size: 0.96rem; color: #e2e8f0; }
    .info-box ul { margin: 0; padding-left: 18px; color: #cbd5e1; font-size: 0.85rem; }
    .info-box li { margin-bottom: 5px; }
    .save-btn {
      background: var(--ok); color: #052e16; border: none; padding: 10px 18px;
      border-radius: 8px; font-weight: 700; cursor: pointer; font-size: 0.9rem;
    }
    .save-btn:hover { filter: brightness(1.08); }
    .alert-bar {
      background: rgba(245, 158, 11, 0.15); border: 1px solid var(--warn); color: #fde68a;
      padding: 12px 16px; border-radius: 10px; margin-bottom: 16px; display: none; font-size: 0.88rem;
    }
    .empty { color: var(--muted); font-style: italic; padding: 14px 4px; font-size: 0.85rem; }
  </style>
</head>
<body>
  <header class="topbar">
    <div>
      <div class="brand">⚡ LeapFar Command & Information Center</div>
      <div class="brand-sub">100% Local Loopback Telemetry • Zero Cloud Tracking • Transferable CRM Automation</div>
    </div>
    <nav class="nav-tabs">
      <button class="tab-btn active" onclick="switchTab('dashboard', this)">📊 Live Dashboard</button>
      <button class="tab-btn" onclick="switchTab('info', this)">📖 How It Works & Rules</button>
      <button class="tab-btn" onclick="switchTab('notifications', this)">🔔 Notification Tuning</button>
      <button class="tab-btn" onclick="switchTab('setup', this)">🚀 Setup & Portability</button>
    </nav>
    <div class="controls">
      <select id="date-select" onchange="fetchOverview()" title="Select Logbook Date"></select>
      <button id="mask-btn" class="pill-btn" onclick="togglePrivacyMask()" title="Mask Lead Names & URLs for Screen-Sharing">🕵️ Privacy Mask: OFF</button>
      <button id="auto-btn" class="pill-btn active" onclick="toggleAutoRefresh()">🟢 Live 5s</button>
    </div>
  </header>

  <main class="container">
    <div id="abort-alert" class="alert-bar" style="background:rgba(239,68,68,0.18);border-color:#ef4444;color:#fecaca;">
      🛑 <strong>MISSION ABORTED (Automation Halted Until Restart or <code class="mono">/resume</code>):</strong> <span id="abort-reason-txt"></span>
    </div>
    <div id="login-alert" class="alert-bar">
      🔑 <strong>CRM Browser Session Waiting on Sign-In:</strong> Chrome (<code class="mono">127.0.0.1:9222</code>) is open on the login page. Sign in once in that Chrome window and background sweeps will resume automatically!
    </div>

    <!-- ================================================================== -->
    <!-- TAB 1: LIVE OPERATIONS DASHBOARD                                   -->
    <!-- ================================================================== -->
    <section id="pane-dashboard" class="tab-pane active">
      <div class="status-strip">
        <div class="health-box">
          <div class="health-lbl">Daemon Process & Uptime</div>
          <div class="health-val" id="h-daemon"><span class="dot warn"></span> Checking...</div>
          <div class="health-sub" id="h-daemon-sub">--</div>
        </div>
        <div class="health-box">
          <div class="health-lbl">Isolated Chrome (CDP 9222)</div>
          <div class="health-val" id="h-chrome"><span class="dot warn"></span> Checking...</div>
          <div class="health-sub" id="h-chrome-sub">--</div>
        </div>
        <div class="health-box">
          <div class="health-lbl">Reactive Sniper (Loop C)</div>
          <div class="health-val" id="h-sniper">--</div>
          <div class="health-sub" id="h-sniper-sub">--</div>
        </div>
        <div class="health-box">
          <div class="health-lbl">Safety Switch & Lock-Screen</div>
          <div class="health-val" id="h-mode">--</div>
          <div class="health-sub" id="h-mode-sub">--</div>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-title">🎯 Out-of-TAT Leads Sniped</div>
          <div class="kpi-num" id="k-sniped">0</div>
          <div class="kpi-foot">Owner Transfer ➔ TC ➔ Reload Verified</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-title">🛡️ Own Reactive Protected</div>
          <div class="kpi-num" id="k-owntc">0</div>
          <div class="kpi-foot">Marked TC (12h anti-spam cooldown)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-title">📞 Connected Dispositions</div>
          <div class="kpi-num" id="k-conn">0</div>
          <div class="kpi-foot">&lt;3m Qualified/WA • &ge;3m FU1/NI</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-title">📵 Auto-DNPs Logged/Staged</div>
          <div class="kpi-num" id="k-dnp">0</div>
          <div class="kpi-foot">DNP 1 ➔ DNP 5 (Clean 'J' rule)</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-title">✅ Double-Check Verified</div>
          <div class="kpi-num" id="k-verified">0</div>
          <div class="kpi-foot" id="k-verified-sub">0 Staged • 0 Mismatches</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-title">🚨 Anti-Theft Alerts</div>
          <div class="kpi-num" id="k-stolen">0</div>
          <div class="kpi-foot" id="k-tracked-sub">0 Total Leads Tracked</div>
        </div>
      </div>

      <div class="two-col">
        <div>
          <div class="section-card">
            <div class="section-hdr">
              <h2>📜 Exact Bot Action & Reload-Verification Ledger</h2>
              <div style="display:flex; gap:8px; flex-wrap:wrap;">
                <select id="filter-loop" onchange="renderLedger()">
                  <option value="ALL">All Loops</option>
                  <option value="LOOP_C_SNIPE">Reactive Snipes</option>
                  <option value="LOOP_C_OWN_TC">Own Lead TC</option>
                  <option value="LOOP_A_TELEPHONY">Telephony Connected</option>
                  <option value="LOOP_A_DNP">Auto-DNP</option>
                  <option value="LOOP_B_DISP">Voice / Text Disp</option>
                  <option value="MANUAL_CONFIRM">1-Tap Approvals</option>
                  <option value="REMINDER">Reminders</option>
                </select>
                <select id="filter-ver" onchange="renderLedger()">
                  <option value="ALL">All Statuses</option>
                  <option value="VERIFIED">VERIFIED</option>
                  <option value="STAGED">STAGED</option>
                  <option value="MISMATCH">MISMATCH</option>
                </select>
                <input type="text" id="filter-q" placeholder="Search lead or proof..." oninput="renderLedger()" />
              </div>
            </div>
            <div style="overflow-x:auto;">
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Loop / Action</th>
                    <th>Lead</th>
                    <th>What Happened & Reload Proof</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody id="ledger-body"></tbody>
              </table>
            </div>
          </div>

          <div class="section-card">
            <div class="section-hdr">
              <h2>🔄 Ownership Transition Watchdog (Captures & Stolen Alerts)</h2>
            </div>
            <div style="overflow-x:auto;">
              <table>
                <thead>
                  <tr>
                    <th>Timestamp</th>
                    <th>Event</th>
                    <th>Lead</th>
                    <th>Owner Change</th>
                    <th>Stage / Reason</th>
                  </tr>
                </thead>
                <tbody id="ownership-body"></tbody>
              </table>
            </div>
          </div>
        </div>

        <div>
          <div class="section-card">
            <div class="section-hdr">
              <h2>🗂️ Today's Numbered Lead Queue (<code class="mono">#1..#N</code>)</h2>
            </div>
            <div style="font-size:0.8rem; color:var(--muted); margin-bottom:8px;">
              Reference any code below at the start of a Telegram voice/text note (e.g. <code class="mono">"#2 qualified VC tomorrow 6pm"</code>) for zero-collision targeting.
            </div>
            <div style="overflow-x:auto; max-height:330px; overflow-y:auto;">
              <table>
                <thead>
                  <tr><th>Code</th><th>Lead</th><th>Phone</th><th>Stage</th></tr>
                </thead>
                <tbody id="queue-body"></tbody>
              </table>
            </div>
          </div>

          <div class="section-card">
            <div class="section-hdr">
              <h2>⏰ Pending Follow-Up Reminders</h2>
            </div>
            <div id="reminders-box"></div>
          </div>

          <div class="section-card">
            <div class="section-hdr">
              <h2>📸 Latest Browser Verification Snapshot</h2>
              <span class="mono" style="color:var(--muted);" id="proof-img-meta">None yet</span>
            </div>
            <div id="proof-img-box" class="empty">Screenshots captured during staging or reload verification appear here automatically.</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ================================================================== -->
    <!-- TAB 2: PROPER SYSTEM INFORMATION & RULES REFERENCE PAGE            -->
    <!-- ================================================================== -->
    <section id="pane-info" class="tab-pane">
      <div class="section-card">
        <div class="section-hdr">
          <h2>🧭 System Architecture — What LeapFar Does & How Every Loop Works</h2>
        </div>
        <p style="color:#cbd5e1; font-size:0.9rem; margin-top:0;">
          LeapFar is a local-first, privacy-preserving CRM co-pilot that attaches to a dedicated Chrome profile over loopback DevTools Protocol (<code class="mono">127.0.0.1:9222</code>). All background sweeps operate strictly inside a <strong>dedicated background worker tab</strong> so your open foreground Lead Record tabs (<code class="mono">/lead/records/...</code>) are never hijacked or closed, and Smartboard filter chips are never randomly altered.
        </p>
        <div class="info-grid">
          <div class="info-box">
            <h3>1️⃣ Loop C — Every-5-Min Reactive Lead Sniper</h3>
            <ul>
              <li>Polls your pre-saved <strong>Reactive Smartboard</strong> every <span id="i-sniper-min">5</span> mins (&plusmn;<span id="i-sniper-jit">15</span>% human jitter).</li>
              <li><strong>Own Lead Reactive:</strong> Posts <code class="mono" id="i-tc-tok">TC</code> in Comments (12h cooldown) and reloads page to verify.</li>
              <li><strong>Other Rep's Lead:</strong> Evaluates the lead's <strong>Previous Stage</strong> (before becoming Reactivated) + time elapsed since the last human call/disposition.</li>
              <li><strong>Strict Snipe Sequence:</strong> 1. <em>Transfer Ownership</em> modal &rarr; verify owner changed &rarr; 2. Post <code class="mono">TC</code> in Comments &rarr; 3. <code class="mono">page.reload()</code> DOM readback + proof screenshot.</li>
            </ul>
          </div>
          <div class="info-box">
            <h3>2️⃣ Loop A — Telephony Today & Undisposed Call Sweep</h3>
            <ul>
              <li>Opens <strong>Telephony Dashboard &rarr; Today</strong> (never defaults to Yesterday; <code class="mono">/checkcalls yesterday</code> available manually).</li>
              <li>Clicks your numeric <strong>TOTAL ATTEMPT</strong> count to inspect live <code class="mono">Call Analytics</code> rows (deduplicated by lead URL, preserving connected talktime).</li>
              <li>Skips any call that already has <code class="mono" id="i-ad-tok">J</code>, human comments, or a newer <code class="mono">Call Disposition Activity</code> on the timeline.</li>
              <li>Stages/submits remaining calls using exact call duration + any manual comment you typed on the portal.</li>
            </ul>
          </div>
          <div class="info-box">
            <h3>3️⃣ Loop B — Zero-Collision Offline Voice & Text Filler</h3>
            <ul>
              <li>Transcribes <code class="mono">.ogg</code> Telegram voice notes 100% offline on CPU via <code class="mono">faster-whisper</code>, then deletes the raw voice message.</li>
              <li>Locks onto the right lead via: (a) Swipe-Reply to a bot card, (b) Daily <code class="mono">#1, #2</code> code, (c) Last-4 phone digits, (d) Lead Name, or (e) Pinned Lead.</li>
              <li><strong>Zero Guessing:</strong> If multiple Lead tabs are open and no lead was named, stops and sends 1-tap disambiguation buttons.</li>
              <li>Each staged card gets its own isolated <code class="mono">stage_id</code> so back-to-back voice notes never overwrite each other.</li>
            </ul>
          </div>
          <div class="info-box">
            <h3>4️⃣ Loop D — Lock-Screen Continuity & Double-Check</h3>
            <ul>
              <li>Calls Win32 <code class="mono">SetThreadExecutionState</code> + Chrome anti-occlusion flags + CDP <code class="mono">setFocusEmulationEnabled</code> so sweeps run continuously while Windows is locked (<code class="mono">Win+L</code>).</li>
              <li>Self-heals Chrome automatically if port <code class="mono">9222</code> closes.</li>
              <li>Every live write is verified across 3 layers: HTTP 2xx mutation status + full <code class="mono">page.reload()</code> DOM readback + proof screenshot.</li>
            </ul>
          </div>
        </div>
      </div>

      <div class="two-col">
        <div class="section-card">
          <div class="section-hdr"><h2>🎯 Exact Reactive TAT Eligibility Matrix</h2></div>
          <table>
            <thead>
              <tr><th>Condition / Previous Stage</th><th>Required TAT</th><th>Bot Action</th></tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>Owned by You</strong></td>
                <td>Immediate (12h cooldown)</td>
                <td><span class="badge b-info">PROTECT</span> Posts <code class="mono">TC</code> in Comments &amp; verifies</td>
              </tr>
              <tr>
                <td><strong>Claimed / Worked Today by Another Rep</strong><br/><span style="color:var(--muted);font-size:0.78rem;">(<code class="mono">Owner updated</code> or human call today)</span></td>
                <td>Hands Off</td>
                <td><span class="badge b-err">SKIP</span> Never steals leads already claimed today</td>
              </tr>
              <tr>
                <td><strong>Converted / Enrolled / Protected Pipeline</strong></td>
                <td>Hands Off</td>
                <td><span class="badge b-err">SKIP</span> Permanently untouched</td>
              </tr>
              <tr>
                <td><strong>Previous Stage == <code class="mono">Follow-up 1</code></strong></td>
                <td><strong>7 Days (168h)</strong> since last disposition/call</td>
                <td><span class="badge b-ok">SNIPE &ge; 168h</span> Transfer Owner &rarr; <code class="mono">TC</code> &rarr; Reload verify</td>
              </tr>
              <tr>
                <td><strong>Any Other Previous Stage</strong><br/><span style="color:var(--muted);font-size:0.78rem;">(<code class="mono">DNP 1..5</code>, <code class="mono">Follow-up 2</code>, <code class="mono">Not Interested</code>, <code class="mono">Dormant</code>, etc.)</span></td>
                <td><strong>1 Day (24h)</strong> since last disposition/call</td>
                <td><span class="badge b-ok">SNIPE &ge; 24h</span> Transfer Owner &rarr; <code class="mono">TC</code> &rarr; Reload verify</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="section-card">
          <div class="section-hdr"><h2>📞 Call-Duration + Voice + Portal Comment Matrix</h2></div>
          <table>
            <thead>
              <tr><th>Call Type / Duration</th><th>Cues in Voice or Portal Note</th><th>Selected Sub-Disposition &amp; Follow-Up</th></tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>Explicit Stage Spoken/Typed</strong></td>
                <td>Names any of the 23 CRM stages</td>
                <td>Exact named stage + spoken future date (or <code class="mono">Tomorrow</code>)</td>
              </tr>
              <tr>
                <td><strong>Not Connected (<code class="mono">00s</code>)</strong></td>
                <td>Switched off / Busy / Rejected / None</td>
                <td><code class="mono">DNP 1 &rarr; DNP 2 &rarr; ... &rarr; DNP 5</code> (<code class="mono">Tomorrow</code>; <code class="mono">No date</code> at DNP 5)</td>
              </tr>
              <tr>
                <td><strong>Connected &lt; 3 mins</strong> (<code class="mono">&lt; 180s</code>)</td>
                <td>Mentions WhatsApp, WA, brochure, syllabus, link, details</td>
                <td><span class="badge b-info">WhatsApp Follow up</span> (Upcoming date / <code class="mono">Tomorrow</code>)</td>
              </tr>
              <tr>
                <td><strong>Connected &lt; 3 mins</strong> (<code class="mono">&lt; 180s</code>)</td>
                <td>Default / Positive / VC cues</td>
                <td><span class="badge b-ok">Qualified</span> (Upcoming date / <code class="mono">Tomorrow</code>)</td>
              </tr>
              <tr>
                <td><strong>Connected &ge; 3 mins</strong> (<code class="mono">&ge; 180s</code>)</td>
                <td>Negative / drop / already joined cues</td>
                <td><span class="badge b-err">Not Interested</span> (<code class="mono">No date</code>)</td>
              </tr>
              <tr>
                <td><strong>Connected &ge; 3 mins</strong> (<code class="mono">&ge; 180s</code>)</td>
                <td>Default / Normal counselling discussion</td>
                <td><span class="badge b-purple">Follow-up 1</span> (Spoken future date or <code class="mono">Tomorrow</code> — never past)</td>
              </tr>
            </tbody>
          </table>
          <div style="margin-top:10px; font-size:0.8rem; color:var(--muted);">
            <strong>Clean Auto-DNP Rule:</strong> Unanswered auto-dispositions record strictly <code class="mono">J</code> with zero bot footprints and never overwrite human comments.
          </div>
        </div>
      </div>

      <div class="section-card">
        <div class="section-hdr"><h2>⌨️ Complete Telegram Bot Command Reference</h2></div>
        <table>
          <thead>
            <tr><th>Command</th><th>What It Does</th></tr>
          </thead>
          <tbody>
            <tr><td><code class="mono">/calls</code> (or <code class="mono">/queue</code>)</td><td>Displays today's numbered <code class="mono">#1, #2, #3...</code> Lead Queue from open Chrome tabs + today's calls, with 1-tap Pin buttons.</td></tr>
            <tr><td><code class="mono">/scan</code></td><td>Runs an immediate Reactive Smartboard TAT check in the background worker tab.</td></tr>
            <tr><td><code class="mono">/checkcalls [yesterday]</code></td><td>Opens Telephony Dashboard (<code class="mono">Today</code> default, or <code class="mono">Yesterday</code> if specified), drills into your attempts, and stages undisposed calls.</td></tr>
            <tr><td><code class="mono">/disp</code></td><td>Opens the 2-page 1-tap picker covering all 23 Connected Sub-Dispositions + Quick Auto-DNP.</td></tr>
            <tr><td><code class="mono">/logbook [YYYY-MM-DD]</code></td><td>Shows the daily executive scorecard and chronological verified action ledger.</td></tr>
            <tr><td><code class="mono">/uptime</code></td><td>Reports continuous session uptime, cumulative daily uptime, lock-screen status, and next 5-min sniper countdown.</td></tr>
            <tr><td><code class="mono">/dashboard</code></td><td>Sends the local link to this web dashboard plus active notification mode summary.</td></tr>
            <tr><td><code class="mono">/mode</code></td><td>Cycles safety switch: <code class="mono">NETWORK_BLOCKED</code> &rarr; <code class="mono">STAGE_AND_SCREENSHOT</code> &rarr; <code class="mono">FULL_AUTO</code>.</td></tr>
            <tr><td><code class="mono">/sniper</code></td><td>Toggles 5-minute Reactive Sniper between <code class="mono">AUTO-CLAIM + AUTO-TC</code> and <code class="mono">WATCH-ONLY</code>.</td></tr>
            <tr><td><code class="mono">/board</code></td><td>Opens your clean pre-saved <code class="mono">Reactive</code> or <code class="mono">DNP1</code> Smartboard URL without touching extra filter chips.</td></tr>
            <tr><td><code class="mono">/target &lt;url&gt;</code></td><td>Adds a specific lead URL to your 5-minute out-of-TAT watchlist.</td></tr>
            <tr><td><code class="mono">/harvest</code></td><td>Downloads connected call recordings &amp; Lead 360 records into your local gitignored <code class="mono">training_vault/</code>.</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ================================================================== -->
    <!-- TAB 3: NOTIFICATION TUNING CENTER                                  -->
    <!-- ================================================================== -->
    <section id="pane-notifications" class="tab-pane">
      <div class="section-card">
        <div class="section-hdr">
          <h2>🔔 Notification Routing & Quiet Hours Configuration</h2>
          <button class="save-btn" onclick="saveNotifications()">💾 Save Notification Rules</button>
        </div>
        <p style="color:#cbd5e1; font-size:0.88rem; margin-top:0;">
          Tune how and when Telegram notifications arrive without stopping any background CRM work. Even when an event is set to <strong>Silent (Dashboard &amp; Logbook Only)</strong> or held during <strong>Quiet Hours</strong>, the bot continues executing sweeps, sniping leads, double-checking reloads, and recording every proof row in the Live Dashboard.
        </p>

        <div class="info-grid" style="margin-bottom:18px;">
          <div class="info-box">
            <h3>🌙 Quiet Hours Window</h3>
            <label style="display:flex; align-items:center; gap:8px; font-size:0.88rem; margin-bottom:10px; cursor:pointer;">
              <input type="checkbox" id="nq-enabled" /> Enable Quiet Hours (suppress non-critical Telegram pings)
            </label>
            <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">
              <label style="font-size:0.82rem; color:var(--muted);">From <input type="time" id="nq-start" value="23:30" /></label>
              <label style="font-size:0.82rem; color:var(--muted);">Until <input type="time" id="nq-end" value="08:00" /></label>
            </div>
          </div>
          <div class="info-box">
            <h3>🚨 Priority Bypass & Digest Cadence</h3>
            <label style="display:flex; align-items:center; gap:8px; font-size:0.88rem; margin-bottom:10px; cursor:pointer;">
              <input type="checkbox" id="nq-crit" checked /> Always allow <strong>CRITICAL</strong> alerts (Stolen Lead &amp; Login Needed) during Quiet Hours
            </label>
            <label style="font-size:0.82rem; color:var(--muted);">
              Digest Batch Interval (mins, for events set to <code class="mono">DIGEST_BATCH</code>):
              <input type="number" id="nq-digest" min="5" max="240" value="30" style="width:75px;" />
            </label>
          </div>
        </div>

        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Event Channel</th>
                <th>Priority</th>
                <th>What Triggers It</th>
                <th>Delivery Mode</th>
                <th>Attach Screenshot</th>
              </tr>
            </thead>
            <tbody id="notif-body"></tbody>
          </table>
        </div>
        <div id="notif-toast" style="margin-top:12px; font-weight:600; color:#6ee7b7;"></div>
      </div>
    </section>

    <!-- ================================================================== -->
    <!-- TAB 4: TRANSFERABLE SETUP & PORTABILITY                            -->
    <!-- ================================================================== -->
    <section id="pane-setup" class="tab-pane">
      <div class="two-col">
        <div class="section-card">
          <div class="section-hdr"><h2>✅ Live Environment Readiness Checklist (Zero Secrets Shown)</h2></div>
          <table>
            <thead>
              <tr><th>Setting / Dependency</th><th>Required</th><th>Status</th><th>Notes</th></tr>
            </thead>
            <tbody id="setup-body"></tbody>
          </table>
        </div>

        <div class="section-card">
          <div class="section-hdr"><h2>📦 5-Minute Transferable Onboarding (For Any User)</h2></div>
          <div class="info-box" style="margin-bottom:12px;">
            <h3>Step 1 — Clone &amp; Install Virtual Environment</h3>
            <pre class="mono" style="background:#0b1120; padding:10px; border-radius:8px; overflow-x:auto; margin:6px 0 0;">python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt faster-whisper
.\.venv\Scripts\playwright install chromium</pre>
          </div>
          <div class="info-box" style="margin-bottom:12px;">
            <h3>Step 2 — Copy <code class="mono">.env.example</code> to <code class="mono">.env</code></h3>
            <ul>
              <li>Create a Telegram bot via <code class="mono">@BotFather</code> and paste <code class="mono">TELEGRAM_BOT_TOKEN</code>.</li>
              <li>Set <code class="mono">CRM_OWNER_NAME</code> to your exact CRM display name.</li>
              <li>Paste your pre-built <code class="mono">REACTIVATED_FILTER_URL</code> and <code class="mono">TELEPHONY_DASHBOARD_URL</code>.</li>
              <li>Send <code class="mono">/id</code> to your bot once and lock <code class="mono">ALLOWED_USER_ID</code>.</li>
            </ul>
          </div>
          <div class="info-box">
            <h3>Step 3 — Launch Browser &amp; Daemon</h3>
            <ul>
              <li>Run <code class="mono">.\launch_chrome.bat</code> and sign into your CRM once inside the isolated profile.</li>
              <li>Run <code class="mono">.\start_bot.bat</code> — starts both the 24/7 Telegram daemon and this local dashboard at <code class="mono">http://127.0.0.1:8787</code>!</li>
              <li>See <code class="mono">docs/SALES_ASSIST_AI_TRAINING_PLAN.md</code> for the Phase 2 personal Sales-Assist AI training architecture.</li>
            </ul>
          </div>
        </div>
      </div>
    </section>
  </main>

  <script>
    let STATE = null;
    let PRIVACY_MASK = false;
    let AUTO_REFRESH = true;
    let TIMER = null;

    function esc(s) {
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;')
        .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function maskName(name) {
      if (!PRIVACY_MASK || !name) return esc(name || 'Lead');
      return esc(String(name).split(/\s+/).map(w => {
        if (w.startsWith('#')) return w;
        return w.length <= 1 ? '*' : (w[0] + '***');
      }).join(' '));
    }

    function maskPhone(mp) {
      if (!PRIVACY_MASK) return esc(mp || '••--');
      return '••****';
    }

    function switchTab(name, btn) {
      document.querySelectorAll('.tab-pane').forEach(el => el.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
      document.getElementById('pane-' + name).classList.add('active');
      if (btn) btn.classList.add('active');
    }

    function togglePrivacyMask() {
      PRIVACY_MASK = !PRIVACY_MASK;
      const b = document.getElementById('mask-btn');
      b.textContent = PRIVACY_MASK ? '🕵️ Privacy Mask: ON' : '🕵️ Privacy Mask: OFF';
      b.classList.toggle('mask-on', PRIVACY_MASK);
      if (STATE) renderAll(STATE);
    }

    function toggleAutoRefresh() {
      AUTO_REFRESH = !AUTO_REFRESH;
      const b = document.getElementById('auto-btn');
      b.textContent = AUTO_REFRESH ? '🟢 Live 5s' : '⏸️ Paused';
      b.classList.toggle('active', AUTO_REFRESH);
    }

    function statusBadge(st) {
      const u = String(st || '').toUpperCase();
      if (u === 'VERIFIED') return '<span class="badge b-ok">✅ VERIFIED</span>';
      if (u === 'STAGED' || u === 'BLOCKED_DRYRUN') return '<span class="badge b-info">📸 ' + esc(u) + '</span>';
      return '<span class="badge b-warn">⚠️ ' + esc(u || 'INFO') + '</span>';
    }

    function renderLedger() {
      if (!STATE) return;
      const loopF = document.getElementById('filter-loop').value;
      const verF = document.getElementById('filter-ver').value;
      const q = (document.getElementById('filter-q').value || '').toLowerCase().trim();
      const rows = (STATE.actions || []).filter(a => {
        if (loopF !== 'ALL' && a.loop_source !== loopF) return false;
        if (verF !== 'ALL' && a.verified_status !== verF) return false;
        if (q) {
          const hay = ((a.lead_name || '') + ' ' + (a.summary || '') + ' ' + (a.verification_proof || '') + ' ' + (a.action_type || '')).toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      const tbody = document.getElementById('ledger-body');
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="empty">No matching bot actions recorded for this date/filter yet.</td></tr>';
        return;
      }
      tbody.innerHTML = rows.map(r => {
        const t = (r.timestamp || '').slice(11, 19) || r.timestamp || '--';
        const nm = maskName(r.lead_name || 'Lead');
        const linkHtml = (r.lead_url && !PRIVACY_MASK)
          ? '<a href="' + esc(r.lead_url) + '" target="_blank" rel="noreferrer">' + nm + '</a>'
          : '<strong>' + nm + '</strong>';
        return '<tr>' +
          '<td class="mono">' + esc(t) + '</td>' +
          '<td><span class="badge b-purple">' + esc(r.action_type) + '</span><div class="mono" style="color:var(--muted);margin-top:3px;">' + esc(r.loop_source) + '</div></td>' +
          '<td>' + linkHtml + '<div class="mono" style="color:var(--muted);">' + maskPhone(r.masked_phone) + '</div></td>' +
          '<td><div>' + esc(r.summary || '') + '</div><div class="mono" style="color:var(--muted);margin-top:3px;">' + esc(r.verification_proof || '') + '</div></td>' +
          '<td>' + statusBadge(r.verified_status) + '<div class="mono" style="color:var(--muted);margin-top:3px;">' + esc(r.run_mode || '') + '</div></td>' +
        '</tr>';
      }).join('');
    }

    function renderNotificationsEditor(notif) {
      if (!notif || document.activeElement?.closest('#pane-notifications')) return;
      const g = notif.global || {};
      document.getElementById('nq-enabled').checked = Boolean(g.quiet_hours_enabled);
      document.getElementById('nq-start').value = g.quiet_hours_start || '23:30';
      document.getElementById('nq-end').value = g.quiet_hours_end || '08:00';
      document.getElementById('nq-crit').checked = Boolean(g.allow_critical_in_quiet_hours);
      document.getElementById('nq-digest').value = g.digest_interval_minutes || 30;

      const tbody = document.getElementById('notif-body');
      tbody.innerHTML = (notif.events || []).map(ev => {
        const pBadge = ev.priority === 'CRITICAL' ? 'b-err' : (ev.priority === 'HIGH' ? 'b-info' : 'b-ok');
        const opts = ['INSTANT', 'DIGEST_BATCH', 'SILENT_LOG_ONLY'].map(m =>
          '<option value="' + m + '"' + (ev.delivery_mode === m ? ' selected' : '') + '>' + m + '</option>'
        ).join('');
        return '<tr data-ek="' + esc(ev.event_key) + '">' +
          '<td><strong>' + esc(ev.label) + '</strong><div class="mono" style="color:var(--muted);">' + esc(ev.event_key) + '</div></td>' +
          '<td><span class="badge ' + pBadge + '">' + esc(ev.priority) + '</span></td>' +
          '<td style="color:#cbd5e1;">' + esc(ev.description) + '</td>' +
          '<td><select class="ev-mode">' + opts + '</select></td>' +
          '<td><input type="checkbox" class="ev-shot"' + (ev.include_screenshot ? ' checked' : '') + ' /></td>' +
        '</tr>';
      }).join('');
    }

    async function saveNotifications() {
      const events = Array.from(document.querySelectorAll('#notif-body tr[data-ek]')).map(tr => ({
        event_key: tr.getAttribute('data-ek'),
        delivery_mode: tr.querySelector('.ev-mode').value,
        include_screenshot: tr.querySelector('.ev-shot').checked,
      }));
      const body = {
        global: {
          quiet_hours_enabled: document.getElementById('nq-enabled').checked,
          quiet_hours_start: document.getElementById('nq-start').value,
          quiet_hours_end: document.getElementById('nq-end').value,
          allow_critical_in_quiet_hours: document.getElementById('nq-crit').checked,
          digest_interval_minutes: parseInt(document.getElementById('nq-digest').value || '30', 10),
        },
        events,
      };
      const res = await fetch('/api/notifications', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-LeapFar-CSRF': window.__LEAPFAR_CSRF || '',
        },
        body: JSON.stringify(body),
      });
      if (res.ok) {
        const toast = document.getElementById('notif-toast');
        toast.textContent = '✅ Saved notification preferences to local SQLite (' + new Date().toLocaleTimeString() + ')';
        setTimeout(() => { toast.textContent = ''; }, 4000);
      }
    }

    function renderAll(d) {
      const dateSel = document.getElementById('date-select');
      const curVal = dateSel.value || d.selected_date;
      if (dateSel.options.length !== (d.available_dates || []).length) {
        dateSel.innerHTML = (d.available_dates || []).map(dt =>
          '<option value="' + esc(dt) + '"' + (dt === curVal ? ' selected' : '') + '>' + esc(dt) + (dt === d.today_date ? ' (Today)' : '') + '</option>'
        ).join('');
      }

      const dh = d.daemon_health || {};
      const ch = d.chrome || {};
      const rt = d.runtime || {};
      const sc = d.scorecard || {};

      document.getElementById('login-alert').style.display = ch.needs_login ? 'block' : 'none';
      const ab = d.abort_state || {};
      document.getElementById('abort-alert').style.display = ab.aborted ? 'block' : 'none';
      if (ab.aborted) {
        document.getElementById('abort-reason-txt').textContent = (ab.reason || 'Manual abort') + (ab.aborted_at ? (' (' + ab.aborted_at.replace('T', ' ').slice(0, 19) + ')') : '');
      }

      document.getElementById('h-daemon').innerHTML = dh.online
        ? '<span class="dot ok"></span> ONLINE (' + esc(dh.cumulative_day_human || '0s') + ' today)'
        : '<span class="dot err"></span> STANDBY / OFFLINE';
      document.getElementById('h-daemon-sub').textContent = dh.last_heartbeat_at
        ? ('Session: ' + (dh.current_session_human || '0s') + ' • Heartbeat ' + (dh.heartbeat_age_seconds ?? '?') + 's ago')
        : 'Start via start_bot.bat';

      document.getElementById('h-chrome').innerHTML = ch.online
        ? (ch.needs_login
            ? '<span class="dot warn"></span> SIGN-IN NEEDED (/login)'
            : '<span class="dot ok"></span> CONNECTED (' + ch.crm_tabs + ' CRM tab' + (ch.crm_tabs === 1 ? '' : 's') + ')')
        : '<span class="dot err"></span> PORT 9222 CLOSED';
      document.getElementById('h-chrome-sub').textContent = ch.online
        ? (ch.open_lead_tabs + ' open Lead Record tab(s) • Isolated profile')
        : 'Auto-launches on next sweep or via launch_chrome.bat';

      document.getElementById('h-sniper').innerHTML = rt.sniper_auto_claim
        ? '<span class="badge b-ok">🔥 AUTO-CLAIM + AUTO-TC</span>'
        : '<span class="badge b-info">👀 WATCH-ONLY</span>';
      document.getElementById('h-sniper-sub').textContent =
        'Sweeps today: ' + (dh.sniper_sweeps_day || 0) + (rt.next_sniper_in ? (' • Next in ' + rt.next_sniper_in) : (' • Every ' + rt.sniper_interval_minutes + 'm'));

      document.getElementById('h-mode').innerHTML = '<span class="badge b-purple">' + esc(rt.run_mode) + '</span>';
      document.getElementById('h-mode-sub').textContent =
        'Win+L Guard: ' + (dh.sleep_lock_active ? 'ACTIVE' : 'STANDBY') + ' • DNP Sweeps: ' + (dh.dnp_sweeps_day || 0);

      document.getElementById('k-sniped').textContent = sc.sniped_leads ?? 0;
      document.getElementById('k-owntc').textContent = sc.own_tc_protected ?? 0;
      document.getElementById('k-conn').textContent = sc.connected_disps ?? 0;
      document.getElementById('k-dnp').textContent = sc.auto_dnps ?? 0;
      document.getElementById('k-verified').textContent = sc.verified_count ?? 0;
      document.getElementById('k-verified-sub').textContent =
        (sc.staged_count ?? 0) + ' Staged • ' + (sc.mismatch_count ?? 0) + ' Mismatches';
      document.getElementById('k-stolen').textContent = sc.stolen_alerts ?? 0;
      document.getElementById('k-tracked-sub').textContent =
        ((d.lead_totals || {}).total_tracked ?? 0) + ' Tracked (' + ((d.lead_totals || {}).my_leads ?? 0) + ' Mine)';

      document.getElementById('i-sniper-min').textContent = rt.sniper_interval_minutes || 5;
      document.getElementById('i-sniper-jit').textContent = rt.sniper_jitter_pct || 15;
      document.getElementById('i-tc-tok').textContent = rt.capture_comment_text || 'TC';
      document.getElementById('i-ad-tok').textContent = rt.autodisp_comment_text || 'NONE (Zero Comments)';

      renderLedger();

      // Ownership events
      const ownBody = document.getElementById('ownership-body');
      const oRows = d.ownership_events || [];
      ownBody.innerHTML = oRows.length ? oRows.map(o => {
        const badge = o.event_type === 'STOLEN_FROM_ME'
          ? '<span class="badge b-err">🚨 STOLEN</span>'
          : '<span class="badge b-ok">🎯 CAPTURED</span>';
        const nm = maskName(o.lead_name || 'Lead');
        const link = (o.lead_url && !PRIVACY_MASK) ? '<a href="' + esc(o.lead_url) + '" target="_blank">' + nm + '</a>' : nm;
        return '<tr>' +
          '<td class="mono">' + esc((o.timestamp || '').replace('T', ' ').slice(0, 19)) + '</td>' +
          '<td>' + badge + '</td>' +
          '<td>' + link + '</td>' +
          '<td>' + maskName(o.from_owner || '?') + ' &rarr; <strong>' + maskName(o.to_owner || '?') + '</strong></td>' +
          '<td><span class="mono">' + esc(o.disposition_tag || '') + '</span><div style="color:var(--muted);font-size:0.77rem;">' + esc(o.reason || '') + '</div></td>' +
        '</tr>';
      }).join('') : '<tr><td colspan="5" class="empty">No ownership transitions logged yet.</td></tr>';

      // Active queue
      const qBody = document.getElementById('queue-body');
      const qRows = d.today_queue || [];
      qBody.innerHTML = qRows.length ? qRows.map(q => {
        const nm = maskName(q.lead_name || 'Lead');
        const link = (q.lead_url && !PRIVACY_MASK) ? '<a href="' + esc(q.lead_url) + '" target="_blank">' + nm + '</a>' : nm;
        return '<tr>' +
          '<td class="mono"><strong>' + esc(q.daily_code || '#?') + '</strong></td>' +
          '<td>' + link + '</td>' +
          '<td class="mono">' + maskPhone(q.masked_phone) + '</td>' +
          '<td><span class="badge b-info">' + esc(q.disposition_tag || 'Active') + '</span></td>' +
        '</tr>';
      }).join('') : '<tr><td colspan="4" class="empty">No leads in today\'s queue yet.</td></tr>';

      // Reminders
      const remBox = document.getElementById('reminders-box');
      const rems = d.upcoming_reminders || [];
      remBox.innerHTML = rems.length ? ('<table><thead><tr><th>Due At</th><th>Lead</th><th>Stage</th></tr></thead><tbody>' +
        rems.map(r => '<tr><td class="mono">' + esc((r.next_followup_at || '').replace('T', ' ').slice(0, 16)) + '</td><td>' +
          maskName((r.daily_code ? r.daily_code + ' ' : '') + (r.lead_name || 'Lead')) + '</td><td>' + esc(r.disposition_tag || '') + '</td></tr>').join('') +
        '</tbody></table>') : '<div class="empty">No pending scheduled follow-up reminders right now.</div>';

      // Proof image
      const imgMeta = d.latest_proof_image;
      const imgBox = document.getElementById('proof-img-box');
      if (imgMeta && !PRIVACY_MASK) {
        document.getElementById('proof-img-meta').textContent = imgMeta.filename + ' (' + imgMeta.updated_at + ')';
        imgBox.innerHTML = '<img class="proof-img" src="' + esc(imgMeta.url) + '" alt="Latest verification proof" />';
      } else if (PRIVACY_MASK) {
        document.getElementById('proof-img-meta').textContent = 'Hidden (Privacy Mask ON)';
        imgBox.innerHTML = '<div class="empty">Browser screenshot hidden while Privacy Mask is enabled.</div>';
      }

      // Setup readiness
      const sBody = document.getElementById('setup-body');
      sBody.innerHTML = (d.setup_readiness || []).map(item =>
        '<tr>' +
          '<td><strong>' + esc(item.label) + '</strong><div class="mono" style="color:var(--muted);">' + esc(item.key) + '</div></td>' +
          '<td>' + (item.required ? '<span class="badge b-info">Required</span>' : '<span class="badge">Optional</span>') + '</td>' +
          '<td>' + (item.ok ? '<span class="badge b-ok">✅ Ready</span>' : '<span class="badge b-warn">⚠️ Action Needed</span>') + '</td>' +
          '<td style="color:#cbd5e1;">' + esc(item.detail) + '</td>' +
        '</tr>'
      ).join('');

      renderNotificationsEditor(d.notifications);
    }

    async function fetchOverview() {
      try {
        const dt = document.getElementById('date-select').value || '';
        const url = '/api/overview' + (dt ? ('?date=' + encodeURIComponent(dt)) : '');
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return;
        STATE = await res.json();
        renderAll(STATE);
      } catch (e) {
        console.debug('Dashboard poll note:', e);
      }
    }

    fetchOverview();
    TIMER = setInterval(() => { if (AUTO_REFRESH) fetchOverview(); }, 5000);
  </script>
</body>
</html>
"""


class DashboardRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _add_security_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )

    def _is_trusted_loopback_request(self, require_csrf: bool = False) -> bool:
        client_ip = (self.client_address[0] if self.client_address else "")
        if client_ip not in ("127.0.0.1", "::1", "localhost"):
            self.send_error(403, "Forbidden: Loopback access only")
            return False
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        allowed_hosts = {
            f"127.0.0.1:{config.DASHBOARD_PORT}",
            f"localhost:{config.DASHBOARD_PORT}",
            "127.0.0.1",
            "localhost",
        }
        if host_hdr and host_hdr not in allowed_hosts:
            self.send_error(403, "Forbidden: Invalid Host header (DNS rebinding guard)")
            return False
        if require_csrf:
            tok = (self.headers.get("X-LeapFar-CSRF") or "").strip()
            if not tok or not secrets.compare_digest(tok, _DASHBOARD_CSRF_TOKEN):
                self.send_error(403, "Forbidden: Invalid CSRF token")
                return False
        return True

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers()
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if not self._is_trusted_loopback_request(require_csrf=False):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/info", "/notifications", "/setup"):
            html_with_csrf = DASHBOARD_HTML.replace(
                "<script>",
                f"<script>window.__LEAPFAR_CSRF = '{_DASHBOARD_CSRF_TOKEN}';\n",
                1,
            )
            body = html_with_csrf.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._add_security_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/overview":
            date_param = (qs.get("date") or [None])[0]
            self._send_json(build_overview_payload(date_str=date_param))
            return

        if path == "/api/notifications":
            self._send_json(state_db.get_notification_settings())
            return

        if path == "/api/latest_proof_image":
            img_path = find_latest_proof_image()
            if not img_path or not os.path.exists(img_path):
                self.send_error(404, "No proof screenshot found")
                return
            with open(img_path, "rb") as f:
                raw_img = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self._add_security_headers()
            self.send_header("Content-Length", str(len(raw_img)))
            self.end_headers()
            self.wfile.write(raw_img)
            return

        self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        length = min(65536, max(0, int(self.headers.get("Content-Length", "0") or "0")))
        raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
        if not self._is_trusted_loopback_request(require_csrf=True):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path == "/api/notifications":
            payload = json.loads(raw_body or "{}")
            updated = state_db.update_notification_settings(payload)
            self._send_json({"ok": True, "notifications": updated})
            return

        self.send_error(404, "Not Found")


def get_dashboard_url() -> str:
    host = "127.0.0.1" if config.DASHBOARD_HOST in ("0.0.0.0", "") else config.DASHBOARD_HOST
    return f"http://{host}:{config.DASHBOARD_PORT}"


def start_dashboard_background_server(
    runtime_state_getter: Optional[Callable[[], dict]] = None,
) -> Optional[ThreadingHTTPServer]:
    """
    Starts the local HTTP dashboard on a background daemon thread inside `superleap_daemon.py`.
    If `launch_dashboard.bat` already bound the port, logs cleanly without raising an error.
    """
    global _SERVER_INSTANCE, _RUNTIME_STATE_GETTER
    _RUNTIME_STATE_GETTER = runtime_state_getter
    if _SERVER_INSTANCE is not None:
        return _SERVER_INSTANCE
    try:
        srv = ThreadingHTTPServer((config.DASHBOARD_HOST, config.DASHBOARD_PORT), DashboardRequestHandler)
        t = threading.Thread(target=srv.serve_forever, name="LeapFarDashboard", daemon=True)
        t.start()
        _SERVER_INSTANCE = srv
        logger.info(f"📊 Local Dashboard & Info Page live at {get_dashboard_url()}")
        return srv
    except OSError as e:
        logger.info(f"📊 Dashboard port {config.DASHBOARD_PORT} already active ({e}) — reusing running server.")
        return None


def main() -> None:
    logging.basicConfig(format="%(asctime)s | %(levelname)-7s | %(message)s", level=logging.INFO)
    state_db.init_db()
    url = get_dashboard_url()
    open_browser = "--open" in sys.argv
    try:
        srv = ThreadingHTTPServer((config.DASHBOARD_HOST, config.DASHBOARD_PORT), DashboardRequestHandler)
    except OSError:
        print(f"📊 Dashboard is already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return

    print(f"📊 LeapFar Operations Dashboard & Info Page running at: {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
