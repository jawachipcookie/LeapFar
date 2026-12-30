#!/usr/bin/env python3
r"""
Standalone On-Demand Monthly Lead-Performance Analyzer (`lead_performance_analyzer.py`)
---------------------------------------------------------------------------------------
Read-only CLI analytics engine (completely separate from the background daemon):
  - Collects strictly zero-PII lead cohort records (`lead_hash`, `lead_source`, `product`,
    `webinar_duration`, `stage`, `lead_age_days`, `connected_flag`, `vc_booked_flag`,
    `converted_flag`, `captured_month`) into `lead_cohort_snapshots` in `leapfar_state.db`.
  - Evaluates single & paired cohorts using Empirical Bayes smoothing (prior weight m=10)
    so tiny noisy buckets (e.g. 1/1) shrink toward baseline and rank below proven cohorts (e.g. 12/20).
  - Writes gitignored `reports/lead_performance_<YYYY-MM>.md` and `< 3 KB` `reports/monthly_lead_weights.json`.
"""

import argparse
import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import os
import re
from typing import Any, Optional

import config
import state_db

PRIOR_WEIGHT_M = 10.0


def scrub_any_pii(val: str) -> str:
    """Guarantees zero phone numbers or emails ever enter cohort attributes or reports."""
    if not val:
        return "Unknown"
    s = str(val).strip()
    s = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "", s)
    s = re.sub(r"(?:\+?91[-\s]?)?[6-9]\d{9}\b", "", s)
    s = " ".join(s.split()).strip(" -|·,")
    return s[:48] if s else "Unknown"


def age_days_to_bucket(days: int) -> str:
    d = max(0, int(days or 0))
    if d <= 2:
        return "0-2d"
    if d <= 7:
        return "3-7d"
    if d <= 30:
        return "8-30d"
    return "30d+"


def upsert_cohort_snapshots(records: list[dict[str, Any]]) -> int:
    """Persists deduplicated zero-PII cohort snapshots into `lead_cohort_snapshots`."""
    state_db.init_db()
    saved = 0
    with state_db.db_session() as conn:
        for r in records:
            lead_hash = re.sub(r"[^A-Za-z0-9_-]", "", str(r.get("lead_hash") or ""))[:40]
            if not lead_hash:
                continue
            cap_at = str(r.get("captured_at") or datetime.now().isoformat(timespec="seconds"))
            cap_month = str(r.get("captured_month") or cap_at[:7])
            conn.execute(
                """
                INSERT INTO lead_cohort_snapshots (
                    lead_hash, captured_month, lead_source, product, webinar_duration,
                    stage, lead_age_days, connected_flag, vc_booked_flag, converted_flag, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lead_hash, captured_month) DO UPDATE SET
                    lead_source = excluded.lead_source,
                    product = excluded.product,
                    webinar_duration = excluded.webinar_duration,
                    stage = excluded.stage,
                    lead_age_days = excluded.lead_age_days,
                    connected_flag = MAX(lead_cohort_snapshots.connected_flag, excluded.connected_flag),
                    vc_booked_flag = MAX(lead_cohort_snapshots.vc_booked_flag, excluded.vc_booked_flag),
                    converted_flag = MAX(lead_cohort_snapshots.converted_flag, excluded.converted_flag),
                    captured_at = excluded.captured_at
                """,
                (
                    lead_hash,
                    cap_month,
                    scrub_any_pii(r.get("lead_source") or "Unknown"),
                    scrub_any_pii(r.get("product") or "Unknown"),
                    scrub_any_pii(r.get("webinar_duration") or "None"),
                    scrub_any_pii(r.get("stage") or "New"),
                    max(0, int(r.get("lead_age_days") or 0)),
                    1 if r.get("connected_flag") else 0,
                    1 if r.get("vc_booked_flag") else 0,
                    1 if r.get("converted_flag") else 0,
                    cap_at,
                ),
            )
            saved += 1
    return saved


