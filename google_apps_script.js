/**
 * ============================================================================
 * LEAPFAR x DORA — MULTI-REP GOOGLE SHEETS WEBHOOK (Google Apps Script)
 * ============================================================================
 * Deploy under your office Google account:
 *   Extensions -> Apps Script -> Deploy -> New deployment -> Web app
 *   Execute as: Me | Who has access: Anyone (protected by WEBHOOK_SECRET)
 *
 * Set Script Properties (Project Settings -> Script Properties) OR pass `sheet_id` in payload:
 *   - FOLLOW_UPS_SHEET_ID : Spreadsheet ID of the office `Follow Ups` Google Sheet
 *   - WEBHOOK_SECRET      : Must match WEBHOOK_SECRET in `.env`
 *   - PERSONAL_SHEET_ID   : (Optional legacy Personal Lead Tracker sheet ID)
 *   - TEAM_MASTER_SHEET_ID: (Optional legacy Team Master VC sheet ID)
 *
 * Preserves existing manual rows in primary rep tab (header row 5) and secondary rep tab (header row 1),
 * deduplicating upserts by normalized Lead CRM Link / Lead ID.
 */

function getProp_(key, fallback) {
  try {
    const val = PropertiesService.getScriptProperties().getProperty(key);
    if (val && String(val).trim()) return String(val).trim();
  } catch (e) {}
  return fallback || "";
}

const DEFAULT_WEBHOOK_SECRET = "CHANGE_ME_TO_MATCH_YOUR_ENV_WEBHOOK_SECRET";
const PERSONAL_TAB_NAME = "Leads";
const TEAM_MASTER_TAB_NAME = "Sheet1";

function jsonOut_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function normalizeLeadKey_(rawLink, rawName) {
  const link = String(rawLink || "").trim().toLowerCase().split("?")[0].split("#")[0].replace(/\/+$/, "");
  if (link) {
    const m = link.match(/\/(?:records|leads?)\/([a-z0-9_-]{4,})$/i);
    return m ? ("id:" + m[1].toLowerCase()) : ("url:" + link);
  }
  const nm = String(rawName || "").trim().toLowerCase().replace(/\s+/g, " ");
  return nm ? ("name:" + nm) : "";
}

function doGet(e) {
  return jsonOut_({
    status: "ok",
    message: "LeapFar x Dora Multi-Rep Google Sheets Webhook is live.",
    timestamp: new Date().toISOString()
  });
}

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents);
    const expectedSecret = getProp_("WEBHOOK_SECRET", DEFAULT_WEBHOOK_SECRET);

    if (
      !expectedSecret ||
      expectedSecret === DEFAULT_WEBHOOK_SECRET ||
      data.secret !== expectedSecret
    ) {
      return jsonOut_({ status: "error", message: "Unauthorized: Invalid or unconfigured WEBHOOK_SECRET" });
    }

    if (data.action === "sync_rep_bundle") {
      return jsonOut_(handleRepBundleSync_(data));
    }
    if (data.action === "upsert_primary_leads" || data.action === "upsert_rep_leads") {
      return jsonOut_(handleUpsertPrimaryLeads_(data));
    }
    if (data.action === "upsert_radar_leads") {
      return jsonOut_(handleUpsertRadarLeads_(data));
    }
    if (data.action === "append_connected_log") {
      return jsonOut_(handleAppendConnectedLog_(data));
    }
    if (data.action === "append_sync_log") {
      return jsonOut_(handleAppendSyncLog_(data));
    }

    return jsonOut_(handleLegacyDispositionLog_(data));
  } catch (err) {
    return jsonOut_({ status: "error", message: err.toString() });
  }
}

/**
 * Multi-Rep Sync into the shared `Follow Ups` Google Sheet (isolated per rep)
 */
