#!/usr/bin/env python3
r"""
Automated JSONL Log Anomaly Auditor CLI (`scripts/audit_logs.py`)
-----------------------------------------------------------------
Scans `logs/events.jsonl` (supporting `--since 24h` / `--lead <id>` / `--file <path>`)
and detects critical operational anomalies:
  1. Duplicate tab opens (`TAB_OPENED`) for the same `lead_id` within a short window (<= 10m).
  2. Repeated Telegram alerts (`TELEGRAM_SENT`) for the same `lead_id` / `session_id`
     (> 3 sends for `DISPBOT` reminders; > 1 send for `REACTIVE` event hash).
  3. Alerts triggered after `PII_ACCESSED` / `LEAD_VIEWED` without a preceding `CALL_CONNECTED` event.
  4. Outbound `DISPBOT` polls/alerts during Quiet Hours (`21:00`–`09:00`) OR while `disp_bot_enabled == 0`
     (while treating 24/7 `REACTIVE` alerts during quiet hours as explicitly valid!).
  5. Unhandled exceptions and `CIRCUIT_BREAKER_TRIPPED` events.
  6. Reports `TC_COLLISION_SKIPPED` counts and 60s Reactive Watcher cadence health.

Exits with code `2` if critical anomalies are found, or `0` when clean.
"""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
import os
import re
import sys
from typing import Optional


def parse_since_window(since_str: str, now: Optional[datetime] = None) -> Optional[datetime]:
    if not since_str:
        return None
    s = since_str.strip().lower()
    now_dt = now or datetime.now().astimezone()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d|day)s?$", s)
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        if unit.startswith("s"):
            return now_dt - timedelta(seconds=val)
        if unit.startswith("m"):
            return now_dt - timedelta(minutes=val)
        if unit.startswith("h"):
            return now_dt - timedelta(hours=val)
        if unit.startswith("d"):
            return now_dt - timedelta(days=val)
    try:
        dt = datetime.fromisoformat(since_str)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except ValueError:
        return None


def parse_ts(ts_iso: str) -> Optional[datetime]:
    if not ts_iso:
        return None
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except Exception:
        return None


def is_in_quiet_hours(dt: datetime, q_start: str = "21:00", q_end: str = "09:00") -> bool:
    hm = dt.strftime("%H:%M")
    if q_start < q_end:
        return q_start <= hm < q_end
    return hm >= q_start or hm < q_end


