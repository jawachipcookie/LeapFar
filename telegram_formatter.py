r"""
Zero-PII Outbound Telegram Sanitizer & Compact Formatter (`telegram_formatter.py`)
----------------------------------------------------------------------------------
DPDP Act (2023) & Corporate InfoSec Lockdown:
  1. `sanitize_telegram_outbound()` strips 100% of customer names, phone numbers,
     emails, raw CRM notes, and full SuperLeap/Dora lead URLs before any Telegram send.
  2. Outbound messages contain ONLY opaque system status, counts, timestamps,
     daily short codes (`#1`), and short non-PII record hashes (`ref:wn5qox_f`).
  3. Zero CRM screenshots are ever sent to Telegram (`TELEGRAM_SEND_SCREENSHOTS=False`).
"""

import re
from typing import Iterable, Optional

# Non-PII system/UI phrases allowed in capitalized status headers
_SAFE_CAPITALIZED_TOKENS = frozenset(
    {
        "leapfar",
        "dora",
        "bot",
        "started",
        "primaryrep",
        "secondaryrep",
        "other",
        "sheets",
        "synced",
        "skipped",
        "superleap",
        "active",
        "mode",
        "auth",
        "needed",
        "google",
        "chrome",
        "online",
        "offline",
        "status",
        "reactive",
        "sniper",
        "retired",
        "breaker",
        "last",
        "disp",
        "poll",
        "uptime",
        "logs",
        "app",
        "not",
        "configured",
        "retry",
        "queued",
        "connected",
        "qualified",
        "follow",
        "up",
        "followup",
        "tomorrow",
        "today",
        "custom",
        "date",
        "no",
        "pocket",
        "courses",
        "guvi",
        "whatsapp",
        "interested",
        "enrolled",
        "converted",
        "pipeline",
        "verified",
        "staged",
        "sweep",
        "done",
        "clear",
        "cleared",
        "parsed",
        "unread",
        "read",
        "manual",
        "verification",
        "required",
        "automation",
        "paused",
        "profile",
        "session",
        "check",
        "login",
        "lead",
        "tabs",
        "are",
        "open",
        "found",
        "disposed",
        "auto",
        "dnp",
        "all",
        "halted",
        "reason",
        "dry",
        "run",
        "only",
        "log",
        "window",
        "minimized",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
)


def short_record_hash(lead_url_or_id: str) -> str:
    """Extracts a short, non-PII opaque record hash (e.g. `ref:wn5qox_fyeag`) from a URL or ID."""
    raw = (lead_url_or_id or "").strip()
    if not raw or raw == "-":
        return "ref:-"
    clean = raw.split("#")[0].split("?")[0].rstrip("/")
    m = re.search(r"/(?:lead/records|leads-tracker/lead|records|leads?)/([A-Za-z0-9_-]{3,40})$", clean, re.IGNORECASE)
    if m:
        return f"ref:{m.group(1)[:14]}"
    if clean.startswith("http://127.0.0.1") or clean.startswith("http://localhost"):
        return clean
    if clean.startswith("http"):
        tail = clean.split("/")[-1][:12] or "portal"
        return f"ref:{tail}"
    slug = re.sub(r"[^A-Za-z0-9_-]", "", clean)[:14]
    return f"ref:{slug}" if slug else "ref:-"


def short_url(lead_url: str) -> str:
    """Backward-compatible helper that now returns strictly non-PII `ref:<hash>` (except localhost app URLs)."""
    return short_record_hash(lead_url)


def sanitize_telegram_outbound(
    text: str,
    *,
    extra_redact_names: Optional[Iterable[str]] = None,
    max_lines: int = 8,
) -> str:
    """
    Hard central DPDP Zero-PII outbound sanitizer for EVERY Telegram message:
      - Strips emails, Indian/international phone numbers, masked phone tails, and bot tokens.
      - Converts full SuperLeap/Dora lead URLs into short opaque `ref:<hash>` tokens.
      - Strips explicit customer/colleague names and multi-word capitalized person names.
      - Removes any legacy automated marker / `Ctrl+Enter` strings.
    """
    if not text:
        return ""
    cleaned = str(text)

    # 1. Explicit caller-provided names (lead_name, owner_name, etc.)
    if extra_redact_names:
        for nm in extra_redact_names:
            n_clean = " ".join((nm or "").strip().split())
            if len(n_clean) >= 2 and n_clean.lower() not in ("primaryrep", "secondaryrep", "lead", "other"):
                cleaned = re.sub(re.escape(n_clean), "[LEAD]", cleaned, flags=re.IGNORECASE)
                for part in n_clean.split():
                    if len(part) >= 3 and part.lower() not in _SAFE_CAPITALIZED_TOKENS:
                        cleaned = re.sub(rf"\b{re.escape(part)}\b", "[LEAD]", cleaned, flags=re.IGNORECASE)

    # 2. Replace full CRM / Dora lead URLs with opaque short `ref:<hash>` (allow 127.0.0.1 local dashboard URL)
    def _replace_url(match: re.Match) -> str:
        u = match.group(0).rstrip(".,;)")
        if u.startswith("http://127.0.0.1") or u.startswith("http://localhost"):
            return u
        return short_record_hash(u)

    cleaned = re.sub(r"https?://[^\s<>\"']+", _replace_url, cleaned)

    # 3. Strip emails, Indian/international phones (contiguous, spaced, or hyphenated), and tokens
    cleaned = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL_REDACTED]", cleaned)
    cleaned = re.sub(r"(?:\+?91[-\s.]?)?[6-9]\d{4}[-\s.]?\d{5}\b", "[PHONE_REDACTED]", cleaned)
    cleaned = re.sub(r"(?:\+?91[-\s.]?)?[6-9]\d{9}\b", "[PHONE_REDACTED]", cleaned)
    cleaned = re.sub(r"\b\d{10,13}\b", "[PHONE_REDACTED]", cleaned)
    cleaned = re.sub(r"••\d{2,4}\b", "[MASKED]", cleaned)
    cleaned = re.sub(r"bot\d{6,12}:[A-Za-z0-9_-]{20,}", "bot[REDACTED]", cleaned)

    # 4. Purge legacy shortcut hint markers
    cleaned = re.sub(r"ctrl\s*\+\s*enter", "", cleaned, flags=re.IGNORECASE)

    # 5. Strip person names (`First Last` or `#12 First Last`) unless every token is an allowlisted system word
    def _redact_person_phrase(match: re.Match) -> str:
        phrase = match.group(0)
        words = phrase.split()
        if all(w.lower().strip("()[]{}:,-") in _SAFE_CAPITALIZED_TOKENS for w in words):
            return phrase
        kept = [w for w in words if w.lower().strip("()[]{}:,-") in _SAFE_CAPITALIZED_TOKENS]
        if kept and len(kept) < len(words):
            # e.g. "Lead Rahul" -> "Lead [LEAD]"
            out_words = [
                w if w.lower().strip("()[]{}:,-") in _SAFE_CAPITALIZED_TOKENS else "[LEAD]"
                for w in words
            ]
            # collapse consecutive [LEAD]
            dedup: list[str] = []
            for ow in out_words:
                if ow == "[LEAD]" and dedup and dedup[-1] == "[LEAD]":
                    continue
                dedup.append(ow)
            return " ".join(dedup)
        return "[LEAD]"

    cleaned = re.sub(r"\b[A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){1,3}\b", _redact_person_phrase, cleaned)
    # Collapse repeated `[LEAD] [LEAD]`
    cleaned = re.sub(r"(?:\[LEAD\]\s*){2,}", "[LEAD] ", cleaned)

    lines = [" ".join(ln.split()).strip() for ln in cleaned.splitlines() if ln.strip()]
    return "\n".join(lines[:max_lines])