function handleRepBundleSync_(data) {
  const sheetId = String(data.sheet_id || getProp_("FOLLOW_UPS_SHEET_ID", "")).trim();
  if (!sheetId) {
    throw new Error("Missing FOLLOW_UPS_SHEET_ID (set in Script Properties or `.env`).");
  }
  const primaryRep = getProp_("PRIMARY_REP_NAME", "PrimaryRep");
  const repName = String(data.rep_name || primaryRep).trim();
  const followupTabName = String(data.followup_tab || repName).trim();
  const queueTabName = String(data.queue_tab || (repName + "_Queue")).trim();
  const headerRow = Number(data.header_row || (repName.toLowerCase() === primaryRep.toLowerCase() ? 5 : 1));

  const ss = SpreadsheetApp.openById(sheetId);

  // 1. Upsert Follow-Ups into rep's existing tab — NEVER delete manual rows!
  const followupsRes = upsertRepFollowups_(ss, followupTabName, headerRow, repName, data.followups || []);

  // 2. Refresh isolated Priority Queue tab (`<Rep>_Queue`)
  const queueCount = refreshRepQueueTab_(ss, queueTabName, data.queue_rows || []);

  // 3. Upsert daily roll-up row per `(Date, Rep)` in `Team_Calling_Stats`
  const statsUpdated = upsertCallingStats_(ss, data.calling_stats || null);

  // 4. Append new verifiable entries into `Audit_Action_Log` (filterable by `Rep`)
  const auditAppended = appendAuditActionLog_(ss, data.audit_rows || []);

  return {
    status: "ok",
    rep_name: repName,
    followup_tab: followupTabName,
    queue_tab: queueTabName,
    followups_inserted: followupsRes.inserted,
    followups_updated: followupsRes.updated,
    queue_rows_written: queueCount,
    stats_updated: statsUpdated,
    audit_rows_appended: auditAppended
  };
}

function upsertRepFollowups_(ss, tabName, headerRow, repName, rows) {
  if (!rows || !rows.length) return { inserted: 0, updated: 0 };

  let sheet = ss.getSheetByName(tabName);
  const isPrimaryLayout = headerRow === 5 || repName.toLowerCase() === getProp_("PRIMARY_REP_NAME", "PrimaryRep").toLowerCase();
  const linkColIdx = isPrimaryLayout ? 2 : 0; // 0-based: Col C (index 2) for 8-col layout, Col A (index 0) for 5-col layout
  const nameColIdx = isPrimaryLayout ? 0 : 1; // 0-based: Col A (index 0) for 8-col layout, Col B (index 1) for 5-col layout

  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    const defaultHeaders = isPrimaryLayout
      ? ["Lead Name", "Contact Number", "Lead CRM Link", "Product", "Lead Pain Points & Notes", "Pitch & Discussion Points", "Next Step", "Status"]
      : ["Lead Link", "Lead Name", "Lead Number", "Comments", "Next Step"];
    sheet.getRange(headerRow, 1, 1, defaultHeaders.length).setValues([defaultHeaders]).setFontWeight("bold");
  }

  const lastRow = sheet.getLastRow();
  const numCols = isPrimaryLayout ? 8 : 5;
  const existingMap = {};

  if (lastRow > headerRow) {
    const existingVals = sheet.getRange(headerRow + 1, 1, lastRow - headerRow, numCols).getValues();
    for (let i = 0; i < existingVals.length; i++) {
      const key = normalizeLeadKey_(existingVals[i][linkColIdx], existingVals[i][nameColIdx]);
      if (key) {
        existingMap[key] = headerRow + 1 + i; // 1-based sheet row
      }
    }
  }

  let inserted = 0;
  let updated = 0;

  for (let i = 0; i < rows.length; i++) {
    const item = rows[i];
    const values = isPrimaryLayout
      ? [
          item.lead_name || "",
          item.contact_number || "",
          item.lead_url || "",
          item.product || "",
          item.pain_points_notes || "",
          item.pitch_points || "",
          item.next_step || "",
          item.status || "Follow-Up Due"
        ]
      : [
          item.lead_url || "",
          item.lead_name || "",
          item.contact_number || "",
          item.comments || "",
          item.next_step || ""
        ];

    const key = normalizeLeadKey_(item.lead_url, item.lead_name);
    if (key && existingMap[key]) {
      const targetRow = existingMap[key];
      const curRowVals = sheet.getRange(targetRow, 1, 1, numCols).getValues()[0];
      // Preserve manual notes already typed by rep; only fill blanks or update Next Step / Status
      const merged = curRowVals.map(function (oldVal, idx) {
        const oldStr = String(oldVal || "").trim();
        const newStr = String(values[idx] || "").trim();
        if (!oldStr && newStr) return newStr;
        if (isPrimaryLayout && (idx === 6 || idx === 7) && newStr) return newStr;
        if (!isPrimaryLayout && idx === 4 && newStr) return newStr;
        return oldVal;
      });
      sheet.getRange(targetRow, 1, 1, numCols).setValues([merged]);
      updated++;
    } else {
      const nextRow = Math.max(sheet.getLastRow() + 1, headerRow + 1);
      sheet.getRange(nextRow, 1, 1, numCols).setValues([values]);
      if (key) existingMap[key] = nextRow;
      inserted++;
    }
  }

  return { inserted: inserted, updated: updated };
}

