import json
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ocuf_funds as fm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START = date(2025, 10, 1)


def line(obligated, fund_type="annual", end=date(2026, 9, 30)):
    return fm.FundingLine("L1", "Prog", "S&E", fund_type, START, end, obligated)


def rows(per_day, days, committed=False, service="Compute"):
    return [{"day": START + timedelta(days=i), "cost": per_day, "line": "L1", "service": service,
             "category": "Usage", "committed": committed} for i in range(days)]


def test_tag_value_reads_focus_tags_and_tolerates_bad_input():
    assert fm.tag_value(json.dumps({"funding_line": "TO-1"})) == "TO-1"
    assert fm.tag_value("") == ""
    assert fm.tag_value("not json") == ""


def test_percentile_interpolates():
    assert fm.percentile([0, 10], 0.5) == 5
    assert fm.percentile([], 0.1) == 0.0


def test_anti_deficiency_risk_and_exhaustion_date():
    # 100/day for 100 days = 10,000 spent; 265 days left at 100/day -> 36,500 projected
    as_of = START + timedelta(days=99)
    r = fm.assess_line(line(20000), rows(100, 100), as_of)
    assert r["status"] == "ANTI-DEFICIENCY RISK"
    assert r["spent_usd"] == 10000
    assert r["projected_end_usd"] == 36500
    assert r["projected_exhaustion"] == (as_of + timedelta(days=100)).isoformat()


def test_expiring_balance_for_annual_funds_only():
    as_of = START + timedelta(days=99)
    r = fm.assess_line(line(100000), rows(100, 100), as_of)
    assert r["status"] == "EXPIRING BALANCE"
    r2 = fm.assess_line(line(100000, fund_type="no-year"), rows(100, 100), as_of)
    assert r2["status"] == "ON TRACK"


def test_watch_when_close_to_obligation():
    as_of = START + timedelta(days=99)
    r = fm.assess_line(line(37500), rows(100, 100), as_of)  # projected 36,500 = 97% of obligation
    assert r["status"] == "WATCH"


def test_committed_spend_is_not_a_commitment_candidate():
    as_of = START + timedelta(days=99)
    r = fm.assess_line(line(100000), rows(100, 100, committed=True), as_of)
    assert r["steady_on_demand_compute_per_year_usd"] == 0
    r2 = fm.assess_line(line(100000), rows(100, 100), as_of)
    assert r2["steady_on_demand_compute_per_year_usd"] == 36500


def test_synthetic_example_end_to_end():
    rep = fm.monitor(os.path.join(ROOT, "examples/funds/funding_lines.json"),
                     os.path.join(ROOT, "examples/funds/billing_focus.csv"))
    status = {l["id"]: l["status"] for l in rep["lines"]}
    assert status == {"TO-0101": "ANTI-DEFICIENCY RISK", "TO-0102": "EXPIRING BALANCE", "TO-0201": "ON TRACK"}
    assert 0 < rep["untraced_share"] < 0.05
    md = fm.to_markdown(rep)
    assert md.index("TO-0101") < md.index("TO-0201")  # most urgent line listed first
