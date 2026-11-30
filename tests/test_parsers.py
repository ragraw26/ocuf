"""Parser tests built from the documented response shapes of each pricing API.
They check this code's logic, not live API output: run `fetch` once and spot-check
a few rows against each provider's pricing page."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ocuf_pricing as op  # noqa: E402

SHAPE = {"shape_class": "gp-4x16", "vcpu": 4.0, "memory_gib": 16.0, "aws_instance": "m7i.xlarge",
         "azure_sku": "Standard_D4s_v5", "gcp_family": "N2", "gcp_machine": "n2-standard-4", "oci_series": "E5"}
T = "2026-11-28T00:00:00Z"


def test_aws_on_demand_and_reserved():
    item = {"product": {"attributes": {"instanceType": "m7i.xlarge"}},
            "terms": {"OnDemand": {"a": {"priceDimensions": {"x": {"unit": "Hrs", "pricePerUnit": {"USD": "0.2016"}}}}},
                      "Reserved": {
                          "nu": {"termAttributes": {"LeaseContractLength": "1yr", "PurchaseOption": "No Upfront",
                                                    "OfferingClass": "standard"},
                                 "priceDimensions": {"h": {"unit": "Hrs", "pricePerUnit": {"USD": "0.1334"}}}},
                          "au": {"termAttributes": {"LeaseContractLength": "3yr", "PurchaseOption": "All Upfront",
                                                    "OfferingClass": "standard"},
                                 "priceDimensions": {"h": {"unit": "Hrs", "pricePerUnit": {"USD": "0"}},
                                                     "q": {"unit": "Quantity", "pricePerUnit": {"USD": "2190"}}}}}}}
    rows = op.parse_aws_product(json.dumps(item), SHAPE, T)
    od = [r for r in rows if r.pricing_model == "on_demand"]
    assert len(od) == 1 and od[0].hourly_rate_usd == 0.2016
    au = [r for r in rows if r.payment_option == "All Upfront"][0]
    assert au.term_years == 3 and abs(au.hourly_rate_usd - 2190 / (8760 * 3)) < 1e-6


def test_aws_savings_plans_skip_dedicated():
    results = [
        {"usageType": "BoxUsage:m7i.xlarge", "rate": "0.1022", "properties": [{"name": "instanceType", "value": "m7i.xlarge"}],
         "savingsPlanOffering": {"planType": "Compute", "durationSeconds": 94608000, "paymentOption": "No Upfront"}},
        {"usageType": "DedicatedUsage:m7i.xlarge", "rate": "0.11", "properties": [{"name": "instanceType", "value": "m7i.xlarge"}],
         "savingsPlanOffering": {"planType": "Compute", "durationSeconds": 94608000, "paymentOption": "No Upfront"}},
    ]
    rows = op.parse_aws_sp_rates(results, {"m7i.xlarge": SHAPE}, T)
    assert len(rows) == 1 and rows[0].term_years == 3 and rows[0].commitment_type == "Compute Savings Plan"


def test_aws_public_files():
    # Structures copied from AWS's public price files (Nov 2026)
    od = {"manifest": {}, "regions": {"US East (N. Virginia)": {
        "m7i xlarge US East N. Virginia Linux": {"price": "0.2016000000", "Instance Type": "m7i.xlarge", "vCPU": "4",
                                                  "Memory": "16 GiB", "Operating System": "Linux", "Pre Installed S/W": "NA"},
        "r7a large US East N. Virginia Linux": {"price": "0.1521500000", "Instance Type": "r7a.large",
                                                 "Operating System": "Linux", "Pre Installed S/W": "NA"}}}}
    rows = op.parse_aws_public_ondemand(od, {"m7i.xlarge": SHAPE}, T)
    assert len(rows) == 1 and rows[0].hourly_rate_usd == 0.2016
    sp = {"manifest": {}, "sets": {}, "regions": {"US East (N. Virginia)": {
        "ComputeSavingsPlans 1 year No Upfront": {"price": "0.14811", "LeaseContractLength": "1",
                                                  "PurchaseOption": "No Upfront", "ec2:Tenancy": "Shared"},
        "EC2InstanceSavingsPlans 3 year All Upfront": {"price": "0.07959", "LeaseContractLength": "3",
                                                       "PurchaseOption": "All Upfront", "ec2:Tenancy": "Shared"}}}}
    rows = op.parse_aws_public_sp(sp, SHAPE, T)
    assert {(r.commitment_type, r.term_years, r.payment_option, r.hourly_rate_usd) for r in rows} == {
        ("Compute Savings Plan", 1, "No Upfront", 0.14811), ("EC2 Instance Savings Plan", 3, "All Upfront", 0.07959)}


def test_azure_filters_and_reservation_hourly():
    items = [
        {"armSkuName": "Standard_D4s_v5", "productName": "Virtual Machines DSv5 Series", "skuName": "D4s v5",
         "type": "Consumption", "unitOfMeasure": "1 Hour", "retailPrice": 0.192,
         "savingsPlan": [{"term": "1 Year", "retailPrice": 0.1317}, {"term": "3 Years", "retailPrice": 0.0884}]},
        {"armSkuName": "Standard_D4s_v5", "productName": "Virtual Machines DSv5 Series Windows", "skuName": "D4s v5",
         "type": "Consumption", "unitOfMeasure": "1 Hour", "retailPrice": 0.376},
        {"armSkuName": "Standard_D4s_v5", "productName": "Virtual Machines DSv5 Series", "skuName": "D4s v5 Spot",
         "type": "Consumption", "unitOfMeasure": "1 Hour", "retailPrice": 0.041},
        {"armSkuName": "Standard_D4s_v5", "productName": "Virtual Machines DSv5 Series", "skuName": "D4s v5",
         "type": "Reservation", "reservationTerm": "3 Years", "unitOfMeasure": "1 Hour", "retailPrice": 1992.0},
    ]
    rows = op.parse_azure_items(items, SHAPE, T)
    od = [r for r in rows if r.pricing_model == "on_demand"]
    assert len(od) == 1 and od[0].hourly_rate_usd == 0.192
    assert sum(1 for r in rows if r.commitment_type == "Savings plan") == 2
    res = [r for r in rows if r.commitment_type == "Reservation"][0]
    assert abs(res.hourly_rate_usd - 1992 / (8760 * 3)) < 1e-6


def test_gcp_per_unit_pricing():
    def sku(desc, usage, units, nanos, region="us-east1"):
        return {"description": desc, "serviceRegions": [region], "category": {"usageType": usage},
                "pricingInfo": [{"pricingExpression": {"tieredRates": [{"unitPrice": {"units": units, "nanos": nanos}}]}}]}
    skus = [sku("N2 Instance Core running in Americas", "OnDemand", "0", 31611000),
            sku("N2 Instance Ram running in Americas", "OnDemand", "0", 4237000),
            sku("N2 Custom Instance Core running in Americas", "OnDemand", "0", 33191550),
            sku("Commitment v1: N2 Cpu in Americas for 1 Year", "Commit1Yr", "0", 19915000),
            sku("Commitment v1: N2 Ram in Americas for 1 Year", "Commit1Yr", "0", 2669000),
            sku("N2 Instance Core running in Europe", "OnDemand", "0", 99000000, region="europe-west1")]
    rates = op.parse_gcp_skus(skus, "N2", "us-east1")
    assert abs(rates[("OnDemand", "cpu")] - 0.031611) < 1e-9  # custom SKU and other regions ignored
    rows = op.gcp_rows_from_rates(rates, SHAPE, T)
    od = [r for r in rows if r.pricing_model == "on_demand"][0]
    assert abs(od.hourly_rate_usd - (4 * 0.031611 + 16 * 0.004237)) < 1e-6
    assert any(r.term_years == 1 for r in rows) and not any(r.term_years == 3 for r in rows)


def test_oci_flex_pricing():
    items = [{"displayName": "Compute - Standard - E5 - OCPU", "currencyCodeLocalizations": [
                {"currencyCode": "USD", "prices": [{"model": "PAY_AS_YOU_GO", "value": 0.03}]}]},
             {"displayName": "Compute - Standard - E5 - Memory", "currencyCodeLocalizations": [
                {"currencyCode": "USD", "prices": [{"model": "PAY_AS_YOU_GO", "value": 0.002}]}]}]
    rows = op.oci_rows_from_rates(op.parse_oci_items(items, "E5"), SHAPE, T)
    assert len(rows) == 1 and abs(rows[0].hourly_rate_usd - 0.092) < 1e-9
    # live API quirks: "OCI - " prefix and doubled spaces
    quirky = [{"displayName": "OCI - Compute - Standard - E6 - OCPU", "currencyCodeLocalizations": [
                  {"currencyCode": "USD", "prices": [{"model": "PAY_AS_YOU_GO", "value": 0.03}]}]},
              {"displayName": "Compute - Standard - E6  - Memory", "currencyCodeLocalizations": [
                  {"currencyCode": "USD", "prices": [{"model": "PAY_AS_YOU_GO", "value": 0.002}]}]}]
    assert op.parse_oci_items(quirky, "E6") == {"ocpu": 0.03, "mem": 0.002}


def test_carry_forward_uses_newest_snapshot_with_provider(tmp_path):
    import csv as _csv
    cols = [f.name for f in op.fields(op.PriceRow)]

    def snap(day, providers):
        d = tmp_path / day
        d.mkdir()
        with open(d / "prices_normalized.csv", "w", newline="") as fh:
            w = _csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for p in providers:
                w.writerow({c: "" for c in cols} | {"provider": p, "retrieved_at": day})
    snap("2026-11-23", ["AWS", "Azure"])
    snap("2026-11-30", ["AWS"])                 # newest snapshot is missing Azure
    rows = op.carry_forward(str(tmp_path), ["azure", "gcp"])
    assert [r["retrieved_at"] for r in rows] == ["2026-11-23"]   # Azure from the older snapshot; no GCP anywhere


def test_monthly_cost_logic():
    # 10 committed, 8 used: pay all 10 at commit rate; nothing at on-demand
    assert op.monthly_cost(0.1, 0.2, True, 10, 8, 730) == 10 * 730 * 0.1
    # 12 used: 2 overflow at on-demand
    assert abs(op.monthly_cost(0.1, 0.2, True, 10, 12, 730) - (730 + 2 * 730 * 0.2)) < 1e-9
    # on-demand with 20% automatic discount
    assert abs(op.monthly_cost(0.2, 0.2, False, 10, 8, 730, 0.2) - 8 * 730 * 0.16) < 1e-9