function refreshRepQueueTab_(ss, queueTabName, queueRows) {
  const headers = [
    "Priority",
    "Bucket",
    "Lead Name",
    "Lead CRM Link",
    "Source",
    "Action Reason / Context Summary",
    "TAT / Due Time",
    "Last Call Outcome",
    "Status"
  ];
  let sheet = ss.getSheetByName(queueTabName);
  if (!sheet) {
    sheet = ss.insertSheet(queueTabName);
  }
  sheet.clearContents();
  sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");

  if (!queueRows || !queueRows.length) return 0;

  const matrix = queueRows.map(function (r) {
    return [
      r.priority || "P3",
      r.bucket || "Warm",
      r.lead_name || "",
      r.lead_url || "",
      r.source || "Bot",
      r.reason || "",
      r.due_time || "",
      r.last_outcome || "",
      r.status || "OPEN"
    ];
  });
  sheet.getRange(2, 1, matrix.length, headers.length).setValues(matrix);
  return matrix.length;
}

function upsertCallingStats_(ss, stats) {
  if (!stats || !stats.date || !stats.rep) return false;
  const tabName = "Team_Calling_Stats";
  const headers = [
    "Date",
    "Rep",
    "Total Dials",
    "Connects (>30s)",
    "Auto-DNPs Marked",
    "Fresh Leads Acquired",
    "Follow-Ups Due",
    "Follow-Ups Completed",
    "VCs Booked",
    "Dora Notifs Found",
    "Dora Notifs Marked Read",
    "Dora Verified Unread=0",
    "Bot Uptime / Last Sync"
  ];
  let sheet = ss.getSheetByName(tabName);
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");
  }

  const rowVals = [
    stats.date,
    stats.rep,
    Number(stats.total_dials || 0),
    Number(stats.connects_gt30 || 0),
    Number(stats.auto_dnps_marked || 0),
    Number(stats.fresh_leads_acquired || 0),
    Number(stats.followups_due || 0),
    Number(stats.followups_completed || 0),
    Number(stats.vcs_booked || 0),
    Number(stats.dora_notifs_found || 0),
    Number(stats.dora_notifs_marked_read || 0),
    stats.dora_verified_zero_unread ? "YES" : "NO",
    stats.bot_uptime_last_sync || new Date().toISOString()
  ];

  const lastRow = sheet.getLastRow();
  if (lastRow > 1) {
    const keys = sheet.getRange(2, 1, lastRow - 1, 2).getValues();
    for (let i = 0; i < keys.length; i++) {
      const dStr = String(keys[i][0] instanceof Date ? Utilities.formatDate(keys[i][0], Session.getScriptTimeZone(), "yyyy-MM-dd") : keys[i][0]).trim();
      const rStr = String(keys[i][1] || "").trim().toLowerCase();
      if (dStr === String(stats.date).trim() && rStr === String(stats.rep).trim().toLowerCase()) {
        sheet.getRange(2 + i, 1, 1, headers.length).setValues([rowVals]);
        return true;
      }
    }
  }
  sheet.appendRow(rowVals);
  return true;
}

function appendAuditActionLog_(ss, auditRows) {
  if (!auditRows || !auditRows.length) return 0;
  const tabName = "Audit_Action_Log";
  const headers = [
    "Timestamp",
    "Rep",
    "Source",
    "Event Type",
    "Lead Name",
    "Lead ID / Link",
    "Notification / Intelligence Summary",
    "Action Needed",
    "Verification Status"
  ];
  let sheet = ss.getSheetByName(tabName);
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");
  }

  const matrix = auditRows.map(function (r) {
    return [
      r.timestamp || new Date().toISOString(),
      r.rep || getProp_("PRIMARY_REP_NAME", "PrimaryRep"),
      r.source || "Dora",
      r.event_type || "DORA_NOTIF",
      r.lead_name || "",
      r.lead_link_or_id || "",
      r.summary || "",
      r.action_needed || "NO",
      r.verification_status || "VERIFIED"
    ];
  });
  const startRow = sheet.getLastRow() + 1;
  sheet.getRange(startRow, 1, matrix.length, headers.length).setValues(matrix);
  return matrix.length;
}

