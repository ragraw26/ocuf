"""Known-answer tests for OCUF utilization and classification."""
import os
import sys
import tempfile
import csv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ocuf_utilization as ou  # noqa: E402


def _row(cid, day, status, cost, provider="AWS", list_cost=0.0, cat="Usage"):
    return {"ProviderName": provider, "ChargePeriodStart": f"2026-06-{day:02d}T00:00:00Z", "ChargeCategory": cat,
            "ServiceCategory": "Compute", "CommitmentDiscountId": cid, "CommitmentDiscountType": "Savings Plan",
            "CommitmentDiscountStatus": status, "EffectiveCost": cost, "ListCost": list_cost}


def test_utilization_definition_is_used_over_committed():
    rows = [_row("c1", 1, "Used", 75), _row("c1", 1, "Unused", 25),
            _row("c1", 1, "Used", 10, cat="Purchase")]           # non-usage rows are ignored
    d = ou.daily_utilization(rows)
    v = list(d["c1"].values())[0]
    assert v["used"] == 75 and v["unused"] == 25


def test_same_formula_across_providers():
    rows = []
    for prov, cid in [("AWS", "a"), ("Microsoft", "m"), ("Google Cloud", "g")]:
        for day in range(1, 31):
            rows += [_row(cid, day, "Used", 80, prov), _row(cid, day, "Unused", 20, prov)]
    s = {r["CommitmentDiscountId"]: r for r in ou.summarize(ou.daily_utilization(rows), {})}
    assert all(abs(s[c]["utilization_30d"] - 0.8) < 1e-9 for c in "amg")


def test_classification_rules():
    T, F = 0.90, 0.60
    assert ou.classify(0.97, 0.97, 0.96, 0.0, T, F) == "Healthy"
    assert ou.classify(0.50, 0.70, 0.93, -0.01, T, F) == "Temporary dip"   # only last week low
    assert ou.classify(0.96, 0.76, 0.80, -0.01, T, F) == "Temporary dip"   # recovered in last 3 days
    assert ou.classify(0.70, 0.68, 0.65, 0.005, T, F) == "Temporary dip"   # clearly rising
    assert ou.classify(0.70, 0.70, 0.72, -0.001, T, F) == "At risk"
    assert ou.classify(0.10, 0.10, 0.12, 0.0, T, F) == "Stranded"


def test_synthetic_scenarios_classify_as_designed():
    with tempfile.TemporaryDirectory() as tmp:
        ou.synth(tmp)
        with open(os.path.join(tmp, "focus_synthetic.csv")) as f:
            rows = list(csv.DictReader(f))
        with open(os.path.join(tmp, "commitments.csv")) as f:
            meta = {r["CommitmentDiscountId"]: r for r in csv.DictReader(f)}
    s = {r["CommitmentDiscountId"]: r for r in ou.summarize(ou.daily_utilization(rows), meta)}
    assert s["aws-sp-stranded"]["status"] == "Stranded"
    assert s["gcp-cud-atrisk"]["status"] == "At risk"
    assert s["azure-ri-dip"]["status"] == "Temporary dip"
    assert s["aws-sp-healthy"]["status"] == "Healthy"
    assert s["azure-ri-ramping"]["status"] == "Healthy"            # has grown into its commitment
    # stranded commitment carries the largest projected waste
    worst = max(s.values(), key=lambda r: float(r["projected_unused_cost_to_term_end"] or 0))
    assert worst["CommitmentDiscountId"] == "aws-sp-stranded"


def test_coverage_excludes_unused_rows():
    rows = [_row("c", 1, "Used", 50, list_cost=100), _row("c", 1, "Unused", 50, list_cost=0),
            {**_row("", 1, "", 40, list_cost=40)}]
    c = ou.coverage(rows)[0]
    assert abs(c["coverage"] - 100 / 140) < 1e-4   # reported to 4 decimals
