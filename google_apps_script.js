/**
 * ============================================================================
 * LEAPFAR — INVISIBLE GOOGLE SHEETS WEBHOOK (Google Apps Script)
 * ============================================================================
 *
 * EXACT SHEET FORMAT FROM NOV 9TH ONWARDS:
 *
 * 1. PERSONAL LEAD SHEET (Tab name: "Leads" — auto-created with headers if missing):
 *    | Col A     | Col B     | Col C | Col D          | Col E       | Col F          | Col G        | Col H          | Col I        |
 *    | Timestamp | Lead Name | Phone | SuperLeap Link | Disposition | Follow-Up Time | VC Booked?   | CRM Note       | Personal Note|
 *
 * 2. OFFICIAL TEAM MASTER SHEET (Tab name: "Sheet1" — NO remarks, ONLY booked VC info):
 *    | Col A     | Col B     | Col C   |
 *    | Lead Name | Lead Link | VC Time |
 */

// 1. Replace with the ID from your Google Sheet URL:
//    https://docs.google.com/spreadsheets/d/THIS_PART_IS_THE_ID/edit
const PERSONAL_SHEET_ID = "PUT_YOUR_PERSONAL_SHEET_ID_HERE";
const PERSONAL_TAB_NAME = "Leads";

const TEAM_MASTER_SHEET_ID = "PUT_TEAM_MASTER_SHEET_ID_HERE";
const TEAM_MASTER_TAB_NAME = "Sheet1"; // Exact tab name at the bottom of the Team Master Sheet

// 2. Shared Secret Token (Must match WEBHOOK_SECRET in your local `.env` file!)
//    Blocks any unauthorized request from writing to your Google Sheets.
const WEBHOOK_SECRET = "CHANGE_ME_TO_MATCH_YOUR_ENV_WEBHOOK_SECRET";

/**
 * Health-check endpoint when you open the Web App URL in a browser
 */
function doGet(e) {
  return ContentService.createTextOutput(
    JSON.stringify({
      status: "ok",
      message: "LeapFar Google Sheets Webhook is live and running under your account.",
      timestamp: new Date().toISOString()
    })
  ).setMimeType(ContentService.MimeType.JSON);
}

/**
 * Receives JSON payload from `superleap_daemon.py`
 */
function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents);

    // Security check: Reject any request that doesn't include your secret token
    if (
      WEBHOOK_SECRET &&
      WEBHOOK_SECRET !== "CHANGE_ME_TO_MATCH_YOUR_ENV_WEBHOOK_SECRET" &&
      data.secret !== WEBHOOK_SECRET
    ) {
      return ContentService.createTextOutput(
        JSON.stringify({ status: "error", message: "Unauthorized: Invalid WEBHOOK_SECRET" })
      ).setMimeType(ContentService.MimeType.JSON);
    }

    const now = new Date();

    // ------------------------------------------------------------------------
    // STEP 1: Always append to your Personal Lead Tracker Sheet
    // ------------------------------------------------------------------------
    const personalSS = SpreadsheetApp.openById(PERSONAL_SHEET_ID);
    let personalSheet = personalSS.getSheetByName(PERSONAL_TAB_NAME);

    // Auto-create tab & header row if it doesn't exist yet
    if (!personalSheet) {
      personalSheet = personalSS.insertSheet(PERSONAL_TAB_NAME);
      personalSheet.appendRow([
        "Timestamp",
        "Lead Name",
        "Phone",
        "SuperLeap Link",
        "Disposition",
        "Follow-Up Time",
        "VC Booked",
        "CRM Website Notes",
        "Personal Context Notes"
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

    // ------------------------------------------------------------------------
    // STEP 2: If VC is booked, append to Official Team Master Sheet
    //         Format: [Lead Name, Lead Link, VC Time] (NO remarks!)
    // ------------------------------------------------------------------------
    let masterUpdated = false;
    if (data.is_vc_booked === true) {
      const masterSS = SpreadsheetApp.openById(TEAM_MASTER_SHEET_ID);
      const masterSheet = masterSS.getSheetByName(TEAM_MASTER_TAB_NAME);

      if (!masterSheet) {
        throw new Error("Could not find tab '" + TEAM_MASTER_TAB_NAME + "' in Team Master Sheet.");
      }

      // Auto-create header row if the Master Sheet tab is completely blank
      if (masterSheet.getLastRow() === 0) {
        masterSheet.appendRow(["Lead Name", "Lead Link", "VC Time"]);
        masterSheet.getRange(1, 1, 1, 3).setFontWeight("bold");
      }

      // Exact 3 columns requested: Lead Name | Lead Link | VC Time (No remarks)
      masterSheet.appendRow([
        data.lead_name || "",
        data.lead_url || "",
        data.vc_time || data.follow_up_date || ""
      ]);
      masterUpdated = true;
    }

    return ContentService.createTextOutput(
      JSON.stringify({
        status: "ok",
        personal_logged: true,
        master_logged: masterUpdated
      })
    ).setMimeType(ContentService.MimeType.JSON);

  } catch (err) {
    return ContentService.createTextOutput(
      JSON.stringify({
        status: "error",
        message: err.toString()
      })
    ).setMimeType(ContentService.MimeType.JSON);
  }
}