/**
 * Legacy single-disposition webhook handler (preserved 100% for existing SuperLeap flows)
 */
function handleLegacyDispositionLog_(data) {
  const now = new Date();
  const personalSheetId = getProp_("PERSONAL_SHEET_ID", "");
  const teamMasterSheetId = getProp_("TEAM_MASTER_SHEET_ID", "");
  let personalLogged = false;
  let masterUpdated = false;

  if (personalSheetId) {
    const personalSS = SpreadsheetApp.openById(personalSheetId);
    let personalSheet = personalSS.getSheetByName(PERSONAL_TAB_NAME);
    if (!personalSheet) {
      personalSheet = personalSS.insertSheet(PERSONAL_TAB_NAME);
      personalSheet.appendRow([
        "Timestamp", "Lead Name", "Phone", "SuperLeap Link",
        "Disposition", "Follow-Up Time", "VC Booked", "CRM Website Notes", "Personal Context Notes"
      ]);
      personalSheet.getRange(1, 1, 1, 9).setFontWeight("bold");
    }
    personalSheet.appendRow([
      now,
      data.lead_name || "Unknown Lead",
      data.lead_phone || "",
      data.lead_url || "",
      data.disposition || "",
      data.follow_up_date || "",
      data.is_vc_booked ? ("YES (" + (data.vc_time || "Booked") + ")") : "NO",
      data.crm_notes || "",
      data.personal_notes || ""
    ]);
    personalLogged = true;
  }

  if (data.is_vc_booked === true && teamMasterSheetId) {
    const masterSS = SpreadsheetApp.openById(teamMasterSheetId);
    const masterSheet = masterSS.getSheetByName(TEAM_MASTER_TAB_NAME);
    if (!masterSheet) {
      throw new Error("Could not find tab '" + TEAM_MASTER_TAB_NAME + "' in Team Master Sheet.");
    }
    if (masterSheet.getLastRow() === 0) {
      masterSheet.appendRow(["Lead Name", "Lead Link", "VC Time"]);
      masterSheet.getRange(1, 1, 1, 3).setFontWeight("bold");
    }
    masterSheet.appendRow([
      data.lead_name || "",
      data.lead_url || "",
      data.vc_time || data.follow_up_date || ""
    ]);
    masterUpdated = true;
  }

  return { status: "ok", personal_logged: personalLogged, master_logged: masterUpdated };
}

/* ============================================================================
 * OFFICE-HOURS PIPELINE SYNC, RADAR & CONNECTED LOG
 *   - Strict guard: NEVER writes to protected/secondary rep tabs.
 *   - Preserves all formula columns (`Lead Hash`, `Dora Link`, TAT formulas, `Prospect Verdict`).
 * ============================================================================ */
function assertTabAllowed_(tabName) {
  const clean = String(tabName || "").trim();
  const low = clean.toLowerCase();
  const forbiddenRaw = getProp_("FORBIDDEN_SHEET_TABS", "SecondaryRep");
  const forbidden = forbiddenRaw.split(",").map(function (s) { return s.trim().toLowerCase(); }).filter(Boolean);
  if (!clean || forbidden.some(function (f) { return low === f || low.indexOf(f + "_") === 0; })) {
    throw new Error("Forbidden: sync strictly rejects writes targeting protected peer tabs.");
  }
  return clean;
}

function getDoraLeadBaseUrl_() {
  return getProp_("DORA_BASE_URL", "<DORA_BASE_URL>").replace(/\/+$/, "") + "/leads-tracker/lead/";
}

function openFollowUpsSpreadsheet_(data) {
  const sheetId = String((data && data.sheet_id) || getProp_("FOLLOW_UPS_SHEET_ID", "")).trim();
  if (!sheetId) {
    throw new Error("Missing FOLLOW_UPS_SHEET_ID (set in Script Properties or `.env`).");
  }
  return SpreadsheetApp.openById(sheetId);
}

