/**
 * ============================================================================
 * LEAPFAR — INVISIBLE GOOGLE SHEETS WEBHOOK (Google Apps Script)
 * ============================================================================
 *
 * HOW TO DEPLOY (Takes 2 minutes):
 * 1. Open your Personal Google Sheet -> Extensions -> Apps Script
 *    (or visit https://script.google.com while signed into your Google account).
 * 2. Paste this entire file into `Code.gs` and replace the two Sheet IDs below.
 * 3. Click "Deploy" (top right) -> "New deployment"
 *    - Select type: "Web app"
 *    - Execute as: "Me" (CRITICAL: ensures all edits on the Team Master Sheet show YOUR name!)
 *    - Who has access: "Anyone"
 * 4. Click "Deploy", authorize access, and copy the "Web app URL" into `.env`
 *    as `APPS_SCRIPT_WEBHOOK_URL=...`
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

// Optional: Your name if the Team Master Sheet has an "Associate / BDA Name" column
const MY_ASSOCIATE_NAME = "YOUR_NAME_HERE";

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
 * Receives JSON payload from `automate_crm.py`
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
        "SuperLeap URL",
        "Disposition",
        "Follow-Up Date/Time",
        "CRM Summary Notes",
        "Personal Context / Objections",
        "VC Booked"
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
      data.crm_notes || "",
      data.personal_notes || "",
      data.is_vc_booked ? "YES" : "NO"
    ]);

    // ------------------------------------------------------------------------
    // STEP 2: If VC is booked, append to the Official Team Master Sheet
    // ------------------------------------------------------------------------
    let masterUpdated = false;
    if (data.is_vc_booked === true) {
      const masterSS = SpreadsheetApp.openById(TEAM_MASTER_SHEET_ID);
      const masterSheet = masterSS.getSheetByName(TEAM_MASTER_TAB_NAME);

      if (!masterSheet) {
        throw new Error("Could not find tab '" + TEAM_MASTER_TAB_NAME + "' in Team Master Sheet.");
      }

      // Customize column order below to match your team's exact Master Sheet columns:
      // Default: [Lead Name, Lead Link, Disposition, Lead VC Typing]
      masterSheet.appendRow([
        data.lead_name || "",
        data.lead_url || "",
        data.disposition || "",
        data.vc_typing || data.crm_notes || ""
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
