"""
OCUF commitment utilization: measure committed cloud capacity against actual use,
on one definition for every provider, from FOCUS-format billing data.

Definitions (per commitment, per day):
    committed value  = EffectiveCost of all rows for the commitment (Used + Unused)
    used value       = EffectiveCost of rows with CommitmentDiscountStatus = "Used"
    unused value     = EffectiveCost of rows with CommitmentDiscountStatus = "Unused"
    utilization      = used value / committed value

FOCUS (FinOps Open Cost and Usage Specification) reports the amortized cost of a
commitment's idle portion as Usage rows marked Unused, the same way for AWS,
Microsoft and Google Cloud exports, so one formula works across providers.

Classification (rolling windows, thresholds are parameters):
    Healthy        30-day utilization >= target
    Temporary dip  only the last 7 days are low; or the month is low but the last
                   3 days are back at target; or the 30-day trend is clearly rising
    At risk        floor <= 30-day utilization < target, flat or falling
    Stranded       30-day utilization < floor, flat or falling: capacity that is
                   unlikely to be used before the term ends

Usage:
    python ocuf_utilization.py synth   --out examples/            # synthetic FOCUS data
    python ocuf_utilization.py analyze --focus examples/focus_synthetic.csv \
                                       --commitments examples/commitments.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import random
from collections import defaultdict
from datetime import date, datetime, timedelta

FOCUS_COLUMNS = [
    "ProviderName", "BillingAccountId", "ChargePeriodStart", "ChargePeriodEnd", "ChargeCategory",
    "ServiceCategory", "ServiceName", "ResourceId", "SkuId", "CommitmentDiscountId",
    "CommitmentDiscountName", "CommitmentDiscountType", "CommitmentDiscountCategory",
    "CommitmentDiscountStatus", "ListCost", "EffectiveCost", "BilledCost",
]


# ------------------------------------------------------------------ synthetic data

SCENARIOS = [
    # id, provider, type, category, $/day committed, pattern, list/effective ratio
    ("aws-sp-healthy", "AWS", "Savings Plan", "Spend", 240.0, "healthy", 1.97),
    ("aws-sp-stranded", "AWS", "Savings Plan", "Spend", 180.0, "stranded", 1.97),
    ("azure-ri-dip", "Microsoft", "Reservation", "Usage", 150.0, "dip", 2.53),
    ("azure-ri-ramping", "Microsoft", "Reservation", "Usage", 120.0, "ramping", 2.53),
    ("gcp-cud-atrisk", "Google Cloud", "Committed Use Discount", "Usage", 200.0, "at_risk", 2.22),
    ("gcp-cud-seasonal", "Google Cloud", "Committed Use Discount", "Usage", 90.0, "seasonal", 2.22),
]


def _pattern(kind: str, day: int, n: int, rng: random.Random) -> float:
    noise = rng.uniform(-0.02, 0.02)
    if kind == "healthy":
        u = 0.97
    elif kind == "stranded":            # workload migrated away at day 60
        u = 0.95 if day < 60 else max(0.25 - 0.002 * (day - 60), 0.10)
    elif kind == "dip":                 # one-week maintenance window near the end
        u = 0.30 if n - 12 <= day < n - 5 else 0.96
    elif kind == "ramping":             # new workload growing into its commitment
        u = min(0.35 + 0.004 * day, 0.98)
    elif kind == "at_risk":             # slow decline
        u = 0.95 - 0.0015 * day
    elif kind == "seasonal":
        u = 0.80 + 0.15 * (1 if (day // 30) % 2 == 0 else -1) * 0.5
    else:
        u = 0.9
    return min(max(u + noise, 0.0), 1.0)


def synth(out_dir: str, days: int = 180, start: date = date(2026, 6, 1), seed: int = 7) -> None:
    rng = random.Random(seed)
    os.makedirs(out_dir, exist_ok=True)
    rows, meta = [], []
    for cid, prov, ctype, ccat, per_day, kind, ratio in SCENARIOS:
        term_years = 1 if "ramping" in cid or "dip" in cid else 3
        c_start = start
        meta.append({"CommitmentDiscountId": cid, "ProviderName": prov, "CommitmentDiscountType": ctype,
                     "TermStart": c_start.isoformat(),
                     "TermEnd": (c_start + timedelta(days=365 * term_years)).isoformat(),
                     "CommittedCostPerDay": per_day, "Scenario": kind})
        for d in range(days):
            day = start + timedelta(days=d)
            u = _pattern(kind, d, days, rng)
            used, unused = round(per_day * u, 4), round(per_day * (1 - u), 4)
            base = {"ProviderName": prov, "BillingAccountId": f"acct-{prov[:3].lower()}",
                    "ChargePeriodStart": day.isoformat() + "T00:00:00Z",
                    "ChargePeriodEnd": (day + timedelta(days=1)).isoformat() + "T00:00:00Z",
                    "ChargeCategory": "Usage", "ServiceCategory": "Compute", "ServiceName": "Virtual Machines",
                    "SkuId": "compute-4x16", "CommitmentDiscountId": cid, "CommitmentDiscountName": cid,
                    "CommitmentDiscountType": ctype, "CommitmentDiscountCategory": ccat, "BilledCost": 0}
            rows.append({**base, "ResourceId": f"{cid}-vms", "CommitmentDiscountStatus": "Used",
                         "ListCost": round(used * ratio, 4), "EffectiveCost": used})
            if unused > 0:
                rows.append({**base, "ResourceId": "", "CommitmentDiscountStatus": "Unused",
                             "ListCost": 0, "EffectiveCost": unused})
            # uncovered on-demand usage alongside, so coverage can be measured
            od = round(per_day * 0.15 * ratio * rng.uniform(0.8, 1.2), 4)
            rows.append({**base, "ResourceId": f"{cid}-ondemand", "CommitmentDiscountId": "",
                         "CommitmentDiscountName": "", "CommitmentDiscountType": "", "CommitmentDiscountCategory": "",
                         "CommitmentDiscountStatus": "", "ListCost": od, "EffectiveCost": od, "BilledCost": od})
    with open(os.path.join(out_dir, "focus_synthetic.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FOCUS_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(out_dir, "commitments.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(meta[0].keys()))
        w.writeheader()
        w.writerows(meta)
    print(f"wrote {len(rows)} FOCUS rows and {len(meta)} commitments -> {out_dir}")


# -------------------------------------------------------------------- the method

def _day(ts: str) -> date:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).date()


def daily_utilization(focus_rows: list[dict]) -> dict:
    """{commitment_id: {day: {"used": x, "unused": y, "provider": p, "type": t}}}"""
    out: dict = defaultdict(dict)
    for r in focus_rows:
        cid = r.get("CommitmentDiscountId")
        status = r.get("CommitmentDiscountStatus")
        if not cid or status not in ("Used", "Unused") or r.get("ChargeCategory") != "Usage":
            continue
        d = _day(r["ChargePeriodStart"])
        rec = out[cid].setdefault(d, {"used": 0.0, "unused": 0.0, "provider": r.get("ProviderName", ""),
                                      "type": r.get("CommitmentDiscountType", "")})
        rec["used" if status == "Used" else "unused"] += float(r["EffectiveCost"] or 0)
    return out


def _window(series: list[tuple[date, dict]], n: int) -> float | None:
    tail = series[-n:]
    used = sum(v["used"] for _, v in tail)
    total = used + sum(v["unused"] for _, v in tail)
    return used / total if total else None


def _slope(values: list[float]) -> float:
    """Least-squares slope per day."""
    n = len(values)
    if n < 2:
        return 0.0
    mx, my = (n - 1) / 2, sum(values) / n
    num = sum((i - mx) * (v - my) for i, v in enumerate(values))
    den = sum((i - mx) ** 2 for i in range(n))
    return num / den if den else 0.0


def classify(u3: float, u7: float, u30: float, slope30: float, target: float, floor: float,
             recovery_slope: float = 0.002) -> str:
    if u30 >= target and u7 >= target:
        return "Healthy"
    if u30 >= target and u7 < target:
        return "Temporary dip"          # only the last week is low
    if u3 >= target:
        return "Temporary dip"          # low month, but the last 3 days are back at target
    if slope30 >= recovery_slope:
        return "Temporary dip"          # below target but clearly recovering
    if u30 < floor:
        return "Stranded"
    return "At risk"


def summarize(daily: dict, meta: dict, target: float = 0.90, floor: float = 0.60) -> list[dict]:
    out = []
    for cid, by_day in daily.items():
        series = sorted(by_day.items())
        if not series:
            continue
        u3, u7, u30 = _window(series, 3), _window(series, 7), _window(series, 30)
        ttd = _window(series, len(series))
        last30 = [v["used"] / (v["used"] + v["unused"]) for _, v in series[-30:] if v["used"] + v["unused"]]
        slope = _slope(last30)
        status = classify(u3, u7, u30, slope, target, floor)
        unused_to_date = sum(v["unused"] for _, v in series)
        last_day = series[-1][0]
        m = meta.get(cid, {})
        days_left, projected = "", ""
        if m.get("TermEnd"):
            days_left = max((date.fromisoformat(m["TermEnd"]) - last_day).days, 0)
            per_day = float(m.get("CommittedCostPerDay") or 0) or \
                sum(v["used"] + v["unused"] for _, v in series[-30:]) / min(len(series), 30)
            projected = round(per_day * days_left * (1 - u30), 2)
        out.append({
            "CommitmentDiscountId": cid, "ProviderName": series[-1][1]["provider"],
            "CommitmentDiscountType": series[-1][1]["type"], "days_observed": len(series),
            "utilization_7d": round(u7, 4), "utilization_30d": round(u30, 4),
            "utilization_to_date": round(ttd, 4), "trend_per_day_30d": round(slope, 5), "status": status,
            "unused_cost_to_date": round(unused_to_date, 2), "days_left_in_term": days_left,
            "projected_unused_cost_to_term_end": projected,
        })
    order = {"Stranded": 0, "At risk": 1, "Temporary dip": 2, "Healthy": 3}
    out.sort(key=lambda r: (order[r["status"]], -float(r["projected_unused_cost_to_term_end"] or 0)))
    return out


def coverage(focus_rows: list[dict]) -> list[dict]:
    """Share of compute usage (at list price) that commitments covered, per provider."""
    cov: dict = defaultdict(lambda: [0.0, 0.0])
    for r in focus_rows:
        if r.get("ChargeCategory") != "Usage" or r.get("ServiceCategory") != "Compute":
            continue
        if r.get("CommitmentDiscountStatus") == "Unused":
            continue
        lc = float(r.get("ListCost") or 0)
        cov[r["ProviderName"]][1] += lc
        if r.get("CommitmentDiscountStatus") == "Used":
            cov[r["ProviderName"]][0] += lc
    return [{"ProviderName": p, "covered_list_cost": round(c, 2), "total_list_cost": round(t, 2),
             "coverage": round(c / t, 4) if t else ""} for p, (c, t) in sorted(cov.items())]


def daily_rows(daily: dict) -> list[dict]:
    rows = []
    for cid, by_day in sorted(daily.items()):
        for d, v in sorted(by_day.items()):
            tot = v["used"] + v["unused"]
            rows.append({"CommitmentDiscountId": cid, "ProviderName": v["provider"], "date": d.isoformat(),
                         "committed_value": round(tot, 4), "used_value": round(v["used"], 4),
                         "unused_value": round(v["unused"], 4),
                         "utilization": round(v["used"] / tot, 4) if tot else ""})
    return rows


def _write(path: str, rows: list[dict]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {path}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("synth", help="write synthetic FOCUS billing data with known scenarios")
    s.add_argument("--out", default="examples")
    s.add_argument("--days", type=int, default=180)
    a = sub.add_parser("analyze", help="measure utilization and classify each commitment")
    a.add_argument("--focus", required=True, help="FOCUS-format cost and usage CSV")
    a.add_argument("--commitments", help="optional CSV with CommitmentDiscountId, TermEnd, CommittedCostPerDay")
    a.add_argument("--target", type=float, default=0.90)
    a.add_argument("--floor", type=float, default=0.60)
    a.add_argument("--out", default=".")
    args = ap.parse_args(argv)
    if args.cmd == "synth":
        synth(args.out, args.days)
        return
    with open(args.focus, newline="") as f:
        rows = list(csv.DictReader(f))
    meta = {}
    if args.commitments:
        with open(args.commitments, newline="") as f:
            meta = {r["CommitmentDiscountId"]: r for r in csv.DictReader(f)}
    daily = daily_utilization(rows)
    summary = summarize(daily, meta, args.target, args.floor)
    os.makedirs(args.out, exist_ok=True)
    _write(os.path.join(args.out, "commitment_summary.csv"), summary)
    _write(os.path.join(args.out, "commitment_utilization_daily.csv"), daily_rows(daily))
    _write(os.path.join(args.out, "coverage_by_provider.csv"), coverage(rows))
    print()
    for r in summary:
        proj = f", projected unused to term end ${float(r['projected_unused_cost_to_term_end']):,.0f}" \
            if r["projected_unused_cost_to_term_end"] != "" else ""
        print(f"{r['status']:<14} {r['CommitmentDiscountId']:<20} 30d {r['utilization_30d']:.0%}  "
              f"7d {r['utilization_7d']:.0%}  trend {r['trend_per_day_30d']:+.4f}/day{proj}")


if __name__ == "__main__":
    main()