def summarize_http_codes(codes: Optional[list[int]]) -> str:
    """Collapses `[200, 200, 200, ...]` into `HTTP 200 (x14)` or `HTTP ERR 500`."""
    if not codes:
        return "DOM-OK"
    errs = [c for c in codes if c >= 400]
    if errs:
        return f"HTTP ERR {errs[0]}"
    return f"HTTP {codes[-1]} (x{len(codes)})"


def clean_single_line(text: str, max_len: int = 110) -> str:
    s = " ".join((text or "").split()).strip()
    s = s.replace("`", "'")
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


def enforce_compact_limit(text: str, max_lines: int = 5) -> str:
    """Guarantees no formatted alert exceeds `max_lines` non-empty lines and applies Zero-PII scrub."""
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    return sanitize_telegram_outbound("\n".join(lines[:max_lines]), max_lines=max_lines)


def format_staged_dnp(
    lead_code: str,
    lead_name: str,
    prev_dnp: str,
    next_dnp: str,
    follow_up: str,
    reason: str,
    lead_url: str,
    status_label: str = "STAGED",
) -> str:
    tag = "[AUTO-DNP]" if status_label == "VERIFIED" else f"[{status_label}]"
    stage_str = f"{prev_dnp} -> {next_dnp}" if prev_dnp and prev_dnp != next_dnp else next_dnp
    ref = short_record_hash(lead_url)
    code_lbl = (lead_code or "").strip() or ref
    return sanitize_telegram_outbound(
        f"{tag} {code_lbl} ({ref}) | {stage_str}\n"
        f"Date: {follow_up} | Status: {status_label}",
        extra_redact_names=[lead_name],
        max_lines=3,
    )


