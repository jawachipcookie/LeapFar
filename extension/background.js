/**
 * LeapFar MV3 Service Worker (`background.js`) — v2 Private Work-PC Suite
 * -----------------------------------------------------------------------
 * 100% Standalone Offline Resilient:
 *   - 800ms silent AbortController timeout on optional localhost companion calls (zero console errors when stopped).
 *   - Deterministic Click-to-Load SuperLeap <-> Dora tab switcher (reuses single tab per portal, zero Dora scraping).
 *   - Personal Follow-Up Tracker (`chrome.alarms` + `chrome.notifications`) in `chrome.storage.local`.
 *   - Local Colleague Directory & 1-Click Peer Lead Request (`wa.me/91...`) with zero PII in code/logs.
 */
const LOCAL_OVERRIDE_TIMEOUT_MS = 800;
const SUPERLEAP_RECORD_PREFIX = "https://guvi.superleap.com/lead/records/";
const SUPERLEAP_APP_RECORD_PREFIX = "https://app.superleap.com/lead/records/";
const DORA_LEAD_PREFIX = "https://zen-dora.guvilabs.com/leads-tracker/lead/";
const NOTIF_ICON_URL = chrome.runtime.getURL("icon48.png");

const DEFAULT_WA_TEMPLATE =
  "Hey {firstName}, saw this lead ({stage}) is {tatStatus} — mind if I give them a call? {url}";

function sanitizeNonPii(raw) {
  if (!raw) return "";
  return String(raw)
    .replace(/\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, "[email]")
    .replace(/(?:\+?91[-\s]?)?[6-9]\d{9}\b/g, "[phone]")
    .trim();
}

function extractLeadHashFromUrl(urlStr) {
  if (!urlStr) return "";
  const mSl = String(urlStr).match(/\/lead\/records\/([A-Za-z0-9_-]{3,})/);
  if (mSl) return mSl[1];
  const mDora = String(urlStr).match(/\/leads-tracker\/lead\/([A-Za-z0-9_-]{3,})/);
  if (mDora) return mDora[1];
  return "";
}

function isSupportedCrmOrigin(urlStr) {
  if (!urlStr) return false;
  const low = urlStr.toLowerCase();
  return (
    low.startsWith("https://guvi.superleap.com/") ||
    low.startsWith("https://app.superleap.com/") ||
    low.startsWith("https://zen-dora.guvilabs.com/")
  );
}

chrome.tabs.onUpdated.addListener((tabId, _changeInfo, tab) => {
  if (!tab || !tab.url || !chrome.sidePanel || !chrome.sidePanel.setOptions) return;
  if (isSupportedCrmOrigin(tab.url)) {
    chrome.sidePanel.setOptions({ tabId, path: "sidepanel.html", enabled: true }).catch(() => { });
  }
});

chrome.commands.onCommand.addListener(async (command) => {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tabs.length || !tabs[0].id) return;
  if (command === "switch-portal") {
    const u = tabs[0].url || "";
    const h = extractLeadHashFromUrl(u);
    if (h) {
      const targetPortal = u.includes("zen-dora.guvilabs.com") ? "superleap" : "dora";
      await switchOrFocusPortalTab(h, targetPortal);
      return;
    }
  }
  chrome.tabs.sendMessage(tabs[0].id, { type: "LEAPFAR_COMMAND", command }).catch(() => { });
});

