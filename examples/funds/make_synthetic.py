"""Generate synthetic FOCUS billing data and funding lines for the funds monitor demo.

All data is invented. Three funding lines show the three non-trivial statuses:
an annual line burning faster than its obligation, an annual line that will leave
funds unspent at fiscal year end, and a no-year line on track with steady on-demand
compute that a commitment could cover. A small share of spend carries no funding tag.

Usage: python examples/funds/make_synthetic.py
"""
import csv, json, os, random
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
START, AS_OF = date(2025, 10, 1), date(2026, 3, 31)
rng = random.Random(7)
FIELDS = ["ProviderName", "BillingAccountId", "ChargePeriodStart", "ChargePeriodEnd", "ChargeCategory",
          "ServiceCategory", "ServiceName", "ResourceId", "CommitmentDiscountId", "ListCost",
          "EffectiveCost", "BilledCost", "Tags"]

def row(day, provider, svc, name, res, cost, line, commit=""):
    c = round(cost * rng.uniform(0.93, 1.07), 2)
    return {"ProviderName": provider, "BillingAccountId": "acct-demo", "ChargePeriodStart": f"{day}T00:00:00Z",
            "ChargePeriodEnd": f"{day + timedelta(days=1)}T00:00:00Z", "ChargeCategory": "Usage",
            "ServiceCategory": svc, "ServiceName": name, "ResourceId": res, "CommitmentDiscountId": commit,
            "ListCost": c, "EffectiveCost": c, "BilledCost": c,
            "Tags": json.dumps({"funding_line": line}) if line else ""}

rows, d = [], START
while d <= AS_OF:
    i = (d - START).days
    ramp = 5500 if i < 92 else 5500 + (i - 92) * 3500 / 90          # AI rollout from January
    rows += [row(d, "AWS", "Compute", "Virtual Machines", "benefits-web", ramp * 0.55, "TO-0101"),
             row(d, "AWS", "Compute", "Virtual Machines", "benefits-sp", ramp * 0.25, "TO-0101", "sp-benefits"),
             row(d, "AWS", "Storage", "Object Storage", "benefits-docs", ramp * 0.20, "TO-0101"),
             row(d, "Azure", "Compute", "Virtual Machines", "analytics-batch", 2100, "TO-0102"),
             row(d, "Azure", "Storage", "Data Lake", "analytics-lake", 900, "TO-0102"),
             row(d, "Google Cloud", "Compute", "Compute Engine", "research-hpc", 4000, "TO-0201"),
             row(d, "Google Cloud", "Storage", "Cloud Storage", "research-data", 1000, "TO-0201"),
             row(d, "AWS", "Networking", "Data Transfer", "shared-egress", 400, "")]
    d += timedelta(days=1)

with open(os.path.join(HERE, "billing_focus.csv"), "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=FIELDS); w.writeheader(); w.writerows(rows)

funding = {"as_of": AS_OF.isoformat(), "note": "Synthetic example. All names and amounts are invented.",
           "lines": [
    {"id": "TO-0101", "program": "Benefits portal", "appropriation": "Salaries and Expenses (FY2026)",
     "fund_type": "annual", "period_start": "2025-10-01", "period_end": "2026-09-30", "obligated_usd": 1800000},
    {"id": "TO-0102", "program": "Analytics platform", "appropriation": "Salaries and Expenses (FY2026)",
     "fund_type": "annual", "period_start": "2025-10-01", "period_end": "2026-09-30", "obligated_usd": 1500000},
    {"id": "TO-0201", "program": "Research cloud", "appropriation": "IT Working Capital Fund (no-year)",
     "fund_type": "no-year", "period_start": "2025-10-01", "period_end": "2027-09-30", "obligated_usd": 4000000}]}
with open(os.path.join(HERE, "funding_lines.json"), "w") as f:
    json.dump(funding, f, indent=2)
print(f"{len(rows)} billing rows, {len(funding['lines'])} funding lines")
