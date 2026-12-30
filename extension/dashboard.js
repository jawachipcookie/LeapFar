/**
 * LeapFar Extension Operations Dashboard Controller (`dashboard.js`)
 * Zero DOM XSS: Builds all nodes strictly via `document.createElement()` and `.textContent`.
 */
(function () {
  let latestPayload = null;
  let activeFilter = "ALL";
  const urlParams = new URLSearchParams(window.location.search);
  const overrideBaseUrl = urlParams.get("engine") || "";

  function el(tag, className, textVal) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textVal !== undefined && textVal !== null) node.textContent = String(textVal);
    return node;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function showToast(msg) {
    const t = document.getElementById("toast-box");
    t.textContent = msg;
    t.style.display = "block";
    setTimeout(() => {
      t.style.display = "none";
    }, 3500);
  }

  function formatDurationCompact(absMs) {
    const totalSec = Math.max(0, Math.floor(absMs / 1000));
    const days = Math.floor(totalSec / 86400);
    const hrs = Math.floor((totalSec % 86400) / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    if (days > 0) return `${days}d ${pad(hrs)}h ${pad(mins)}m ${pad(secs)}s`;
    return `${pad(hrs)}h ${pad(mins)}m ${pad(secs)}s`;
  }

  function matchesActionFilter(item, query) {
    const isExt = String(item.loop_source || "") === "MV3_EXTENSION";
    const actType = String(item.action_type || "").toUpperCase();
    if (activeFilter === "PC_ENGINE" && isExt) return false;
    if (activeFilter === "EXTENSION" && !isExt) return false;
    if (activeFilter === "SNIPE_TC" && !actType.includes("SNIPE") && !actType.includes("TC")) return false;
    if (activeFilter === "DISP" && !actType.includes("DISP") && !actType.includes("DNP") && !actType.includes("VOICE")) return false;

    if (query) {
      const hay = `${item.ts} ${item.source_node} ${item.action_type} ${item.lead_label} ${item.summary} ${item.verified_status}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    return true;
  }

  function renderActionsTable() {
    if (!latestPayload) return;
    const tbody = document.getElementById("actions-tbody");
    clearChildren(tbody);
    const query = document.getElementById("search-actions").value.trim().toLowerCase();

    const combined = []
      .concat(latestPayload.extensionActions || [])
      .concat(latestPayload.engineActions || [])
      .sort((a, b) => String(b.ts || "").localeCompare(String(a.ts || "")));

    const filtered = combined.filter((x) => matchesActionFilter(x, query));
    if (!filtered.length) {
      const tr = el("tr");
      const td = el("td", "", "No automation actions recorded for this filter yet.");
      td.colSpan = 6;
      td.style.color = "#94a3b8";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    const frag = document.createDocumentFragment();
    filtered.slice(0, 120).forEach((item) => {
      const tr = el("tr");
      tr.appendChild(el("td", "mono", item.ts || "-"));

      const tdNode = el("td");
      const isExt = String(item.loop_source || "") === "MV3_EXTENSION";
      tdNode.appendChild(el("span", "badge " + (isExt ? "b-ext" : "b-pc"), item.source_node || "Engine"));
      tr.appendChild(tdNode);

      tr.appendChild(el("td", "mono", item.action_type || "-"));
      tr.appendChild(el("td", "mono", item.lead_label || item.lead_id || "-"));

      const tdSum = el("td");
      tdSum.appendChild(el("div", "", item.summary || ""));
      if (item.proof) {
        const pr = el("div", "mono", item.proof);
        pr.style.color = "#94a3b8";
        pr.style.fontSize = "11px";
        tdSum.appendChild(pr);
      }
      tr.appendChild(tdSum);

      const tdSt = el("td");
      const v = String(item.verified_status || "VERIFIED").toUpperCase();
      const bCls = v === "VERIFIED" ? "b-ok" : v === "STAGED" ? "b-warn" : "b-err";
      tdSt.appendChild(el("span", "badge " + bCls, v));
      tr.appendChild(tdSt);

      frag.appendChild(tr);
    });
    tbody.appendChild(frag);
  }

  function renderTimersAndEvents() {
    if (!latestPayload) return;
    const timersMap = latestPayload.activeTimers || {};
    const keys = Object.keys(timersMap);
    const tBody = document.getElementById("timers-tbody");
    clearChildren(tBody);

    let inTat = 0;
    let breached = 0;

    if (!keys.length) {
      const tr = el("tr");
      const td = el("td", "", "No active lead TAT timers open right now. Open any SuperLeap lead record tab to auto-start.");
      td.colSpan = 4;
      td.style.color = "#94a3b8";
      tr.appendChild(td);
      tBody.appendChild(tr);
    } else {
      keys.forEach((k) => {
        const t = timersMap[k];
        const diff = (t.targetEpochMs || Date.now()) - Date.now();
        if (diff <= 0) breached += 1;
        else inTat += 1;

        const tr = el("tr");
        tr.appendChild(el("td", "mono", t.leadId || k));
        tr.appendChild(el("td", "mono", t.mode || "SLA"));
        tr.appendChild(
          el(
            "td",
            "mono",
            diff <= 0
              ? `OUT OF TAT (+${formatDurationCompact(Math.abs(diff))})`
              : `IN TAT (${formatDurationCompact(diff)} left)`
          )
        );
        const tdSt = el("td");
        tdSt.appendChild(el("span", "badge " + (diff <= 0 ? "b-err" : "b-ok"), diff <= 0 ? "BREACHED" : "IN TAT"));
        tr.appendChild(tdSt);
        tBody.appendChild(tr);
      });
    }

    document.getElementById("ext-timers-pill").textContent = `${keys.length} Active TAT Timer(s)`;
    document.getElementById("st-in-tat").textContent = String(inTat);
    document.getElementById("st-breached").textContent = String(breached);

    const eBody = document.getElementById("events-tbody");
    clearChildren(eBody);
    const evs = latestPayload.liveEvents || [];
    if (!evs.length) {
      const tr = el("tr");
      const td = el(
        "td",
        "",
        latestPayload.standaloneMode
          ? "Work-Laptop Standalone Mode active — live second-by-second stream runs on Personal PC (`127.0.0.1:8765`)."
          : "No recent engine telemetry events yet."
      );
      td.colSpan = 6;
      td.style.color = "#94a3b8";
      tr.appendChild(td);
      eBody.appendChild(tr);
      return;
    }
    evs.slice(0, 50).forEach((ev) => {
      const tr = el("tr");
      tr.appendChild(el("td", "mono", ev.ts || ""));
      tr.appendChild(el("td", "mono", ev.loop || "SYSTEM"));
      tr.appendChild(el("td", "mono", ev.level || "INFO"));
      tr.appendChild(el("td", "mono", ev.lead_id || "-"));
      tr.appendChild(el("td", "mono", ev.action || ""));
      tr.appendChild(el("td", "", ev.detail || ""));
      eBody.appendChild(tr);
    });
  }

  function applyDashboardPayload(data) {
    latestPayload = data;
    const connBadge = document.getElementById("conn-badge");
    if (data.standaloneMode) {
      connBadge.className = "mode-badge standalone";
      connBadge.textContent = data.syncedSnapshotUsed
        ? "Work Laptop Standalone • Personal-PC Ledger Synced"
        : "Work Laptop Standalone Mode (Zero Backend)";
    } else {
      connBadge.className = "mode-badge";
      connBadge.textContent = "Personal PC Heavy Engine Connected (Live)";
    }

    const rt = data.liveRuntime || {};
    const eng = data.engine || {};
    const kpis = data.kpis || {};
    const rh = data.realHealth || {};
    const extCount = (data.extensionActions || []).length;

    const rhCallsEl = document.getElementById("rh-calls");
    if (rhCallsEl) rhCallsEl.textContent = String(rh.telephony_calls_parsed_today ?? 0);
    const rhMarkedEl = document.getElementById("rh-marked");
    if (rhMarkedEl) rhMarkedEl.textContent = String(rh.dnps_auto_marked_today ?? 0);
    const rhSkippedEl = document.getElementById("rh-skipped");
    if (rhSkippedEl) rhSkippedEl.textContent = String(rh.dnps_skipped_today ?? 0);
    const rhReasonEl = document.getElementById("rh-skip-reason");
    if (rhReasonEl) rhReasonEl.textContent = `Top skip guard: ${rh.top_skip_reason || "None"}`;
    const rhErrEl = document.getElementById("rh-error");
    if (rhErrEl) {
      const errTxt = rh.last_actual_error || "None";
      rhErrEl.textContent = errTxt;
      rhErrEl.style.color = errTxt === "None" ? "#4ade80" : "#f87171";
    }

    document.getElementById("pc-loop-pill").textContent = rt.active_loop || "IDLE";
    document.getElementById("pc-doing-headline").textContent =
      rt.active_loop && rt.active_loop !== "IDLE"
        ? `Currently Executing: ${rt.active_loop}`
        : "dispBOT & Dora Watcher Standing By (Reactive Sniper: RETIRED)";
    document.getElementById("pc-doing-detail").textContent =
      rt.active_detail || "Reactive Sniper: RETIRED • Daytime Telephony/Auto-DNP & Dora Auto-Read active.";

    document.getElementById("st-reactive").textContent = "RETIRED";
    const dispOn = Boolean(eng.disp_bot_enabled || rt.disp_bot_enabled);
    const dispEl = document.getElementById("st-dispbot");
    dispEl.textContent = dispOn ? "ON" : "OFF";
    dispEl.style.color = dispOn ? "#4ade80" : "#fbbf24";
    document.getElementById("st-breaker").textContent = eng.cb_tripped ? "TRIPPED" : "OK";
    document.getElementById("st-runmode").textContent = rt.run_mode || "STAGE_AND_SCREENSHOT";
    document.getElementById("st-last-rx").textContent = (eng.last_disp_poll_at || "-").slice(11, 19) || "-";
    document.getElementById("st-uptime").textContent = eng.uptime_today || "-";

    const ctrlBtns = ["btn-ctrl-dispbot", "btn-ctrl-calls", "btn-ctrl-mode"];
    ctrlBtns.forEach((bid) => {
      const b = document.getElementById(bid);
      if (b) {
        b.disabled = Boolean(data.standaloneMode);
        b.style.opacity = data.standaloneMode ? "0.48" : "1";
      }
    });
    const dispBtn = document.getElementById("btn-ctrl-dispbot");
    if (dispBtn) {
      dispBtn.textContent = dispOn ? "📞 Pause DNP & DispBot" : "📞 Turn ON DNP & DispBot";
    }
    const ctrlNote = document.getElementById("pc-control-note");
    if (ctrlNote) {
      ctrlNote.textContent = data.standaloneMode
        ? "Work Laptop Standalone Mode — Heavy engine runs on Personal PC; Extension TAT HUD & Alt+D/Alt+N run locally here."
        : "Connected to Personal PC (`127.0.0.1:8765`) — 1-click live controls execute immediately.";
    }

    document.getElementById("st-ext-count").textContent = String(extCount);
    document.getElementById("st-sync-src").textContent = data.standaloneMode ? "Chrome Storage" : "Live 127.0.0.1";
    document.getElementById("st-sync-time").textContent = (data.generatedAt || "-").slice(11) || "-";

    const totalSavedMin = Math.round(((kpis.estimated_minutes_saved || 0) + extCount * 1.2) * 10) / 10;
    document.getElementById("kpi-time-saved").textContent =
      totalSavedMin >= 60 ? `${(totalSavedMin / 60).toFixed(1)}h` : `${totalSavedMin}m`;
    document.getElementById("kpi-sniped").textContent = String((kpis.sniped_total || 0) + (kpis.reclaimed_total || 0));
    document.getElementById("kpi-reclaimed-foot").textContent =
      `Includes ${kpis.reclaimed_total || 0} stolen lead(s) auto-reclaimed`;
    document.getElementById("kpi-own-tc").textContent = String(kpis.own_tc_total || 0);
    document.getElementById("kpi-disps").textContent = String(
      (kpis.connected_disp_total || 0) + (kpis.auto_dnp_total || 0) + extCount
    );
    document.getElementById("kpi-ver-rate").textContent = `${kpis.verified_rate_pct ?? 100}%`;
    document.getElementById("kpi-collisions").textContent = String(kpis.tc_collisions_prevented || 0);

    renderActionsTable();
    renderTimersAndEvents();
  }

  function refreshDashboard(forceProbe = false) {
    chrome.runtime.sendMessage(
      { type: "GET_EXTENSION_DASHBOARD", forceProbe, overrideBaseUrl },
      (res) => {
        if (res && res.ok) {
          applyDashboardPayload(res);
        }
      }
    );
  }

  function switchTab(which) {
    const map = { actions: "pane-actions", live: "pane-live", arch: "pane-arch" };
    const btns = { actions: "tab-actions", live: "tab-live", arch: "tab-arch" };
    Object.keys(map).forEach((k) => {
      document.getElementById(map[k]).classList.toggle("active", k === which);
      document.getElementById(btns[k]).classList.toggle("active", k === which);
    });
  }

  document.getElementById("tab-actions").addEventListener("click", () => switchTab("actions"));
  document.getElementById("tab-live").addEventListener("click", () => switchTab("live"));
  document.getElementById("tab-arch").addEventListener("click", () => switchTab("arch"));

  document.getElementById("filter-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-filter]");
    if (!btn) return;
    activeFilter = btn.getAttribute("data-filter") || "ALL";
    document.querySelectorAll("#filter-chips button").forEach((b) => b.classList.toggle("active", b === btn));
    renderActionsTable();
  });

  document.getElementById("search-actions").addEventListener("input", renderActionsTable);
  document.getElementById("btn-sync-now").addEventListener("click", () => refreshDashboard(true));

  function sendEngineControl(actionName) {
    chrome.runtime.sendMessage(
      { type: "EXT_ENGINE_CONTROL", action: actionName, overrideBaseUrl },
      (res) => {
        if (res && res.ok) {
          showToast(res.message || `Executed: ${actionName}`);
          setTimeout(() => refreshDashboard(true), 350);
        } else {
          showToast((res && res.error) || "Control available on Personal PC only.");
        }
      }
    );
  }

  const bindCtrl = (id, act) => {
    const node = document.getElementById(id);
    if (node) node.addEventListener("click", () => sendEngineControl(act));
  };
  bindCtrl("btn-ctrl-dispbot", "toggle_dispbot");
  bindCtrl("btn-ctrl-calls", "checkcalls");
  bindCtrl("btn-ctrl-mode", "cycle_mode");

  // Export sanitized Personal-PC snapshot JSON (to email/transfer to Work Laptop if using separate Chrome accounts)
  document.getElementById("btn-export-snap").addEventListener("click", () => {
    if (!latestPayload) return;
    const snap = {
      synced_at: latestPayload.generatedAt || new Date().toISOString(),
      live_runtime: latestPayload.liveRuntime || {},
      engine: latestPayload.engine || {},
      kpis: latestPayload.kpis || {},
      recent_actions: (latestPayload.engineActions || []).slice(0, 40)
    };
    const blob = new Blob([JSON.stringify(snap, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "leapfar_sync_snapshot.json";
    a.click();
    URL.revokeObjectURL(url);
    showToast("Exported zero-PII Personal-PC snapshot (.json) ready for Work Laptop.");
  });

  const fileInput = document.getElementById("file-import");
  document.getElementById("btn-import-snap").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(String(reader.result || "{}"));
        chrome.runtime.sendMessage({ type: "IMPORT_SYNC_SNAPSHOT", snapshot: parsed }, (res) => {
          if (res && res.ok) {
            showToast("Imported Personal-PC action history into this laptop!");
            refreshDashboard(false);
          }
        });
      } catch (_) {
        showToast("Invalid snapshot JSON file.");
      }
    };
    reader.readAsText(file);
  });

  refreshDashboard(true);
  setInterval(() => refreshDashboard(false), 2500);
})();