def format_connected_stage(
    lead_code: str,
    lead_name: str,
    sub_disp: str,
    follow_up: str,
    note: str,
    lead_url: str,
    duration_label: str = "",
    status_label: str = "STAGED",
) -> str:
    tag = f"[CONNECTED {duration_label}]" if duration_label else "[STAGED]"
    if status_label == "VERIFIED":
        tag = "[DISPOSED]"
    ref = short_record_hash(lead_url)
    code_lbl = (lead_code or "").strip() or ref
    return sanitize_telegram_outbound(
        f"{tag} {code_lbl} ({ref}) -> {sub_disp}\n"
        f"Date: {follow_up} | Status: {status_label}",
        extra_redact_names=[lead_name, note],
        max_lines=3,
    )


def format_snipe_receipt(
    lead_name: str,
    from_owner: str,
    prev_stage: str,
    idle_label: str,
    verified: bool,
    tc_token: str,
    lead_url: str,
) -> str:
    st = "VERIFIED" if verified else "CHECK"
    ref = short_record_hash(lead_url)
    return sanitize_telegram_outbound(
        f"[ACQUIRED] {ref} -> {tc_token} ({st})\n"
        f"Prev: {clean_single_line(prev_stage, 24)} ({idle_label})",
        extra_redact_names=[lead_name, from_owner],
        max_lines=2,
    )


def format_own_tc_receipt(
    lead_name: str,
    prev_stage: str,
    verified: bool,
    tc_token: str,
    lead_url: str,
) -> str:
    st = "VERIFIED" if verified else "CHECK"
    ref = short_record_hash(lead_url)
    return sanitize_telegram_outbound(
        f"[OWN-TC] {ref} -> {tc_token} ({st}) | Prev: {clean_single_line(prev_stage, 24)}",
        extra_redact_names=[lead_name],
        max_lines=2,
    )


def format_stolen_alert(
    lead_name: str,
    my_name: str,
    new_owner: str,
    prev_stage: str,
    lead_url: str,
) -> str:
    ref = short_record_hash(lead_url)
    return sanitize_telegram_outbound(
        f"[REASSIGNED] {ref} | Stage: {clean_single_line(prev_stage, 28)}",
        extra_redact_names=[lead_name, my_name, new_owner],
        max_lines=2,
    )