function extractHashFromUrl_(urlStr) {
  const s = String(urlStr || "").trim().split("?")[0].split("#")[0].replace(/\/+$/, "");
  const m = s.match(/\/(?:lead\/records|leads-tracker\/lead|records|leads?)\/([A-Za-z0-9_-]{3,})$/i);
  return m ? m[1] : "";
}

/**
 * 1. `upsert_primary_leads` — Upserts by Lead Hash into primary rep's tab:
 *    - Never overwrites existing formula cells (`Lead Hash`, `Dora Link`).
 *    - Never overwrites already-populated manual columns (`Pain Points & Call Notes`, `Next Pitch / Action`, `Prospect Verdict`).
 *    - Updates CRM-driven columns (`Current Stage`, `Quality Signals`, `TAT Status`, `Last Bot Sync`).
 */
function handleUpsertPrimaryLeads_(data) {
  const tabName = assertTabAllowed_(data.tab_name || getProp_("PRIMARY_REP_NAME", "PrimaryRep"));
  const rows = data.rows || [];
  if (!rows.length) return { status: "ok", tab_name: tabName, inserted: 0, updated: 0 };

  const ss = openFollowUpsSpreadsheet_(data);
  const headerRow = Number(data.header_row || 5);
  let sheet = ss.getSheetByName(tabName);

  const defaultHeaders = [
    "Lead Hash", "Lead Name", "SuperLeap Link", "Dora Link", "Product",
    "Current Stage", "Quality Signals", "TAT Status", "Next Follow-Up",
    "Last Call Outcome", "Pain Points & Call Notes", "Next Pitch / Action",
    "Prospect Verdict", "Last Bot Sync"
  ];
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(headerRow, 1, 1, defaultHeaders.length).setValues([defaultHeaders]).setFontWeight("bold");
  }

  const maxCols = Math.max(sheet.getLastColumn(), defaultHeaders.length);
  const headerVals = sheet.getRange(headerRow, 1, 1, maxCols).getValues()[0];
  const colIdx = {};
  for (let c = 0; c < headerVals.length; c++) {
    const h = String(headerVals[c] || "").trim().toLowerCase();
    if (h) colIdx[h] = c + 1; // 1-based column index
  }

  const findCol = function (aliases) {
    for (let i = 0; i < aliases.length; i++) {
      const k = aliases[i].toLowerCase();
      if (colIdx[k]) return colIdx[k];
    }
    return 0;
  };

  const cHash = findCol(["lead hash"]);
  const cName = findCol(["lead name", "name"]);
  const cSlLink = findCol(["superleap link", "lead crm link", "lead link"]);
  const cDoraLink = findCol(["dora link"]);
  const cProduct = findCol(["product"]);
  const cStage = findCol(["current stage", "stage", "status"]);
  const cQuality = findCol(["quality signals"]);
  const cTat = findCol(["tat status"]);
  const cNextFu = findCol(["next follow-up", "next follow-up date", "next step"]);
  const cOutcome = findCol(["last call outcome"]);
  const cPain = findCol(["pain points & call notes", "lead pain points & notes", "pain points"]);
  const cPitch = findCol(["next pitch / action", "pitch & discussion points"]);
  const cVerdict = findCol(["prospect verdict"]);
  const cSync = findCol(["last bot sync"]);

  // Build hash -> rowIndex map from existing rows
  const existingMap = {};
  const lastRow = sheet.getLastRow();
  if (lastRow > headerRow) {
    const scanVals = sheet.getRange(headerRow + 1, 1, lastRow - headerRow, maxCols).getValues();
    for (let i = 0; i < scanVals.length; i++) {
      let hVal = cHash ? String(scanVals[i][cHash - 1] || "").trim() : "";
      if (!hVal && cSlLink) hVal = extractHashFromUrl_(scanVals[i][cSlLink - 1]);
      if (hVal) existingMap[hVal.toLowerCase()] = headerRow + 1 + i;
    }
  }

  const setIfNotFormula = function (rowNum, colNum, val, preserveIfPopulated) {
    if (!colNum || val === undefined || val === null || String(val).trim() === "") return;
    const rng = sheet.getRange(rowNum, colNum);
    if (rng.getFormula()) return; // NEVER overwrite any formula cell
    if (preserveIfPopulated && String(rng.getValue() || "").trim() !== "") return;
    rng.setValue(val);
  };

  let inserted = 0;
  let updated = 0;
  for (let i = 0; i < rows.length; i++) {
    const item = rows[i];
    const hKey = String(item.lead_hash || extractHashFromUrl_(item.superleap_link)).trim().toLowerCase();
    if (!hKey) continue;

    if (existingMap[hKey]) {
      const rNum = existingMap[hKey];
      // Fill identifying blanks without touching formulas or manual notes
      setIfNotFormula(rNum, cName, item.lead_name, true);
      setIfNotFormula(rNum, cSlLink, item.superleap_link, true);
      setIfNotFormula(rNum, cProduct, item.product, true);
      // CRM-driven fields updated on every hourly sync
      setIfNotFormula(rNum, cStage, item.current_stage, false);
      setIfNotFormula(rNum, cQuality, item.quality_signals, false);
      setIfNotFormula(rNum, cTat, item.tat_status, false);
      setIfNotFormula(rNum, cSync, item.last_bot_sync, false);
      setIfNotFormula(rNum, cNextFu, item.next_followup_at, true);
      setIfNotFormula(rNum, cOutcome, item.last_call_outcome, true);
      // Manual fields strictly preserved if already filled by the rep
      setIfNotFormula(rNum, cPain, item.pain_points_call_notes, true);
      setIfNotFormula(rNum, cPitch, item.next_pitch_action, true);
      setIfNotFormula(rNum, cVerdict, item.prospect_verdict, true);
      updated++;
    } else {
      const rNum = Math.max(sheet.getLastRow() + 1, headerRow + 1);
      if (cSlLink) sheet.getRange(rNum, cSlLink).setValue(item.superleap_link || "");
      // Write formulas for Lead Hash & Dora Link when those columns exist
      if (cHash && cSlLink) {
        const slColLetter = columnToLetter_(cSlLink);
        sheet.getRange(rNum, cHash).setFormula('=IFERROR(REGEXEXTRACT(' + slColLetter + rNum + ',"records/([A-Za-z0-9_-]+)"),"")');
      }
      if (cDoraLink && cHash) {
        const hashColLetter = columnToLetter_(cHash);
        sheet.getRange(rNum, cDoraLink).setFormula('=IF(' + hashColLetter + rNum + '="","",HYPERLINK("' + getDoraLeadBaseUrl_() + '"&' + hashColLetter + rNum + ',"Open Dora"))');
      }
      setIfNotFormula(rNum, cName, item.lead_name, false);
      setIfNotFormula(rNum, cProduct, item.product, false);
      setIfNotFormula(rNum, cStage, item.current_stage, false);
      setIfNotFormula(rNum, cQuality, item.quality_signals, false);
      setIfNotFormula(rNum, cTat, item.tat_status, false);
      setIfNotFormula(rNum, cNextFu, item.next_followup_at, false);
      setIfNotFormula(rNum, cOutcome, item.last_call_outcome, false);
      setIfNotFormula(rNum, cPain, item.pain_points_call_notes, false);
      setIfNotFormula(rNum, cPitch, item.next_pitch_action, false);
      setIfNotFormula(rNum, cVerdict, item.prospect_verdict, false);
      setIfNotFormula(rNum, cSync, item.last_bot_sync, false);
      existingMap[hKey] = rNum;
      inserted++;
    }
  }
  return { status: "ok", tab_name: tabName, inserted: inserted, updated: updated };
}