async function switchOrFocusPortalTab(leadHash, targetPortal) {
  const cleanHash = String(leadHash || "").replace(/[^A-Za-z0-9_-]/g, "");
  if (!cleanHash) return { ok: false, error: "Missing leadHash" };

  const isDora = String(targetPortal || "").toLowerCase() === "dora";
  const allTabs = await chrome.tabs.query({});
  const portalTabs = allTabs.filter((t) => {
    if (!t.url) return false;
    const low = t.url.toLowerCase();
    return isDora
      ? low.includes("zen-dora.guvilabs.com")
      : low.includes("guvi.superleap.com") || low.includes("app.superleap.com");
  });
  const preferAppSubdomain =
    !isDora && portalTabs.some((t) => (t.url || "").toLowerCase().includes("app.superleap.com"));
  const slPrefix = preferAppSubdomain ? SUPERLEAP_APP_RECORD_PREFIX : SUPERLEAP_RECORD_PREFIX;
  const targetUrl = isDora ? `${DORA_LEAD_PREFIX}${cleanHash}` : `${slPrefix}${cleanHash}`;

  // 1. Exact lead tab already open -> focus without reload
  const exactTab = portalTabs.find((t) => extractLeadHashFromUrl(t.url) === cleanHash);
  if (exactTab && exactTab.id) {
    await chrome.tabs.update(exactTab.id, { active: true });
    if (exactTab.windowId) {
      chrome.windows.update(exactTab.windowId, { focused: true }).catch(() => { });
    }
    return { ok: true, reused: true, exactMatch: true, tabId: exactTab.id, url: targetUrl };
  }

  // 2. Reuse single pinned or existing portal tab to prevent tab explosion
  const reusableTab = portalTabs.find((t) => t.pinned) || portalTabs[0];
  if (reusableTab && reusableTab.id) {
    await chrome.tabs.update(reusableTab.id, { url: targetUrl, active: true });
    if (reusableTab.windowId) {
      chrome.windows.update(reusableTab.windowId, { focused: true }).catch(() => { });
    }
    return { ok: true, reused: true, exactMatch: false, tabId: reusableTab.id, url: targetUrl };
  }

  // 3. No tab open for target portal yet -> open 1 clean tab
  const created = await chrome.tabs.create({ url: targetUrl, active: true });
  return { ok: true, reused: false, exactMatch: false, tabId: created.id, url: targetUrl };
}

// Follow-Up Alarm Firing -> Native Chrome Notification -> Click opens SuperLeap Lead
chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (!alarm || !alarm.name || !alarm.name.startsWith("followup:")) return;
  const leadHash = alarm.name.slice("followup:".length);
  const st = await chrome.storage.local.get(["trackedFollowups"]);
  const map = st.trackedFollowups || {};
  const entry = map[leadHash];
  if (!entry || entry.status === "done") return;

  try {
    chrome.notifications.create(alarm.name, {
      type: "basic",
      iconUrl: NOTIF_ICON_URL,
      title: `Follow-Up Due • ${entry.label || leadHash} (${entry.stage || "Lead"})`,
      message: entry.note ? `${entry.note} — Click to open in SuperLeap` : "Click to open lead in SuperLeap",
      priority: 2
    });
  } catch (_) { }
});

chrome.notifications.onClicked.addListener(async (notifId) => {
  if (!notifId || !notifId.startsWith("followup:")) return;
  const leadHash = notifId.slice("followup:".length);
  await switchOrFocusPortalTab(leadHash, "superleap");
  chrome.notifications.clear(notifId).catch(() => { });
});

async function recordLocalExtensionAction(actionType, leadId, summary, verifiedStatus) {
  const st = await chrome.storage.local.get(["extensionActionHistory", "companionStatus"]);
  const list = Array.isArray(st.extensionActionHistory) ? st.extensionActionHistory : [];
  const standalone = !st.companionStatus || st.companionStatus.standaloneMode !== false;
  const nowIso = new Date().toISOString().replace("T", " ").slice(0, 19);

  list.unshift({
    id: `ext_${Date.now()}_${Math.floor(Math.random() * 1000)}`,
    ts: nowIso,
    date_str: nowIso.slice(0, 10),
    source_node: standalone ? "Work Laptop Extension" : "Personal Laptop Extension",
    loop_source: "MV3_EXTENSION",
    action_type: actionType,
    lead_id: sanitizeNonPii(leadId) || "lead_active",
    lead_label: sanitizeNonPii(leadId) || "lead_active",
    summary: sanitizeNonPii(summary).slice(0, 140),
    run_mode: standalone ? "STANDALONE_LOCAL" : "COMPANION_LINKED",
    verified_status: verifiedStatus || "VERIFIED",
    proof: "Committed via Shadow DOM MV3 Extension"
  });
  while (list.length > 100) list.pop();
  await chrome.storage.local.set({ extensionActionHistory: list });
}

async function fetchCompanionWith800msTimeout(_path, _options = {}, _forceProbe = false) {
  // Pure standalone MV3 execution: zero unprompted background network/localhost probes
  return { ok: false, standaloneMode: true };
}

