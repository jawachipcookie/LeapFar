/**
 * LeapFar Shadow DOM Content Script (`content.js`) — Standalone Work-PC Ready
 * ---------------------------------------------------------------------------
 * Zero DOM XSS: Uses `document.createElement()` + `.textContent` exclusively (no raw HTML injection).
 * Works 100% standalone via `chrome.storage.local` when `http://127.0.0.1:8765` is absent:
 *   1. SL-Green (`#16a34a`) Live TAT Countdown HUD (`Alt+T`):
 *      - Auto-initializes from DOM / intercepted API timestamps + popup `tatSettings`.
 *      - Displays `IN TAT • Time left to go out of TAT: ...` -> Amber -> Pulsing Red
 *        `OUT OF TIME (OUT OF TAT) • Time since out of TAT: +...`.
 *      - Auto-clears when a disposition save OR colleague `TC` comment is detected in the DOM!
 *   2. Zero-Mouse Keyboard Disposition Bar (`Alt+D`) + Scratchpad (`Alt+N`) + Voice Fill (`Alt+V`).
 *   3. Passive-Action Immunity (`LEAD_VIEWED` & `PII_ACCESSED` never trigger wrap-up timers/alerts).
 */
(function () {
  if (window.__LEAPFAR_CONTENT_MOUNTED) return;
  window.__LEAPFAR_CONTENT_MOUNTED = true;

  const DISPOSITION_OPTIONS = [
    { primary: "Connected", sub: "Qualified", code: "qual" },
    { primary: "Connected", sub: "WhatsApp Follow up", code: "wa" },
    { primary: "Connected", sub: "Follow-up 1", code: "fu1" },
    { primary: "Connected", sub: "Follow-up 2", code: "fu2" },
    { primary: "Connected", sub: "Agreed to Enroll", code: "agree" },
    { primary: "Connected", sub: "Likely to Enroll", code: "likely" },
    { primary: "Connected", sub: "Pipeline", code: "pipe" },
    { primary: "Connected", sub: "Exploring Courses", code: "explore" },
    { primary: "Connected", sub: "Pocket Courses", code: "pocket" },
    { primary: "Connected", sub: "Financial Issues", code: "fin" },
    { primary: "Connected", sub: "Classroom Lead", code: "class" },
    { primary: "Connected", sub: "Enroll Later", code: "later" },
    { primary: "Connected", sub: "Not Interested", code: "ni" },
    { primary: "Connected", sub: "Language Barrier", code: "lang" },
    { primary: "Connected", sub: "Thought Free", code: "free" },
    { primary: "Connected", sub: "Not Aware of the Course", code: "unaware" },
    { primary: "Connected", sub: "Not Looking for the Course", code: "notlook" },
    { primary: "Connected", sub: "Did Not Apply", code: "dna" },
    { primary: "Connected", sub: "Dormant", code: "dormant" },
    { primary: "Connected", sub: "Not Eligible", code: "inelig" },
    { primary: "Connected", sub: "Junk", code: "junk" },
    { primary: "Connected", sub: "Invalid", code: "inv" },
    { primary: "Connected", sub: "DND", code: "dnd" },
    { primary: "Not Connected", sub: "DNP 1", code: "dnp1" },
    { primary: "Not Connected", sub: "DNP 2", code: "dnp2" },
    { primary: "Not Connected", sub: "DNP 3", code: "dnp3" },
    { primary: "Not Connected", sub: "DNP 4", code: "dnp4" },
    { primary: "Not Connected", sub: "DNP 5", code: "dnp5" },
    { primary: "Not Connected", sub: "Not Reachable", code: "nr" }
  ];

  let selectors = {
    leadName: "[data-testid='lead-name'], h1, header h2",
    leadPhone: "[data-testid='lead-phone'], a[href^='tel:']",
    leadStage: "[data-testid='lead-stage'], [data-stage-badge]",
    leadOwner: "[data-testid='lead-owner'], #owner-display, [data-testid='owner-select']",
    leadSource: "[data-testid='lead-source']",
    leadProduct: "[data-testid='lead-product']",
    lastActivityAgeHours: "[data-testid='last-activity-hours']",
    lastActivityTimestamp: "[data-testid='last-activity-ts'], time[datetime]",
    piiRevealTriggers: "[data-testid*='pii' i], [data-testid*='reveal' i], [aria-label*='Copy' i], a[href^='tel:']",
    primaryDispositionInput: "#disp-input, [data-testid='primary-disp-input'], input[name='disposition']",
    subDispositionInput: "#sub-disp-input, [data-testid='sub-disp-input'], input[name='sub_disposition']",
    followUpInput: "#followup-input, [data-testid='followup-input'], input[name='followup_iso']",
    notesTextarea: "#notes-textarea, [data-testid='disposition-notes'], textarea[placeholder*='note' i], textarea",
    dispositionSavedBanner: "[data-testid='disposition-saved-toast'], #disposition-saved-banner"
  };

  try {
    fetch(chrome.runtime.getURL("selectors.json"))
      .then((r) => r.json())
      .then((s) => {
        if (s && typeof s === "object") selectors = Object.assign(selectors, s);
      })
      .catch(() => { });
  } catch (_) { }

  function el(tag, className, textValue) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textValue !== undefined && textValue !== null) node.textContent = String(textValue);
    return node;
  }

  function extractRawLeadHash() {
    const m = window.location.pathname.match(/\/leads?\/(?:records\/)?([A-Za-z0-9_-]{3,})/i);
    if (m) return m[1];
    const q = new URLSearchParams(window.location.search).get("lead_id");
    if (q) return q.replace(/[^A-Za-z0-9_-]/g, "");
    return "";
  }

  function extractLeadId() {
    const h = extractRawLeadHash();
    return h ? `lead_${h.toLowerCase()}` : "lead_active_tab";
  }

  function parseDomAgeHoursFallback() {
    const ageNode = document.querySelector(selectors.lastActivityAgeHours);
    if (ageNode && ageNode.textContent) {
      const v = parseFloat(ageNode.textContent);
      if (Number.isFinite(v)) return v;
    }
    const tsNode = document.querySelector(selectors.lastActivityTimestamp);
    if (tsNode) {
      const rawTs = tsNode.getAttribute("datetime") || tsNode.getAttribute("data-ts") || tsNode.textContent || "";
      const ep = Date.parse(rawTs.trim());
      if (Number.isFinite(ep)) return Math.max(0, (Date.now() - ep) / 3600000);
    }
    const bodyTxt = (document.body ? document.body.innerText : "").slice(0, 4500);
    if (/\bjust\s+now\b/i.test(bodyTxt)) return 0.02;
    const minMatch = bodyTxt.match(/(\d+(?:\.\d+)?)\s*(?:mins?|minutes?)\s*ago/i);
    if (minMatch) return parseFloat(minMatch[1]) / 60.0;
    const hrMatch = bodyTxt.match(/(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\s*ago/i);
    if (hrMatch) return parseFloat(hrMatch[1]);
    const dayMatch = bodyTxt.match(/(\d+(?:\.\d+)?)\s*days?\s*ago/i);
    if (dayMatch) return parseFloat(dayMatch[1]) * 24.0;
    if (/\byesterday\b/i.test(bodyTxt)) return 26.0;
    const explicitDt = bodyTxt.match(/\b(\d{1,2}\s+[A-Za-z]{3}\s+20\d{2}(?:,\s*\d{1,2}:\d{2}\s*(?:AM|PM))?)/i);
    if (explicitDt) {
      const ep2 = Date.parse(explicitDt[1]);
      if (Number.isFinite(ep2)) return Math.max(0, (Date.now() - ep2) / 3600000);
    }
    return null;
  }

  function parseDomOwnerFallback() {
    const ownNode = document.querySelector(selectors.leadOwner);
    if (ownNode && (ownNode.textContent || "").trim()) {
      return (ownNode.textContent || "").trim();
    }
    const lbls = Array.from(document.querySelectorAll("label, div, span"));
    for (const n of lbls) {
      const t = (n.textContent || "").trim();
      if (/^(?:Lead\s+)?Owner$/i.test(t) && n.nextElementSibling) {
        const cand = (n.nextElementSibling.textContent || "").trim().split("\n")[0].trim();
        if (cand && cand.length < 48) return cand;
      }
    }
    return "";
  }

  function parseDomStageFallback() {
    const stageNode = document.querySelector(selectors.leadStage);
    if (stageNode && (stageNode.textContent || "").trim()) {
      return (stageNode.textContent || "").trim();
    }
    const bodyTxt = (document.body ? document.body.innerText : "").slice(0, 3500);
    const known = [
      "Converted", "Agreed to Enroll", "Likely to Enroll", "Qualified",
      "WhatsApp Follow up", "Follow-up 1", "Follow-up 2", "Pipeline",
      "Exploring Courses", "Pocket Courses", "Financial Issues",
      "DNP 1", "DNP 2", "DNP 3", "DNP 4", "DNP 5", "Not Interested", "New"
    ];
    for (const st of known) {
      const rx = new RegExp(`\\b${st.replace(/[-/\\^$*+?.()|[\]{}]/g, "\\$&")}\\b`, "i");
      if (rx.test(bodyTxt)) return st;
    }
    return "New";
  }

  function extractLeadMeta() {
    const nameNode = document.querySelector(selectors.leadName);
    const phoneNode = document.querySelector(selectors.leadPhone);
    const srcNode = document.querySelector(selectors.leadSource);
    const prodNode = document.querySelector(selectors.leadProduct);
    const rawName = nameNode ? (nameNode.textContent || "").trim() : "Lead";
    const firstLabel = (rawName.split(/\s+/)[0] || "Lead").replace(/[^A-Za-z0-9._-]/g, "").slice(0, 24) || "Lead";
    return {
      leadHash: extractRawLeadHash(),
      leadId: extractLeadId(),
      leadName: rawName,
      shortLabel: firstLabel,
      phone: phoneNode ? (phoneNode.textContent || "").trim() : "",
      stage: parseDomStageFallback(),
      ownerName: parseDomOwnerFallback(),
      leadSource: srcNode ? (srcNode.textContent || "").trim() : "",
      product: prodNode ? (prodNode.textContent || "").trim() : "",
      ageHours: parseDomAgeHoursFallback(),
      leadUrl: window.location.href.split("#")[0].split("?")[0]
    };
  }

  function computeTatWindowMs(stageText, tatSettings) {
    const s = String(stageText || "").trim().toLowerCase();
    if (s === "converted") return null;
    const cfg = tatSettings || {};
    const pref = cfg.defaultTatMode ? String(cfg.defaultTatMode) : "AUTO";
    if (pref !== "AUTO") {
      const customHrs = parseFloat(pref);
      if (Number.isFinite(customHrs) && customHrs > 0) return customHrs * 3600 * 1000;
    }
    const fu1Hrs = Number(cfg.followUp1Hours) > 0 ? Number(cfg.followUp1Hours) : 168;
    const otherHrs = Number(cfg.otherStageHours) > 0 ? Number(cfg.otherStageHours) : 24;
    if (/^follow[-\s]*up\s*1$/i.test(s)) {
      return fu1Hrs * 3600 * 1000;
    }
    return otherHrs * 3600 * 1000;
  }

  function formatDurationCompact(absMs) {
    const totalSec = Math.max(0, Math.floor(absMs / 1000));
    const days = Math.floor(totalSec / 86400);
    const hrs = Math.floor((totalSec % 86400) / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    if (days > 0) return `${days}d ${pad(hrs)}h ${pad(mins)}m`;
    return `${pad(hrs)}h ${pad(mins)}m ${pad(secs)}s`;
  }

  function parseQuickCallbackShorthand(expr) {
    const s = String(expr || "").trim().toLowerCase();
    if (!s) return "";
    const now = new Date();
    const rel = s.match(/^\+(\d{1,3})\s*(m|min|h|hr|d|day)$/);
    if (rel) {
      const v = parseInt(rel[1], 10);
      const u = rel[2];
      const ms = u.startsWith("m") ? v * 60000 : u.startsWith("h") ? v * 3600000 : v * 86400000;
      return new Date(now.getTime() + ms).toISOString().slice(0, 16);
    }
    const tMatch = s.match(/^t\s*(\d{1,2})(?::(\d{2}))?\s*(a|am|p|pm)$/);
    if (tMatch) {
      let hr = parseInt(tMatch[1], 10);
      const mn = parseInt(tMatch[2] || "0", 10);
      const ap = tMatch[3];
      if (ap.startsWith("p") && hr < 12) hr += 12;
      if (ap.startsWith("a") && hr === 12) hr = 0;
      const dt = new Date(now.getTime() + 86400000);
      dt.setHours(hr, mn, 0, 0);
      return new Date(dt.getTime() - dt.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    return expr;
  }

  function setNativeFormValue(element, value) {
    if (!element) return false;
    const proto =
      element.tagName === "TEXTAREA"
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
    const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor && typeof descriptor.set === "function") {
      descriptor.set.call(element, value);
    } else {
      element.value = value;
    }
    element.dispatchEvent(new Event("input", { bubbles: true }));
    element.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  // Forward read-only Main-World network captures AND auto-sync API TAT timestamps
  window.addEventListener("message", async (event) => {
    if (event.source !== window || !event.data || !event.data.__leapfar_net) return;
    const p = event.data.payload || {};
    try {
      chrome.runtime.sendMessage({
        type: "NET_PAYLOAD_CAPTURED",
        crmSource: event.data.crmSource,
        url: event.data.url,
        payload: p
      });
      const tsCandidate = p.last_activity_at || p.updated_at || p.reactivated_at || "";
      if (tsCandidate) {
        const parsedEpoch = Date.parse(tsCandidate);
        if (Number.isFinite(parsedEpoch)) {
          const st = await chrome.storage.local.get(["tatSettings", "timersByLead"]);
          const windowMs = computeTatWindowMs(p.stage || extractLeadMeta().stage, st.tatSettings);
          const meta = extractLeadMeta();
          const timersByLead = st.timersByLead || {};
          timersByLead[meta.leadId] = {
            leadId: meta.leadId,
            mode: "SLA",
            durationMs: windowMs,
            targetEpochMs: parsedEpoch + windowMs,
            status: "RUNNING"
          };
          activeTimerState = timersByLead[meta.leadId];
          await chrome.storage.local.set({ timersByLead });
          renderTimerTick();
        }
      }
    } catch (_) { }
  });

  // Mount isolated Shadow DOM root (`pointer-events: none` on outer host so native CRM clicks always pass through!)
  const host = document.createElement("div");
  host.id = "leapfar-qol-host";
  host.style.cssText = "position:fixed;inset:0;width:0;height:0;overflow:visible;pointer-events:none;z-index:2147483640;";
  document.documentElement.appendChild(host);
  const shadow = host.attachShadow({ mode: "open" });

  const styleNode = document.createElement("style");
  styleNode.textContent = `
    :host { all: initial; pointer-events: none; font-family: "Inter", "Segoe UI", system-ui, sans-serif; }
    @keyframes slPulseRed {
      0%, 100% { box-shadow: 0 0 0 0 rgba(220, 38, 38, 0.65); }
      50% { box-shadow: 0 0 0 8px rgba(220, 38, 38, 0); }
    }
    .tat-hud {
      position: fixed; top: 14px; right: 18px; z-index: 2147483640; pointer-events: auto;
      display: flex; align-items: center; gap: 8px;
      padding: 7px 12px; border-radius: 999px; cursor: grab; user-select: none;
      color: #ffffff; font-size: 12px; font-weight: 700; letter-spacing: 0.01em;
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.26); transition: background 0.2s ease, padding 0.15s ease;
    }
    .tat-hud.collapsed { padding: 6px 10px; gap: 6px; opacity: 0.94; }
    .tat-hud.collapsed .hud-extra { display: none !important; }
    .tat-green { background: linear-gradient(135deg, #16a34a 0%, #15803d 100%); border: 1px solid #4ade80; }
    .tat-amber { background: linear-gradient(135deg, #d97706 0%, #b45309 100%); border: 1px solid #fcd34d; }
    .tat-red {
      background: linear-gradient(135deg, #dc2626 0%, #991b1b 100%);
      border: 1px solid #fca5a5; animation: slPulseRed 1.5s infinite;
    }
    .tat-cleared { background: #1e293b; border: 1px solid #4ade80; color: #86efac; }
    .tat-dot { width: 8px; height: 8px; border-radius: 50%; background: #bbf7d0; flex-shrink: 0; }
    .tat-red .tat-dot { background: #fecaca; }
    .tat-btn {
      background: rgba(255,255,255,0.18); color: #fff; border: 1px solid rgba(255,255,255,0.35);
      border-radius: 999px; padding: 2px 8px; font-size: 11px; font-weight: 700; cursor: pointer;
    }
    .tat-presets {
      position: fixed; top: 56px; right: 18px; z-index: 2147483641; pointer-events: auto;
      background: #0f172a; color: #f8fafc; border: 1px solid #22c55e; border-radius: 10px;
      padding: 10px; display: none; gap: 6px; flex-wrap: wrap; width: 300px;
      box-shadow: 0 12px 28px rgba(0,0,0,0.45);
    }
    .tat-presets.open { display: flex; }
    .preset-chip {
      background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px;
      padding: 5px 9px; font-size: 11.5px; font-weight: 600; cursor: pointer;
    }
    .preset-chip:hover { border-color: #22c55e; color: #4ade80; }
    .quick-assist-row { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
    .staged-highlight {
      border: 2px solid #38bdf8 !important;
      background: rgba(56, 189, 248, 0.09) !important;
    }
    .lf-toast {
      position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%); z-index: 2147483646;
      pointer-events: auto; background: #0f172a; color: #fcd34d; border: 1px solid #f59e0b;
      border-radius: 999px; padding: 6px 14px; font-size: 11.5px; font-weight: 700;
      box-shadow: 0 8px 24px rgba(0,0,0,0.45); display: none;
    }
    .lf-toast.show { display: block; }

    .cmd-backdrop {
      position: fixed; inset: 0; z-index: 2147483645; pointer-events: auto; background: rgba(2, 6, 23, 0.58);
      display: none; align-items: flex-start; justify-content: center; padding-top: 8vh;
    }
    .cmd-backdrop.open { display: flex; }
    .cmd-modal {
      width: min(560px, 94vw); background: #0f172a; color: #f8fafc;
      border: 1px solid #22c55e; border-radius: 12px; padding: 16px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.6);
    }
    .cmd-hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
    .cmd-title { font-size: 14px; font-weight: 700; color: #4ade80; }
    .cmd-kbd { font-size: 11px; color: #94a3b8; font-family: Consolas, monospace; }
    .field-lbl { display: flex; justify-content: space-between; font-size: 11px; color: #cbd5e1; margin: 8px 0 4px; font-weight: 600; }
    .cmd-input, .cmd-textarea {
      width: 100%; box-sizing: border-box; background: #020617; color: #f8fafc;
      border: 1px solid #334155; border-radius: 7px; padding: 8px 10px; font-size: 12.5px; outline: none;
    }
    .cmd-input:focus, .cmd-textarea:focus { border-color: #22c55e; }
    .low-confidence {
      border: 2px solid #f59e0b !important;
      background: rgba(245, 158, 11, 0.10) !important;
    }
    .amber-badge { color: #fbbf24; font-weight: 700; font-size: 10.5px; }
    .opt-list {
      max-height: 150px; overflow-y: auto; margin-top: 6px; border: 1px solid #1e293b;
      border-radius: 7px; background: #090d16;
    }
    .opt-item {
      padding: 6px 10px; font-size: 12px; cursor: pointer; display: flex; justify-content: space-between;
      border-bottom: 1px solid rgba(51, 65, 85, 0.35); color: #e2e8f0;
    }
    .opt-item.active, .opt-item:hover { background: rgba(22, 163, 74, 0.25); color: #86efac; }
    .cmd-actions { display: flex; justify-content: space-between; align-items: center; margin-top: 12px; gap: 8px; }
    .btn-sl {
      background: #16a34a; color: #fff; border: none; border-radius: 7px;
      padding: 8px 14px; font-size: 12px; font-weight: 700; cursor: pointer;
    }
    .btn-ptt {
      background: #1e293b; color: #38bdf8; border: 1px solid #38bdf8; border-radius: 7px;
      padding: 7px 12px; font-size: 12px; font-weight: 700; cursor: pointer;
    }
    .btn-ptt.recording { background: #dc2626; color: #fff; border-color: #fca5a5; }
    .status-msg { font-size: 11.5px; color: #4ade80; margin-top: 8px; min-height: 16px; }

    .scratchpad {
      position: fixed; bottom: 18px; right: 18px; z-index: 2147483642; pointer-events: auto;
      width: 300px; background: #0f172a; color: #f8fafc; border: 1px solid #22c55e;
      border-radius: 10px; padding: 10px; display: none; box-shadow: 0 12px 30px rgba(0,0,0,0.5);
    }
    .scratchpad.open { display: block; }
    .scratch-actions { display: flex; justify-content: flex-end; gap: 6px; margin-top: 6px; }
  `;
  shadow.appendChild(styleNode);

  const subtleToast = el("div", "lf-toast", "");
  subtleToast.setAttribute("data-testid", "leapfar-toast");
  shadow.appendChild(subtleToast);
  let toastTimer = null;
  function showSubtleToast(msgText, durMs = 3200) {
    subtleToast.textContent = msgText;
    subtleToast.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => subtleToast.classList.remove("show"), durMs);
  }

  // 1. SL-GREEN TAT CALCULATOR, DORA SWITCHER (Alt+O), FOLLOW-UP ALARMS & WA PEER REQUEST HUD
  let isHudCollapsed = false;
  const hudPill = el("div", "tat-hud tat-green");
  hudPill.setAttribute("data-testid", "leapfar-tat-hud");
  const hudDot = el("span", "tat-dot");
  const hudText = el("span", "", "IN TAT • -- left");
  hudText.setAttribute("data-testid", "leapfar-tat-text");

  const hudCohortBadge = el("span", "tat-btn hud-extra", "");
  hudCohortBadge.setAttribute("data-testid", "leapfar-cohort-badge");
  hudCohortBadge.style.display = "none";
  hudCohortBadge.style.background = "rgba(192, 132, 252, 0.25)";
  hudCohortBadge.style.borderColor = "rgba(192, 132, 252, 0.55)";

  const hudDoraBtn = el("button", "tat-btn hud-extra", "Open in Dora ↗");
  hudDoraBtn.type = "button";
  hudDoraBtn.title = "Open matching lead in Dora (Alt+O)";
  hudDoraBtn.setAttribute("data-testid", "leapfar-open-dora-btn");
  hudDoraBtn.style.background = "rgba(15, 23, 42, 0.45)";

  const hudWaBtn = el("button", "tat-btn hud-extra", "Request Lead (WA)");
  hudWaBtn.type = "button";
  hudWaBtn.setAttribute("data-testid", "leapfar-wa-request-btn");
  hudWaBtn.style.display = "none";
  hudWaBtn.style.background = "rgba(34, 197, 94, 0.35)";
  hudWaBtn.style.borderColor = "#86efac";

  const hudCfgBtn = el("button", "tat-btn hud-extra", "⏰ Timer (Alt+T)");
  hudCfgBtn.type = "button";
  const hudVoiceBtn = el("button", "tat-btn hud-extra", "🎙️ Voice (Alt+V)");
  hudVoiceBtn.type = "button";
  hudVoiceBtn.setAttribute("data-testid", "leapfar-hud-voice-btn");
  hudVoiceBtn.style.background = "rgba(56, 189, 248, 0.25)";
  hudVoiceBtn.style.borderColor = "rgba(56, 189, 248, 0.55)";

  const hudCollapseBtn = el("button", "tat-btn", "▾");
  hudCollapseBtn.type = "button";
  hudCollapseBtn.title = "Collapse / Expand HUD to corner pill (Alt+M)";
  hudCollapseBtn.setAttribute("data-testid", "leapfar-hud-collapse-btn");

  hudPill.appendChild(hudDot);
  hudPill.appendChild(hudText);
  hudPill.appendChild(hudCohortBadge);
  hudPill.appendChild(hudDoraBtn);
  hudPill.appendChild(hudWaBtn);
  hudPill.appendChild(hudVoiceBtn);
  hudPill.appendChild(hudCfgBtn);
  hudPill.appendChild(hudCollapseBtn);
  shadow.appendChild(hudPill);

  function triggerPortalSwitchToDora() {
    const meta = extractLeadMeta();
    if (!meta.leadHash) return;
    chrome.runtime.sendMessage({
      type: "SWITCH_PORTAL",
      leadHash: meta.leadHash,
      targetPortal: "dora"
    });
  }
  hudDoraBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    triggerPortalSwitchToDora();
  });

  // Inline WhatsApp Colleague Number Prompt (shown when colleague is not yet in local directory)
  const waInlineBox = el("div", "tat-presets");
  waInlineBox.setAttribute("data-testid", "leapfar-wa-inline-prompt");
  waInlineBox.style.width = "330px";
  const waInlineTitle = el("div", "field-lbl", "Save Colleague WhatsApp (Local Only)");
  waInlineTitle.style.width = "100%";
  const waDigitsInput = el("input", "cmd-input");
  waDigitsInput.type = "tel";
  waDigitsInput.placeholder = "10-digit WhatsApp number";
  waDigitsInput.setAttribute("data-testid", "leapfar-wa-digits-input");
  const waMsgPreview = el("div", "", "");
  waMsgPreview.setAttribute("data-testid", "leapfar-wa-msg-preview");
  waMsgPreview.style.fontSize = "11px";
  waMsgPreview.style.color = "#94a3b8";
  waMsgPreview.style.width = "100%";
  const waBtnRow = el("div", "cmd-actions");
  waBtnRow.style.width = "100%";
  waBtnRow.style.marginTop = "6px";
  const waSaveOpenBtn = el("button", "btn-sl", "Save & Open WA");
  waSaveOpenBtn.type = "button";
  waSaveOpenBtn.setAttribute("data-testid", "leapfar-wa-save-open-btn");
  const waCopyBtn = el("button", "preset-chip", "Copy Message");
  waCopyBtn.type = "button";
  waCopyBtn.setAttribute("data-testid", "leapfar-wa-copy-btn");
  const waCloseBtn = el("button", "preset-chip", "Close");
  waCloseBtn.type = "button";
  waBtnRow.appendChild(waSaveOpenBtn);
  waBtnRow.appendChild(waCopyBtn);
  waBtnRow.appendChild(waCloseBtn);
  waInlineBox.appendChild(waInlineTitle);
  waInlineBox.appendChild(waDigitsInput);
  waInlineBox.appendChild(waMsgPreview);
  waInlineBox.appendChild(waBtnRow);
  shadow.appendChild(waInlineBox);

  let pendingWaMessage = "";
  function computeCurrentTatBrief() {
    if (!activeTimerState || activeTimerState.status === "UNKNOWN") return "pending follow-up";
    if (activeTimerState.status === "CLOSED") return "closed";
    const diff = (activeTimerState.targetEpochMs || Date.now()) - Date.now();
    if (diff <= 0) return `out of TAT by ${formatDurationCompact(Math.abs(diff))}`;
    return `in TAT (${formatDurationCompact(diff)} left)`;
  }

  hudWaBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const meta = extractLeadMeta();
    if (!meta.leadHash || !meta.ownerName) return;
    chrome.runtime.sendMessage(
      {
        type: "BUILD_WA_LEAD_REQUEST",
        leadHash: meta.leadHash,
        ownerName: meta.ownerName,
        stage: meta.stage,
        tatStatusText: computeCurrentTatBrief(),
        openTab: true
      },
      (res) => {
        if (!res || !res.ok) return;
        pendingWaMessage = res.message || "";
        if (!res.mapped) {
          waInlineTitle.textContent = `Save WhatsApp for ${meta.ownerName} (Local Only)`;
          waMsgPreview.textContent = pendingWaMessage;
          waInlineBox.classList.add("open");
          waDigitsInput.focus();
        }
      }
    );
  });

  waSaveOpenBtn.addEventListener("click", () => {
    const digits = (waDigitsInput.value || "").replace(/\D/g, "").slice(-10);
    if (digits.length !== 10) {
      waMsgPreview.textContent = "Enter a valid 10-digit WhatsApp number.";
      return;
    }
    const meta = extractLeadMeta();
    chrome.runtime.sendMessage(
      {
        type: "BUILD_WA_LEAD_REQUEST",
        leadHash: meta.leadHash,
        ownerName: meta.ownerName,
        stage: meta.stage,
        tatStatusText: computeCurrentTatBrief(),
        saveDigits: digits,
        openTab: true
      },
      () => {
        waInlineBox.classList.remove("open");
      }
    );
  });

  waCopyBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(pendingWaMessage || "");
      waCopyBtn.textContent = "✓ Copied!";
      setTimeout(() => {
        waCopyBtn.textContent = "Copy Message";
      }, 1500);
    } catch (_) { }
  });
  waCloseBtn.addEventListener("click", () => waInlineBox.classList.remove("open"));

  // TAT Manual Override + Personal Follow-Up Alarm Popover (`Alt+T`)
  const presetMenu = el("div", "tat-presets");
  presetMenu.setAttribute("data-testid", "leapfar-tat-presets");
  presetMenu.style.width = "335px";

  const fuSectionHdr = el("div", "field-lbl", "⏰ Personal Follow-Up Alarm (Chrome Notification)");
  fuSectionHdr.style.width = "100%";
  fuSectionHdr.style.marginTop = "0";
  presetMenu.appendChild(fuSectionHdr);

  function computeFollowupPresetEpoch(code) {
    const now = new Date();
    if (code === "+15m") return now.getTime() + 15 * 60000;
    if (code === "+1h") return now.getTime() + 3600000;
    if (code === "+3h") return now.getTime() + 3 * 3600000;
    if (code === "today6pm") {
      const d = new Date(now);
      d.setHours(18, 0, 0, 0);
      if (d.getTime() <= now.getTime()) d.setDate(d.getDate() + 1);
      return d.getTime();
    }
    if (code === "tmrw11am") {
      const d = new Date(now.getTime() + 86400000);
      d.setHours(11, 0, 0, 0);
      return d.getTime();
    }
    return now.getTime() + 3600000;
  }

  const fuTimeInput = el("input", "cmd-input");
  fuTimeInput.placeholder = "Shorthand (t2p, +45m) or YYYY-MM-DDTHH:MM";
  fuTimeInput.setAttribute("data-testid", "leapfar-fu-time-input");
  const fuNoteInput = el("input", "cmd-input");
  fuNoteInput.placeholder = "Short non-PII note (e.g. Pitch EMI Friday)";
  fuNoteInput.setAttribute("data-testid", "leapfar-fu-note-input");
  fuNoteInput.style.marginTop = "5px";

  function schedulePersonalFollowup(dueEpochMs) {
    const meta = extractLeadMeta();
    const h = meta.leadHash || meta.leadId;
    chrome.runtime.sendMessage(
      {
        type: "SET_FOLLOWUP_TIMER",
        leadHash: h,
        label: meta.shortLabel,
        stage: meta.stage,
        dueAtEpochMs: dueEpochMs,
        note: fuNoteInput.value.trim()
      },
      () => {
        presetMenu.classList.remove("open");
      }
    );
  }

  [
    { label: "+15m", code: "+15m" },
    { label: "+1h", code: "+1h" },
    { label: "+3h", code: "+3h" },
    { label: "Today 6 PM", code: "today6pm" },
    { label: "Tomorrow 11 AM", code: "tmrw11am" }
  ].forEach((fp) => {
    const b = el("button", "preset-chip", fp.label);
    b.type = "button";
    b.addEventListener("click", () => schedulePersonalFollowup(computeFollowupPresetEpoch(fp.code)));
    presetMenu.appendChild(b);
  });

  presetMenu.appendChild(fuTimeInput);
  presetMenu.appendChild(fuNoteInput);
  const setFuBtn = el("button", "btn-sl", "⏰ Set Follow-Up Alarm");
  setFuBtn.type = "button";
  setFuBtn.style.width = "100%";
  setFuBtn.style.marginTop = "6px";
  setFuBtn.setAttribute("data-testid", "leapfar-set-followup-btn");
  setFuBtn.addEventListener("click", () => {
    const raw = fuTimeInput.value.trim();
    const iso = parseQuickCallbackShorthand(raw);
    const parsedEpoch = iso ? Date.parse(iso) : NaN;
    schedulePersonalFollowup(Number.isFinite(parsedEpoch) ? parsedEpoch : Date.now() + 3600000);
  });
  presetMenu.appendChild(setFuBtn);

  const tatSectionHdr = el("div", "field-lbl", "Manual Lead TAT Override");
  tatSectionHdr.style.width = "100%";
  presetMenu.appendChild(tatSectionHdr);

  const presets = [
    { label: "+15m Manual", mode: "MANUAL", durMs: 15 * 60 * 1000 },
    { label: "+1h Callback", mode: "MANUAL", durMs: 60 * 60 * 1000 },
    { label: "24h Qualified/DNP TAT", mode: "SLA", durMs: 24 * 3600 * 1000 },
    { label: "7d Follow-up TAT", mode: "SLA", durMs: 7 * 24 * 3600 * 1000 },
    { label: "Test Out-of-TAT Breach", mode: "SLA", durMs: -15 * 60 * 1000 }
  ];
  presets.forEach((p) => {
    const b = el("button", "preset-chip", p.label);
    b.type = "button";
    b.addEventListener("click", () => setLeadTimer(p.mode, p.durMs));
    presetMenu.appendChild(b);
  });
  shadow.appendChild(presetMenu);

  hudCfgBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    presetMenu.classList.toggle("open");
  });

  function clampHudIntoViewport() {
    if (!hudPill.style.left || hudPill.style.left === "auto") return;
    const rect = hudPill.getBoundingClientRect();
    const w = Math.max(rect.width || 140, 80);
    const h = Math.max(rect.height || 34, 28);
    const maxL = Math.max(6, window.innerWidth - w - 8);
    const maxT = Math.max(6, window.innerHeight - h - 8);
    const curL = parseFloat(hudPill.style.left) || 6;
    const curT = parseFloat(hudPill.style.top) || 6;
    hudPill.style.left = `${Math.min(maxL, Math.max(6, curL))}px`;
    hudPill.style.top = `${Math.min(maxT, Math.max(6, curT))}px`;
  }

  function applyHudCollapseState(collapsed) {
    isHudCollapsed = Boolean(collapsed);
    hudPill.classList.toggle("collapsed", isHudCollapsed);
    hudCollapseBtn.textContent = isHudCollapsed ? "▸" : "▾";
    setTimeout(clampHudIntoViewport, 20);
  }

  function toggleHudCollapsed() {
    applyHudCollapseState(!isHudCollapsed);
    chrome.storage.local.set({ hudCollapsed: isHudCollapsed }).catch(() => { });
  }

  hudCollapseBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleHudCollapsed();
  });

  chrome.storage.local.get(["hudCollapsed", "hudPosition"]).then((st) => {
    if (st.hudCollapsed) applyHudCollapseState(true);
    if (st.hudPosition && typeof st.hudPosition.left === "number") {
      hudPill.style.right = "auto";
      hudPill.style.left = `${st.hudPosition.left}px`;
      hudPill.style.top = `${st.hudPosition.top}px`;
      clampHudIntoViewport();
    }
  }).catch(() => { });

  let dragOffset = null;
  let movedDuringDrag = false;
  hudPill.addEventListener("mousedown", (e) => {
    if (e.target.tagName === "BUTTON") return;
    const rect = hudPill.getBoundingClientRect();
    dragOffset = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    movedDuringDrag = false;
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragOffset) return;
    movedDuringDrag = true;
    hudPill.style.right = "auto";
    hudPill.style.left = `${Math.max(6, e.clientX - dragOffset.x)}px`;
    hudPill.style.top = `${Math.max(6, e.clientY - dragOffset.y)}px`;
  });
  window.addEventListener("mouseup", () => {
    if (dragOffset && movedDuringDrag) {
      clampHudIntoViewport();
      chrome.storage.local.set({
        hudPosition: {
          left: parseFloat(hudPill.style.left) || 14,
          top: parseFloat(hudPill.style.top) || 14
        }
      }).catch(() => { });
    }
    dragOffset = null;
  });
  window.addEventListener("resize", clampHudIntoViewport);

  let activeTimerState = null;
  let lastCacheWriteMs = 0;

  async function refreshOwnerWaButtonAndCohortBadge() {
    const meta = extractLeadMeta();
    const st = await chrome.storage.local.get(["tatSettings", "myOwnerName", "monthlyLeadWeights"]);
    const myName = String(
      st.myOwnerName || (st.tatSettings && st.tatSettings.myBdaName) || ""
    )
      .trim()
      .toLowerCase();
    const liveOwner = (meta.ownerName || "").trim();
    if (liveOwner && (!myName || liveOwner.toLowerCase() !== myName)) {
      hudWaBtn.style.display = "inline-block";
    } else {
      hudWaBtn.style.display = "none";
    }

    // Optional offline Monthly Cohort Score Badge (`monthly_lead_weights.json`)
    const weights = st.monthlyLeadWeights && typeof st.monthlyLeadWeights === "object" ? st.monthlyLeadWeights : null;
    if (weights) {
      const candidates = [
        meta.leadSource && meta.product ? `${meta.leadSource} × ${meta.product}` : "",
        meta.leadSource ? `source:${meta.leadSource}` : "",
        meta.product ? `product:${meta.product}` : "",
        meta.stage ? `stage:${meta.stage}` : ""
      ].filter(Boolean);
      let hit = null;
      for (const c of candidates) {
        const matchKey = Object.keys(weights).find((k) => k.toLowerCase() === c.toLowerCase());
        if (matchKey && weights[matchKey]) {
          hit = weights[matchKey];
          break;
        }
      }
      if (hit && typeof hit.score === "number") {
        hudCohortBadge.textContent = `Cohort ${Math.round(hit.score)} (${hit.lift || 1}x)`;
        hudCohortBadge.style.display = "inline-block";
      } else {
        hudCohortBadge.style.display = "none";
      }
    }
  }

  async function syncLeadStatusCache(forceNow = false) {
    const now = Date.now();
    if (!forceNow && now - lastCacheWriteMs < 12000) return;
    const meta = extractLeadMeta();
    if (!meta.leadHash) return;
    lastCacheWriteMs = now;
    const st = await chrome.storage.local.get(["leadStatusCache", "recentlyViewedLeads"]);
    const cache = st.leadStatusCache || {};
    cache[meta.leadHash] = {
      leadHash: meta.leadHash,
      label: meta.shortLabel,
      stage: meta.stage,
      ownerName: meta.ownerName || "",
      tatDeadlineEpochMs: activeTimerState && activeTimerState.targetEpochMs ? activeTimerState.targetEpochMs : null,
      tatStatusText: hudText.textContent || "",
      updatedAt: now
    };
    const keys = Object.keys(cache);
    if (keys.length > 150) {
      keys
        .sort((a, b) => (cache[a].updatedAt || 0) - (cache[b].updatedAt || 0))
        .slice(0, keys.length - 150)
        .forEach((k) => delete cache[k]);
    }
    const recent = Array.isArray(st.recentlyViewedLeads)
      ? st.recentlyViewedLeads.filter((x) => x.leadHash !== meta.leadHash)
      : [];
    recent.unshift({
      leadHash: meta.leadHash,
      label: meta.shortLabel,
      stage: meta.stage,
      viewedAt: now
    });
    while (recent.length > 30) recent.pop();
    await chrome.storage.local.set({ leadStatusCache: cache, recentlyViewedLeads: recent });
  }

  async function initOrLoadLeadTimer() {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["timersByLead", "tatSettings"]);
    const timersByLead = store.timersByLead || {};
    const totalWindowMs = computeTatWindowMs(meta.stage, store.tatSettings);

    if (totalWindowMs === null) {
      activeTimerState = { leadId: meta.leadId, status: "CLOSED", stage: meta.stage };
    } else if (!timersByLead[meta.leadId] || timersByLead[meta.leadId].mode === "SLA") {
      if (meta.ageHours === null || !Number.isFinite(meta.ageHours)) {
        activeTimerState = { leadId: meta.leadId, status: "UNKNOWN", durationMs: totalWindowMs };
      } else {
        const elapsedMs = Math.max(0, meta.ageHours * 3600 * 1000);
        timersByLead[meta.leadId] = {
          leadId: meta.leadId,
          mode: "SLA",
          durationMs: totalWindowMs,
          targetEpochMs: Date.now() + (totalWindowMs - elapsedMs),
          status: elapsedMs >= totalWindowMs ? "BREACHED" : "RUNNING"
        };
        activeTimerState = timersByLead[meta.leadId];
        await chrome.storage.local.set({ timersByLead });
      }
    } else {
      activeTimerState = timersByLead[meta.leadId];
    }
    renderTimerTick();
    await refreshOwnerWaButtonAndCohortBadge();
    await syncLeadStatusCache(true);
  }

  async function setLeadTimer(mode, deltaMs) {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["timersByLead"]);
    const timersByLead = store.timersByLead || {};
    const totalMs = Math.abs(deltaMs) || 3600000;
    timersByLead[meta.leadId] = {
      leadId: meta.leadId,
      mode,
      durationMs: totalMs,
      targetEpochMs: Date.now() + deltaMs,
      status: deltaMs <= 0 ? "BREACHED" : "RUNNING"
    };
    activeTimerState = timersByLead[meta.leadId];
    await chrome.storage.local.set({ timersByLead });
    presetMenu.classList.remove("open");
    renderTimerTick();
    await syncLeadStatusCache(true);
  }

  async function clearActiveTimer(reasonLabel) {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["timersByLead"]);
    const timersByLead = store.timersByLead || {};
    delete timersByLead[meta.leadId];
    activeTimerState = { status: "CLEARED", reason: reasonLabel };
    await chrome.storage.local.set({ timersByLead });
    renderTimerTick();
    await syncLeadStatusCache(true);
  }

  let lastSpaHref = window.location.href;
  async function reloadScratchpadForActiveLead() {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["scratchpadsByLead"]);
    scratchInput.value = (store.scratchpadsByLead || {})[meta.leadId] || "";
  }

  function renderTimerTick() {
    if (window.location.href !== lastSpaHref) {
      lastSpaHref = window.location.href;
      initOrLoadLeadTimer().catch(() => { });
      reloadScratchpadForActiveLead().catch(() => { });
    }
    if (!activeTimerState) return;
    const colSuffix = isHudCollapsed ? " collapsed" : "";
    if (activeTimerState.status === "CLEARED") {
      hudPill.className = "tat-hud tat-cleared" + colSuffix;
      hudText.textContent = `TAT CLEARED • ${activeTimerState.reason || "Disposition / TC Recorded"}`;
      return;
    }
    if (activeTimerState.status === "CLOSED") {
      hudPill.className = "tat-hud tat-cleared" + colSuffix;
      hudText.textContent = "N/A (Closed • Converted)";
      return;
    }
    if (activeTimerState.status === "UNKNOWN") {
      hudPill.className = "tat-hud tat-amber" + colSuffix;
      hudText.textContent = "TAT: Unknown (Set Manual)";
      return;
    }
    const diffMs = activeTimerState.targetEpochMs - Date.now();
    const totalMs = Math.max(1, activeTimerState.durationMs || 86400000);
    const pctLeft = diffMs / totalMs;
    const prefix = activeTimerState.mode === "WRAP_UP" ? "[WRAP-UP] " : "";

    if (diffMs <= 0) {
      hudPill.className = "tat-hud tat-red" + colSuffix;
      hudText.textContent = `${prefix}OUT OF TAT • ${formatDurationCompact(Math.abs(diffMs))} overdue`;
    } else if (pctLeft < 0.2) {
      hudPill.className = "tat-hud tat-amber" + colSuffix;
      hudText.textContent = `${prefix}IN TAT • ${formatDurationCompact(diffMs)} left`;
    } else {
      hudPill.className = "tat-hud tat-green" + colSuffix;
      hudText.textContent = `${prefix}IN TAT • ${formatDurationCompact(diffMs)} left`;
    }
    syncLeadStatusCache(false).catch(() => { });
  }

  setInterval(renderTimerTick, 1000);

  // Auto-clear timer when DOM shows Disposition Saved toast OR a Colleague `TC` comment!
  async function checkDomForSaveOrColleagueTc() {
    if (activeTimerState && activeTimerState.status === "CLEARED") return;
    if (document.querySelector(selectors.dispositionSavedBanner)) {
      const m = extractLeadMeta();
      chrome.runtime.sendMessage({
        type: "INGEST_STATE_EVENT",
        eventType: "DISPOSITION_SAVED",
        leadId: m.leadId,
        leadUrl: m.leadUrl,
        leadName: m.leadName
      });
      await clearActiveTimer("Disposition Saved");
      return;
    }
    const commentNodes = document.querySelectorAll(
      "#posted-comments .comment-item, [data-testid*='comment-item' i], [data-testid='colleague-tc-comment']"
    );
    if (commentNodes.length > 0) {
      const st = await chrome.storage.local.get(["tatSettings"]);
      const myName = ((st.tatSettings && st.tatSettings.myBdaName) || "").trim().toLowerCase();
      for (const node of commentNodes) {
        const txt = (node.textContent || "").trim();
        if (/\bTC\b/i.test(txt)) {
          const author = (node.getAttribute("data-author") || "").trim().toLowerCase();
          if (!myName || !author || author !== myName) {
            const m = extractLeadMeta();
            chrome.runtime.sendMessage({
              type: "INGEST_STATE_EVENT",
              eventType: "CLAIMED_BY_OTHER_TC",
              leadId: m.leadId,
              leadUrl: m.leadUrl,
              leadName: m.leadName
            });
            await clearActiveTimer("Colleague TC Detected");
            return;
          }
        }
      }
    }
  }

  const domObserver = new MutationObserver(() => {
    checkDomForSaveOrColleagueTc().catch(() => { });
  });
  if (document.body) {
    domObserver.observe(document.body, { childList: true, subtree: true });
  }

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && changes.timersByLead) {
      const meta = extractLeadMeta();
      const map = changes.timersByLead.newValue || {};
      if (map[meta.leadId]) {
        activeTimerState = map[meta.leadId];
        renderTimerTick();
      }
    }
  });

  // 2. PERSISTENT CALL SCRATCHPAD (Alt+N) — survives SPA route changes + 1-click Copy or Inject into CRM Notes
  const scratchBox = el("div", "scratchpad");
  scratchBox.setAttribute("data-testid", "leapfar-scratchpad");
  const scratchHdr = el("div", "field-lbl");
  scratchHdr.appendChild(el("span", "", "Call Scratchpad (Alt+N)"));
  const scratchClose = el("button", "tat-btn", "×");
  scratchClose.type = "button";
  scratchClose.addEventListener("click", () => scratchBox.classList.remove("open"));
  scratchHdr.appendChild(scratchClose);
  const scratchInput = el("textarea", "cmd-textarea");
  scratchInput.rows = 4;
  scratchInput.setAttribute("data-testid", "leapfar-scratch-textarea");
  scratchInput.placeholder = "Jot live call notes... survives navigation & syncs to Alt+D!";

  const scratchActs = el("div", "scratch-actions");
  const scratchCopyBtn = el("button", "preset-chip", "📋 Copy");
  scratchCopyBtn.type = "button";
  scratchCopyBtn.setAttribute("data-testid", "leapfar-scratch-copy");
  const scratchInjectBtn = el("button", "btn-sl", "⤵ Inject to CRM");
  scratchInjectBtn.type = "button";
  scratchInjectBtn.style.padding = "5px 10px";
  scratchInjectBtn.setAttribute("data-testid", "leapfar-scratch-inject");
  scratchActs.appendChild(scratchCopyBtn);
  scratchActs.appendChild(scratchInjectBtn);

  scratchBox.appendChild(scratchHdr);
  scratchBox.appendChild(scratchInput);
  scratchBox.appendChild(scratchActs);
  shadow.appendChild(scratchBox);

  scratchCopyBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(scratchInput.value || "");
      scratchCopyBtn.textContent = "✓ Copied";
      setTimeout(() => { scratchCopyBtn.textContent = "📋 Copy"; }, 1400);
    } catch (_) { }
  });

  scratchInjectBtn.addEventListener("click", () => {
    const val = scratchInput.value || "";
    if (!val.trim()) {
      showSubtleToast("Type a quick call note in Scratchpad first.");
      return;
    }
    // Check visible Radix Disposition dialog editable textarea (strictly skipping read-only Last Disposition Notes)
    const dlg = Array.from(document.querySelectorAll('[role="dialog"]')).find((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && /Disposition/i.test(d.textContent || "");
    });
    if (dlg) {
      const areas = Array.from(dlg.querySelectorAll("textarea:not([disabled]):not([readonly])")).filter((ta) => {
        const r = ta.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && !/last disposition/i.test(ta.parentElement ? ta.parentElement.textContent || "" : "");
      });
      if (areas.length > 0) {
        setNativeFormValue(areas[0], val);
        showSubtleToast("✓ Note injected into SuperLeap Disposition Form!");
        return;
      }
    }
    const localN = document.querySelector(selectors.notesTextarea);
    if (localN && !localN.disabled && !localN.readOnly) {
      setNativeFormValue(localN, val);
      showSubtleToast("✓ Note injected into CRM form!");
      return;
    }
    notesField.value = val;
    openDispositionBar();
    showSubtleToast("Staged note inside Alt+D Command Bar.");
  });

  scratchInput.addEventListener("input", async () => {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["scratchpadsByLead"]);
    const map = store.scratchpadsByLead || {};
    map[meta.leadId] = scratchInput.value;
    await chrome.storage.local.set({ scratchpadsByLead: map });
    if (notesField.value !== scratchInput.value) notesField.value = scratchInput.value;
  });
  reloadScratchpadForActiveLead().catch(() => { });

  // 3. ZERO-MOUSE DISPOSITION COMMAND BAR (Alt+D) + SMART 1-CLICK CHIPS (100% Local Rules, Zero Cloud Voice)
  const cmdBackdrop = el("div", "cmd-backdrop");
  cmdBackdrop.setAttribute("data-testid", "leapfar-disposition-modal");
  const cmdModal = el("div", "cmd-modal");

  const cmdHdr = el("div", "cmd-hdr");
  cmdHdr.appendChild(el("span", "cmd-title", "Zero-Mouse Disposition Bar"));
  cmdHdr.appendChild(el("span", "cmd-kbd", "Alt+D • Enter Fill • Mod+Enter Submit"));
  cmdModal.appendChild(cmdHdr);

  // Smart 1-Click Auto-Stage & DNP Assist Chips (Stages clearly without silently submitting!)
  const quickAssistLbl = el("div", "field-lbl");
  quickAssistLbl.appendChild(el("span", "", "⚡ 1-Click Smart Stage (Review & Confirm)"));
  cmdModal.appendChild(quickAssistLbl);
  const quickAssistRow = el("div", "quick-assist-row");
  quickAssistRow.setAttribute("data-testid", "leapfar-quick-chips");

  function computeNextDnpStageName(curStage) {
    const m = String(curStage || "").match(/dnp\s*([1-5])/i);
    if (!m) return "DNP 1";
    const n = parseInt(m[1], 10);
    return n >= 5 ? "Not Reachable" : `DNP ${n + 1}`;
  }

  function stageQuickAssistOption(primaryName, subName, shorthandCb, defaultNote) {
    const opt = DISPOSITION_OPTIONS.find(
      (o) => o.primary.toLowerCase() === primaryName.toLowerCase() && o.sub.toLowerCase() === subName.toLowerCase()
    ) || DISPOSITION_OPTIONS[0];
    chosenOption = opt;
    searchInput.value = `${opt.primary} → ${opt.sub}`;
    cbInput.value = shorthandCb ? parseQuickCallbackShorthand(shorthandCb) : "";
    if (!notesField.value.trim()) notesField.value = defaultNote;
    [searchInput, cbInput, notesField].forEach((inp) => {
      inp.classList.remove("low-confidence");
      inp.classList.add("staged-highlight");
    });
    subConfBadge.textContent = "";
    cbConfBadge.textContent = "";
    notesConfBadge.textContent = "";
    statusMsg.textContent = `⚡ Staged ${opt.primary} → ${opt.sub}. Review fields before submitting.`;
    renderOptionList();
  }

  [
    {
      label: "📵 Next DNP",
      tid: "chip-next-dnp",
      run: () => {
        const nextSub = computeNextDnpStageName(extractLeadMeta().stage);
        const cb = nextSub === "DNP 5" || nextSub === "Not Reachable" ? "" : "t2p";
        stageQuickAssistOption("Not Connected", nextSub, cb, "");
      }
    },
    {
      label: "⭐ Qualified (<3m)",
      tid: "chip-qualified",
      run: () => stageQuickAssistOption("Connected", "Qualified", "t2p", "")
    },
    {
      label: "💬 WhatsApp Follow-up",
      tid: "chip-wa-followup",
      run: () => stageQuickAssistOption("Connected", "WhatsApp Follow up", "t2p", "")
    },
    {
      label: "📅 Connected - Follow-up",
      tid: "chip-conn-followup",
      run: () => stageQuickAssistOption("Connected", "Follow-up 1", "t2p", "")
    }
  ].forEach((item) => {
    const chip = el("button", "preset-chip", item.label);
    chip.type = "button";
    chip.setAttribute("data-testid", item.tid);
    chip.addEventListener("click", item.run);
    quickAssistRow.appendChild(chip);
  });
  cmdModal.appendChild(quickAssistRow);

  const searchLbl = el("div", "field-lbl");
  searchLbl.appendChild(el("span", "", "1. Fuzzy Disposition Search"));
  const subConfBadge = el("span", "amber-badge", "");
  searchLbl.appendChild(subConfBadge);
  cmdModal.appendChild(searchLbl);

  const searchInput = el("input", "cmd-input");
  searchInput.type = "text";
  searchInput.placeholder = "Type 'qual', 'wa', 'fu1', 'dnp1', 'ni'...";
  searchInput.setAttribute("data-testid", "leapfar-disp-search");
  cmdModal.appendChild(searchInput);

  const optList = el("div", "opt-list");
  cmdModal.appendChild(optList);

  const cbLbl = el("div", "field-lbl");
  cbLbl.appendChild(el("span", "", "2. Quick Callback Time (e.g. t2p, +3h, tmrw 6pm)"));
  const cbConfBadge = el("span", "amber-badge", "");
  cbLbl.appendChild(cbConfBadge);
  cmdModal.appendChild(cbLbl);

  const cbInput = el("input", "cmd-input");
  cbInput.type = "text";
  cbInput.placeholder = "t2p -> Tomorrow 14:00 | +3h -> in 3 hours";
  cbInput.setAttribute("data-testid", "leapfar-callback-input");
  cmdModal.appendChild(cbInput);

  const notesLbl = el("div", "field-lbl");
  notesLbl.appendChild(el("span", "", "3. CRM Disposition Notes"));
  const notesConfBadge = el("span", "amber-badge", "");
  notesLbl.appendChild(notesConfBadge);
  cmdModal.appendChild(notesLbl);

  const notesField = el("textarea", "cmd-textarea");
  notesField.rows = 3;
  notesField.placeholder = "Summary notes to commit to CRM...";
  notesField.setAttribute("data-testid", "leapfar-notes-input");
  cmdModal.appendChild(notesField);

  const actionsRow = el("div", "cmd-actions");
  const pttBtn = el("button", "btn-ptt", "✨ Smart Parse Shorthand");
  pttBtn.type = "button";
  pttBtn.setAttribute("data-testid", "leapfar-voice-btn");
  const parseNoteBtn = el("button", "btn-ptt", "✨ Parse Note");
  parseNoteBtn.type = "button";
  parseNoteBtn.style.color = "#fbbf24";
  parseNoteBtn.style.borderColor = "rgba(251, 191, 36, 0.5)";
  const commitBtn = el("button", "btn-sl", "Fill CRM Form");
  commitBtn.type = "button";
  commitBtn.setAttribute("data-testid", "leapfar-commit-btn");
  const autoSubmitBtn = el("button", "btn-sl", "⚡ Fill & Submit");
  autoSubmitBtn.type = "button";
  autoSubmitBtn.style.background = "#0284c7";
  actionsRow.appendChild(pttBtn);
  actionsRow.appendChild(parseNoteBtn);
  actionsRow.appendChild(commitBtn);
  actionsRow.appendChild(autoSubmitBtn);
  cmdModal.appendChild(actionsRow);

  const statusMsg = el("div", "status-msg", "");
  statusMsg.setAttribute("data-testid", "leapfar-cmd-status");
  cmdModal.appendChild(statusMsg);

  cmdBackdrop.appendChild(cmdModal);
  shadow.appendChild(cmdBackdrop);

  let filteredOptions = DISPOSITION_OPTIONS.slice();
  let selectedIdx = 0;
  let chosenOption = DISPOSITION_OPTIONS[0];

  function renderOptionList() {
    while (optList.firstChild) optList.removeChild(optList.firstChild);
    filteredOptions.forEach((opt, idx) => {
      const row = el("div", "opt-item" + (idx === selectedIdx ? " active" : ""));
      row.appendChild(el("span", "", `${opt.primary} → ${opt.sub}`));
      row.appendChild(el("span", "cmd-kbd", opt.code));
      row.addEventListener("click", () => {
        selectedIdx = idx;
        chosenOption = opt;
        searchInput.value = `${opt.primary} → ${opt.sub}`;
        searchInput.classList.remove("low-confidence");
        subConfBadge.textContent = "";
        renderOptionList();
      });
      optList.appendChild(row);
    });
  }

  searchInput.addEventListener("input", () => {
    const q = searchInput.value.trim().toLowerCase();
    filteredOptions = DISPOSITION_OPTIONS.filter(
      (o) =>
        o.sub.toLowerCase().includes(q) ||
        o.primary.toLowerCase().includes(q) ||
        o.code.toLowerCase().includes(q)
    );
    if (!filteredOptions.length) filteredOptions = DISPOSITION_OPTIONS.slice();
    selectedIdx = 0;
    chosenOption = filteredOptions[0];
    renderOptionList();
  });

  cbInput.addEventListener("blur", () => {
    const parsed = parseQuickCallbackShorthand(cbInput.value);
    if (parsed && parsed !== cbInput.value) {
      cbInput.value = parsed;
      cbInput.classList.remove("low-confidence");
      cbConfBadge.textContent = "";
    }
  });

  function applyConfidenceHighlight(inputEl, badgeEl, score) {
    if (typeof score === "number" && score < 0.8) {
      inputEl.classList.add("low-confidence");
      badgeEl.textContent = `⚠ Review (${Math.round(score * 100)}% conf)`;
    } else {
      inputEl.classList.remove("low-confidence");
      badgeEl.textContent = "";
    }
  }

  // 100% Local Deterministic Shorthand Parser (Zero Web Speech Cloud Streaming, Zero Microphone Access)
  async function triggerLocalShorthandParse(hintOverride) {
    if (!cmdBackdrop.classList.contains("open")) {
      await openDispositionBar();
    }
    const inputTxt = (hintOverride || notesField.value || "").trim();
    runLocalShorthandParse(inputTxt);
  }

  function runLocalShorthandParse(hintText) {
    statusMsg.textContent = "Parsing typed shorthand locally...";
    const meta = extractLeadMeta();
    chrome.runtime.sendMessage(
      { type: "VOICE_TRANSCRIBE", hintText, leadId: meta.leadId },
      (res) => {
        if (!res || !res.ok) {
          statusMsg.textContent = "Local shorthand parser ready.";
          return;
        }
        const match = DISPOSITION_OPTIONS.find(
          (o) => o.sub.toLowerCase() === String(res.sub_disposition || "").toLowerCase()
        );
        if (match) chosenOption = match;
        searchInput.value = `${res.disposition} → ${res.sub_disposition}`;
        cbInput.value = res.callback_datetime_iso ? String(res.callback_datetime_iso).slice(0, 16) : "";
        if (hintText) {
          notesField.value = hintText;
        }

        const cmap = res.confidence_map || {};
        applyConfidenceHighlight(searchInput, subConfBadge, cmap.sub_disposition);
        applyConfidenceHighlight(cbInput, cbConfBadge, cmap.callback_datetime_iso);
        applyConfidenceHighlight(notesField, notesConfBadge, cmap.notes);

        statusMsg.textContent = "✓ Parsed locally! Review any amber (<80% conf) fields before filling SuperLeap.";
      }
    );
  }

  pttBtn.addEventListener("click", () => triggerLocalShorthandParse(""));
  hudVoiceBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    triggerLocalShorthandParse("");
  });
  parseNoteBtn.addEventListener("click", () => {
    const txt = (notesField.value || searchInput.value || "").trim();
    if (!txt) {
      statusMsg.textContent = "Type a quick call summary in Notes first!";
      return;
    }
    runLocalShorthandParse(txt);
  });

  const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));
  const isElVisible = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  async function pickLiveRadixOption(targetText, allowSearch) {
    await sleepMs(260);
    if (allowSearch) {
      const searchInputs = Array.from(document.querySelectorAll('input[placeholder*="Search" i]')).filter(isElVisible);
      if (searchInputs.length > 0) {
        setNativeFormValue(searchInputs[searchInputs.length - 1], targetText);
        await sleepMs(220);
      }
    }
    const opts = Array.from(document.querySelectorAll('[role="option"]')).filter(isElVisible);
    const exact = opts.find((o) => (o.textContent || "").trim().toLowerCase() === targetText.toLowerCase());
    const partial =
      exact || opts.find((o) => (o.textContent || "").trim().toLowerCase().includes(targetText.toLowerCase()));
    if (partial) {
      partial.click();
      await sleepMs(280);
      return true;
    }
    return false;
  }

  async function fillLiveSuperleapRadixDialog(primaryDisp, subDisp, cbIsoStr, noteText, clickSubmitAfter) {
    // 1. Open SuperLeap's `Disposition Form` modal if not already open
    let dlg = Array.from(document.querySelectorAll('[role="dialog"]')).find(
      (d) => isElVisible(d) && /Disposition Form/i.test(d.textContent || "")
    );
    if (!dlg) {
      const dispBtn = Array.from(document.querySelectorAll("button")).find(
        (b) => isElVisible(b) && /Disposition Form/i.test(b.textContent || "")
      );
      if (!dispBtn) return false;
      dispBtn.click();
      for (let i = 0; i < 12; i++) {
        await sleepMs(200);
        dlg = Array.from(document.querySelectorAll('[role="dialog"]')).find(
          (d) => isElVisible(d) && /Disposition Form/i.test(d.textContent || "")
        );
        if (dlg) break;
      }
    }
    if (!dlg) return false;

    // 2. Select Primary `Call Disposition *` (`Connected` | `Not Connected`)
    let combos = Array.from(dlg.querySelectorAll('button[role="combobox"]:not([disabled])')).filter(isElVisible);
    if (combos.length >= 1) {
      if ((combos[0].textContent || "").trim().toLowerCase() !== primaryDisp.toLowerCase()) {
        combos[0].click();
        await pickLiveRadixOption(primaryDisp, false);
      }
    }

    // 3. Select `Call Sub Disposition *`
    combos = Array.from(dlg.querySelectorAll('button[role="combobox"]:not([disabled])')).filter(isElVisible);
    if (combos.length >= 2) {
      const uiSub = subDisp === "Pocket Courses" ? "GUVI Pocket Courses" : subDisp;
      combos[1].click();
      const matched = await pickLiveRadixOption(uiSub, true);
      if (!matched && uiSub !== subDisp) {
        await pickLiveRadixOption(subDisp, true);
      }
    }

    // 4. Select `Follow Up Date` (`Today` / `Tomorrow`) when callback date is set
    if (cbIsoStr) {
      const isToday = cbIsoStr.slice(0, 10) === new Date().toISOString().slice(0, 10);
      const dayChipLabel = isToday ? "Today" : "Tomorrow";
      const lbls = Array.from(dlg.querySelectorAll("label"));
      for (const lbl of lbls) {
        if (/follow[-\s]*up\s*date/i.test(lbl.textContent || "") && lbl.parentElement) {
          const trig =
            lbl.parentElement.querySelector("button:not([disabled]), input:not([disabled])") ||
            Array.from(lbl.parentElement.querySelectorAll("div, span")).find(
              (e) => (e.textContent || "").trim().toLowerCase() === "select date"
            );
          if (trig) {
            trig.click();
            await sleepMs(300);
            const chip = Array.from(document.querySelectorAll("button, div, span")).find(
              (b) => isElVisible(b) && (b.textContent || "").trim() === dayChipLabel
            );
            if (chip) {
              chip.click();
              await sleepMs(220);
            }
            const okBtn = Array.from(document.querySelectorAll("button")).find(
              (b) => isElVisible(b) && /^(ok|apply|done)$/i.test((b.textContent || "").trim())
            );
            if (okBtn) {
              okBtn.click();
              await sleepMs(220);
            }
          }
          break;
        }
      }
    }

    // 5. Auto-fill required `*` dropdowns in `Additional Disposition Details` if left on `Select an option`
    for (let pass = 0; pass < 5; pass++) {
      const allCombos = Array.from(dlg.querySelectorAll('button[role="combobox"]:not([disabled])')).filter(isElVisible);
      const emptyStar = allCombos.find((btn) => {
        const txt = (btn.textContent || "").trim().toLowerCase();
        const blk = (btn.parentElement ? btn.parentElement.textContent || "" : "").toLowerCase();
        return txt.includes("select an option") && blk.includes("*") && !blk.includes("last disposition");
      });
      if (!emptyStar) break;
      const blkLow = (emptyStar.parentElement ? emptyStar.parentElement.textContent || "" : "").toLowerCase();
      emptyStar.click();
      await sleepMs(240);
      let picked = false;
      if (blkLow.includes("intent")) picked = await pickLiveRadixOption("Medium", false);
      else if (blkLow.includes("willing")) picked = await pickLiveRadixOption("Within", false);
      else if (blkLow.includes("payment")) picked = await pickLiveRadixOption("Need", false);
      else if (blkLow.includes("next step")) picked = await pickLiveRadixOption("Follow", false);
      if (!picked) {
        const firstOpt = Array.from(document.querySelectorAll('[role="option"]')).find(isElVisible);
        if (firstOpt) {
          firstOpt.click();
          await sleepMs(220);
        } else break;
      }
    }

    // 6. Fill editable `Notes` textarea inside the dialog ONLY when user typed clean manual notes (skipping `Last Disposition Notes`)
    if (noteText) {
      const noteAreas = Array.from(dlg.querySelectorAll("textarea:not([disabled]):not([readonly])")).filter(
        (ta) => isElVisible(ta) && !/last disposition/i.test(ta.parentElement ? ta.parentElement.textContent || "" : "")
      );
      if (noteAreas.length > 0) {
        setNativeFormValue(noteAreas[0], noteText);
      }
    }

    if (clickSubmitAfter) {
      await sleepMs(250);
      const subBtn = Array.from(dlg.querySelectorAll("button:not([disabled])")).find((b) =>
        /Submit Form/i.test(b.textContent || "")
      );
      if (subBtn) subBtn.click();
    }
    return true;
  }

  async function commitDispositionToCrm(autoSubmitNow = false) {
    const resolvedCb = parseQuickCallbackShorthand(cbInput.value);
    if (resolvedCb) cbInput.value = resolvedCb;
    // Zero-Comment Policy: Never inject automatic comments, "J", hotkey hints, or synthetic tags into CRM notes
    const cleanedUserNote = String(notesField.value || "")
      .replace(/press\s+ctrl\s*\+\s*enter[^\n]*/gi, "")
      .replace(/ctrl\s*\+\s*enter/gi, "")
      .replace(/\bautodisp\b/gi, "")
      .trim();
    const finalNote = cleanedUserNote;

    const pEl = document.querySelector(selectors.primaryDispositionInput);
    const sEl = document.querySelector(selectors.subDispositionInput);
    const fEl = document.querySelector(selectors.followUpInput);
    const nEl = document.querySelector(selectors.notesTextarea);

    let appliedOk = true;
    if (pEl || sEl) {
      setNativeFormValue(pEl, chosenOption.primary);
      setNativeFormValue(sEl, chosenOption.sub);
      if (cbInput.value) setNativeFormValue(fEl, cbInput.value);
      if (finalNote) setNativeFormValue(nEl, finalNote);
    } else {
      cmdBackdrop.classList.remove("open");
      appliedOk = await fillLiveSuperleapRadixDialog(
        chosenOption.primary,
        chosenOption.sub,
        cbInput.value,
        finalNote,
        Boolean(autoSubmitNow)
      );
    }

    if (!appliedOk) {
      try {
        await navigator.clipboard.writeText(finalNote);
      } catch (_) { }
      showSubtleToast("Selector changed — manual fallback (note copied to clipboard)");
      return;
    }

    const meta = extractLeadMeta();
    chrome.runtime.sendMessage({
      type: "INGEST_STATE_EVENT",
      eventType: "DISPOSITION_SAVED",
      leadId: meta.leadId,
      leadHash: meta.leadHash,
      leadUrl: meta.leadUrl,
      leadName: meta.shortLabel,
      product: meta.product,
      disposition: chosenOption.primary,
      subDisposition: chosenOption.sub,
      followupIso: cbInput.value || "",
      notes: finalNote.slice(0, 240),
      summary: `${chosenOption.primary} -> ${chosenOption.sub}: ${finalNote.slice(0, 70)}`
    });
    await clearActiveTimer("Disposition Saved");

    statusMsg.textContent = `✓ Committed ${chosenOption.primary} → ${chosenOption.sub} to CRM form!`;
    setTimeout(() => {
      cmdBackdrop.classList.remove("open");
    }, 380);
  }

  commitBtn.addEventListener("click", () => commitDispositionToCrm(false));
  autoSubmitBtn.addEventListener("click", () => commitDispositionToCrm(true));

  async function openDispositionBar() {
    const meta = extractLeadMeta();
    const store = await chrome.storage.local.get(["scratchpadsByLead"]);
    const scratch = (store.scratchpadsByLead || {})[meta.leadId] || "";
    if (scratch && !notesField.value) notesField.value = scratch;
    renderOptionList();
    cmdBackdrop.classList.add("open");
    searchInput.focus();
  }

  window.addEventListener("keydown", (e) => {
    if (e.altKey && (e.key === "t" || e.key === "T")) {
      e.preventDefault();
      presetMenu.classList.toggle("open");
    } else if (e.altKey && (e.key === "d" || e.key === "D")) {
      e.preventDefault();
      if (cmdBackdrop.classList.contains("open")) {
        cmdBackdrop.classList.remove("open");
      } else {
        openDispositionBar();
      }
    } else if (e.altKey && (e.key === "n" || e.key === "N")) {
      e.preventDefault();
      scratchBox.classList.toggle("open");
      if (scratchBox.classList.contains("open")) scratchInput.focus();
    } else if (e.altKey && (e.key === "o" || e.key === "O")) {
      e.preventDefault();
      triggerPortalSwitchToDora();
    } else if (e.altKey && (e.key === "m" || e.key === "M")) {
      e.preventDefault();
      toggleHudCollapsed();
    } else if (cmdBackdrop.classList.contains("open")) {
      if (e.key === "Escape") {
        cmdBackdrop.classList.remove("open");
      } else if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        commitDispositionToCrm(true);
      } else if (e.key === "Enter" && e.target !== notesField) {
        e.preventDefault();
        commitDispositionToCrm(false);
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        selectedIdx = (selectedIdx + 1) % filteredOptions.length;
        chosenOption = filteredOptions[selectedIdx];
        renderOptionList();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        selectedIdx = (selectedIdx - 1 + filteredOptions.length) % filteredOptions.length;
        chosenOption = filteredOptions[selectedIdx];
        renderOptionList();
      }
    }
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || msg.type !== "LEAPFAR_COMMAND") return;
    if (msg.command === "toggle-tat-timer") presetMenu.classList.toggle("open");
    if (msg.command === "open-disposition-bar") openDispositionBar();
    if (msg.command === "open-scratchpad") scratchBox.classList.toggle("open");
  });

  const initialMeta = extractLeadMeta();
  chrome.runtime.sendMessage({
    type: "INGEST_STATE_EVENT",
    eventType: "LEAD_VIEWED",
    leadId: initialMeta.leadId,
    leadUrl: initialMeta.leadUrl,
    leadName: initialMeta.leadName,
    phone: initialMeta.phone,
    stage: initialMeta.stage
  });

  document.addEventListener(
    "click",
    (e) => {
      const target = e.target && e.target.closest ? e.target.closest(selectors.piiRevealTriggers) : null;
      if (target) {
        const m = extractLeadMeta();
        chrome.runtime.sendMessage({
          type: "INGEST_STATE_EVENT",
          eventType: "PII_ACCESSED",
          leadId: m.leadId,
          leadUrl: m.leadUrl,
          leadName: m.leadName,
          phone: m.phone,
          stage: m.stage
        });
      }
    },
    true
  );

  initOrLoadLeadTimer();
  checkDomForSaveOrColleagueTc().catch(() => { });
})();