/**
 * 2. `upsert_radar_leads` — Writes into `Across_The_Board` WITHOUT EVER overwriting
 *    formula columns A (1), D (4), L (12), M (13), N (14), O (15).
 */
function handleUpsertRadarLeads_(data) {
  const tabName = assertTabAllowed_(data.tab_name || "Across_The_Board");
  const rows = data.rows || [];
  if (!rows.length) return { status: "ok", tab_name: tabName, inserted: 0, updated: 0 };

  const ss = openFollowUpsSpreadsheet_(data);
  let sheet = ss.getSheetByName(tabName);
  const headers = [
    "Lead Hash", "Lead Name", "SuperLeap Link", "Dora Link", "Product",
    "Stage", "Current Owner", "Sweetness Signal", "Reactivation Count",
    "Quality Score", "Last Activity At", "TAT Window (Hrs)", "TAT Expires At",
    "Hours Left / Overdue", "TAT Status", "Auto-Acquire Status", "Last Hourly Check"
  ];
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");
  }

  // Build hash -> rowNum lookup from Col A (formula result) or Col C (SuperLeap Link)
  const existingMap = {};
  const lastRow = sheet.getLastRow();
  if (lastRow > 1) {
    const vals = sheet.getRange(2, 1, lastRow - 1, 3).getValues();
    for (let i = 0; i < vals.length; i++) {
      const h = String(vals[i][0] || "").trim() || extractHashFromUrl_(vals[i][2]);
      if (h) existingMap[h.toLowerCase()] = 2 + i;
    }
  }

  // Strictly non-formula column ranges ONLY: [B..C] (cols 2..3), [E..K] (cols 5..11), [P..Q] (cols 16..17)
  // Formula columns A (1), D (4), L (12), M (13), N (14), O (15) are NEVER overwritten!
  let inserted = 0;
  let updated = 0;
  for (let i = 0; i < rows.length; i++) {
    const item = rows[i];
    const cols = item.columns || {};
    const hKey = String(item.lead_hash || extractHashFromUrl_(cols.C)).trim().toLowerCase();
    if (!hKey) continue;

    let rNum = existingMap[hKey];
    const isNew = !rNum;
    if (isNew) {
      rNum = Math.max(sheet.getLastRow() + 1, 2);
    }

    sheet.getRange(rNum, 2, 1, 2).setValues([[cols.B || "", cols.C || ""]]);
    sheet.getRange(rNum, 5, 1, 7).setValues([[
      cols.E || "",
      cols.F || "",
      cols.G || "",
      cols.H || "",
      Number(cols.I || 0),
      Number(cols.J || 0),
      cols.K || ""
    ]]);
    sheet.getRange(rNum, 16, 1, 2).setValues([[cols.P || "WATCHING", cols.Q || ""]]);

    if (isNew) {
      // Seed formulas on new row ONLY (existing rows keep their live formulas untouched)
      sheet.getRange(rNum, 1).setFormula('=IFERROR(REGEXEXTRACT(C' + rNum + ',"records/([A-Za-z0-9_-]+)"),"")');
      sheet.getRange(rNum, 4).setFormula('=IF(A' + rNum + '="","",HYPERLINK("' + getDoraLeadBaseUrl_() + '"&A' + rNum + ',"Open Dora"))');
      sheet.getRange(rNum, 12).setFormula('=IF(REGEXMATCH(F' + rNum + ',"(?i)^follow[- ]?up\\\\s*1$"),168,24)');
      sheet.getRange(rNum, 13).setFormula('=IF(K' + rNum + '="","",K' + rNum + '+(L' + rNum + '/24))');
      sheet.getRange(rNum, 14).setFormula('=IF(M' + rNum + '="","",ROUND((M' + rNum + '-NOW())*24,1))');
      sheet.getRange(rNum, 15).setFormula('=IF(N' + rNum + '="","",IF(N' + rNum + '<=0,"OUT OF TAT",IF(N' + rNum + '<=4,"APPROACHING","IN TAT")))');
      existingMap[hKey] = rNum;
      inserted++;
    } else {
      updated++;
    }
  }
  return { status: "ok", tab_name: tabName, inserted: inserted, updated: updated };
}