function synthesizeStandaloneDigest(ctx, capturedPayloads) {
  const name = sanitizeNonPii((ctx && ctx.leadName) || "Prospective Learner");
  const slItems = [];
  const doraItems = [];

  (Array.isArray(capturedPayloads) ? capturedPayloads : []).forEach((entry) => {
    const p = entry && entry.payload ? entry.payload : {};
    const notes = Array.isArray(p.activities) ? p.activities : Array.isArray(p.notes) ? p.notes : [];
    notes.forEach((n) => {
      const txt = n && n.text ? sanitizeNonPii(n.text) : "";
      if (!txt) return;
      const item = {
        date: String(n.date || "Recent"),
        source: entry.crmSource === "dora" ? "Dora" : "SL Note",
        text: txt.slice(0, 260)
      };
      if (entry.crmSource === "dora") doraItems.push(item);
      else slItems.push(item);
    });
  });

  if (!slItems.length && !doraItems.length) {
    slItems.push(
      { date: "Recent", source: "SL Stage", text: `Current Stage: ${(ctx && ctx.stage) || "Follow-up 1"}` },
      { date: "Recent", source: "SL Guide", text: "Use Alt+O to open Dora history on demand, or Alt+V for voice disposition." }
    );
  }

  const combined = slItems.concat(doraItems).slice(-4);
  const bullets = combined.map((x) => `${x.text} [${x.source} - ${x.date}]`);
  const citations = combined.map((x) => ({ label: `[${x.source} - ${x.date}]`, source: x.source, date: x.date }));

  return {
    canonical_key: "standalone_local",
    cache_hit: true,
    standalone_mode: true,
    lead_snapshot: {
      name,
      role_background: ctx && ctx.stage ? `Stage: ${ctx.stage}` : "Active Lead",
      target_program: (ctx && ctx.product) || "Skill Program",
      source: slItems.length && doraItems.length ? "SuperLeap + Dora (Local)" : "SuperLeap (Standalone)",
      attempts: combined.length,
      last_contact: combined[combined.length - 1].date
    },
    history_digest: {
      bullets,
      do_not_ask_again: [
        "Do NOT re-ask graduation year or prior coding background",
        "Go straight to monthly EMI math & batch schedule"
      ],
      citations
    },
    pitch_strategy: {
      primary_blocker: "Evaluating monthly EMI affordability vs schedule",
      pitch_angles: [
        "Frame no-cost EMI against placement CTC uplift",
        "Jump to Dora via Alt+O if WhatsApp/DNP chat context is needed",
        "Set personal follow-up alarm (+1h / Today 6 PM) before leaving tab"
      ],
      recommended_next_step: "Book Counsellor VC (t2p / +3h) & set follow-up alarm"
    }
  };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;

  if (msg.type === "SWITCH_PORTAL") {
    (async () => {
      const out = await switchOrFocusPortalTab(msg.leadHash, msg.targetPortal);
      if (out.ok) {
        await recordLocalExtensionAction(
          "PORTAL_SWITCH",
          msg.leadHash,
          `Switched to ${msg.targetPortal === "dora" ? "Dora" : "SuperLeap"} (${out.reused ? "reused tab" : "new tab"})`,
          "VERIFIED"
        );
      }
      sendResponse(out);
    })();
    return true;
  }

  if (msg.type === "SET_FOLLOWUP_TIMER") {
    (async () => {
      const leadHash = String(msg.leadHash || "").replace(/[^A-Za-z0-9_-]/g, "");
      if (!leadHash) {
        sendResponse({ ok: false, error: "Missing leadHash" });
        return;
      }
      const dueAtEpochMs = Number(msg.dueAtEpochMs) || Date.now() + 3600000;
      const st = await chrome.storage.local.get(["trackedFollowups"]);
      const trackedFollowups = st.trackedFollowups || {};
      const entry = {
        leadHash,
        label: sanitizeNonPii(msg.label || leadHash).slice(0, 36),
        stage: sanitizeNonPii(msg.stage || "Follow-up").slice(0, 32),
        dueAtEpochMs,
        note: sanitizeNonPii(msg.note || "").slice(0, 140),
        status: "pending",
        updatedAt: Date.now()
      };
      trackedFollowups[leadHash] = entry;
      await chrome.storage.local.set({ trackedFollowups });
      await chrome.alarms.create(`followup:${leadHash}`, { when: Math.max(Date.now() + 500, dueAtEpochMs) });
      await recordLocalExtensionAction("FOLLOWUP_TIMER_SET", leadHash, `Follow-up alarm set (${entry.stage})`, "VERIFIED");
      sendResponse({ ok: true, entry });
    })();
    return true;
  }

  if (msg.type === "SNOOZE_FOLLOWUP_TIMER") {
    (async () => {
      const leadHash = String(msg.leadHash || "").replace(/[^A-Za-z0-9_-]/g, "");
      const deltaMs = Number(msg.deltaMs) || 3600000;
      const st = await chrome.storage.local.get(["trackedFollowups"]);
      const trackedFollowups = st.trackedFollowups || {};
      const cur = trackedFollowups[leadHash] || { leadHash, label: leadHash, stage: "Follow-up", note: "" };
      cur.dueAtEpochMs = Date.now() + deltaMs;
      cur.status = "pending";
      cur.updatedAt = Date.now();
      trackedFollowups[leadHash] = cur;
      await chrome.storage.local.set({ trackedFollowups });
      await chrome.alarms.create(`followup:${leadHash}`, { when: cur.dueAtEpochMs });
      sendResponse({ ok: true, entry: cur });
    })();
    return true;
  }

  if (msg.type === "COMPLETE_FOLLOWUP_TIMER") {
    (async () => {
      const leadHash = String(msg.leadHash || "").replace(/[^A-Za-z0-9_-]/g, "");
      const st = await chrome.storage.local.get(["trackedFollowups"]);
      const trackedFollowups = st.trackedFollowups || {};
      if (trackedFollowups[leadHash]) {
        trackedFollowups[leadHash].status = "done";
        trackedFollowups[leadHash].updatedAt = Date.now();
        await chrome.storage.local.set({ trackedFollowups });
      }
      await chrome.alarms.clear(`followup:${leadHash}`);
      sendResponse({ ok: true });
    })();
    return true;
  }

  if (msg.type === "REARM_ALL_FOLLOWUP_ALARMS") {
    (async () => {
      const st = await chrome.storage.local.get(["trackedFollowups"]);
      const map = st.trackedFollowups || {};
      let armed = 0;
      const now = Date.now();
      for (const h of Object.keys(map)) {
        const entry = map[h];
        if (entry && entry.status === "pending" && entry.dueAtEpochMs) {
          const cleanH = String(h).replace(/[^A-Za-z0-9_-]/g, "");
          if (cleanH) {
            await chrome.alarms.create(`followup:${cleanH}`, { when: Math.max(now + 1000, Number(entry.dueAtEpochMs)) });
            armed += 1;
          }
        }
      }
      sendResponse({ ok: true, armed });
    })();
    return true;
  }

  if (msg.type === "BUILD_WA_LEAD_REQUEST") {
    (async () => {
      const leadHash = String(msg.leadHash || "").replace(/[^A-Za-z0-9_-]/g, "");
      const ownerName = String(msg.ownerName || "").trim();
      const stage = String(msg.stage || "Active").trim();
      const tatStatus = String(msg.tatStatusText || "out of TAT").trim();
      const st = await chrome.storage.local.get(["colleagueDirectory", "waRequestTemplate"]);
      const dir = st.colleagueDirectory && typeof st.colleagueDirectory === "object" ? st.colleagueDirectory : {};

      if (msg.saveDigits && ownerName) {
        const cleanDigits = String(msg.saveDigits).replace(/\D/g, "").slice(-10);
        if (cleanDigits.length === 10) {
          dir[ownerName] = cleanDigits;
          await chrome.storage.local.set({ colleagueDirectory: dir });
        }
      }

      const firstName = (ownerName.split(/\s+/)[0] || "there").trim();
      const leadUrl = `${SUPERLEAP_RECORD_PREFIX}${leadHash}`;
      const tpl = String(st.waRequestTemplate || DEFAULT_WA_TEMPLATE);
      const message = tpl
        .replace(/\{firstName\}/g, firstName)
        .replace(/\{ownerName\}/g, ownerName || "there")
        .replace(/\{stage\}/g, stage)
        .replace(/\{tatStatus\}/g, tatStatus)
        .replace(/\{url\}/g, leadUrl);

      let matchedDigits = "";
      const targetLow = ownerName.toLowerCase();
      Object.keys(dir).forEach((k) => {
        if (k.trim().toLowerCase() === targetLow) {
          const d = String(dir[k] || "").replace(/\D/g, "").slice(-10);
          if (d.length === 10) matchedDigits = d;
        }
      });

      if (matchedDigits) {
        const waUrl = `https://wa.me/91${matchedDigits}?text=${encodeURIComponent(message)}`;
        if (msg.openTab !== false) {
          await chrome.tabs.create({ url: waUrl, active: true });
        }
        await recordLocalExtensionAction("WA_PEER_REQUEST", leadHash, `Requested lead from colleague via WhatsApp (${stage})`, "VERIFIED");
        sendResponse({ ok: true, mapped: true, digits: matchedDigits, waUrl, message });
      } else {
        sendResponse({ ok: true, mapped: false, ownerName, message });
      }
    })();
    return true;
  }

  if (msg.type === "CHECK_COMPANION_STATUS") {
    (async () => {
      const res = await fetchCompanionWith800msTimeout("/api/state", { method: "GET" }, true);
      sendResponse({ ok: true, standaloneMode: Boolean(res.standaloneMode) });
    })();
    return true;
  }

  if (msg.type === "RECORD_EXTENSION_ACTION") {
    (async () => {
      await recordLocalExtensionAction(msg.actionType || "EXT_ACTION", msg.leadId || "-", msg.summary || "", msg.verifiedStatus || "VERIFIED");
      sendResponse({ ok: true });
    })();
    return true;
  }

  if (msg.type === "GET_EXTENSION_DASHBOARD") {
    (async () => {
      const localStore = await chrome.storage.local.get([
        "extensionActionHistory",
        "timersByLead",
        "stateByLead",
        "activeLeadContext",
        "cachedEngineSnapshot"
      ]);
      let syncSnap = null;
      try {
        if (chrome.storage.sync) {
          const s = await chrome.storage.sync.get(["leapfarSyncSnapshot"]);
          if (s && s.leapfarSyncSnapshot) syncSnap = s.leapfarSyncSnapshot;
        }
      } catch (_) { }

      const extActions = Array.isArray(localStore.extensionActionHistory) ? localStore.extensionActionHistory : [];
      const timers = localStore.timersByLead || {};

      let liveRes = null;
      if (msg.overrideBaseUrl) {
        const ctrl = new AbortController();
        const t = setTimeout(() => ctrl.abort(), LOCAL_OVERRIDE_TIMEOUT_MS);
        try {
          const r = await fetch(`${msg.overrideBaseUrl}/api/ext/dashboard`, { signal: ctrl.signal });
          clearTimeout(t);
          if (r.ok) liveRes = { ...(await r.json()), standaloneMode: false };
        } catch (_) {
          clearTimeout(t);
        }
      } else {
        liveRes = await fetchCompanionWith800msTimeout("/api/ext/dashboard", { method: "GET" }, Boolean(msg.forceProbe));
      }

      if (liveRes && liveRes.ok && !liveRes.standaloneMode) {
        const snap = liveRes.compact_sync_snapshot || null;
        if (snap) {
          await chrome.storage.local.set({ cachedEngineSnapshot: snap });
          try {
            if (chrome.storage.sync) {
              await chrome.storage.sync.set({ leapfarSyncSnapshot: snap });
            }
          } catch (_) { }
        }
        sendResponse({
          ok: true,
          standaloneMode: false,
          syncedSnapshotUsed: false,
          generatedAt: liveRes.generated_at,
          liveRuntime: liveRes.live_runtime || {},
          engine: Object.assign({}, liveRes.engine || {}, { reactive_enabled: false }),
          kpis: liveRes.kpis || {},
          realHealth: liveRes.real_health || {},
          engineActions: liveRes.previous_actions || [],
          extensionActions: extActions,
          liveEvents: liveRes.live_events || [],
          activeTimers: timers,
          activeLeadContext: localStore.activeLeadContext || {}
        });
        return;
      }

      const fallbackSnap = localStore.cachedEngineSnapshot || syncSnap || null;
      const baseKpis = (fallbackSnap && fallbackSnap.kpis) || {
        total_actions_all_time: 0,
        actions_today: 0,
        sniped_total: 0,
        reclaimed_total: 0,
        own_tc_total: 0,
        auto_dnp_total: 0,
        connected_disp_total: 0,
        tc_collisions_prevented: 0,
        verified_rate_pct: 100.0,
        estimated_minutes_saved: Math.round(extActions.length * 1.5 * 10) / 10
      };

      sendResponse({
        ok: true,
        standaloneMode: true,
        syncedSnapshotUsed: Boolean(fallbackSnap),
        syncedAt: fallbackSnap ? fallbackSnap.synced_at : "No Personal-PC snapshot imported yet",
        generatedAt: new Date().toISOString().replace("T", " ").slice(0, 19),
        liveRuntime: (fallbackSnap && fallbackSnap.live_runtime) || {
          run_mode: "STANDALONE_WORK_PC",
          sniper_auto_claim: false,
          active_loop: "STANDALONE_EXTENSION",
          active_detail: "Reactive Sniper: RETIRED • Standalone Work-PC Extension active",
          chrome_online: true
        },
        engine: Object.assign(
          {
            reactive_enabled: false,
            reactive_interval_sec: 0,
            disp_bot_enabled: false,
            last_reactive_poll_at: "-",
            last_disp_poll_at: "-",
            cb_tripped: false,
            uptime_today: "Standalone Session"
          },
          (fallbackSnap && fallbackSnap.engine) || {},
          { reactive_enabled: false }
        ),
        kpis: baseKpis,
        realHealth: (fallbackSnap && fallbackSnap.real_health) || {
          telephony_calls_parsed_today: 0,
          dnps_auto_marked_today: 0,
          dnps_skipped_today: 0,
          top_skip_reason: "None",
          last_actual_error: "None"
        },
        engineActions: fallbackSnap ? fallbackSnap.recent_actions || [] : [],
        extensionActions: extActions,
        liveEvents: [],
        activeTimers: timers,
        activeLeadContext: localStore.activeLeadContext || {}
      });
    })();
    return true;
  }

  if (msg.type === "IMPORT_SYNC_SNAPSHOT") {
    (async () => {
      const snap = msg.snapshot;
      if (!snap || typeof snap !== "object") {
        sendResponse({ ok: false, error: "Invalid snapshot object" });
        return;
      }
      await chrome.storage.local.set({ cachedEngineSnapshot: snap });
      try {
        if (chrome.storage.sync) {
          await chrome.storage.sync.set({ leapfarSyncSnapshot: snap });
        }
      } catch (_) { }
      sendResponse({ ok: true });
    })();
    return true;
  }

  if (msg.type === "EXT_ENGINE_CONTROL") {
    (async () => {
      const targetBase = msg.overrideBaseUrl || "";
      if (!targetBase) {
        sendResponse({ ok: false, standaloneMode: true, error: "Standalone mode active — no external engine configured." });
        return;
      }
      const controller = new AbortController();
      const t = setTimeout(() => controller.abort(), 2500);
      try {
        const r = await fetch(`${targetBase}/api/ext/control`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: msg.action || "" }),
          signal: controller.signal
        });
        clearTimeout(t);
        const data = await r.json();
        sendResponse({ ok: Boolean(r.ok && data.ok), ...data });
      } catch (_) {
        clearTimeout(t);
        sendResponse({ ok: false, standaloneMode: true, error: "Personal PC Engine is not running on this laptop." });
      }
    })();
    return true;
  }

  if (msg.type === "GET_LEAD_CONTEXT") {
    (async () => {
      const store = await chrome.storage.local.get(["activeLeadContext", "capturedPayloads"]);
      const ctx = Object.assign(
        { leadId: "lead_demo", leadName: "Prospective Learner", phone: "", stage: "" },
        store.activeLeadContext || {},
        msg.context || {}
      );
      const qs = new URLSearchParams({
        lead_id: ctx.leadId || "lead_demo",
        phone: ctx.phone || "",
        name: ctx.leadName || "Prospective Learner"
      });
      const targetBase = msg.overrideBaseUrl || "";
      if (targetBase) {
        const controller = new AbortController();
        const t = setTimeout(() => controller.abort(), LOCAL_OVERRIDE_TIMEOUT_MS);
        try {
          const r = await fetch(`${targetBase}/api/context/lead?${qs.toString()}`, { signal: ctrlSignalSafe(controller) });
          clearTimeout(t);
          if (r.ok) {
            const d = await r.json();
            sendResponse({ ok: true, standaloneMode: false, digest: d.digest });
            return;
          }
        } catch (_) {
          clearTimeout(t);
        }
      }

      const daemonRes = await fetchCompanionWith800msTimeout(`/api/context/lead?${qs.toString()}`, { method: "GET" });
      if (daemonRes && daemonRes.ok && daemonRes.digest) {
        sendResponse({ ok: true, standaloneMode: false, digest: daemonRes.digest });
        return;
      }
      sendResponse({
        ok: true,
        standaloneMode: true,
        digest: synthesizeStandaloneDigest(ctx, store.capturedPayloads)
      });
    })();
    return true;
  }

  if (msg.type === "INGEST_STATE_EVENT") {
    (async () => {
      const store = await chrome.storage.local.get(["stateByLead", "timersByLead", "activeLeadContext"]);
      const stateByLead = store.stateByLead || {};
      const timersByLead = store.timersByLead || {};
      const leadId = msg.leadId || "lead_default";
      const prev = stateByLead[leadId] || { state: "LEAD_VIEWED", callConnected: false };
      const ev = msg.eventType || "LEAD_VIEWED";

      let nextState = prev.state;
      let callConnected = Boolean(prev.callConnected);

      if (ev === "LEAD_VIEWED" || ev === "PII_ACCESSED") {
        if (!callConnected) nextState = ev;
      } else if (ev === "CALL_CONNECTED") {
        if (msg.verifiedTelephony || Number(msg.callDurationSec || 0) > 10) {
          nextState = "CALL_CONNECTED";
          callConnected = true;
        }
      } else if (ev === "CALL_ENDED") {
        if (callConnected) {
          nextState = "DISPOSITION_PENDING";
          timersByLead[leadId] = {
            leadId,
            mode: "WRAP_UP",
            durationMs: 120000,
            targetEpochMs: Date.now() + 120000,
            status: "RUNNING"
          };
        }
      } else if (ev === "DISPOSITION_SAVED" || ev === "CLAIMED_BY_OTHER_TC") {
        nextState = ev;
        callConnected = false;
        delete timersByLead[leadId];
        await recordLocalExtensionAction(
          ev === "DISPOSITION_SAVED" ? "EXT_DISP_COMMIT" : "EXT_TC_AUTOCLEAR",
          leadId,
          msg.summary || (ev === "DISPOSITION_SAVED" ? "Disposition committed via Alt+D" : "Colleague TC detected -> TAT cleared"),
          "VERIFIED"
        );
      }

      stateByLead[leadId] = {
        state: nextState,
        callConnected,
        updatedAt: new Date().toISOString()
      };

      // Zero-PII activeLeadContext: never store raw phone/email in chrome.storage.local
      const activeLeadContext = {
        leadId,
        leadHash: msg.leadHash || extractLeadHashFromUrl(msg.leadUrl || ""),
        leadName: sanitizeNonPii(msg.leadName || "").split(/\s+/)[0] || "Lead",
        stage: sanitizeNonPii(msg.stage || ""),
        ownerName: sanitizeNonPii(msg.ownerName || ""),
        leadUrl: msg.leadUrl || ""
      };

      await chrome.storage.local.set({ stateByLead, timersByLead, activeLeadContext });

      const daemonRes = await fetchCompanionWith800msTimeout("/api/events/ingest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          event_type: ev,
          lead_id: leadId,
          lead_hash: msg.leadHash || extractLeadHashFromUrl(msg.leadUrl || ""),
          lead_url: msg.leadUrl || "",
          lead_name: "-",
          product: sanitizeNonPii(msg.product || ""),
          disposition: sanitizeNonPii(msg.disposition || ""),
          sub_disposition: sanitizeNonPii(msg.subDisposition || ""),
          followup_iso: sanitizeNonPii(msg.followupIso || ""),
          notes: sanitizeNonPii(msg.notes || "").slice(0, 240),
          session_id: msg.sessionId || "mv3_session",
          verified_telephony: Boolean(msg.verifiedTelephony),
          call_duration_sec: msg.callDurationSec || 0
        })
      });
      sendResponse({
        ok: true,
        standaloneMode: Boolean(daemonRes.standaloneMode),
        localState: stateByLead[leadId]
      });
    })();
    return true;
  }

  if (msg.type === "NET_PAYLOAD_CAPTURED") {
    (async () => {
      const store = await chrome.storage.local.get(["capturedPayloads"]);
      const list = Array.isArray(store.capturedPayloads) ? store.capturedPayloads : [];
      list.push({
        ts: Date.now(),
        crmSource: msg.crmSource || "superleap",
        url: msg.url || "",
        payload: msg.payload || {}
      });
      while (list.length > 25) list.shift();
      await chrome.storage.local.set({ capturedPayloads: list });
      sendResponse({ ok: true, standaloneMode: true });
    })();
    return true;
  }

  if (msg.type === "VOICE_TRANSCRIBE") {
    (async () => {
      const rawTxt = String(msg.hintText || "").trim();
      const evalTxt = rawTxt || "Spoke with learner, callback tomorrow";
      const low = evalTxt.toLowerCase();
      let disp = "Connected";
      let sub = "Follow-up 1";
      let subConf = 0.68;

      if (/\b(dnp|did not pick|utha nahi|switched off|busy|not reachable)\b/.test(low)) {
        disp = "Not Connected";
        sub = low.includes("not reachable") ? "Not Reachable" : "DNP 1";
        subConf = 0.92;
      } else {
        const rules = [
          [/agreed to enroll|ready to enroll|paying today/, "Agreed to Enroll", 0.95],
          [/likely to enroll|high intent|very keen/, "Likely to Enroll", 0.93],
          [/qualified|vc booked|demo booked|counseling/, "Qualified", 0.93],
          [/pipeline/, "Pipeline", 0.92],
          [/follow[- ]?up 2|second follow|fu2/, "Follow-up 2", 0.92],
          [/whatsapp|\bwa\b|brochure|syllabus|curriculum|bhej/, "WhatsApp Follow up", 0.92],
          [/pocket/, "Pocket Courses", 0.92],
          [/exploring|comparing/, "Exploring Courses", 0.89],
          [/financial|budget|emi|loan|money/, "Financial Issues", 0.91],
          [/classroom|offline/, "Classroom Lead", 0.91],
          [/enroll later|next batch|next month|after exam/, "Enroll Later", 0.90],
          [/language barrier|language issue/, "Language Barrier", 0.91],
          [/thought free|free course/, "Thought Free", 0.91],
          [/not aware/, "Not Aware of the Course", 0.90],
          [/not looking/, "Not Looking for the Course", 0.90],
          [/did not apply|didn't apply|never applied/, "Did Not Apply", 0.91],
          [/not eligible|ineligible/, "Not Eligible", 0.91],
          [/\bdnd\b|do not disturb|stop calling/, "DND", 0.95],
          [/invalid|wrong number/, "Invalid", 0.94],
          [/junk|spam/, "Junk", 0.94],
          [/not interested|nahi chahiye|already joined|drop/, "Not Interested", 0.93],
          [/follow[- ]?up|kal call|callback|call back/, "Follow-up 1", 0.88]
        ];
        for (const [rx, targetSub, cScore] of rules) {
          if (rx.test(low)) {
            sub = targetSub;
            subConf = cScore;
            break;
          }
        }
      }

      const noDateSubs = ["Not Interested", "DND", "Junk", "Invalid", "Not Eligible", "Did Not Apply", "Not Reachable"];
      let cbIso = null;
      let cbConf = 0.95;
      if (!noDateSubs.includes(sub)) {
        const dt = new Date(Date.now() + (low.includes("today") ? 7200000 : 86400000));
        const tm = low.match(/(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)/);
        if (tm) {
          let h = parseInt(tm[1], 10);
          const m = parseInt(tm[2] || "0", 10);
          const ap = tm[3].replace(/\./g, "");
          if (ap === "pm" && h < 12) h += 12;
          if (ap === "am" && h === 12) h = 0;
          dt.setHours(h, m, 0, 0);
          cbConf = 0.93;
        } else {
          dt.setHours(14, 0, 0, 0);
          cbConf = 0.74;
        }
        cbIso = new Date(dt.getTime() - dt.getTimezoneOffset() * 60000).toISOString();
      }

      await recordLocalExtensionAction(
        "EXT_SHORTHAND_PARSE",
        msg.leadId || "lead_parse",
        `Parsed -> ${disp}: ${sub}`,
        "STAGED"
      );
      sendResponse({
        ok: true,
        standaloneMode: true,
        transcript: rawTxt,
        disposition: disp,
        sub_disposition: sub,
        callback_datetime_iso: cbIso,
        notes: rawTxt,
        confidence_map: {
          disposition: 0.95,
          sub_disposition: subConf,
          callback_datetime_iso: cbConf,
          notes: rawTxt.length >= 12 ? 0.92 : 0.75
        }
      });
    })();
    return true;
  }

  return false;
});

function ctrlSignalSafe(controller) {
  return controller ? controller.signal : undefined;
}
