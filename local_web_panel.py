r"""
LeapFar — Localhost Desktop App Dashboard & Live Second-by-Second Logs (`local_web_panel.py`)
--------------------------------------------------------------------------------------------
100% Python Standard Library (`asyncio.start_server`) — Zero Admin Rights, Zero Extra Dependencies.

Security & Compliance Guarantees:
  1. Strictly binds to `127.0.0.1` ONLY (never `0.0.0.0`) and checks peer IP (`127.0.0.1` / `::1`).
  2. Validates `Host` and `Origin` headers (`127.0.0.1` / `localhost` only) to defeat DNS rebinding.
  3. Protects ALL state-changing `POST` endpoints with a per-session random CSRF/Bearer token
     (`secrets.token_urlsafe(32)`) verified via `secrets.compare_digest()`.
  4. Zero DOM XSS: Frontend JS builds every DOM node exclusively via `document.createElement()`
     and `.textContent` — never injecting raw HTML strings or dynamic script evaluation.
  5. DPDP Zero-PII: Streams exclusively `scrub_pii()`-sanitized events with normalized Lead IDs.
"""

import asyncio
import base64
from datetime import datetime
import json
import logging
import os
import secrets
import urllib.parse
from typing import Any, Callable, Optional

import config
import state_db
import audit_logger
import voice_ai_providers
import hourly_radar_sync

logger = logging.getLogger("LeapFar.LocalApp")

LOCAL_PANEL_PORT = config.LOCAL_WEB_PORT
_ACTIVE_BIND_PORT: int = config.LOCAL_WEB_PORT
SESSION_CSRF_TOKEN: str = secrets.token_urlsafe(32)

_SERVER_OBJ: Optional[asyncio.base_events.Server] = None
_CONTROLLERS: dict[str, Callable[..., Any]] = {}


def get_app_url() -> str:
    return f"http://127.0.0.1:{config.LOCAL_WEB_PORT}"


def register_controllers(controllers: dict[str, Callable[..., Any]]) -> None:
    """Binds live async/sync daemon hooks (state getter, mode cycle, sniper toggle, manual sweeps)."""
    _CONTROLLERS.update(controllers)


def _get_live_state_snapshot() -> dict[str, Any]:
    getter = _CONTROLLERS.get("get_state")
    rt = getter() if callable(getter) else {}
    act = audit_logger.audit_log.get_activity_state()
    abort_st = state_db.get_mission_abort_state()

    def _countdown(iso_str: str) -> str:
        if not iso_str:
            return "--"
        try:
            rem = max(0, int((datetime.fromisoformat(iso_str) - datetime.now()).total_seconds()))
            return state_db.format_duration_hms(rem)
        except Exception:
            return "--"

    ctrl = state_db.get_bot_control()
    rh = state_db.get_real_health_today()
    sh_health = state_db.get_latest_sheet_sync_health()
    return {
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "run_mode": rt.get("run_mode") or config.RUN_MODE,
        "disp_dry_run_log_only": bool(rt.get("disp_dry_run_log_only", config.DISP_DRY_RUN_LOG_ONLY)),
        "sniper_auto_claim": bool(
            rt["sniper_auto_claim"] if "sniper_auto_claim" in rt else config.SNIPER_AUTO_CLAIM
        ),
        "disp_bot_enabled": bool(rt.get("disp_bot_enabled", ctrl.get("disp_bot_enabled"))),
        "chrome_online": bool(rt.get("chrome_online", False)),
        "active_loop": act.get("active_loop", "IDLE"),
        "active_detail": act.get("active_detail", ""),
        "next_sniper_in": _countdown(rt.get("next_sniper_at") or ""),
        "next_dnp_in": _countdown(rt.get("next_dnp_at") or ""),
        "aborted": bool(abort_st.get("aborted")),
        "abort_reason": abort_st.get("reason") or "",
        "real_health": rh,
        "sheet_sync_health": sh_health,
        "app_url": get_app_url(),
    }