/**
 * 3. `append_connected_log` — Deduplicated by `Lead Hash + Date` in `Connected_Log`.
 *    Never overwrites formula columns C (3), F (6), J (10).
 */
function handleAppendConnectedLog_(data) {
  const tabName = assertTabAllowed_(data.tab_name || "Connected_Log");
  const rows = data.rows || [];
  if (!rows.length) return { status: "ok", tab_name: tabName, inserted: 0, updated: 0 };

  const ss = openFollowUpsSpreadsheet_(data);
  let sheet = ss.getSheetByName(tabName);
  const headers = [
    "Date & Time", "Rep", "Lead Hash", "Lead Name", "SuperLeap Link",
    "Dora Link", "Product", "Call Duration / Type", "Conversation Outcome",
    "Prospect Verdict", "Background & Pain Points", "Why It Worked / Didn't Work",
    "Next Follow-Up Date", "Follow-Up Status"
  ];
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");
  }

  const existingMap = {};
  const lastRow = sheet.getLastRow();
  if (lastRow > 1) {
    const vals = sheet.getRange(2, 1, lastRow - 1, 5).getValues();
    for (let i = 0; i < vals.length; i++) {
      const rawDt = vals[i][0];
      const dStr = rawDt instanceof Date
        ? Utilities.formatDate(rawDt, Session.getScriptTimeZone(), "yyyy-MM-dd")
        : String(rawDt || "").slice(0, 10);
      const h = String(vals[i][2] || "").trim() || extractHashFromUrl_(vals[i][4]);
      if (h && dStr) existingMap[(h + "|" + dStr).toLowerCase()] = 2 + i;
    }
  }

  let inserted = 0;
  let updated = 0;
  for (let i = 0; i < rows.length; i++) {
    const item = rows[i];
    const cols = item.columns || {};
    const key = String(item.dedup_key || ((item.lead_hash || "") + "|" + (item.date_str || ""))).toLowerCase();
    if (!key) continue;

    let rNum = existingMap[key];
    const isNew = !rNum;
    if (isNew) rNum = Math.max(sheet.getLastRow() + 1, 2);

    // Strictly write non-formula columns ONLY: A..B (1..2), D..E (4..5), G..I (7..9), K..N (11..14)
    sheet.getRange(rNum, 1, 1, 2).setValues([[cols.A || "", cols.B || getProp_("PRIMARY_REP_NAME", "PrimaryRep")]]);
    sheet.getRange(rNum, 4, 1, 2).setValues([[cols.D || "", cols.E || ""]]);
    sheet.getRange(rNum, 7, 1, 3).setValues([[cols.G || "", cols.H || "", cols.I || ""]]);
    sheet.getRange(rNum, 11, 1, 4).setValues([[cols.K || "", cols.L || "", cols.M || "", cols.N || ""]]);

    if (isNew) {
      sheet.getRange(rNum, 3).setFormula('=IFERROR(REGEXEXTRACT(E' + rNum + ',"records/([A-Za-z0-9_-]+)"),"")');
      sheet.getRange(rNum, 6).setFormula('=IF(C' + rNum + '="","",HYPERLINK("' + getDoraLeadBaseUrl_() + '"&C' + rNum + ',"Open Dora"))');
      sheet.getRange(rNum, 10).setFormula('=IF(I' + rNum + '="","",IF(REGEXMATCH(I' + rNum + ',"(?i)^(Real Prospect|Demo Done|Enrolled)"),"Real Prospect","Did Not Work"))');
      existingMap[key] = rNum;
      inserted++;
    } else {
      updated++;
    }
  }
  return { status: "ok", tab_name: tabName, inserted: inserted, updated: updated };
}

