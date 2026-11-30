"""Known-answer tests for the federal commitment planner."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ocuf_planner as op  # noqa: E402

PRICES = {"on_demand": 0.2016, 1: 0.13336, 3: 0.09145}


def _s(**kw):
    base = dict(provider="AWS", sku="m7i.xlarge", commitment_type="EC2 Instance Savings Plan",
                appropriation="annual", funds_available_years=1, base_pop_remaining_years=1,
                vehicle_max_term_years=3, expected_instances=100, low_case_instances=80, tranches=12)
    base.update(kw)
    return op.Scenario(**base)


def test_annual_funds_limit_term_to_one_year_and_flag_counsel():
    p = op.plan(_s(), PRICES)
    assert p["recommendation"]["term_years"] == 1
    assert any("severable" in x for x in p["requires_counsel_review"])


def test_never_recommends_upfront_payment():
    for appr in ("annual", "no-year"):
        p = op.plan(_s(appropriation=appr, funds_available_years=3, base_pop_remaining_years=3), PRICES)
        assert "No Upfront" in p["recommendation"]["payment_option"]


def test_vehicle_without_commitments_gives_on_demand_only():
    p = op.plan(_s(vehicle_max_term_years=0), PRICES)
    assert p["recommendation"]["term_years"] == 0
    assert p["savings_vs_on_demand_pct"]["steady_state"] == 0.0


def test_no_year_funds_allow_three_years_but_pop_caps_it():
    assert op.plan(_s(appropriation="no-year", funds_available_years=3, base_pop_remaining_years=3), PRICES)["recommendation"]["term_years"] == 3
    assert op.plan(_s(appropriation="no-year", funds_available_years=3, base_pop_remaining_years=1), PRICES)["recommendation"]["term_years"] == 1


def test_commit_sized_to_low_case_and_stagger_math():
    p = op.plan(_s(expected_instances=80, low_case_instances=80), PRICES)
    assert p["recommendation"]["committed_instances"] == 80
    assert abs(op.year_one_coverage(12) - 6.5 / 12) < 1e-9
    assert p["savings_vs_on_demand_pct"]["steady_state"] == 33.8     # 1 - 0.13336/0.2016
    assert p["savings_vs_on_demand_pct"]["year_one"] == 18.3
