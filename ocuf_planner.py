"""Commitment planner for U.S. federal buyers (prototype v0).

Recommends a cloud commitment mix that stays inside stated federal budget and
contract constraints, using official prices from the weekly pipeline snapshot.

It separates two kinds of output:
  * TECHNICAL: follows from the inputs and the constraints encoded below.
  * COUNSEL REVIEW: a legal treatment the agency's counsel or contracting
    officer must confirm (for example, that a commitment is a severable service).

This is economic and operational analysis, not legal advice.

Usage:
    python ocuf_planner.py plan --scenario examples/planner_scenario.json \
        --prices data/2026-11-30/prices_normalized.csv --out examples/output/planner
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from dataclasses import dataclass, field

HOURS_PER_YEAR = 8760

# Rules encoded as constraints. Each carries the authority it rests on so the
# output can cite it; none of these is a legal conclusion.
RULES = {
    "no_upfront": "31 U.S.C. 3324(a): payment may not exceed the value of service already provided, "
                  "so only no-upfront (monthly, in arrears) payment options are recommended.",
    "annual_term": "Annual (fiscal-year) funds: commitments are limited to 12 months or less. 41 U.S.C. 3902 "
                   "allows a severable-services contract of up to one year to cross fiscal years and be "
                   "obligated in full from current-year funds.",
    "multi_year_term": "Multiple-year or no-year funds: GAO B-317636 holds the one-year limits do not restrict "
                       "severable-services contracts funded by such appropriations, so the term may be matched "
                       "to the period the funds remain available.",
    "pop_cap": "The commitment term is capped at the remaining base period of performance, so it does not "
               "depend on an option being exercised.",
    "vehicle": "The contract vehicle's stated permissions are applied as limits on term.",
    "low_case": "Commitment is sized to the low-case usage forecast, so committed capacity stays used if "
                "usage falls to the low case.",
}


@dataclass
class Scenario:
    provider: str
    sku: str
    commitment_type: str          # e.g. "EC2 Instance Savings Plan", "Savings plan", "Resource-based CUD"
    appropriation: str            # "annual", "multi-year", "no-year"
    funds_available_years: float  # remaining availability of the funds (annual funds: 1)
    base_pop_remaining_years: float
    vehicle_max_term_years: int   # 0 = vehicle does not permit commitments, 1, or 3
    expected_instances: float     # expected steady baseline (instances running all hours)
    low_case_instances: float     # low-case steady baseline
    tranches: int = 12            # stagger purchases over this many months
    notes: list = field(default_factory=list)


def load_prices(path: str, provider: str, sku: str, commitment_type: str) -> dict:
    """Return {'on_demand': rate, 1: rate, 3: rate} for no-upfront / monthly payment."""
    out: dict = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r["provider"] != provider or r["sku"] != sku:
                continue
            rate = float(r["hourly_rate_usd"])
            if r["pricing_model"] == "on_demand":
                out["on_demand"] = rate
            elif r["commitment_type"] == commitment_type and r["payment_option"] in ("No Upfront", "Monthly"):
                out[int(r["term_years"])] = rate
    if "on_demand" not in out:
        raise ValueError(f"no on-demand price for {provider} {sku}")
    return out


def allowed_term(s: Scenario) -> tuple[int, list[str], list[str]]:
    """Longest commitment term (years) the constraints allow, with rule and counsel notes."""
    rules, counsel = ["no_upfront", "vehicle", "pop_cap"], []
    if s.vehicle_max_term_years <= 0:
        return 0, rules, ["Vehicle does not permit commitments: confirm whether a modification or another "
                          "vehicle is available."]
    if s.appropriation == "annual":
        cap = 1
        rules.append("annual_term")
        counsel.append("Confirm the commitment is a severable service so 41 U.S.C. 3902 applies.")
    elif s.appropriation in ("multi-year", "no-year"):
        cap = 3 if s.funds_available_years >= 3 else 1
        rules.append("multi_year_term")
        counsel.append("Confirm the funds' period of availability and that B-317636 applies to this commitment.")
    else:
        raise ValueError("appropriation must be annual, multi-year or no-year")
    cap = min(cap, s.vehicle_max_term_years)
    if s.base_pop_remaining_years < cap:
        cap = 1 if s.base_pop_remaining_years >= 1 else 0
    # providers sell 1- and 3-year terms only
    term = 3 if cap >= 3 else (1 if cap >= 1 else 0)
    return term, rules, counsel


def year_one_coverage(tranches: int) -> float:
    """Average share of the committed level in place during year one when bought in equal monthly tranches."""
    tranches = max(1, min(12, tranches))
    months = [min(m + 1, tranches) / tranches for m in range(12)]
    return sum(months) / 12


def plan(s: Scenario, prices: dict) -> dict:
    term, rule_keys, counsel = allowed_term(s)
    od = prices["on_demand"]
    commit_level = s.low_case_instances if term else 0.0
    rate = prices.get(term) if term else None
    if term and rate is None:
        raise ValueError(f"no {term}-year no-upfront price for {s.provider} {s.sku} {s.commitment_type}")
    if term:
        rule_keys.append("low_case")

    def annual_cost(instances_committed: float, cov: float) -> float:
        covered = instances_committed * cov
        on_demand = s.expected_instances - covered
        return (covered * rate + on_demand * od) * HOURS_PER_YEAR if term else s.expected_instances * od * HOURS_PER_YEAR

    all_od = s.expected_instances * od * HOURS_PER_YEAR
    cov1 = year_one_coverage(s.tranches) if term else 0.0
    yr1 = annual_cost(commit_level, cov1)
    steady = annual_cost(commit_level, 1.0)
    bench3 = prices.get(3)
    bench = (commit_level * bench3 + (s.expected_instances - commit_level) * od) * HOURS_PER_YEAR if bench3 else None

    # risk if the agency instead committed at the expected level and usage fell to the low case
    over = max(0.0, s.expected_instances - s.low_case_instances)
    risk_at_expected = over * rate * HOURS_PER_YEAR * term if term else 0.0

    return {
        "inputs": s.__dict__,
        "prices_per_hour": {str(k): v for k, v in prices.items()},
        "recommendation": {
            "class": "TECHNICAL",
            "term_years": term,
            "payment_option": "No Upfront (monthly, in arrears)" if term else "On-demand only",
            "committed_instances": commit_level,
            "stagger": ("a single purchase" if s.tranches <= 1 else f"{s.tranches} equal monthly tranches") if term else "n/a",
        },
        "annual_cost_usd": {
            "all_on_demand": round(all_od, 2),
            "year_one_with_stagger": round(yr1, 2),
            "steady_state": round(steady, 2),
            "benchmark_3yr_at_same_commit_level": round(bench, 2) if bench else None,
        },
        "savings_vs_on_demand_pct": {
            "year_one": round(100 * (1 - yr1 / all_od), 1),
            "steady_state": round(100 * (1 - steady / all_od), 1),
        },
        "gap_to_3yr_benchmark_usd_per_year": round(steady - bench, 2) if bench and term == 1 else 0.0,
        "unused_commitment_risk": {
            "at_recommended_level_if_low_case_usd": 0.0,
            "if_committed_at_expected_level_and_low_case_occurs_usd": round(risk_at_expected, 2),
        },
        "constraints_applied": [RULES[k] for k in rule_keys],
        "requires_counsel_review": counsel,
        "disclaimer": "Economic and operational analysis, not legal advice. Items under requires_counsel_review "
                      "must be confirmed by the agency's counsel or contracting officer.",
    }


def to_markdown(p: dict) -> str:
    r, c, s = p["recommendation"], p["annual_cost_usd"], p["savings_vs_on_demand_pct"]
    i = p["inputs"]
    lines = [
        f"# Commitment plan: {i['provider']} {i['sku']} ({i['commitment_type']})",
        "",
        f"Appropriation: {i['appropriation']}; base period of performance remaining: {i['base_pop_remaining_years']} years; "
        f"vehicle max term: {i['vehicle_max_term_years']} years. Expected baseline {i['expected_instances']} instances, "
        f"low case {i['low_case_instances']}.",
        "",
        "## Recommendation (technical)",
        f"- Term: {r['term_years']} year(s); payment: {r['payment_option']}",
        f"- Commit: {r['committed_instances']} instances, bought as {r['stagger']}",
        "",
        "## Annual cost (USD)",
        f"- All on-demand: {c['all_on_demand']:,.0f}",
        f"- Year one, staggered: {c['year_one_with_stagger']:,.0f} ({s['year_one']}% saved)",
        f"- Steady state: {c['steady_state']:,.0f} ({s['steady_state']}% saved)",
    ]
    if c["benchmark_3yr_at_same_commit_level"]:
        lines.append(f"- 3-year benchmark at same level: {c['benchmark_3yr_at_same_commit_level']:,.0f} "
                     f"(gap left by the constraint: {p['gap_to_3yr_benchmark_usd_per_year']:,.0f} per year)")
    u = p["unused_commitment_risk"]
    lines += ["", "## Unused-commitment risk",
              f"- At the recommended level, if usage falls to the low case: {u['at_recommended_level_if_low_case_usd']:,.0f}",
              f"- If committed at the expected level instead: {u['if_committed_at_expected_level_and_low_case_occurs_usd']:,.0f}",
              "", "## Constraints applied"] + [f"- {x}" for x in p["constraints_applied"]]
    lines += ["", "## Requires counsel review"] + [f"- {x}" for x in p["requires_counsel_review"]]
    lines += ["", f"_{p['disclaimer']}_", ""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan")
    pp.add_argument("--scenario", required=True)
    pp.add_argument("--prices", required=True)
    pp.add_argument("--out", required=True, help="output path prefix (writes .json and .md)")
    a = ap.parse_args()
    s = Scenario(**json.load(open(a.scenario)))
    prices = load_prices(a.prices, s.provider, s.sku, s.commitment_type)
    result = plan(s, prices)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    json.dump(result, open(a.out + ".json", "w"), indent=2)
    open(a.out + ".md", "w").write(to_markdown(result))
    print(to_markdown(result))


if __name__ == "__main__":
    main()