def format_followup_reminder(
    lead_code: str,
    lead_name: str,
    stage: str,
    note: str,
    lead_url: str,
) -> str:
    ref = short_record_hash(lead_url)
    code_lbl = (lead_code or "").strip() or ref
    return sanitize_telegram_outbound(
        f"[FOLLOW-UP DUE] {code_lbl} ({ref}) | Stage: {clean_single_line(stage, 24)}",
        extra_redact_names=[lead_name, note],
        max_lines=2,
    )


def format_disp_sweep_digest(
    marked_count: int,
    skipped_count: int,
    dry_run: bool = False,
    ts_label: str = "",
) -> str:
    mode_tag = "[DISP DRY-RUN]" if dry_run else "[DISP]"
    t_part = f" ({ts_label})" if ts_label else ""
    return sanitize_telegram_outbound(
        f"{mode_tag} Sweep done{t_part}: {int(marked_count)} marked | {int(skipped_count)} skipped (human/qualified/guard)",
        max_lines=2,
    )


def format_dora_clear_summary(
    rep_name: str,
    before_unread: int,
    after_unread: int,
    followups_count: int = 0,
    sheets_label: str = "Skipped",
    ts_label: str = "21:00",
) -> str:
    rep_safe = rep_name if rep_name in ("PrimaryRep", "SecondaryRep", "Other") else "Other"
    return sanitize_telegram_outbound(
        f"[DORA] {ts_label} Clear ({rep_safe}): {int(before_unread)} -> {int(after_unread)} unread\n"
        f"Actionable: {int(followups_count)} | Sheets: {clean_single_line(sheets_label, 22)}",
        max_lines=2,
    )


def format_boot_ping(
    owner_name: str,
    sniper_auto: bool,
    run_mode: str,
    app_url: str,
) -> str:
    return sanitize_telegram_outbound(
        f"[ONLINE] LeapFar active | Mode: {run_mode}\n"
        f"App Logs: {app_url}",
        extra_redact_names=[owner_name],
        max_lines=2,
    )


def format_start_compact(
    owner_name: str,
    run_mode: str,
    sniper_auto: bool = False,
    app_url: str = "",
) -> str:
    """Compact zero-PII `/start` reply (owner name is never echoed)."""
    lines = [
        f"[LEAPFAR] Bot online | Mode: {run_mode} | Reactive Sniper: RETIRED",
        "Commands: /on /off /status /checkcalls /dora_read /logbook",
    ]
    if app_url:
        lines.append(f"App Logs: {app_url}")
    return sanitize_telegram_outbound("\n".join(lines), extra_redact_names=[owner_name], max_lines=3)


def format_live_startup_confirmation(
    rep_name: str,
    dora_read: int,
    dora_unread_after: int,
    followups_captured: int,
    sheets_status: str = "Synced",
    superleap_status: str = "Active",
    run_mode: str = "FULL_AUTO",
) -> str:
    rep_safe = rep_name if rep_name in ("PrimaryRep", "SecondaryRep", "Other") else "PrimaryRep"
    return (
        f"[LIVE] LeapFar + Dora Bot Started ({rep_safe})\n"
        f"Dora: {int(dora_read)} read -> {int(dora_unread_after)} unread ({int(followups_captured)} follow-ups captured)\n"
        f"Sheets: {clean_single_line(sheets_status, 22)} | SuperLeap: {clean_single_line(superleap_status, 22)} | Mode: {run_mode}"
    )


def format_auth_needed_alert(
    portal: str,
    rep_name: str = "",
    reason: str = "",
) -> str:
    rep_safe = rep_name if rep_name in ("PrimaryRep", "SecondaryRep", "Other", "") else "Other"
    rep_part = f" ({rep_safe})" if rep_safe else ""
    lines = [
        f"[AUTH NEEDED] {clean_single_line(portal, 24)} session requires 1-time Google login on PC. Automation paused until signed in."
    ]
    if rep_part or reason:
        lines.append(f"Profile{rep_part}: {clean_single_line(reason or 'Manual Google verification required', 90)}")
    return sanitize_telegram_outbound("\n".join(lines), max_lines=3)


