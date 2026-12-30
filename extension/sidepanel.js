/**
 * LeapFar Unified Side Panel Controller (`sidepanel.js`) — Private Work-PC Suite v2
 *   - Sorted My Follow-Ups & Tracked Leads (Overdue -> Due Today -> Upcoming -> Recently Viewed)
 *   - 1-Click SL ↗, Dora ↗, Snooze (+1h), and ✓ Done per row
 *   - 1-Click Open in Dora ↗ & Request Lead (WA) for active tab
 *   - 3-Block Context View (100% standalone resilient)
 */
(function () {
  function el(tag, className, textVal) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textVal !== undefined && textVal !== null) node.textContent = String(textVal);
    return node;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function extractHashFromUrl(urlStr) {
    if (!urlStr) return "";
    const m1 = String(urlStr).match(/\/lead\/records\/([A-Za-z0-9_-]{3,})/);
    if (m1) return m1[1];
    const m2 = String(urlStr).match(/\/leads-tracker\/lead\/([A-Za-z0-9_-]{3,})/);
    if (m2) return m2[1];
    return "";
  }

  async function resolveActiveLeadInfo() {
    const st = await chrome.storage.local.get(["activeLeadContext", "leadStatusCache"]);
    let hash = (st.activeLeadContext && st.activeLeadContext.leadHash) || "";
    try {
      const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      if (tabs && tabs[0] && tabs[0].url) {
        const fromTab = extractHashFromUrl(tabs[0].url);
        if (fromTab) hash = fromTab;
      }
    } catch (_) {}
    const cached = (hash && st.leadStatusCache && st.leadStatusCache[hash]) || {};
    return {
      leadHash: hash,
      label: cached.label || (st.activeLeadContext && st.activeLeadContext.leadName) || hash || "Lead",
      stage: cached.stage || (st.activeLeadContext && st.activeLeadContext.stage) || "Follow-up",
      ownerName: cached.ownerName || (st.activeLeadContext && st.activeLeadContext.ownerName) || "",
      tatStatusText: cached.tatStatusText || "out of TAT"
    };
  }

  function computePresetEpoch(code) {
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

  function classifyFollowupBucket(dueEpochMs, nowMs) {
    if (dueEpochMs <= nowMs) {
      return { rank: 1, badgeText: "OVERDUE", badgeCls: "fu-badge b-overdue" };
    }
    const endOfToday = new Date(nowMs);
    endOfToday.setHours(23, 59, 59, 999);
    if (dueEpochMs <= endOfToday.getTime()) {
      return { rank: 2, badgeText: "DUE TODAY", badgeCls: "fu-badge b-today" };
    }
    return { rank: 3, badgeText: "UPCOMING", badgeCls: "fu-badge b-upcoming" };
  }

  async function renderFollowupsList() {
    const listEl = document.getElementById("followups-list");
    clearChildren(listEl);
    const st = await chrome.storage.local.get(["trackedFollowups", "recentlyViewedLeads"]);
    const map = st.trackedFollowups || {};
    const nowMs = Date.now();

    const pendingItems = Object.values(map)
      .filter((x) => x && x.leadHash && x.status === "pending")
      .map((x) => {
        const b = classifyFollowupBucket(Number(x.dueAtEpochMs || nowMs), nowMs);
        return Object.assign({}, x, b);
      })
      .sort((a, b) => (a.rank !== b.rank ? a.rank - b.rank : (a.dueAtEpochMs || 0) - (b.dueAtEpochMs || 0)));

    document.getElementById("fu-count-lbl").textContent = `${pendingItems.length} Pending`;

    const trackedSet = new Set(pendingItems.map((x) => x.leadHash));
    const recents = (Array.isArray(st.recentlyViewedLeads) ? st.recentlyViewedLeads : [])
      .filter((r) => r && r.leadHash && !trackedSet.has(r.leadHash))
      .slice(0, 6)
      .map((r) => ({
        leadHash: r.leadHash,
        label: r.label || r.leadHash,
        stage: r.stage || "Viewed",
        dueAtEpochMs: null,
        note: "",
        rank: 4,
        badgeText: "RECENT",
        badgeCls: "fu-badge b-recent"
      }));

    const combined = pendingItems.concat(recents);
    if (!combined.length) {
      listEl.appendChild(el("div", "fu-note", "No tracked follow-ups yet. Open a lead and click +15m / +1h / Tmrw 11 AM."));
      return;
    }

    combined.forEach((item) => {
      const card = el("div", "fu-card");
      card.setAttribute("data-testid", "followup-row");
      card.setAttribute("data-lead-hash", item.leadHash);
      card.setAttribute("data-bucket", item.badgeText);

      const top = el("div", "fu-top");
      top.appendChild(el("span", "", `${item.label || item.leadHash} (${item.stage || "Lead"})`));
      top.appendChild(el("span", item.badgeCls, item.badgeText));
      card.appendChild(top);

      const dueTxt = item.dueAtEpochMs
        ? new Date(item.dueAtEpochMs).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
        : "Recently viewed";
      card.appendChild(el("div", "fu-note", item.note ? `${dueTxt} — ${item.note}` : dueTxt));

      const acts = el("div", "fu-actions");
      const btnSl = el("button", "mini-act", "SL ↗");
      btnSl.type = "button";
      btnSl.addEventListener("click", () => {
        chrome.runtime.sendMessage({ type: "SWITCH_PORTAL", leadHash: item.leadHash, targetPortal: "superleap" });
      });

      const btnDora = el("button", "mini-act", "Dora ↗");
      btnDora.type = "button";
      btnDora.addEventListener("click", () => {
        chrome.runtime.sendMessage({ type: "SWITCH_PORTAL", leadHash: item.leadHash, targetPortal: "dora" });
      });

      acts.appendChild(btnSl);
      acts.appendChild(btnDora);

      if (item.rank <= 3) {
        const btnSnooze = el("button", "mini-act", "Snooze (+1h)");
        btnSnooze.type = "button";
        btnSnooze.addEventListener("click", () => {
          chrome.runtime.sendMessage({ type: "SNOOZE_FOLLOWUP_TIMER", leadHash: item.leadHash, deltaMs: 3600000 }, () => {
            renderFollowupsList();
          });
        });

        const btnDone = el("button", "mini-act", "✓ Done");
        btnDone.type = "button";
        btnDone.addEventListener("click", () => {
          chrome.runtime.sendMessage({ type: "COMPLETE_FOLLOWUP_TIMER", leadHash: item.leadHash }, () => {
            renderFollowupsList();
          });
        });
        acts.appendChild(btnSnooze);
        acts.appendChild(btnDone);
      }

      card.appendChild(acts);
      listEl.appendChild(card);
    });
  }

  function renderDigest(digest, standaloneMode) {
    const modeBadge = document.getElementById("mode-indicator");
    if (modeBadge) {
      modeBadge.textContent = standaloneMode ? "Standalone Mode" : "Daemon Connected";
    }

    const snap = digest.lead_snapshot || {};
    document.getElementById("snap-source").textContent = snap.source || "SuperLeap + Dora";
    document.getElementById("snap-name").textContent = snap.name || "Learner";
    document.getElementById("snap-attempts").textContent = `${snap.attempts || 0} • ${snap.last_contact || "Recent"}`;
    document.getElementById("snap-role").textContent = snap.role_background || "--";
    document.getElementById("snap-program").textContent = snap.target_program || "--";
    document.getElementById("sync-badge").textContent = standaloneMode
      ? "Local Browser Storage (Zero Backend)"
      : `Key: ${digest.canonical_key || "local"} • ${digest.cache_hit ? "SQLite Cache Hit" : "Fresh Synthesis"}`;

    const ulBullets = document.getElementById("digest-bullets");
    clearChildren(ulBullets);
    (digest.history_digest && digest.history_digest.bullets ? digest.history_digest.bullets : [])
      .slice(0, 4)
      .forEach((b) => {
        ulBullets.appendChild(el("li", "", b));
      });

    const dnaBox = document.getElementById("dna-container");
    clearChildren(dnaBox);
    const dnaList = (digest.history_digest && digest.history_digest.do_not_ask_again) || [];
    dnaBox.appendChild(el("div", "", "🚫 Do Not Ask Again: " + (dnaList.join(" | ") || "None")));

    const citeRow = document.getElementById("cite-chips");
    const citePreview = document.getElementById("cite-preview");
    clearChildren(citeRow);
    const citations = (digest.history_digest && digest.history_digest.citations) || [];
    citations.forEach((c, idx) => {
      const btn = el("button", "cite-chip", c.label || `[Note ${idx + 1}]`);
      btn.type = "button";
      btn.addEventListener("click", () => {
        const matchBullet = (digest.history_digest.bullets || [])[idx] || "";
        citePreview.textContent = `${c.source || "CRM"} (${c.date || "Recent"}): ${matchBullet}`;
        citePreview.style.display = "block";
      });
      citeRow.appendChild(btn);
    });

    const strat = digest.pitch_strategy || {};
    document.getElementById("strat-blocker").textContent = "Primary Blocker: " + (strat.primary_blocker || "--");
    const ulAngles = document.getElementById("strat-angles");
    clearChildren(ulAngles);
    (strat.pitch_angles || []).forEach((ang) => {
      ulAngles.appendChild(el("li", "", ang));
    });
    document.getElementById("strat-next").textContent = "Next Outcome: " + (strat.recommended_next_step || "--");
  }

  function loadLeadContext() {
    chrome.runtime.sendMessage({ type: "GET_LEAD_CONTEXT" }, (res) => {
      if (res && res.ok && res.digest) {
        renderDigest(res.digest, Boolean(res.standaloneMode));
      }
    });
    renderFollowupsList().catch(() => {});
  }

  document.querySelectorAll("button[data-fu]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const info = await resolveActiveLeadInfo();
      if (!info.leadHash) return;
      const noteEl = document.getElementById("sp-fu-note");
      chrome.runtime.sendMessage(
        {
          type: "SET_FOLLOWUP_TIMER",
          leadHash: info.leadHash,
          label: info.label,
          stage: info.stage,
          dueAtEpochMs: computePresetEpoch(btn.getAttribute("data-fu")),
          note: noteEl ? noteEl.value.trim() : ""
        },
        () => {
          if (noteEl) noteEl.value = "";
          renderFollowupsList();
        }
      );
    });
  });

  document.getElementById("sp-open-dora").addEventListener("click", async () => {
    const info = await resolveActiveLeadInfo();
    if (!info.leadHash) return;
    chrome.runtime.sendMessage({ type: "SWITCH_PORTAL", leadHash: info.leadHash, targetPortal: "dora" });
  });

  document.getElementById("sp-wa-req").addEventListener("click", async () => {
    const info = await resolveActiveLeadInfo();
    if (!info.leadHash || !info.ownerName) return;
    chrome.runtime.sendMessage(
      {
        type: "BUILD_WA_LEAD_REQUEST",
        leadHash: info.leadHash,
        ownerName: info.ownerName,
        stage: info.stage,
        tatStatusText: info.tatStatusText,
        openTab: true
      },
      async (res) => {
        if (res && res.ok && !res.mapped && res.message) {
          try {
            await navigator.clipboard.writeText(res.message);
          } catch (_) {}
        }
      }
    );
  });

  chrome.storage.onChanged.addListener((_changes, area) => {
    if (area === "local") renderFollowupsList().catch(() => {});
  });

  const dashBtn = document.getElementById("btn-open-dash");
  if (dashBtn) {
    dashBtn.addEventListener("click", () => {
      chrome.tabs.create({ url: chrome.runtime.getURL("dashboard.html") });
    });
  }
  document.getElementById("btn-refresh").addEventListener("click", loadLeadContext);
  loadLeadContext();
})();