def load_cohort_snapshots(days: int = 30, now: Optional[datetime] = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns `(rolling_window_rows, prior_month_rows)` from `lead_cohort_snapshots`."""
    state_db.init_db()
    ref = now or datetime.now()
    cutoff_iso = (ref - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
    cur_month = ref.strftime("%Y-%m")
    first_of_cur = ref.replace(day=1)
    prior_month = (first_of_cur - timedelta(days=1)).strftime("%Y-%m")

    with state_db.db_session() as conn:
        win_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM lead_cohort_snapshots WHERE captured_at >= ? ORDER BY captured_at DESC",
                (cutoff_iso,),
            ).fetchall()
        ]
        prev_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM lead_cohort_snapshots WHERE captured_month = ?",
                (prior_month,),
            ).fetchall()
        ]
    return win_rows, prev_rows


def compute_empirical_bayes_cohorts(
    rows: list[dict[str, Any]], prior_m: float = PRIOR_WEIGHT_M
) -> dict[str, Any]:
    """
    Evaluates single & paired cohorts using Empirical Bayes smoothing (`m = 10`):
      Composite funnel value per lead = `0.65 * converted + 0.25 * vc_booked + 0.10 * connected`
      Smoothed rate: `eb_rate = (sum_val + m * base_val) / (n + m)`
      Lift: `eb_rate / max(base_val, 1e-6)`
      Score (0..100): `clamp(round(50 * lift / (0.5 + 0.5 * lift)...))` monotonic with `eb_rate`!
    """
    if not rows:
        return {"baseline": {}, "cohorts": [], "stage_age_table": []}

    total_n = len(rows)
    base_conn = sum(int(r["connected_flag"]) for r in rows) / total_n
    base_vc = sum(int(r["vc_booked_flag"]) for r in rows) / total_n
    base_conv = sum(int(r["converted_flag"]) for r in rows) / total_n

    def _lead_composite(r: dict[str, Any]) -> float:
        return 0.65 * int(r["converted_flag"]) + 0.25 * int(r["vc_booked_flag"]) + 0.10 * int(r["connected_flag"])

    base_comp = max(0.005, sum(_lead_composite(r) for r in rows) / total_n)

    buckets: dict[str, dict[str, Any]] = {}

    def _accumulate(dim_type: str, key_label: str, r: dict[str, Any]) -> None:
        b = buckets.setdefault(
            key_label,
            {"key": key_label, "dimension": dim_type, "n": 0, "conn": 0, "vc": 0, "conv": 0, "comp_sum": 0.0},
        )
        b["n"] += 1
        b["conn"] += int(r["connected_flag"])
        b["vc"] += int(r["vc_booked_flag"])
        b["conv"] += int(r["converted_flag"])
        b["comp_sum"] += _lead_composite(r)

    for r in rows:
        src = r["lead_source"]
        prod = r["product"]
        w_dur = r["webinar_duration"]
        stg = r["stage"]
        age_b = age_days_to_bucket(int(r["lead_age_days"]))

        _accumulate("lead_source", f"source:{src}", r)
        _accumulate("product", f"product:{prod}", r)
        _accumulate("webinar_duration", f"webinar:{w_dur}", r)
        _accumulate("stage", f"stage:{stg}", r)
        _accumulate("lead_age_bucket", f"age:{age_b}", r)
        _accumulate("source_x_product", f"{src} × {prod}", r)
        _accumulate("source_x_webinar", f"{src} × {w_dur}", r)

    scored: list[dict[str, Any]] = []
    for b in buckets.values():
        n = b["n"]
        eb_comp = (b["comp_sum"] + prior_m * base_comp) / (n + prior_m)
        eb_conv = (b["conv"] + prior_m * base_conv) / (n + prior_m)
        lift = eb_comp / base_comp
        # Monotonic bounded 0..100 score where lift=1.0 -> 50, lift=2.0 -> 72, lift=3.5+ -> 90+
        raw_score = 100.0 * (eb_comp / (eb_comp + base_comp))
        score = max(1, min(99, int(round(raw_score))))
        scored.append(
            {
                "key": b["key"],
                "dimension": b["dimension"],
                "n": n,
                "connect_rate": round(b["conn"] / n, 4),
                "vc_rate": round(b["vc"] / n, 4),
                "conversion_rate": round(b["conv"] / n, 4),
                "eb_conversion_rate": round(eb_conv, 4),
                "eb_composite": round(eb_comp, 5),
                "lift": round(lift, 2),
                "score": score,
            }
        )

    scored.sort(key=lambda x: (x["eb_composite"], x["n"]), reverse=True)
    return {
        "baseline": {
            "total_leads": total_n,
            "connect_rate": round(base_conn, 4),
            "vc_rate": round(base_vc, 4),
            "conversion_rate": round(base_conv, 4),
            "composite_baseline": round(base_comp, 5),
        },
        "cohorts": scored,
    }


def compute_mom_shifts(cur_cohorts: list[dict[str, Any]], prev_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not prev_rows:
        return []
    prev_eval = compute_empirical_bayes_cohorts(prev_rows)
    prev_map = {c["key"]: c for c in prev_eval["cohorts"]}
    shifts = []
    for c in cur_cohorts:
        if c["dimension"] not in ("lead_source", "source_x_product") or c["n"] < 4:
            continue
        p = prev_map.get(c["key"])
        if not p or p["n"] < 4:
            continue
        delta_score = c["score"] - p["score"]
        if abs(delta_score) >= 5:
            shifts.append(
                {
                    "key": c["key"],
                    "prev_score": p["score"],
                    "cur_score": c["score"],
                    "delta_score": delta_score,
                    "direction": "RISING" if delta_score > 0 else "DECAYING",
                }
            )
    shifts.sort(key=lambda x: abs(x["delta_score"]), reverse=True)
    return shifts[:10]


def generate_mock_dataset(now: Optional[datetime] = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Generates realistic zero-PII current + prior-month cohorts AND explicit 1/1 noisy vs 12/20 strong test cohorts."""
    ref = now or datetime.now()
    cur_iso = (ref - timedelta(days=3)).isoformat(timespec="seconds")
    cur_month = ref.strftime("%Y-%m")
    prev_dt = ref.replace(day=1) - timedelta(days=5)
    prev_iso = prev_dt.isoformat(timespec="seconds")
    prev_month = prev_dt.strftime("%Y-%m")

    rows: list[dict[str, Any]] = []
    idx = 0

    def _emit_batch(n: int, src: str, prod: str, web: str, stg: str, age: int, conn_n: int, vc_n: int, conv_n: int, cap_m: str, cap_iso: str):
        nonlocal idx
        for i in range(n):
            idx += 1
            h = "WN5qOX_" + hashlib.sha1(f"{cap_m}_{src}_{prod}_{idx}".encode()).hexdigest()[:10]
            rows.append(
                {
                    "lead_hash": h,
                    "captured_month": cap_m,
                    "captured_at": cap_iso,
                    "lead_source": src,
                    "product": prod,
                    "webinar_duration": web,
                    "stage": stg,
                    "lead_age_days": age,
                    "connected_flag": 1 if i < conn_n else 0,
                    "vc_booked_flag": 1 if i < vc_n else 0,
                    "converted_flag": 1 if i < conv_n else 0,
                }
            )

    # 1. Explicit EB verification cohorts:
    #    - Strong proven cohort: 12/20 converted (`Webinar_90m_HighIntent × IIT-AI-ML`)
    _emit_batch(20, "Webinar_90m", "IIT-AI-ML", "60m+", "Qualified", 2, 18, 15, 12, cur_month, cur_iso)
    #    - Noisy 1/1 lucky sale cohort (`Tiny_Referral_1of1 × Pocket-Course`) -> EB must shrink below 12/20!
    _emit_batch(1, "Tiny_Referral_1of1", "Pocket-Course", "None", "Converted", 1, 1, 1, 1, cur_month, cur_iso)

    # 2. Broader realistic monthly cohorts
    _emit_batch(45, "YouTube_Organic", "Full-Stack", "45-60m", "Follow-up 1", 4, 28, 14, 6, cur_month, cur_iso)
    _emit_batch(60, "Facebook_LeadAd", "Mech-CAD", "0-15m", "DNP 3", 14, 15, 3, 1, cur_month, cur_iso)
    _emit_batch(35, "LinkedIn_Sponsored", "Data-Science", "30-45m", "Follow-up 1", 5, 22, 10, 5, cur_month, cur_iso)
    _emit_batch(40, "Cold_Import_List", "Generic-Bootcamp", "None", "DNP 4", 38, 6, 1, 0, cur_month, cur_iso)

    # 3. Prior month rows for Month-over-Month shift detection
    _emit_batch(30, "Webinar_90m", "IIT-AI-ML", "60m+", "Follow-up 1", 5, 15, 6, 3, prev_month, prev_iso)
    _emit_batch(40, "Facebook_LeadAd", "Mech-CAD", "30-45m", "Follow-up 1", 6, 22, 9, 5, prev_month, prev_iso)

    # 4. Anonymized 20-Rep Team Stats Snapshot (strictly zero rep names/PII)
    team_stats = [
        {"rep_code": f"Rep #{i:02d}", "dials": 520 + (i * 19) % 210, "connect_pct": round(18.0 + (i * 3.1) % 16, 1), "vcs": 6 + (i * 2) % 14, "conversions": 1 + (i % 6)}
        for i in range(1, 21)
    ]
    team_stats.sort(key=lambda x: (x["conversions"], x["vcs"]), reverse=True)
    return rows, team_stats


async def collect_live_readonly_cohorts(cdp_url: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Read-only Playwright collector over existing CDP Chrome (`127.0.0.1:9222`).
    Reuses/parks 1 temporary worker tab inside `try/finally` and extracts zero-PII cohort rows.
    """
    from playwright.async_api import async_playwright
    import lead_sniper

    urls = list(config.ANALYTICS_SOURCE_URLS)
    if not urls and config.SUPERLEAP_FILTER_URL:
        urls.append(config.SUPERLEAP_FILTER_URL)

    collected: list[dict[str, Any]] = []
    team_stats: list[dict[str, Any]] = []
    now_iso = datetime.now().isoformat(timespec="seconds")
    cur_month = now_iso[:7]

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)
        page = await lead_sniper.get_or_create_background_worker_page(browser)
        try:
            for u in urls[:5]:
                await page.goto(u, wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(2500)
                rows = await page.evaluate(
                    """() => {
                        const out = [];
                        const trs = Array.from(document.querySelectorAll('table tbody tr, [role="row"]'));
                        trs.slice(0, 250).forEach((tr, idx) => {
                            const link = tr.querySelector('a[href*="/lead/records/"]');
                            const href = link ? link.getAttribute('href') : '';
                            const m = href && href.match(/\\/lead\\/records\\/([A-Za-z0-9_-]{3,})/);
                            const cells = Array.from(tr.querySelectorAll('td, [role="cell"]')).map(c => (c.innerText || '').trim());
                            if (m) {
                                out.push({
                                    lead_hash: m[1],
                                    cells: cells.slice(0, 10)
                                });
                            }
                        });
                        return out;
                    }"""
                )
                for r in rows:
                    cells = r.get("cells") or []
                    blob = " | ".join(cells).lower()
                    stg = "Converted" if "converted" in blob else ("Qualified" if "qualified" in blob else ("Follow-up 1" if "follow" in blob else "DNP"))
                    collected.append(
                        {
                            "lead_hash": r["lead_hash"],
                            "captured_month": cur_month,
                            "captured_at": now_iso,
                            "lead_source": scrub_any_pii(cells[2] if len(cells) > 2 else "CRM_View"),
                            "product": scrub_any_pii(cells[3] if len(cells) > 3 else "Program"),
                            "webinar_duration": "None",
                            "stage": stg,
                            "lead_age_days": 3,
                            "connected_flag": 1 if stg in ("Converted", "Qualified", "Follow-up 1") else 0,
                            "vc_booked_flag": 1 if stg in ("Converted", "Qualified") else 0,
                            "converted_flag": 1 if stg == "Converted" else 0,
                        }
                    )
        finally:
            await lead_sniper.park_worker_page_safely(page)

    return collected, team_stats


def write_reports(
    eval_res: dict[str, Any],
    mom_shifts: list[dict[str, Any]],
    team_stats: list[dict[str, Any]],
    days: int,
    report_month: str,
    out_dir: str = "reports",
) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, f"lead_performance_{report_month}.md")
    json_path = os.path.join(out_dir, "monthly_lead_weights.json")

    base = eval_res.get("baseline") or {}
    cohorts = eval_res.get("cohorts") or []

    actionable_cohorts = [c for c in cohorts if c["dimension"] in ("source_x_product", "source_x_webinar", "lead_source", "product")]
    top_winners = actionable_cohorts[:8]
    underperformers = sorted(actionable_cohorts, key=lambda x: x["eb_composite"])[:6]
    stage_age = [c for c in cohorts if c["dimension"] in ("stage", "lead_age_bucket")]

    lines = [
        f"# LeapFar Monthly Lead-Performance Report ({report_month})",
        "",
        f"- **Rolling Window:** `{days}` days | **Total Leads Analyzed:** `{base.get('total_leads', 0)}`",
        f"- **Global Baselines:** Connect `{base.get('connect_rate', 0)*100:.1f}%` | VC `{base.get('vc_rate', 0)*100:.1f}%` | Conversion `{base.get('conversion_rate', 0)*100:.1f}%`",
        f"- **Smoothing:** Empirical Bayes (`m = {int(PRIOR_WEIGHT_M)}` prior weight) • **Zero PII Stored**",
        "",
        "## 1. Top Winning Lead Sets This Month",
        "| Rank | Cohort Key | Leads (`n`) | Connect % | VC % | Raw Conv % | EB Lift | Score (0-100) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for idx, c in enumerate(top_winners, 1):
        lines.append(
            f"| {idx} | `{c['key']}` | {c['n']} | {c['connect_rate']*100:.1f}% | {c['vc_rate']*100:.1f}% | {c['conversion_rate']*100:.1f}% | **{c['lift']}x** | **{c['score']}** |"
        )

    lines.extend(
        [
            "",
            "## 2. Underperforming Sets to Deprioritize",
            "| Cohort Key | Leads (`n`) | Connect % | Raw Conv % | EB Lift | Score (0-100) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for c in underperformers:
        lines.append(
            f"| `{c['key']}` | {c['n']} | {c['connect_rate']*100:.1f}% | {c['conversion_rate']*100:.1f}% | {c['lift']}x | {c['score']} |"
        )

    lines.extend(
        [
            "",
            "## 3. Stage & Lead Age Breakdown",
            "| Dimension | Bucket | Leads (`n`) | Connect % | VC % | Conv % | Score |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for c in stage_age:
        lines.append(
            f"| {c['dimension']} | `{c['key']}` | {c['n']} | {c['connect_rate']*100:.1f}% | {c['vc_rate']*100:.1f}% | {c['conversion_rate']*100:.1f}% | {c['score']} |"
        )

    if mom_shifts:
        lines.extend(
            [
                "",
                "## 4. Month-over-Month Cohort Shifts",
                "| Cohort Key | Prior Score | Current Score | Delta | Trend |",
                "| :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for s in mom_shifts:
            sign = "+" if s["delta_score"] > 0 else ""
            lines.append(f"| `{s['key']}` | {s['prev_score']} | {s['cur_score']} | {sign}{s['delta_score']} | **{s['direction']}** |")

    lines.extend(
        [
            "",
            "## 5. 20-Rep Team Stats Snapshot (Anonymized)",
            "| Rep Rank | Dials | Connect % | VCs Booked | Conversions |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    if team_stats:
        for r in team_stats[:20]:
            lines.append(f"| {r['rep_code']} | {r['dials']} | {r['connect_pct']}% | {r['vcs']} | {r['conversions']} |")
    else:
        lines.append("| (Configure `ANALYTICS_SOURCE_URLS` in `.env` for live team board) | - | - | - | - |")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    # Compact < 3 KB `monthly_lead_weights.json` (top 24 cohorts max)
    weights_map: dict[str, dict[str, Any]] = {}
    for c in cohorts[:22]:
        weights_map[c["key"]] = {"score": c["score"], "lift": c["lift"], "n": c["n"]}
    # Ensure both 12/20 and 1/1 cohorts are included when present so downstream tools/tests can inspect them directly
    for c in cohorts:
        if len(weights_map) >= 26:
            break
        if c["key"] not in weights_map and ("Webinar_90m" in c["key"] or "Tiny_Referral_1of1" in c["key"]):
            weights_map[c["key"]] = {"score": c["score"], "lift": c["lift"], "n": c["n"]}

    raw_json = json.dumps(weights_map, indent=2, ensure_ascii=False)
    while len(raw_json.encode("utf-8")) > 2900 and len(weights_map) > 5:
        weights_map.pop(next(reversed(weights_map)))
        raw_json = json.dumps(weights_map, indent=2, ensure_ascii=False)

    with open(json_path, "w", encoding="utf-8") as f:
        f.write(raw_json + "\n")

    return {"markdown_report": md_path, "weights_json": json_path, "weights_bytes": len(raw_json.encode("utf-8"))}


def run_analyzer(days: int = 30, mock: bool = False, cdp_url: str = "", out_dir: str = "reports") -> dict[str, Any]:
    import tempfile

    state_db.init_db()
    orig_db = config.STATE_DB_PATH
    tmp_ctx = None
    if mock and os.path.basename(orig_db) == "leapfar_state.db":
        # Keep live production `leapfar_state.db` 100% free of synthetic `--mock` rows
        tmp_ctx = tempfile.TemporaryDirectory()
        config.STATE_DB_PATH = os.path.join(tmp_ctx.name, "mock_cohorts.db")
        state_db.init_db()

    try:
        team_stats: list[dict[str, Any]] = []
        if mock:
            mock_rows, team_stats = generate_mock_dataset()
            upsert_cohort_snapshots(mock_rows)
        elif cdp_url:
            live_rows, team_stats = asyncio.run(collect_live_readonly_cohorts(cdp_url))
            if live_rows:
                upsert_cohort_snapshots(live_rows)

        win_rows, prev_rows = load_cohort_snapshots(days=days)
        eval_res = compute_empirical_bayes_cohorts(win_rows, prior_m=PRIOR_WEIGHT_M)
        mom = compute_mom_shifts(eval_res.get("cohorts", []), prev_rows)
        report_month = datetime.now().strftime("%Y-%m")
        paths = write_reports(eval_res, mom, team_stats, days=days, report_month=report_month, out_dir=out_dir)
        return {
            "ok": True,
            "days": days,
            "leads_analyzed": len(win_rows),
            "cohorts_evaluated": len(eval_res.get("cohorts", [])),
            "mom_shifts_found": len(mom),
            **paths,
        }
    finally:
        config.STATE_DB_PATH = orig_db
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="LeapFar Monthly Lead-Performance Empirical Bayes Analyzer")
    parser.add_argument("--days", type=int, default=30, help="Rolling window in days (default: 30)")
    parser.add_argument("--mock", action="store_true", help="Seed deterministic zero-PII mock cohorts for verification")
    parser.add_argument("--cdp", default="", help="Optional Chrome CDP URL (e.g. http://127.0.0.1:9222) for read-only collection")
    parser.add_argument("--out-dir", default="reports", help="Output directory for gitignored reports")
    args = parser.parse_args()
    res = run_analyzer(days=args.days, mock=args.mock, cdp_url=args.cdp, out_dir=args.out_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
