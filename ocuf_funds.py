"""Appropriation-aware cloud spend monitor for U.S. federal buyers (prototype v0).

Cloud bills move with usage, but federal funds are fixed by appropriation and
obligation. This module reads a FOCUS billing export, maps each charge to a
funding line through a tag, and reports for each line:

  * spend to date against the amount obligated, and the pace against time elapsed
  * the projected spend at the end of the period of availability
  * the projected date the obligated amount runs out, if it does
  * a status: ANTI-DEFICIENCY RISK, WATCH, EXPIRING BALANCE or ON TRACK
  * steady on-demand compute that the commitment planner could cover

It also reports spend that carries no funding tag, because a charge that cannot be
traced to a funding line cannot be checked against one.

This is operational analysis, not legal advice. Whether a projected overrun is an
Anti-Deficiency Act matter, and how to respond, is for the agency's budget office
and counsel to decide.

Usage:
    python ocuf_funds.py monitor --billing examples/funds/billing_focus.csv \
        --funding examples/funds/funding_lines.json --out examples/output/funds \
        --page docs/funds.html
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

TAG_KEY = "funding_line"
WATCH_PACE = 1.10          # spending 10% faster than time elapsed
WATCH_PROJECTED = 0.95     # projected to use 95% or more of the obligation
EXPIRING_SHARE = 0.10      # annual funds projected to leave 10% or more unspent
BURN_WINDOW_DAYS = 30
BASELINE_WINDOW_DAYS = 60
BASELINE_PERCENTILE = 0.10
ONE_YEAR_SAVINGS_VS_ON_DEMAND = 0.31  # low end of the 1-year range in the price data

AUTHORITIES = {
    "ada": "31 U.S.C. 1341(a): an officer may not obligate or spend more than the amount available.",
    "period": "31 U.S.C. 1502(a): funds are available only for needs arising in their period of availability.",
    "expired": "31 U.S.C. 1552: annual funds expire at the end of the fiscal year and are then "
               "available only to adjust or liquidate obligations already made.",
}


@dataclass
class FundingLine:
    id: str
    program: str
    appropriation: str
    fund_type: str          # annual | multi-year | no-year
    period_start: date
    period_end: date
    obligated_usd: float


def _d(s: str) -> date:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s)


def load_funding(path: str) -> tuple[date, list[FundingLine]]:
    with open(path) as f:
        raw = json.load(f)
    lines = [FundingLine(l["id"], l["program"], l["appropriation"], l["fund_type"],
                         _d(l["period_start"]), _d(l["period_end"]), float(l["obligated_usd"]))
             for l in raw["lines"]]
    return _d(raw["as_of"]), lines


def tag_value(tags: str, key: str = TAG_KEY) -> str:
    """FOCUS Tags is a JSON object of key-value pairs; an empty or bad value means untagged."""
    if not tags:
        return ""
    try:
        return str(json.loads(tags).get(key, "") or "")
    except (ValueError, AttributeError):
        return ""


def load_billing(path: str, as_of: date) -> list[dict]:
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            day = _d(r["ChargePeriodStart"])
            if day > as_of:
                continue
            rows.append({
                "day": day,
                "cost": float(r.get("EffectiveCost") or r.get("BilledCost") or 0),
                "line": tag_value(r.get("Tags", "")),
                "service": r.get("ServiceCategory", ""),
                "category": r.get("ChargeCategory", ""),
                "committed": bool(r.get("CommitmentDiscountId")),
            })
    return rows


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def assess_line(fl: FundingLine, rows: list[dict], as_of: date) -> dict:
    mine = [r for r in rows if r["line"] == fl.id and fl.period_start <= r["day"] <= fl.period_end]
    daily = defaultdict(float)
    od_compute = defaultdict(float)
    for r in mine:
        daily[r["day"]] += r["cost"]
        if r["service"] == "Compute" and r["category"] == "Usage" and not r["committed"]:
            od_compute[r["day"]] += r["cost"]

    spent = sum(daily.values())
    total_days = (fl.period_end - fl.period_start).days + 1
    elapsed = max(0, min((as_of - fl.period_start).days + 1, total_days))
    remaining = total_days - elapsed
    elapsed_share = elapsed / total_days if total_days else 0.0
    spent_share = spent / fl.obligated_usd if fl.obligated_usd else 0.0
    pace = spent_share / elapsed_share if elapsed_share else 0.0

    window = [as_of - timedelta(days=i) for i in range(BURN_WINDOW_DAYS)]
    burn = sum(daily.get(d, 0.0) for d in window) / BURN_WINDOW_DAYS
    prior = [as_of - timedelta(days=BURN_WINDOW_DAYS + i) for i in range(BURN_WINDOW_DAYS)]
    prior_burn = sum(daily.get(d, 0.0) for d in prior) / BURN_WINDOW_DAYS
    trend = (burn / prior_burn - 1) if prior_burn else None

    projected = spent + burn * remaining
    balance = fl.obligated_usd - spent
    exhaustion = None
    if burn > 0 and projected > fl.obligated_usd:
        exhaustion = as_of + timedelta(days=int(balance / burn) if balance > 0 else 0)
    projected_unspent = fl.obligated_usd - projected

    base_days = [as_of - timedelta(days=i) for i in range(BASELINE_WINDOW_DAYS)]
    base_days = [d for d in base_days if d >= fl.period_start]
    baseline = percentile([od_compute.get(d, 0.0) for d in base_days], BASELINE_PERCENTILE)
    commit_candidate = baseline * 365
    commit_savings = commit_candidate * ONE_YEAR_SAVINGS_VS_ON_DEMAND

    if projected > fl.obligated_usd:
        status, why, cite = ("ANTI-DEFICIENCY RISK",
                             f"At the last {BURN_WINDOW_DAYS} days' burn rate, the obligation runs out on "
                             f"{exhaustion.isoformat()}, before the period ends on {fl.period_end.isoformat()}.",
                             ["ada"])
    elif pace >= WATCH_PACE or projected >= WATCH_PROJECTED * fl.obligated_usd:
        status, why, cite = ("WATCH",
                             f"Spending is at {pace:.2f}x the pace of time elapsed; projected to use "
                             f"{projected / fl.obligated_usd:.0%} of the obligation.", ["ada"])
    elif fl.fund_type == "annual" and projected_unspent >= EXPIRING_SHARE * fl.obligated_usd:
        status, why, cite = ("EXPIRING BALANCE",
                             f"About ${projected_unspent:,.0f} ({projected_unspent / fl.obligated_usd:.0%}) is "
                             f"projected to be unused when these annual funds expire on {fl.period_end.isoformat()}. "
                             "Plan any reallocation through the budget office; the balance may not be used for "
                             "needs of a later period.", ["period", "expired"])
    else:
        status, why, cite = ("ON TRACK", "Spending is in line with time elapsed and the obligation.", [])

    return {
        "id": fl.id, "program": fl.program, "appropriation": fl.appropriation, "fund_type": fl.fund_type,
        "period_start": fl.period_start.isoformat(), "period_end": fl.period_end.isoformat(),
        "obligated_usd": round(fl.obligated_usd, 2), "spent_usd": round(spent, 2),
        "spent_share": round(spent_share, 4), "elapsed_share": round(elapsed_share, 4), "pace": round(pace, 3),
        "burn_per_day_usd": round(burn, 2),
        "burn_trend_vs_prior_30d": None if trend is None else round(trend, 3),
        "projected_end_usd": round(projected, 2),
        "projected_exhaustion": exhaustion.isoformat() if exhaustion else None,
        "status": status, "reason": why, "authorities": [AUTHORITIES[c] for c in cite],
        "steady_on_demand_compute_per_year_usd": round(commit_candidate, 2),
        "indicative_1yr_commitment_savings_usd": round(commit_savings, 2),
        "daily": [[d.isoformat(), round(daily[d], 2)] for d in sorted(daily)],
    }


def monitor(funding_path: str, billing_path: str) -> dict:
    as_of, lines = load_funding(funding_path)
    rows = load_billing(billing_path, as_of)
    known = {l.id for l in lines}
    total = sum(r["cost"] for r in rows)
    untagged = sum(r["cost"] for r in rows if r["line"] not in known)
    return {
        "as_of": as_of.isoformat(),
        "lines": [assess_line(l, rows, as_of) for l in lines],
        "total_spend_usd": round(total, 2),
        "untraced_spend_usd": round(untagged, 2),
        "untraced_share": round(untagged / total, 4) if total else 0.0,
        "note": "Operational analysis, not legal advice. Budget office and counsel decide any response.",
    }


def to_markdown(rep: dict) -> str:
    order = {"ANTI-DEFICIENCY RISK": 0, "WATCH": 1, "EXPIRING BALANCE": 2, "ON TRACK": 3}
    out = [f"# Cloud spend against federal funds, as of {rep['as_of']}", "",
           "| Funding line | Program | Fund type | Obligated | Spent | Pace | Projected at period end | Status |",
           "| --- | --- | --- | ---: | ---: | ---: | ---: | --- |"]
    for l in sorted(rep["lines"], key=lambda x: order[x["status"]]):
        out.append(f"| {l['id']} | {l['program']} | {l['fund_type']} | ${l['obligated_usd']:,.0f} | "
                   f"${l['spent_usd']:,.0f} | {l['pace']:.2f}x | ${l['projected_end_usd']:,.0f} | {l['status']} |")
    out += ["", "## Findings", ""]
    for l in sorted(rep["lines"], key=lambda x: order[x["status"]]):
        out.append(f"- **{l['id']} ({l['status']})**: {l['reason']}")
        if l["steady_on_demand_compute_per_year_usd"] > 0:
            out.append(f"  - Steady on-demand compute of about ${l['steady_on_demand_compute_per_year_usd']:,.0f} "
                       f"a year could be covered by a commitment; indicative 1-year savings about "
                       f"${l['indicative_1yr_commitment_savings_usd']:,.0f}. Check with `ocuf_planner.py` "
                       "for the term this funding allows.")
        for a in l["authorities"]:
            out.append(f"  - Authority: {a}")
    out += ["", f"Spend with no funding tag: ${rep['untraced_spend_usd']:,.0f} "
                f"({rep['untraced_share']:.1%} of total). Untagged spend cannot be checked against any obligation.",
            "", f"_{rep['note']}_", ""]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    mp = sub.add_parser("monitor")
    mp.add_argument("--billing", required=True)
    mp.add_argument("--funding", required=True)
    mp.add_argument("--out", required=True)
    mp.add_argument("--page", help="also write a standalone HTML page to this path")
    a = ap.parse_args()
    rep = monitor(a.funding, a.billing)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "funds_report.json"), "w") as f:
        json.dump(rep, f, indent=2)
    with open(os.path.join(a.out, "funds_report.md"), "w") as f:
        f.write(to_markdown(rep))
    if a.page:
        tpl = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "funds_template.html")
        with open(tpl) as f:
            html = f.read().replace("__REPORT__", json.dumps(rep).replace("</", "<\\/"))
        with open(a.page, "w") as f:
            f.write(html)
    for l in rep["lines"]:
        print(f"{l['id']:<10} {l['status']:<22} spent ${l['spent_usd']:>12,.0f} of ${l['obligated_usd']:>12,.0f}")
    print(f"untraced spend {rep['untraced_share']:.1%}")


if __name__ == "__main__":
    main()
