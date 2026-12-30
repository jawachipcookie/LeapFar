/**
 * LeapFar v2 Popup Controller (`popup.js`)
 * Manages local-only TAT stage windows, My Owner Name, Colleague WA Directory, and Monthly Cohort Weights.
 */
(function () {
  const DEFAULT_WA_TPL =
    "Hey {firstName}, saw this lead ({stage}) is {tatStatus} — mind if I give them a call? {url}";

  const presetEl = document.getElementById("tat-preset");
  const bdaEl = document.getElementById("my-bda-input");
  const fu1El = document.getElementById("fu1-hrs");
  const otherEl = document.getElementById("other-hrs");
  const waTplEl = document.getElementById("wa-tpl-input");
  const modeEl = document.getElementById("popup-mode");
  const msgEl = document.getElementById("saved-msg");
  const colListEl = document.getElementById("col-list");

  function el(tag, className, textVal) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (textVal !== undefined && textVal !== null) n.textContent = String(textVal);
    return n;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function renderDirectory(dirObj) {
    clearChildren(colListEl);
    const keys = Object.keys(dirObj || {}).sort();
    if (!keys.length) {
      colListEl.appendChild(el("div", "dir-row", "No colleagues saved locally yet."));
      return;
    }
    keys.forEach((name) => {
      const row = el("div", "dir-row");
      const lbl = el("span", "", `${name} • ••${String(dirObj[name] || "").slice(-4)}`);
      lbl.style.cursor = "pointer";
      lbl.addEventListener("click", () => {
        document.getElementById("col-name").value = name;
        document.getElementById("col-phone").value = String(dirObj[name] || "");
      });
      const del = el("button", "mini-del", "×");
      del.type = "button";
      del.addEventListener("click", async () => {
        const st = await chrome.storage.local.get(["colleagueDirectory"]);
        const d = st.colleagueDirectory || {};
        delete d[name];
        await chrome.storage.local.set({ colleagueDirectory: d });
        renderDirectory(d);
      });
      row.appendChild(lbl);
      row.appendChild(del);
      colListEl.appendChild(row);
    });
  }

  async function initPopup() {
    const st = await chrome.storage.local.get([
      "tatSettings",
      "myOwnerName",
      "waRequestTemplate",
      "colleagueDirectory",
      "monthlyLeadWeights"
    ]);
    const cfg = st.tatSettings || { defaultTatMode: "AUTO", myBdaName: "", followUp1Hours: 168, otherStageHours: 24 };
    presetEl.value = String(cfg.defaultTatMode || "AUTO");
    bdaEl.value = st.myOwnerName || cfg.myBdaName || "";
    fu1El.value = String(cfg.followUp1Hours || 168);
    otherEl.value = String(cfg.otherStageHours || 24);
    waTplEl.value = st.waRequestTemplate || DEFAULT_WA_TPL;
    renderDirectory(st.colleagueDirectory || {});

    if (st.monthlyLeadWeights && Object.keys(st.monthlyLeadWeights).length) {
      msgEl.textContent = `${Object.keys(st.monthlyLeadWeights).length} cohort weight(s) loaded.`;
    }

    chrome.runtime.sendMessage({ type: "CHECK_COMPANION_STATUS" }, (res) => {
      const standalone = !res || res.standaloneMode !== false;
      modeEl.textContent = standalone
        ? "Work Laptop Standalone (100% Local)"
        : "Personal PC Engine Linked (127.0.0.1:8765)";
    });
  }

  document.getElementById("btn-open-dashboard").addEventListener("click", () => {
    chrome.tabs.create({ url: chrome.runtime.getURL("dashboard.html") });
    window.close();
  });

  document.getElementById("btn-open-panel").addEventListener("click", async () => {
    try {
      const win = await chrome.windows.getCurrent();
      if (chrome.sidePanel && chrome.sidePanel.open) {
        await chrome.sidePanel.open({ windowId: win.id });
        window.close();
      }
    } catch (_) {}
  });

  document.getElementById("btn-save-cfg").addEventListener("click", async () => {
    const ownerVal = bdaEl.value.trim();
    const tatSettings = {
      defaultTatMode: presetEl.value || "AUTO",
      myBdaName: ownerVal,
      followUp1Hours: Math.max(1, parseInt(fu1El.value || "168", 10)),
      otherStageHours: Math.max(1, parseInt(otherEl.value || "24", 10))
    };
    await chrome.storage.local.set({
      tatSettings,
      myOwnerName: ownerVal,
      waRequestTemplate: waTplEl.value.trim() || DEFAULT_WA_TPL
    });
    msgEl.textContent = "✓ Saved local settings.";
  });

  document.getElementById("btn-add-col").addEventListener("click", async () => {
    const name = document.getElementById("col-name").value.trim();
    const digits = document.getElementById("col-phone").value.replace(/\D/g, "").slice(-10);
    if (!name || digits.length !== 10) {
      msgEl.textContent = "Enter colleague CRM name and 10-digit number.";
      return;
    }
    const st = await chrome.storage.local.get(["colleagueDirectory"]);
    const d = st.colleagueDirectory || {};
    d[name] = digits;
    await chrome.storage.local.set({ colleagueDirectory: d });
    document.getElementById("col-name").value = "";
    document.getElementById("col-phone").value = "";
    renderDirectory(d);
    msgEl.textContent = `✓ Saved ${name} locally.`;
  });

  document.getElementById("btn-exp-col").addEventListener("click", async () => {
    const st = await chrome.storage.local.get(["colleagueDirectory", "myOwnerName", "waRequestTemplate"]);
    const blob = new Blob([JSON.stringify(st, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "leapfar_colleague_directory.json";
    a.click();
    URL.revokeObjectURL(url);
  });

  const impColFile = document.getElementById("file-imp-col");
  document.getElementById("btn-imp-col").addEventListener("click", () => impColFile.click());
  impColFile.addEventListener("change", (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = async () => {
      try {
        const parsed = JSON.parse(String(r.result || "{}"));
        const incoming = parsed.colleagueDirectory || parsed;
        const st = await chrome.storage.local.get(["colleagueDirectory"]);
        const merged = Object.assign({}, st.colleagueDirectory || {}, incoming);
        await chrome.storage.local.set({ colleagueDirectory: merged });
        renderDirectory(merged);
        msgEl.textContent = "✓ Imported colleague directory.";
      } catch (_) {
        msgEl.textContent = "Invalid JSON file.";
      }
    };
    r.readAsText(f);
  });

  const impWeightsFile = document.getElementById("file-imp-weights");
  document.getElementById("btn-imp-weights").addEventListener("click", () => impWeightsFile.click());
  impWeightsFile.addEventListener("change", (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = async () => {
      try {
        const parsed = JSON.parse(String(r.result || "{}"));
        const weights = parsed.cohorts || parsed;
        await chrome.storage.local.set({ monthlyLeadWeights: weights });
        msgEl.textContent = `✓ Imported ${Object.keys(weights).length} cohort weight(s).`;
      } catch (_) {
        msgEl.textContent = "Invalid weights JSON.";
      }
    };
    r.readAsText(f);
  });

  // 2-Second Full Non-PII Setup Export / Import (Home PC <-> Work PC)
  const SETUP_PORTABLE_KEYS = [
    "tatSettings",
    "myOwnerName",
    "colleagueDirectory",
    "waRequestTemplate",
    "monthlyLeadWeights",
    "trackedFollowups",
    "hudCollapsed"
  ];

  async function buildPortableSetupObject() {
    const st = await chrome.storage.local.get(SETUP_PORTABLE_KEYS);
    return {
      leapfarSetupVersion: "2.1",
      exportedAt: new Date().toISOString(),
      tatSettings: st.tatSettings || { defaultTatMode: "AUTO", myBdaName: st.myOwnerName || "", followUp1Hours: 168, otherStageHours: 24 },
      myOwnerName: st.myOwnerName || "",
      colleagueDirectory: st.colleagueDirectory || {},
      waRequestTemplate: st.waRequestTemplate || DEFAULT_WA_TPL,
      monthlyLeadWeights: st.monthlyLeadWeights || {},
      trackedFollowups: st.trackedFollowups || {},
      hudCollapsed: Boolean(st.hudCollapsed)
    };
  }

  async function applyPortableSetupObject(parsed) {
    if (!parsed || typeof parsed !== "object") throw new Error("Invalid setup object");
    const toStore = {};
    if (parsed.tatSettings && typeof parsed.tatSettings === "object") toStore.tatSettings = parsed.tatSettings;
    if (typeof parsed.myOwnerName === "string") toStore.myOwnerName = parsed.myOwnerName.trim();
    if (parsed.colleagueDirectory && typeof parsed.colleagueDirectory === "object") {
      const cur = (await chrome.storage.local.get(["colleagueDirectory"])).colleagueDirectory || {};
      toStore.colleagueDirectory = Object.assign({}, cur, parsed.colleagueDirectory);
    }
    if (typeof parsed.waRequestTemplate === "string" && parsed.waRequestTemplate.trim()) {
      toStore.waRequestTemplate = parsed.waRequestTemplate.trim();
    }
    if (parsed.monthlyLeadWeights && typeof parsed.monthlyLeadWeights === "object") {
      toStore.monthlyLeadWeights = parsed.monthlyLeadWeights;
    }
    if (parsed.trackedFollowups && typeof parsed.trackedFollowups === "object") {
      const curFu = (await chrome.storage.local.get(["trackedFollowups"])).trackedFollowups || {};
      toStore.trackedFollowups = Object.assign({}, curFu, parsed.trackedFollowups);
    }
    if (typeof parsed.hudCollapsed === "boolean") toStore.hudCollapsed = parsed.hudCollapsed;

    await chrome.storage.local.set(toStore);
    chrome.runtime.sendMessage({ type: "REARM_ALL_FOLLOWUP_ALARMS" }, () => {});
    await initPopup();
    msgEl.textContent = "✓ Full setup imported & follow-up timers armed!";
  }

  // Expose helper on window for deterministic standalone Playwright round-trip verification
  window.__leapfarPortableSetup = {
    exportJson: buildPortableSetupObject,
    importJson: applyPortableSetupObject
  };

  document.getElementById("btn-export-setup").addEventListener("click", async () => {
    const payload = await buildPortableSetupObject();
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "leapfar_setup_bundle.json";
    a.click();
    URL.revokeObjectURL(url);
    msgEl.textContent = "✓ Exported full setup (.json).";
  });

  const impSetupFile = document.getElementById("file-import-setup");
  document.getElementById("btn-import-setup").addEventListener("click", () => impSetupFile.click());
  impSetupFile.addEventListener("change", (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = async () => {
      try {
        const parsed = JSON.parse(String(r.result || "{}"));
        await applyPortableSetupObject(parsed);
      } catch (_) {
        msgEl.textContent = "Invalid setup JSON file.";
      }
    };
    r.readAsText(f);
  });

  initPopup();
})();