def audit_events_file(
    file_path: str,
    since_str: str = "24h",
    lead_filter: str = "",
    dup_tab_window_sec: int = 600,
    max_alerts_per_session: int = 3,
    quiet_start: str = "21:00",
    quiet_end: str = "09:00",
) -> dict:
    report = {
        "file_path": file_path,
        "scanned_events": 0,
        "duplicate_tabs": [],
        "repeated_alerts": [],
        "pii_without_call_alerts": [],
        "quiet_hour_alerts": [],
        "dispbot_while_off": [],
        "exceptions": [],
        "circuit_breaker_trips": [],
        "tc_collision_skipped_count": 0,
        "reactive_cadence": {"poll_count": 0, "avg_interval_sec": None, "status": "NO_POLLS_IN_WINDOW"},
        "critical_count": 0,
    }

    if not os.path.exists(file_path):
        return report

    cutoff_dt = parse_since_window(since_str)
    lead_filter_low = (lead_filter or "").strip().lower()

    tab_opens_by_lead: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    alerts_by_key: dict[str, list[datetime]] = defaultdict(list)
    lead_state_history: dict[str, list[str]] = defaultdict(list)
    reactive_poll_ts: list[datetime] = []
    disp_bot_state: Optional[bool] = None

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                ev = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            ts = parse_ts(ev.get("ts_iso", ""))
            if cutoff_dt and ts and ts < cutoff_dt:
                continue

            ev_type = str(ev.get("event_type") or "").upper()
            details = ev.get("details") if isinstance(ev.get("details"), dict) else {}

            # Track dispBOT ON/OFF control transitions across stream
            if ev_type == "DISPBOT_ON":
                disp_bot_state = True
            elif ev_type in ("DISPBOT_OFF", "DISPBOT_AUTO_OFF_QUIET_HOURS", "DISPBOT_AUTO_OFF_INACTIVITY"):
                disp_bot_state = False

            lead_id = str(ev.get("lead_id") or "-")
            if lead_filter_low and lead_filter_low not in lead_id.lower():
                continue

            report["scanned_events"] += 1
            level = str(ev.get("level") or "INFO").upper()
            state_to = str(ev.get("state_to") or "-")
            tab_id = str(ev.get("tab_id") or "-")

            if state_to and state_to != "-" and lead_id != "-":
                lead_state_history[lead_id].append(state_to)

            if ev_type == "TC_COLLISION_SKIPPED":
                report["tc_collision_skipped_count"] += 1

            if ev_type == "REACTIVE_POLL" and ts:
                reactive_poll_ts.append(ts)

            # Check DISPBOT_POLL while OFF or during quiet hours
            if ev_type == "DISPBOT_POLL" and ts:
                explicit_flag = details.get("disp_bot_enabled")
                is_off = (explicit_flag is False) or (explicit_flag is None and disp_bot_state is False)
                if is_off:
                    report["dispbot_while_off"].append(
                        {"line": line_no, "event_type": ev_type, "reason": "polled_while_disp_bot_off", "ts_iso": ev.get("ts_iso")}
                    )
                if is_in_quiet_hours(ts, quiet_start, quiet_end):
                    report["quiet_hour_alerts"].append(
                        {"line": line_no, "lead_id": lead_id, "alert_type": "DISPBOT_POLL", "ts_iso": ev.get("ts_iso")}
                    )

            # 1. Duplicate tab opens for same lead within short window
            if ev_type == "TAB_OPENED" and lead_id != "-" and ts:
                prior = tab_opens_by_lead[lead_id]
                for prev_ts, prev_tab in prior:
                    delta = abs((ts - prev_ts).total_seconds())
                    if delta <= dup_tab_window_sec:
                        report["duplicate_tabs"].append(
                            {
                                "line": line_no,
                                "lead_id": lead_id,
                                "tab_id": tab_id,
                                "prev_tab_id": prev_tab,
                                "delta_sec": round(delta, 1),
                                "ts_iso": ev.get("ts_iso"),
                            }
                        )
                        break
                prior.append((ts, tab_id))

            # 2. Telegram Alerts: Deduplication, PII-only check, DispBot OFF check, & Quiet Hours (REACTIVE exempt!)
            if ev_type == "TELEGRAM_SENT" and ts:
                sess_id = str(details.get("session_id") or "default")
                alert_type = str(details.get("alert_type") or "DISP")
                alert_up = alert_type.upper()
                priority = str(details.get("priority") or "NORMAL").upper()
                is_reactive = alert_up.startswith("REACTIVE") or alert_type in (
                    "reactive_pick",
                    "lead_sniped",
                    "own_reactive_tc",
                    "stolen_lead_alert",
                )
                is_dispbot = not is_reactive and alert_up not in ("SYSTEM", "CIRCUIT_BREAKER")

                akey = f"{lead_id}:{sess_id}:{alert_type}"
                alerts_by_key[akey].append(ts)
                cap_for_key = 1 if is_reactive else max_alerts_per_session
                if len(alerts_by_key[akey]) > cap_for_key:
                    report["repeated_alerts"].append(
                        {
                            "line": line_no,
                            "alert_key": akey,
                            "count": len(alerts_by_key[akey]),
                            "ts_iso": ev.get("ts_iso"),
                        }
                    )

                if is_dispbot:
                    explicit_flag = details.get("disp_bot_enabled")
                    if explicit_flag is False or (explicit_flag is None and disp_bot_state is False):
                        report["dispbot_while_off"].append(
                            {
                                "line": line_no,
                                "lead_id": lead_id,
                                "alert_type": alert_type,
                                "reason": "alert_fired_while_disp_bot_off",
                                "ts_iso": ev.get("ts_iso"),
                            }
                        )

                    if lead_id != "-":
                        states = lead_state_history.get(lead_id, [])
                        saw_passive = any(s in ("PII_ACCESSED", "LEAD_VIEWED") for s in states)
                        saw_call = any(s in ("CALL_CONNECTED", "CALL_INITIATED", "CALL_ENDED") for s in states)
                        if saw_passive and not saw_call:
                            report["pii_without_call_alerts"].append(
                                {
                                    "line": line_no,
                                    "lead_id": lead_id,
                                    "states_seen": states[-5:],
                                    "ts_iso": ev.get("ts_iso"),
                                }
                            )

                    if priority != "CRITICAL" and is_in_quiet_hours(ts, quiet_start, quiet_end):
                        report["quiet_hour_alerts"].append(
                            {
                                "line": line_no,
                                "lead_id": lead_id,
                                "alert_type": alert_type,
                                "ts_iso": ev.get("ts_iso"),
                            }
                        )

            # 5. Unhandled exceptions & Circuit Breaker trips
            if ev_type in ("UNHANDLED_EXCEPTION", "EXCEPTION") or level == "ERROR":
                report["exceptions"].append(
                    {"line": line_no, "event_type": ev_type, "details": details, "ts_iso": ev.get("ts_iso")}
                )
            if ev_type == "CIRCUIT_BREAKER_TRIPPED":
                report["circuit_breaker_trips"].append(
                    {"line": line_no, "details": details, "ts_iso": ev.get("ts_iso")}
                )

    if reactive_poll_ts:
        reactive_poll_ts.sort()
        if len(reactive_poll_ts) >= 2:
            gaps = [
                (reactive_poll_ts[i] - reactive_poll_ts[i - 1]).total_seconds()
                for i in range(1, len(reactive_poll_ts))
            ]
            avg_gap = round(sum(gaps) / len(gaps), 1)
            cad_status = "HEALTHY_60S" if 30.0 <= avg_gap <= 95.0 else "CADENCE_DRIFT"
        else:
            avg_gap = 60.0
            cad_status = "HEALTHY_SINGLE_POLL"
        report["reactive_cadence"] = {
            "poll_count": len(reactive_poll_ts),
            "avg_interval_sec": avg_gap,
            "status": cad_status,
        }

    report["critical_count"] = (
        len(report["duplicate_tabs"])
        + len(report["repeated_alerts"])
        + len(report["pii_without_call_alerts"])
        + len(report["quiet_hour_alerts"])
        + len(report["dispbot_while_off"])
        + len(report["exceptions"])
        + len(report["circuit_breaker_trips"])
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit LeapFar structured JSONL logs for spam/tab/PII/DispBot anomalies.")
    parser.add_argument("--file", default="logs/events.jsonl", help="Path to events.jsonl")
    parser.add_argument("--since", default="24h", help="Lookback window (e.g. 24h, 60m, 7d, or ISO timestamp)")
    parser.add_argument("--lead", default="", help="Filter by lead_id substring")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON report")
    args = parser.parse_args()

    rep = audit_events_file(file_path=args.file, since_str=args.since, lead_filter=args.lead)

    if args.json:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    else:
        cad = rep["reactive_cadence"]
        print("=" * 72)
        print(f"LEAPFAR LOG AUDITOR REPORT ({rep['file_path']} | since={args.since})")
        print("=" * 72)
        print(f"  Events Scanned                  : {rep['scanned_events']}")
        print(f"  1. Duplicate Tab Opens          : {len(rep['duplicate_tabs'])}")
        print(f"  2. Repeated Telegram Alerts     : {len(rep['repeated_alerts'])}")
        print(f"  3. PII-Only False-Positive Alert: {len(rep['pii_without_call_alerts'])}")
        print(f"  4. Quiet-Hours DispBot Leaks    : {len(rep['quiet_hour_alerts'])}")
        print(f"  5. DispBot Fired While OFF      : {len(rep['dispbot_while_off'])}")
        print(f"  6. Unhandled Exceptions         : {len(rep['exceptions'])}")
        print(f"  7. Circuit Breaker Trips        : {len(rep['circuit_breaker_trips'])}")
        print(f"  • Colleague TC Skips (Guarded)  : {rep['tc_collision_skipped_count']}")
        print(f"  • Reactive 60s Cadence Health   : {cad['status']} (polls={cad['poll_count']}, avg={cad['avg_interval_sec']}s)")
        print("-" * 72)
        if rep["critical_count"] == 0:
            print("STATUS: PASS (0 anomalies detected)")
        else:
            print(f"STATUS: FAIL ({rep['critical_count']} critical anomaly event(s) detected)")
            for category in (
                "duplicate_tabs",
                "repeated_alerts",
                "pii_without_call_alerts",
                "quiet_hour_alerts",
                "dispbot_while_off",
                "exceptions",
                "circuit_breaker_trips",
            ):
                for item in rep[category][:5]:
                    print(f"  [!] {category.upper()}: {item}")

    return 2 if rep["critical_count"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