/**
 * 4. `append_sync_log` — Appends 1 hourly audit row into `Hourly_Bot_Sync_Log`.
 */
function handleAppendSyncLog_(data) {
  const tabName = assertTabAllowed_(data.tab_name || "Hourly_Bot_Sync_Log");
  const r = data.row || {};
  const ss = openFollowUpsSpreadsheet_(data);
  let sheet = ss.getSheetByName(tabName);
  const headers = [
    "Run Timestamp (IST)", "Status", "Personal Synced", "Radar Scanned",
    "Radar Matched", "Acquired", "Skipped Owner Active", "Connected Logged",
    "Duration (ms)", "Note"
  ];
  if (!sheet) {
    sheet = ss.insertSheet(tabName);
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]).setFontWeight("bold");
  }
  sheet.appendRow([
    r.run_at || new Date().toISOString(),
    r.status || "OK",
    Number(r.personal_leads || 0),
    Number(r.radar_scanned || 0),
    Number(r.radar_matched || 0),
    Number(r.acquired || 0),
    Number(r.skipped_owner_active || 0),
    Number(r.connected_logged || 0),
    Number(r.duration_ms || 0),
    r.note || ""
  ]);
  return { status: "ok", tab_name: tabName, appended: 1 };
}

function columnToLetter_(column) {
  let temp;
  let letter = "";
  let col = column;
  while (col > 0) {
    temp = (col - 1) % 26;
    letter = String.fromCharCode(temp + 65) + letter;
    col = (col - temp - 1) / 26;
  }
  return letter;
}