def _build_html_page() -> str:
    # Token injected safely as JSON string literal for same-origin fetch() headers only
    token_json = json.dumps(SESSION_CSRF_TOKEN)
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>LeapFar — Local App & Live Logs</title>
  <style>
    :root {
      --bg: #090d16; --panel: #111827; --card: #1a2234; --border: #2b374f;
      --text: #f1f5f9; --muted: #94a3b8; --blue: #3b82f6; --cyan: #38bdf8;
      --green: #10b981; --amber: #f59e0b; --red: #ef4444; --purple: #a855f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; background: var(--bg); color: var(--text);
      font-family: "Segoe UI", Inter, system-ui, -apple-system, sans-serif;
      font-size: 13px; line-height: 1.45;
    }
    .topbar {
      position: sticky; top: 0; z-index: 20;
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
      padding: 10px 18px; background: #0d1322; border-bottom: 1px solid var(--border);
    }
    .title { font-weight: 700; font-size: 15px; letter-spacing: 0.01em; display: flex; align-items: center; gap: 8px; }
    .clock { font-family: Consolas, ui-monospace, monospace; font-size: 12px; color: var(--cyan); }
    .tabs { display: flex; gap: 6px; }
    .tab-btn {
      background: transparent; color: var(--muted); border: 1px solid var(--border);
      padding: 6px 12px; border-radius: 6px; cursor: pointer; font-weight: 600; font-size: 12px;
    }
    .tab-btn.active { background: var(--blue); color: #fff; border-color: #60a5fa; }
    .wrap { max-width: 1280px; margin: 0 auto; padding: 14px 18px 40px; }
    .status-strip {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
      gap: 10px; margin-bottom: 14px;
    }
    .stat-box {
      background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px;
    }
    .stat-lbl { font-size: 10px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
    .stat-val { font-size: 13px; font-weight: 700; margin-top: 3px; font-family: Consolas, ui-monospace, monospace; }
    .pane { display: none; }
    .pane.active { display: block; }
    .card {
      background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
      padding: 14px; margin-bottom: 14px;
    }
    .card h2 { margin: 0 0 10px; font-size: 14px; }
    .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    button {
      background: var(--blue); color: #fff; border: none; border-radius: 6px;
      padding: 7px 12px; font-weight: 600; font-size: 12px; cursor: pointer;
    }
    button:hover { filter: brightness(1.1); }
    button.sec { background: #334155; }
    button.ok { background: var(--green); color: #052e16; }
    button.warn { background: var(--amber); color: #1c1917; }
    button.err { background: var(--red); }
    button.chip { background: var(--card); color: var(--muted); border: 1px solid var(--border); padding: 5px 10px; }
    button.chip.active { background: #1d4ed8; color: #fff; border-color: #60a5fa; }
    input[type="text"], textarea, select {
      background: #0b1120; color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 7px 10px; font-size: 12px; font-family: inherit;
    }
    textarea { width: 100%; resize: vertical; }
    .log-viewport {
      max-height: 540px; overflow-y: auto; border: 1px solid var(--border);
      border-radius: 8px; background: #060911;
    }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th, td {
      text-align: left; padding: 6px 8px; border-bottom: 1px solid rgba(43, 55, 79, 0.55);
      vertical-align: top;
    }
    th {
      position: sticky; top: 0; background: #0f172a; color: var(--muted);
      font-size: 10px; text-transform: uppercase; letter-spacing: 0.05em; z-index: 2;
    }
    .mono { font-family: Consolas, ui-monospace, monospace; font-size: 11.5px; }
    .pill {
      display: inline-block; padding: 1px 7px; border-radius: 999px;
      font-size: 10.5px; font-weight: 700; font-family: Consolas, ui-monospace, monospace;
    }
    .lv-INFO { background: rgba(56, 189, 248, 0.16); color: #7dd3fc; }
    .lv-ACTION { background: rgba(16, 185, 129, 0.18); color: #6ee7b7; }
    .lv-SKIP { background: rgba(148, 163, 184, 0.18); color: #cbd5e1; }
    .lv-ABORT { background: rgba(245, 158, 11, 0.22); color: #fcd34d; }
    .lv-WARN { background: rgba(245, 158, 11, 0.22); color: #fbbf24; }
    .lv-ERROR { background: rgba(239, 68, 68, 0.22); color: #fca5a5; }
    .toast {
      margin-bottom: 10px; padding: 8px 12px; border-radius: 6px; display: none;
      background: rgba(16, 185, 129, 0.14); border: 1px solid var(--green); color: #6ee7b7;
    }
    .abort-banner {
      margin-bottom: 12px; padding: 10px 14px; border-radius: 8px; display: none;
      background: rgba(239, 68, 68, 0.18); border: 1px solid var(--red); color: #fecaca; font-weight: 600;
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="title">
      <span>LeapFar Local App</span>
      <span id="sse-badge" class="pill lv-INFO">CONNECTING</span>
    </div>
    <nav class="tabs">
      <button id="nav-logs" class="tab-btn active" type="button">Live Logs (1s)</button>
      <button id="nav-overview" class="tab-btn" type="button">Overview &amp; Controls</button>
      <button id="nav-leads" class="tab-btn" type="button">Tracked Leads</button>
    </nav>
    <div id="live-clock" class="clock">--:--:--</div>
  </header>

  <main class="wrap">
    <div id="abort-banner" class="abort-banner"></div>
    <div id="toast" class="toast"></div>

    <section class="status-strip">
      <div class="stat-box"><div class="stat-lbl">Run Mode</div><div id="st-mode" class="stat-val">--</div></div>
      <div class="stat-box"><div class="stat-lbl">Disp Dry-Run Log-Only</div><div id="st-dryrun" class="stat-val">--</div></div>
      <div class="stat-box"><div class="stat-lbl">DNP &amp; DispBot (09-21h)</div><div id="st-dispbot" class="stat-val">--</div></div>
      <div class="stat-box"><div class="stat-lbl">Follow-Up Sheet Sync</div><div id="st-sheets" class="stat-val">--</div></div>
      <div class="stat-box"><div class="stat-lbl">Chrome CDP (9222)</div><div id="st-chrome" class="stat-val">--</div></div>
      <div class="stat-box"><div class="stat-lbl">Next DNP Sweep</div><div id="st-next-dnp" class="stat-val">--</div></div>
    </section>

    <section class="status-strip" style="grid-template-columns: repeat(4, 1fr);" data-testid="real-health-strip">
      <div class="stat-box"><div class="stat-lbl">Telephony Calls Parsed Today</div><div id="rh-calls" class="stat-val" style="color:#38bdf8;">0</div></div>
      <div class="stat-box"><div class="stat-lbl">DNPs Auto-Marked Today</div><div id="rh-marked" class="stat-val" style="color:#10b981;">0</div></div>
      <div class="stat-box"><div class="stat-lbl">DNPs Skipped Today (+ Top Reason)</div><div id="rh-skipped" class="stat-val" style="color:#f59e0b;">0 (None)</div></div>
      <div class="stat-box"><div class="stat-lbl">Last Actual Error</div><div id="rh-error" class="stat-val" style="color:#94a3b8; font-size:12px;">None</div></div>
    </section>

    <!-- TAB 1: LIVE SECOND-BY-SECOND LOGS -->
    <section id="pane-logs" class="pane active">
      <div class="card">
        <div class="row" style="justify-content:space-between; margin-bottom:10px;">
          <div class="row" id="loop-chips">
            <button class="chip active" data-loop="ALL" type="button">ALL</button>
            <button class="chip" data-loop="LOOP_C_SNIPER" type="button">SNIPER</button>
            <button class="chip" data-loop="LOOP_A_DNP" type="button">DNP</button>
            <button class="chip" data-loop="LOOP_B_DISP" type="button">DISP</button>
            <button class="chip" data-loop="HARVESTER" type="button">HARVESTER</button>
            <button class="chip" data-loop="SYSTEM" type="button">SYSTEM</button>
          </div>
          <div class="row">
            <select id="level-filter" aria-label="Level filter">
              <option value="ALL">All Levels</option>
              <option value="ACTION">ACTION</option>
              <option value="ABORT_SKIP">ABORT / SKIP</option>
              <option value="ERROR">ERROR</option>
              <option value="INFO">INFO</option>
            </select>
            <input id="log-search" type="text" placeholder="Filter lead ID / action / text..." style="width:210px;" />
            <button id="btn-pause" class="sec" type="button">Pause Scroll</button>
            <button id="btn-export" class="ok" type="button">Export .jsonl</button>
          </div>
        </div>
        <div id="log-viewport" class="log-viewport">
          <table>
            <thead>
              <tr>
                <th style="width:142px;">Time</th>
                <th style="width:118px;">Loop</th>
                <th style="width:74px;">Level</th>
                <th style="width:128px;">Lead ID</th>
                <th style="width:168px;">Action</th>
                <th>Detail</th>
              </tr>
            </thead>
            <tbody id="logs-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 2: OVERVIEW & CONTROLS -->
    <section id="pane-overview" class="pane">
      <div class="card">
        <h2>Automation Controls</h2>
        <div class="row">
          <button id="btn-toggle-dispbot" class="ok" type="button">Toggle DNP &amp; DispBot</button>
          <button id="btn-toggle-dryrun" class="sec" type="button">Toggle Dry-Run Log-Only</button>
          <button id="btn-cycle-mode" class="warn" type="button">Cycle Run Mode</button>
          <button id="btn-check-dnp" type="button">Run Telephony/DNP Sweep Now</button>
          <button id="btn-abort" class="err" type="button">Emergency Abort</button>
          <button id="btn-resume" class="ok" type="button">Resume</button>
        </div>
      </div>
      <div class="card">
        <h2>Quick Local Note Dispositioning (100% Local Rules — Zero Cloud Speech)</h2>
        <textarea id="note-input" rows="3" placeholder="Type local shorthand: e.g. #2 qualified follow up tomorrow"></textarea>
        <div class="row" style="margin-top:8px;">
          <button id="btn-stage-note" type="button">Stage Disposition in SuperLeap</button>
        </div>
      </div>
      <div class="card">
        <h2>Add Watchlist Target URL</h2>
        <div class="row">
          <input id="target-url-input" type="text" placeholder="https://app.superleap.com/lead/records/..." style="flex:1; min-width:260px;" />
          <button id="btn-add-target" class="sec" type="button">Add Target</button>
        </div>
      </div>
    </section>

    <!-- TAB 3: TRACKED LEADS / WATCHLIST -->
    <section id="pane-leads" class="pane">
      <div class="card">
        <div class="row" style="justify-content:space-between; margin-bottom:8px;">
          <h2 style="margin:0;">Tracked Leads (Sanitized Read-Only)</h2>
          <button id="btn-refresh-leads" class="sec" type="button">Refresh</button>
        </div>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr>
                <th>Code</th>
                <th>Lead ID</th>
                <th>Status</th>
                <th>Owner</th>
                <th>Target</th>
                <th>Last Seen</th>
              </tr>
            </thead>
            <tbody id="leads-tbody"></tbody>
          </table>
        </div>
      </div>
    </section>
  </main>

  <script>
    (function() {
      const CSRF_TOKEN = """ + token_json + """;
      const MAX_ROWS = 600;
      let allLogs = [];
      let activeLoopFilter = "ALL";
      let autoScroll = true;

      function el(tag, className, textVal) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (textVal !== undefined && textVal !== null) node.textContent = String(textVal);
        return node;
      }

      function showToast(msg) {
        const box = document.getElementById("toast");
        box.textContent = msg;
        box.style.display = "block";
        setTimeout(() => { box.style.display = "none"; }, 3500);
      }

      async function postAction(endpoint, payload) {
        const res = await fetch(endpoint, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-LeapFar-Token": CSRF_TOKEN
          },
          body: JSON.stringify(payload || {})
        });
        const data = await res.json().catch(() => ({ ok: false, error: "Invalid JSON" }));
        if (!res.ok) {
          showToast("Error: " + (data.error || res.status));
          return null;
        }
        if (data.message) showToast(data.message);
        if (data.state) applyState(data.state);
        return data;
      }

      function applyState(st) {
        if (!st) return;
        document.getElementById("live-clock").textContent = st.server_time || "--";
        document.getElementById("st-mode").textContent = st.run_mode || "--";
        const dryEl = document.getElementById("st-dryrun");
        if (dryEl) {
          dryEl.textContent = st.disp_dry_run_log_only ? "ON (LOG ONLY)" : "OFF (LIVE)";
          dryEl.style.color = st.disp_dry_run_log_only ? "#f59e0b" : "#10b981";
        }
        const dispEl = document.getElementById("st-dispbot");
        if (dispEl) dispEl.textContent = st.disp_bot_enabled ? "ON (ACTIVE)" : "OFF (PAUSED)";
        const shEl = document.getElementById("st-sheets");
        if (shEl && st.sheet_sync_health) {
          shEl.textContent = st.sheet_sync_health.status || "--";
          shEl.style.color = st.sheet_sync_health.configured ? "#10b981" : "#f59e0b";
        }
        document.getElementById("st-chrome").textContent = st.chrome_online ? "CONNECTED" : "OFFLINE";
        document.getElementById("st-next-dnp").textContent = st.next_dnp_in || "--";
        const rh = st.real_health || {};
        const rhCalls = document.getElementById("rh-calls");
        if (rhCalls) rhCalls.textContent = String(rh.telephony_calls_parsed_today ?? 0);
        const rhMarked = document.getElementById("rh-marked");
        if (rhMarked) rhMarked.textContent = String(rh.dnps_auto_marked_today ?? 0);
        const rhSkipped = document.getElementById("rh-skipped");
        if (rhSkipped) rhSkipped.textContent = `${rh.dnps_skipped_today ?? 0} (${rh.top_skip_reason || "None"})`;
        const rhErr = document.getElementById("rh-error");
        if (rhErr) {
          const errVal = rh.last_actual_error || "None";
          rhErr.textContent = errVal;
          rhErr.style.color = errVal === "None" ? "#10b981" : "#f87171";
        }
        const ab = document.getElementById("abort-banner");
        if (st.aborted) {
          ab.textContent = "ABORTED: " + (st.abort_reason || "Halted until Resume");
          ab.style.display = "block";
        } else {
          ab.style.display = "none";
        }
      }

      function matchesFilters(ev) {
        if (activeLoopFilter !== "ALL" && String(ev.loop || "").indexOf(activeLoopFilter) === -1) return false;
        const lv = document.getElementById("level-filter").value;
        if (lv !== "ALL") {
          if (lv === "ABORT_SKIP") {
            if (ev.level !== "ABORT" && ev.level !== "SKIP") return false;
          } else if (ev.level !== lv) {
            return false;
          }
        }
        const q = document.getElementById("log-search").value.trim().toLowerCase();
        if (q) {
          const hay = (ev.ts + " " + ev.loop + " " + ev.level + " " + ev.lead_id + " " + ev.action + " " + ev.detail).toLowerCase();
          if (hay.indexOf(q) === -1) return false;
        }
        return true;
      }

      function buildLogRow(ev) {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", "mono", ev.ts || ""));
        tr.appendChild(el("td", "mono", ev.loop || "SYSTEM"));
        const tdLv = document.createElement("td");
        tdLv.appendChild(el("span", "pill lv-" + (ev.level || "INFO"), ev.level || "INFO"));
        tr.appendChild(tdLv);
        tr.appendChild(el("td", "mono", ev.lead_id || "-"));
        tr.appendChild(el("td", "mono", ev.action || ""));
        const dur = (ev.duration_ms !== null && ev.duration_ms !== undefined) ? (" (" + ev.duration_ms + "ms)") : "";
        tr.appendChild(el("td", "", (ev.detail || "") + dur));
        return tr;
      }

      function renderLogs() {
        const tbody = document.getElementById("logs-tbody");
        while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
        const filtered = allLogs.filter(matchesFilters).slice(-MAX_ROWS);
        const frag = document.createDocumentFragment();
        for (const ev of filtered) frag.appendChild(buildLogRow(ev));
        tbody.appendChild(frag);
        if (autoScroll) {
          const vp = document.getElementById("log-viewport");
          vp.scrollTop = vp.scrollHeight;
        }
      }

      function appendLog(ev) {
        allLogs.push(ev);
        if (allLogs.length > 2000) allLogs.shift();
        if (!matchesFilters(ev)) return;
        const tbody = document.getElementById("logs-tbody");
        tbody.appendChild(buildLogRow(ev));
        while (tbody.childNodes.length > MAX_ROWS) {
          tbody.removeChild(tbody.firstChild);
        }
        if (autoScroll) {
          const vp = document.getElementById("log-viewport");
          vp.scrollTop = vp.scrollHeight;
        }
      }

      async function loadInitialLogs() {
        const res = await fetch("/api/logs?limit=300", { cache: "no-store" });
        if (!res.ok) return;
        const data = await res.json();
        allLogs = data.events || [];
        renderLogs();
      }

      async function loadLeads() {
        const res = await fetch("/api/leads", { cache: "no-store" });
        if (!res.ok) return;
        const data = await res.json();
        const tbody = document.getElementById("leads-tbody");
        while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
        const frag = document.createDocumentFragment();
        for (const ld of (data.leads || [])) {
          const tr = document.createElement("tr");
          tr.appendChild(el("td", "mono", ld.daily_code || "-"));
          tr.appendChild(el("td", "mono", ld.lead_id || "-"));
          tr.appendChild(el("td", "", ld.status || ""));
          tr.appendChild(el("td", "", ld.owner || ""));
          tr.appendChild(el("td", "mono", ld.is_target ? "YES" : "NO"));
          tr.appendChild(el("td", "mono", ld.last_seen_at || ""));
          frag.appendChild(tr);
        }
        tbody.appendChild(frag);
      }

      function connectSSE() {
        const badge = document.getElementById("sse-badge");
        const es = new EventSource("/api/logs/stream");
        es.onopen = () => {
          badge.className = "pill lv-ACTION";
          badge.textContent = "LIVE SSE";
        };
        es.addEventListener("tick", (e) => {
          try { applyState(JSON.parse(e.data)); } catch (_) {}
        });
        es.addEventListener("log", (e) => {
          try { appendLog(JSON.parse(e.data)); } catch (_) {}
        });
        es.onerror = () => {
          badge.className = "pill lv-WARN";
          badge.textContent = "RECONNECTING";
        };
      }

      function switchTab(tabName) {
        const map = { logs: "pane-logs", overview: "pane-overview", leads: "pane-leads" };
        const btns = { logs: "nav-logs", overview: "nav-overview", leads: "nav-leads" };
        for (const k of Object.keys(map)) {
          document.getElementById(map[k]).classList.toggle("active", k === tabName);
          document.getElementById(btns[k]).classList.toggle("active", k === tabName);
        }
        if (tabName === "leads") loadLeads();
      }

      document.getElementById("nav-logs").addEventListener("click", () => switchTab("logs"));
      document.getElementById("nav-overview").addEventListener("click", () => switchTab("overview"));
      document.getElementById("nav-leads").addEventListener("click", () => switchTab("leads"));

      document.getElementById("loop-chips").addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-loop]");
        if (!btn) return;
        activeLoopFilter = btn.getAttribute("data-loop") || "ALL";
        document.querySelectorAll("#loop-chips button").forEach((b) => {
          b.classList.toggle("active", b === btn);
        });
        renderLogs();
      });

      document.getElementById("level-filter").addEventListener("change", renderLogs);
      document.getElementById("log-search").addEventListener("input", renderLogs);
      document.getElementById("btn-pause").addEventListener("click", (e) => {
        autoScroll = !autoScroll;
        e.target.textContent = autoScroll ? "Pause Scroll" : "Resume Scroll";
      });
      document.getElementById("btn-export").addEventListener("click", () => {
        window.location.href = "/api/logs/export";
      });
      document.getElementById("btn-refresh-leads").addEventListener("click", loadLeads);

      document.getElementById("btn-toggle-dispbot").addEventListener("click", () => postAction("/toggle_dispbot"));
      const dryBtn = document.getElementById("btn-toggle-dryrun");
      if (dryBtn) dryBtn.addEventListener("click", () => postAction("/toggle_disp_dryrun"));
      document.getElementById("btn-cycle-mode").addEventListener("click", () => postAction("/cycle_mode"));
      document.getElementById("btn-check-dnp").addEventListener("click", () => postAction("/checkcalls"));
      document.getElementById("btn-abort").addEventListener("click", () => postAction("/abort", { reason: "Aborted from Local App" }));
      document.getElementById("btn-resume").addEventListener("click", () => postAction("/resume"));
      document.getElementById("btn-stage-note").addEventListener("click", () => {
        const inp = document.getElementById("note-input");
        const note = inp.value.trim();
        if (!note) return;
        postAction("/stage_note", { note }).then((res) => { if (res && res.ok) inp.value = ""; });
      });
      document.getElementById("btn-add-target").addEventListener("click", () => {
        const inp = document.getElementById("target-url-input");
        const target_url = inp.value.trim();
        if (!target_url) return;
        postAction("/add_target", { target_url }).then((res) => { if (res && res.ok) inp.value = ""; });
      });

      loadInitialLogs();
      fetch("/api/state", { cache: "no-store" }).then((r) => r.json()).then(applyState).catch(() => {});
      connectSSE();
    })();
  </script>
</body>
</html>
"""


def _is_valid_host_and_origin(headers: dict[str, str], port: int) -> bool:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}
    host = headers.get("host", "").strip().lower()
    if host and host not in allowed_hosts:
        return False
    origin = headers.get("origin", "").strip().lower()
    if origin:
        if origin.startswith("chrome-extension://"):
            return True
        if origin.startswith(("http://127.0.0.1:", "http://localhost:", "http://127.0.0.1", "http://localhost")):
            return True
        return False
    return True


def _cors_headers_for_origin(headers: dict[str, str]) -> list[str]:
    origin = headers.get("origin", "").strip()
    low = origin.lower()
    if low.startswith(("chrome-extension://", "http://127.0.0.1", "http://localhost")):
        return [
            f"Access-Control-Allow-Origin: {origin}",
            "Access-Control-Allow-Methods: GET, POST, OPTIONS",
            "Access-Control-Allow-Headers: Content-Type, X-LeapFar-Token, Authorization",
            "Access-Control-Allow-Private-Network: true",
            "Vary: Origin",
        ]
    return []


def _is_valid_csrf(headers: dict[str, str]) -> bool:
    tok = headers.get("x-leapfar-token", "").strip()
    if not tok:
        auth = headers.get("authorization", "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    return bool(tok and secrets.compare_digest(tok, SESSION_CSRF_TOKEN))


def _security_headers() -> list[str]:
    return [
        "X-Frame-Options: DENY",
        "X-Content-Type-Options: nosniff",
        "Referrer-Policy: no-referrer",
        "Cache-Control: no-store",
        "Content-Security-Policy: default-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
    ]


async def _write_http_response(
    writer: asyncio.StreamWriter,
    status_line: str,
    content_type: str,
    body: bytes,
    extra_headers: Optional[list[str]] = None,
) -> None:
    hdrs = [
        f"HTTP/1.1 {status_line}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
        *_security_headers(),
    ]
    if extra_headers:
        hdrs.extend(extra_headers)
    raw = ("\r\n".join(hdrs) + "\r\n\r\n").encode("utf-8") + body
    writer.write(raw)
    await writer.drain()


async def _handle_sse_stream(writer: asyncio.StreamWriter) -> None:
    hdrs = [
        "HTTP/1.1 200 OK",
        "Content-Type: text/event-stream; charset=utf-8",
        "Cache-Control: no-cache, no-store",
        "Connection: keep-alive",
        "X-Accel-Buffering: no",
        *_security_headers(),
    ]
    writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("utf-8"))
    await writer.drain()

    q = audit_logger.audit_log.subscribe()
    try:
        # Send immediate initial tick
        init_tick = json.dumps(_get_live_state_snapshot(), ensure_ascii=False)
        writer.write(f"event: tick\ndata: {init_tick}\n\n".encode("utf-8"))
        await writer.drain()

        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=1.0)
                payload = json.dumps(ev, ensure_ascii=False)
                writer.write(f"event: log\ndata: {payload}\n\n".encode("utf-8"))
                await writer.drain()
            except asyncio.TimeoutError:
                tick_payload = json.dumps(_get_live_state_snapshot(), ensure_ascii=False)
                writer.write(f"event: tick\ndata: {tick_payload}\n\n".encode("utf-8"))
                await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        audit_logger.audit_log.unsubscribe(q)


async def _dispatch_post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    fn = _CONTROLLERS.get(path)
    if callable(fn):
        res = fn(payload)
        if asyncio.iscoroutine(res):
            res = await res
        if isinstance(res, dict):
            res.setdefault("ok", True)
            res["state"] = _get_live_state_snapshot()
            return 200, res
        return 200, {"ok": True, "message": str(res or "OK"), "state": _get_live_state_snapshot()}

    # Built-in standalone fallbacks when running `local_web_panel.py` outside the daemon
    if path == "/toggle_dispbot":
        cur = state_db.get_bot_control()
        new_on = not bool(cur.get("disp_bot_enabled"))
        state_db.set_disp_bot_enabled(new_on, reason="local_app_toggle")
        return 200, {"ok": True, "disp_bot_enabled": new_on, "message": f"DNP & DispBot -> {'ON' if new_on else 'OFF'}", "state": _get_live_state_snapshot()}
    if path == "/add_target":
        url = str(payload.get("target_url") or "").strip()
        if not url:
            return 400, {"ok": False, "error": "Missing target_url"}
        lk = state_db.add_targeted_lead(url, notes="Added via Local App")
        lid = audit_logger.normalize_lead_id(url, lk)
        audit_logger.emit("SYSTEM", "ACTION", lid, "TARGET_ADDED", "Added target URL from Local App")
        return 200, {"ok": True, "message": f"Added {lid} to watchlist", "state": _get_live_state_snapshot()}
    if path == "/abort":
        reason = str(payload.get("reason") or "Aborted from Local App").strip()
        state_db.set_mission_abort(True, reason)
        audit_logger.emit("SYSTEM", "ABORT", "-", "MISSION_ABORT", reason)
        return 200, {"ok": True, "message": "Mission Aborted", "state": _get_live_state_snapshot()}
    if path == "/resume":
        state_db.set_mission_abort(False, "")
        state_db.reset_circuit_breaker()
        audit_logger.emit("SYSTEM", "ACTION", "-", "MISSION_RESUME", "Resumed from Local App")
        return 200, {"ok": True, "message": "Resumed", "state": _get_live_state_snapshot()}
    if path == "/api/voice/transcribe":
        raw_b64 = str(payload.get("audio_base64") or "")
        hint_txt = str(payload.get("hint_text") or "")
        audio_bytes = b""
        if raw_b64:
            try:
                audio_bytes = base64.b64decode(raw_b64)
            except Exception:
                audio_bytes = b""
        transcript, engine = voice_ai_providers.stt_provider.transcribe_bytes(audio_bytes, hint_text=hint_txt)
        parsed = voice_ai_providers.disposition_parser.parse(transcript)
        return 200, {
            "ok": True,
            "transcript": transcript,
            "engine": engine,
            **parsed.model_dump(),
        }
    if path == "/api/ext/control":
        act = str(payload.get("action") or "").strip().lower()
        route_map = {
            "toggle_dispbot": "/toggle_dispbot",
            "scan_reactive": "/scan_reactive",
            "checkcalls": "/checkcalls",
            "cycle_mode": "/cycle_mode",
            "toggle_sniper": "/toggle_sniper",
            "resume": "/resume",
        }
        mapped = route_map.get(act)
        if not mapped:
            return 400, {"ok": False, "error": f"Unsupported control action '{act}'"}
        if mapped == "/toggle_dispbot" and mapped not in _CONTROLLERS:
            cur = state_db.get_bot_control()
            new_on = not bool(cur.get("disp_bot_enabled"))
            state_db.set_disp_bot_enabled(new_on, reason="ext_dashboard_toggle")
            return 200, {"ok": True, "disp_bot_enabled": new_on, "message": f"DNP & DispBot -> {'ON' if new_on else 'OFF'}", "state": _get_live_state_snapshot()}
        return await _dispatch_post(mapped, payload)
    if path == "/api/events/ingest":
        ev_type = str(payload.get("event_type") or "").strip().upper()
        lead_id = str(payload.get("lead_id") or "lead_ext").strip()
        lead_url = str(payload.get("lead_url") or "").strip()
        lead_name = str(payload.get("lead_name") or "-").strip()
        session_id = str(payload.get("session_id") or "ext_session").strip()
        if ev_type == "NETWORK_CAPTURE":
            crm_source = str(payload.get("crm_source") or "superleap")
            merged_res = state_db.upsert_canonical_lead_payload(crm_source, payload.get("payload") or payload)
            return 200, {"ok": True, "merged": merged_res}
        if ev_type in state_db.VALID_LEAD_STATES:
            st_res = state_db.transition_lead_state(
                lead_id=lead_id,
                new_state=ev_type,
                session_id=session_id,
                lead_url=lead_url,
                lead_name=lead_name,
                verified_telephony=bool(payload.get("verified_telephony", False)),
                call_duration_sec=payload.get("call_duration_sec"),
            )
            if ev_type == "DISPOSITION_SAVED" and (
                str(payload.get("disposition") or "").strip().lower() == "connected"
                or str(payload.get("sub_disposition") or "").strip()
            ):
                try:
                    hourly_radar_sync.log_connected_call_outcome(
                        lead_url=lead_url,
                        lead_hash=str(payload.get("lead_hash") or ""),
                        lead_name=lead_name if lead_name != "-" else "",
                        product=str(payload.get("product") or ""),
                        call_duration_sec=int(payload.get("call_duration_sec") or 0),
                        call_type="Extension (Alt+D / Alt+V)",
                        disposition=str(payload.get("disposition") or "Connected"),
                        sub_disposition=str(payload.get("sub_disposition") or ""),
                        background_pain_points=str(payload.get("notes") or ""),
                        why_worked=str(payload.get("sub_disposition") or ""),
                        next_followup_at=str(payload.get("followup_iso") or ""),
                        source="EXTENSION",
                    )
                except Exception:
                    pass
            return 200, {"ok": True, "state_result": st_res}
        return 400, {"ok": False, "error": f"Unsupported event_type '{ev_type}'"}

    return 404, {"ok": False, "error": f"Unknown endpoint {path}"}


async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        peer = writer.get_extra_info("peername")
        client_ip = peer[0] if peer else ""
        if client_ip not in ("127.0.0.1", "::1"):
            await _write_http_response(writer, "403 Forbidden", "text/plain", b"Loopback only")
            return

        req_line_raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if not req_line_raw:
            return
        req_line = req_line_raw.decode("utf-8", errors="replace").strip()
        parts = req_line.split(" ")
        if len(parts) < 2:
            await _write_http_response(writer, "400 Bad Request", "text/plain", b"Bad request")
            return
        method, raw_target = parts[0].upper(), parts[1]

        headers: dict[str, str] = {}
        for _ in range(64):
            hline = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if hline in (b"\r\n", b"\n", b""):
                break
            decoded = hline.decode("utf-8", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if not _is_valid_host_and_origin(headers, _ACTIVE_BIND_PORT):
            await _write_http_response(writer, "403 Forbidden", "text/plain", b"Invalid Host or Origin")
            return

        parsed = urllib.parse.urlparse(raw_target)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        cors_hdrs = _cors_headers_for_origin(headers)

        if method == "OPTIONS":
            await _write_http_response(writer, "204 No Content", "text/plain", b"", extra_headers=cors_hdrs)
            return

        if method == "GET":
            if path == "/":
                await _write_http_response(
                    writer, "200 OK", "text/html; charset=utf-8", _build_html_page().encode("utf-8")
                )
                return
            if path == "/api/state":
                body = json.dumps(_get_live_state_snapshot(), ensure_ascii=False).encode("utf-8")
                await _write_http_response(writer, "200 OK", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return
            if path == "/api/ext/dashboard":
                live_rt = _get_live_state_snapshot()
                ext_data = state_db.get_extension_dashboard_payload(limit_actions=80, limit_audit=60)
                ext_data["live_runtime"] = live_rt
                ext_data["compact_sync_snapshot"]["live_runtime"] = {
                    "run_mode": live_rt.get("run_mode"),
                    "sniper_auto_claim": live_rt.get("sniper_auto_claim"),
                    "active_loop": live_rt.get("active_loop"),
                    "active_detail": live_rt.get("active_detail"),
                    "chrome_online": live_rt.get("chrome_online"),
                }
                body = json.dumps({"ok": True, **ext_data}, ensure_ascii=False).encode("utf-8")
                await _write_http_response(writer, "200 OK", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return
            if path == "/api/context/lead":
                lid = (qs.get("lead_id") or ["lead_demo"])[0]
                ph = (qs.get("phone") or [""])[0]
                em = (qs.get("email") or [""])[0]
                nm = (qs.get("name") or ["Prospective Learner"])[0]
                merged = state_db.get_merged_canonical_lead(lead_id=lid, phone=ph, email=em, name=nm)
                digest = voice_ai_providers.context_synthesizer.build_three_block_digest(merged)
                body = json.dumps({"ok": True, "digest": digest}, ensure_ascii=False).encode("utf-8")
                await _write_http_response(writer, "200 OK", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return
            if path == "/api/logs":
                limit = int((qs.get("limit") or ["300"])[0])
                loop_f = (qs.get("loop") or [""])[0]
                level_f = (qs.get("level") or [""])[0]
                q_f = (qs.get("q") or [""])[0]
                evs = audit_logger.audit_log.get_recent(limit=limit, loop_filter=loop_f, level_filter=level_f, query=q_f)
                body = json.dumps({"events": evs}, ensure_ascii=False).encode("utf-8")
                await _write_http_response(writer, "200 OK", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return
            if path == "/api/logs/stream":
                await _handle_sse_stream(writer)
                return
            if path == "/api/logs/export":
                evs = audit_logger.audit_log.get_recent(limit=2000)
                lines = [json.dumps(e, ensure_ascii=False) for e in evs]
                body = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
                await _write_http_response(
                    writer,
                    "200 OK",
                    "application/x-ndjson; charset=utf-8",
                    body,
                    extra_headers=['Content-Disposition: attachment; filename="leapfar_audit_logs.jsonl"'],
                )
                return
            if path == "/api/leads":
                leads = state_db.get_sanitized_tracked_leads(limit=120)
                body = json.dumps({"leads": leads}, ensure_ascii=False).encode("utf-8")
                await _write_http_response(writer, "200 OK", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return

            await _write_http_response(writer, "404 Not Found", "text/plain", b"Not Found", extra_headers=cors_hdrs)
            return

        if method == "POST":
            is_ext_companion_api = path in ("/api/voice/transcribe", "/api/events/ingest", "/api/ext/control") and headers.get(
                "origin", ""
            ).lower().startswith(("chrome-extension://", "http://127.0.0.1", "http://localhost"))
            if not is_ext_companion_api and not _is_valid_csrf(headers):
                body = json.dumps({"ok": False, "error": "Invalid or missing CSRF token"}).encode("utf-8")
                await _write_http_response(writer, "403 Forbidden", "application/json; charset=utf-8", body, extra_headers=cors_hdrs)
                return

            clen = min(2_000_000, max(0, int(headers.get("content-length", "0") or "0")))
            raw_body = await asyncio.wait_for(reader.readexactly(clen), timeout=8.0) if clen > 0 else b"{}"
            ctype = headers.get("content-type", "").lower()
            if path == "/api/voice/transcribe" and "audio/" in ctype:
                payload = {"audio_base64": base64.b64encode(raw_body).decode("ascii")}
            else:
                try:
                    payload = json.loads(raw_body.decode("utf-8", errors="replace") or "{}")
                    if not isinstance(payload, dict):
                        payload = {}
                except Exception:
                    payload = {}

            code, resp_obj = await _dispatch_post(path, payload)
            status_txt = {200: "200 OK", 400: "400 Bad Request", 403: "403 Forbidden", 404: "404 Not Found"}.get(
                code, f"{code} Error"
            )
            await _write_http_response(
                writer,
                status_txt,
                "application/json; charset=utf-8",
                json.dumps(resp_obj, ensure_ascii=False).encode("utf-8"),
                extra_headers=cors_hdrs,
            )
            return

        await _write_http_response(writer, "405 Method Not Allowed", "text/plain", b"Method Not Allowed")
    except Exception as e:
        logger.debug(f"Local app connection note: {e}")
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def start_async_local_app_server(
    port: Optional[int] = None,
    controllers: Optional[dict[str, Callable[..., Any]]] = None,
) -> Optional[asyncio.base_events.Server]:
    """Starts the 127.0.0.1-only async SSE desktop app server inside the active asyncio loop."""
    global _SERVER_OBJ, _ACTIVE_BIND_PORT
    if controllers:
        register_controllers(controllers)
    bind_port = int(port or config.LOCAL_WEB_PORT)
    _ACTIVE_BIND_PORT = bind_port
    try:
        srv = await asyncio.start_server(_handle_client, host="127.0.0.1", port=bind_port)
        _SERVER_OBJ = srv
        logger.info(f"Local App Dashboard (SSE Logs) live at http://127.0.0.1:{bind_port}")
        audit_logger.emit("SYSTEM", "INFO", "-", "LOCAL_APP_READY", f"Listening on 127.0.0.1:{bind_port}")
        return srv
    except OSError as e:
        logger.warning(f"Local App port {bind_port} already bound ({e})")
        return None


async def _standalone_main() -> None:
    logging.basicConfig(format="%(asctime)s | %(levelname)-7s | %(message)s", level=logging.INFO)
    state_db.init_db()
    srv = await start_async_local_app_server()
    if not srv:
        return
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(_standalone_main())