def format_health_alert(title: str, detail: str, app_url: str = "") -> str:
    lines = [f"[{title.upper()}] {clean_single_line(detail, 110)}"]
    if app_url:
        lines.append(f"App Logs: {app_url}")
    return sanitize_telegram_outbound("\n".join(lines), max_lines=3)


def format_scan_summary(
    scanned: int,
    sniped: int,
    own_tc: int,
    stolen: int,
    skipped: int,
    app_url: str,
) -> str:
    return sanitize_telegram_outbound(
        f"[SCAN DONE] Scanned: {int(scanned)} | Skipped: {int(skipped)}\n"
        f"Logs: {app_url}",
        max_lines=2,
    )


def format_checkcalls_summary(
    date_tab: str,
    discovered: int,
    connected_staged: int,
    dnp_staged: int,
    already_disposed: int,
    app_url: str,
) -> str:
    return sanitize_telegram_outbound(
        f"[CALLS {date_tab.upper()}] Found: {int(discovered)} | Disposed/Skipped: {int(already_disposed)}\n"
        f"Connected: {int(connected_staged)} | Auto-DNP: {int(dnp_staged)}\n"
        f"Logs: {app_url}",
        max_lines=3,
    )


def format_status_compact(
    chrome_ok: bool,
    crm_tabs: int,
    open_leads: int,
    run_mode: str,
    sniper_auto: bool,
    uptime_str: str,
    app_url: str,
    disp_bot_on: bool = False,
    worker_tabs: int = 0,
    cb_tripped: bool = False,
    last_reactive_poll: str = "-",
    last_disp_poll: str = "-",
) -> str:
    ch = f"ONLINE ({crm_tabs} CRM, {open_leads} Lead, {worker_tabs} Worker)" if chrome_ok else "OFFLINE (9222)"
    disp_lbl = "ON" if disp_bot_on else "OFF"
    cb_lbl = "TRIPPED" if cb_tripped else "OK"
    d_ts = (last_disp_poll or "-").replace("T", " ")[:19]
    return (
        f"[STATUS] Reactive Sniper: RETIRED | dispBOT: {disp_lbl}\n"
        f"Chrome: {ch} | Breaker: {cb_lbl} | Mode: {run_mode}\n"
        f"Last Disp Poll: {d_ts}\n"
        f"Uptime: {uptime_str} | Logs: {app_url}"
    )


def format_reactive_pick_visibility(
    lead_name: str,
    lead_id: str,
    picked_by: str,
    action_detail: str,
    ts_str: str,
    lead_url: str,
) -> str:
    ref = short_record_hash(lead_url or lead_id)
    return sanitize_telegram_outbound(
        f"[REACTIVE PICK] {ref} | Time: {ts_str}",
        extra_redact_names=[lead_name, picked_by],
        max_lines=2,
    )


def format_abort_banner(reason: str, app_url: str) -> str:
    return sanitize_telegram_outbound(
        f"[ABORTED] All automation halted until /resume or restart\n"
        f"Reason: {clean_single_line(reason, 100)}\n"
        f"App Logs: {app_url}",
        max_lines=3,
    )


def format_logbook_compact(
    date_str: str,
    sniped: int,
    own_tc: int,
    conn: int,
    dnp: int,
    verified: int,
    uptime_str: str,
    app_url: str,
) -> str:
    return sanitize_telegram_outbound(
        f"[LOGBOOK {date_str}] Uptime: {uptime_str} | Verified: {int(verified)}\n"
        f"Connected: {int(conn)} | Auto-DNP: {int(dnp)}\n"
        f"App Logs: {app_url}",
        max_lines=3,
    )
