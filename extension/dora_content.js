/* LeapFar Dora Companion (`dora_content.js`) — Private Standalone Work-PC Suite v2
 * 1. On `/leads-tracker/lead/<LEAD_HASH>`: Renders a compact, draggable Shadow-DOM pill showing:
 *    - `Open in SuperLeap ↗` button + `Alt+O` shortcut (reuses/focuses SuperLeap tab, zero background fetch)
 *    - Locally cached non-PII status from `chrome.storage.local` (SuperLeap stage, TAT status, next follow-up alarm)
 * 2. On `/notifications`: Renders the 1-click `Mark All Read` procedural helper.
 * Strict DOM creation (`document.createElement` + `.textContent`).
 */
(() => {
  if (window.__LEAPFAR_DORA_READER_INIT__) return;
  window.__LEAPFAR_DORA_READER_INIT__ = true;

  const host = document.createElement("div");
  host.id = "leapfar-dora-shadow-host";
  host.style.cssText =
    "position:fixed;bottom:18px;right:18px;z-index:2147483640;pointer-events:none;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;";
  const shadow = host.attachShadow({ mode: "open" });

  function el(tag, className, textVal) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (textVal !== undefined && textVal !== null) n.textContent = String(textVal);
    return n;
  }

  const style = el("style");
  style.textContent = `
    :host { pointer-events: none; }
    .wrap {
      display: none;
      pointer-events: auto;
      align-items: center;
      gap: 8px;
      background: #0f172a;
      color: #f8fafc;
      border: 1px solid #16a34a;
      border-radius: 999px;
      padding: 6px 10px 6px 13px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.32);
      font-size: 12px;
      font-weight: 600;
      cursor: grab;
      user-select: none;
    }
    .wrap.show { display: inline-flex; }
    .wrap.collapsed { padding: 6px 9px; gap: 6px; }
    .wrap.collapsed .meta, .wrap.collapsed .btn-main { display: none; }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #16a34a;
      flex-shrink: 0;
    }
    .dot.running { background: #f59e0b; }
    .btn {
      background: #16a34a;
      color: #ffffff;
      border: none;
      border-radius: 999px;
      padding: 5px 12px;
      font-size: 11.5px;
      font-weight: 700;
      cursor: pointer;
      white-space: nowrap;
    }
    .btn:hover { background: #15803d; }
    .btn.stop { background: #dc2626; }
    .btn-mini {
      background: rgba(255,255,255,0.12);
      color: #cbd5e1;
      border: 1px solid rgba(255,255,255,0.22);
      border-radius: 999px;
      padding: 2px 7px;
      font-size: 11px;
      font-weight: 700;
      cursor: pointer;
    }
    .meta { color: #cbd5e1; font-size: 11.5px; white-space: nowrap; }
  `;
  shadow.appendChild(style);

  // Pill A: Dora Lead Tracker Reverse Switcher (`/leads-tracker/lead/<LEAD_HASH>`)
  const leadPill = el("div", "wrap");
  leadPill.setAttribute("data-testid", "leapfar-dora-lead-pill");
  const leadDot = el("span", "dot");
  const leadMetaText = el("span", "meta", "SuperLeap Status: --");
  leadMetaText.setAttribute("data-testid", "leapfar-dora-cached-status");
  const openSlBtn = el("button", "btn btn-main", "Open in SuperLeap ↗");
  openSlBtn.type = "button";
  openSlBtn.title = "Jump to matching SuperLeap record (Alt+O)";
  openSlBtn.setAttribute("data-testid", "leapfar-open-superleap-btn");
  const doraCollapseBtn = el("button", "btn-mini", "▾");
  doraCollapseBtn.type = "button";
  doraCollapseBtn.title = "Collapse / Expand pill (Alt+M)";
  doraCollapseBtn.setAttribute("data-testid", "leapfar-dora-collapse-btn");
  leadPill.appendChild(leadDot);
  leadPill.appendChild(leadMetaText);
  leadPill.appendChild(openSlBtn);
  leadPill.appendChild(doraCollapseBtn);
  shadow.appendChild(leadPill);

  // Pill B: Dora Notifications Auto-Read (`/notifications`)
  const notifWrap = el("div", "wrap");
  const notifDot = el("span", "dot");
  const notifLbl = el("span", "meta", "Dora Auto-Read");
  const notifBtn = el("button", "btn", "Mark All Read");
  notifBtn.type = "button";
  notifWrap.appendChild(notifDot);
  notifWrap.appendChild(notifLbl);
  notifWrap.appendChild(notifBtn);
  shadow.appendChild(notifWrap);

  document.documentElement.appendChild(host);

  function clampDoraIntoViewport() {
    if (!host.style.left || host.style.left === "auto") return;
    const rect = host.getBoundingClientRect();
    const w = Math.max(rect.width || 120, 60);
    const h = Math.max(rect.height || 36, 32);
    const maxL = Math.max(6, window.innerWidth - w - 8);
    const maxT = Math.max(6, window.innerHeight - h - 8);
    const curL = parseFloat(host.style.left) || 6;
    const curT = parseFloat(host.style.top) || 6;
    host.style.left = `${Math.min(maxL, Math.max(6, curL))}px`;
    host.style.top = `${Math.min(maxT, Math.max(6, curT))}px`;
  }

  chrome.storage.local.get(["doraHudPosition", "doraHudCollapsed"]).then((st) => {
    if (st.doraHudCollapsed) {
      leadPill.classList.add("collapsed");
      doraCollapseBtn.textContent = "▸";
    }
    if (st.doraHudPosition && typeof st.doraHudPosition.left === "number") {
      host.style.right = "auto";
      host.style.bottom = "auto";
      host.style.left = `${st.doraHudPosition.left}px`;
      host.style.top = `${st.doraHudPosition.top}px`;
      clampDoraIntoViewport();
    }
  }).catch(() => {});

  doraCollapseBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const isCol = leadPill.classList.toggle("collapsed");
    doraCollapseBtn.textContent = isCol ? "▸" : "▾";
    chrome.storage.local.set({ doraHudCollapsed: isCol }).catch(() => {});
    setTimeout(clampDoraIntoViewport, 20);
  });

  // Draggable support with persistent storage & viewport clamping
  let dragOffset = null;
  let movedDuringDrag = false;
  host.addEventListener("mousedown", (e) => {
    const path = e.composedPath ? e.composedPath() : [];
    if (path.some((n) => n && n.tagName === "BUTTON")) return;
    const r = host.getBoundingClientRect();
    dragOffset = { x: e.clientX - r.left, y: e.clientY - r.top };
    movedDuringDrag = false;
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragOffset) return;
    movedDuringDrag = true;
    host.style.right = "auto";
    host.style.bottom = "auto";
    host.style.left = `${Math.max(6, e.clientX - dragOffset.x)}px`;
    host.style.top = `${Math.max(6, e.clientY - dragOffset.y)}px`;
  });
  window.addEventListener("mouseup", () => {
    if (dragOffset && movedDuringDrag) {
      clampDoraIntoViewport();
      chrome.storage.local.set({
        doraHudPosition: {
          left: parseFloat(host.style.left) || 12,
          top: parseFloat(host.style.top) || 12
        }
      }).catch(() => {});
    }
    dragOffset = null;
  });
  window.addEventListener("resize", clampDoraIntoViewport);

  function extractDoraLeadHash() {
    const m = (window.location.pathname || "").match(/\/leads-tracker\/lead\/([A-Za-z0-9_-]{3,})/);
    return m ? m[1] : "";
  }

  function switchToSuperleap() {
    const h = extractDoraLeadHash();
    if (!h) return;
    chrome.runtime.sendMessage({
      type: "SWITCH_PORTAL",
      leadHash: h,
      targetPortal: "superleap"
    });
  }

  openSlBtn.addEventListener("click", switchToSuperleap);

  window.addEventListener("keydown", (e) => {
    if (e.altKey && (e.key === "o" || e.key === "O")) {
      const h = extractDoraLeadHash();
      if (h) {
        e.preventDefault();
        switchToSuperleap();
      }
    }
  });

  async function refreshDoraLeadCachedStatus() {
    const h = extractDoraLeadHash();
    if (!h) {
      leadPill.classList.remove("show");
      return;
    }
    leadPill.classList.add("show");
    const st = await chrome.storage.local.get(["leadStatusCache", "trackedFollowups"]);
    const cached = (st.leadStatusCache || {})[h] || null;
    const fu = (st.trackedFollowups || {})[h] || null;

    const parts = [];
    if (cached && cached.stage) parts.push(`SL: ${cached.stage}`);
    if (cached && cached.tatStatusText) parts.push(cached.tatStatusText);
    if (fu && fu.status === "pending" && fu.dueAtEpochMs) {
      const dtStr = new Date(fu.dueAtEpochMs).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      parts.push(`⏰ ${dtStr}`);
    }
    leadMetaText.textContent = parts.length ? parts.join(" • ") : `Lead ${h.slice(-8)} (No cached SL state yet)`;
  }

  chrome.storage.onChanged.addListener((_changes, area) => {
    if (area === "local") refreshDoraLeadCachedStatus().catch(() => {});
  });

  let running = false;
  let stopRequested = false;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function readBellUnread() {
    const bell = document.querySelector('button[title="Notifications"]');
    const aria = bell ? bell.getAttribute("aria-label") || "" : "";
    const m = aria.match(/(\d+)\s*unread/i);
    return m ? parseInt(m[1], 10) : null;
  }

  function updateVisibility() {
    const path = window.location.pathname || "";
    if (/\/leads-tracker\/lead\//i.test(path)) {
      notifWrap.classList.remove("show");
      refreshDoraLeadCachedStatus().catch(() => {});
      return;
    }
    leadPill.classList.remove("show");
    if (/\/notifications\b/i.test(path)) {
      notifWrap.classList.add("show");
      if (!running) {
        const rem = readBellUnread();
        notifLbl.textContent = rem !== null ? `Dora Unread: ${rem}` : "Dora Auto-Read";
        notifBtn.textContent = rem === 0 ? "All Caught Up" : "Mark All Read";
        notifBtn.className = "btn";
        notifDot.className = "dot";
      }
    } else {
      notifWrap.classList.remove("show");
    }
  }

  async function runAutoReadLoop() {
    if (running) {
      stopRequested = true;
      notifBtn.textContent = "Stopping...";
      return;
    }
    running = true;
    stopRequested = false;
    notifDot.className = "dot running";
    notifBtn.className = "btn stop";
    notifBtn.textContent = "Stop";

    const navBtns = Array.from(document.querySelectorAll('nav[aria-label="Notification filters"] button'));
    const unreadBtn = navBtns.find((b) => /^unread\b/i.test((b.innerText || "").trim()));
    if (unreadBtn && unreadBtn.getAttribute("aria-current") !== "page") {
      unreadBtn.click();
      await sleep(700);
    }

    const clickedSet = new WeakSet();
    let totalClicked = 0;
    let idleRounds = 0;

    while (!stopRequested) {
      const btns = Array.from(document.querySelectorAll('button[aria-label="Mark as read"]')).filter(
        (b) => !clickedSet.has(b)
      );
      const batch = btns.slice(0, 10);
      if (batch.length > 0) {
        idleRounds = 0;
        for (const b of batch) {
          if (stopRequested) break;
          if (!b.isConnected) continue;
          clickedSet.add(b);
          b.click();
          totalClicked += 1;
          await sleep(45);
        }
        const rem = readBellUnread();
        notifLbl.textContent = `Cleared ${totalClicked}${rem !== null ? ` • Left: ${rem}` : ""}`;
        await sleep(600);
      } else {
        idleRounds += 1;
        const rem = readBellUnread();
        if (rem === 0) break;
        if (idleRounds === 2) {
          const rf = document.querySelector('button[aria-label="Refresh"]');
          if (rf) rf.click();
          await sleep(1100);
        } else if (idleRounds >= 5) {
          break;
        } else {
          await sleep(650);
        }
      }
    }

    const rfFinal = document.querySelector('button[aria-label="Refresh"]');
    if (rfFinal) rfFinal.click();
    await sleep(900);

    running = false;
    stopRequested = false;
    const finalRem = readBellUnread();
    notifDot.className = "dot";
    notifBtn.className = "btn";
    notifBtn.textContent = finalRem === 0 ? "All Caught Up" : "Mark All Read";
    notifLbl.textContent = `Done (+${totalClicked} read${finalRem !== null ? ` • Left: ${finalRem}` : ""})`;
  }

  notifBtn.addEventListener("click", runAutoReadLoop);
  updateVisibility();
  setInterval(updateVisibility, 1500);
})();
