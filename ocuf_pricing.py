"""
OCUF pricing pipeline: pull public list prices for comparable VM shapes from the
official pricing APIs of AWS, Microsoft Azure, Google Cloud and Oracle Cloud,
normalize them into one table, and compare on-demand vs commitment options.

Uses public list prices only. No account-specific, negotiated or private pricing.

Usage:
    python ocuf_pricing.py fetch   [--providers aws,azure,gcp,oci] [--out prices_normalized.csv]
    python ocuf_pricing.py compare [--prices prices_normalized.csv] [--committed 10] [--used 8]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict, fields
from datetime import datetime, timezone

HOURS_PER_YEAR = 8760
HOURS_PER_MONTH = 730

# Region per provider. Edit to compare other regions.
REGIONS = {
    "aws": {"code": "us-east-1", "location": "US East (N. Virginia)"},
    "azure": {"code": "eastus"},
    "gcp": {"code": "us-east1"},
    "oci": {"code": "global (same list price in all commercial regions)"},
}

AZURE_API = "https://prices.azure.com/api/retail/prices"
GCP_API = "https://cloudbilling.googleapis.com/v1/services/6F81-5844-456A/skus"  # Compute Engine
OCI_API = "https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/"


@dataclass
class PriceRow:
    provider: str
    shape_class: str
    sku: str
    region: str
    vcpu: float
    memory_gib: float
    pricing_model: str        # on_demand | commitment
    commitment_type: str      # e.g. Compute Savings Plan, Reserved Instance (standard), Reservation, Resource CUD
    term_years: int           # 0 for on-demand
    payment_option: str       # No Upfront | Partial Upfront | All Upfront | n/a
    hourly_rate_usd: float    # effective hourly rate, upfront amortized over the term
    source_api: str
    retrieved_at: str


_SESSION = None


def http():
    """requests session that retries rate limits (429) and server errors with backoff."""
    global _SESSION
    if _SESSION is None:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        _SESSION = requests.Session()
        retry = Retry(total=6, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
                      allowed_methods=["GET"], respect_retry_after_header=True)
        _SESSION.mount("https://", HTTPAdapter(max_retries=retry))
        _SESSION.headers["User-Agent"] = "ocuf-pricing (github.com/ragraw26/ocuf)"
    return _SESSION


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_shapes(path: str = "shapes.csv") -> list[dict]:
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["vcpu"] = float(r["vcpu"])
        r["memory_gib"] = float(r["memory_gib"])
    return rows


# --------------------------------------------------------------------------- AWS
# On-demand and Reserved Instances: AWS Price List Query API (boto3 "pricing").
# Savings Plans: boto3 "savingsplans" describe_savings_plans_offering_rates.
# Both are free public-price APIs but need any valid AWS credentials to call.

def parse_aws_product(price_list_item: str | dict, shape: dict, retrieved: str) -> list[PriceRow]:
    item = json.loads(price_list_item) if isinstance(price_list_item, str) else price_list_item
    attrs = item["product"]["attributes"]
    inst = attrs["instanceType"]
    rows: list[PriceRow] = []
    base = dict(provider="AWS", shape_class=shape["shape_class"], sku=inst, region=REGIONS["aws"]["code"],
                vcpu=shape["vcpu"], memory_gib=shape["memory_gib"], source_api="AWS Price List Query API",
                retrieved_at=retrieved)
    for term in item.get("terms", {}).get("OnDemand", {}).values():
        for dim in term["priceDimensions"].values():
            if dim.get("unit") == "Hrs":
                rate = float(dim["pricePerUnit"]["USD"])
                if rate > 0:
                    rows.append(PriceRow(**base, pricing_model="on_demand", commitment_type="On-demand",
                                         term_years=0, payment_option="n/a", hourly_rate_usd=rate))
    for term in item.get("terms", {}).get("Reserved", {}).values():
        ta = term["termAttributes"]
        years = 1 if ta["LeaseContractLength"].startswith("1") else 3
        hourly, upfront = 0.0, 0.0
        for dim in term["priceDimensions"].values():
            usd = float(dim["pricePerUnit"]["USD"])
            if dim.get("unit") == "Hrs":
                hourly += usd
            elif dim.get("unit") == "Quantity":
                upfront += usd
        eff = hourly + upfront / (HOURS_PER_YEAR * years)
        rows.append(PriceRow(**base, pricing_model="commitment",
                             commitment_type=f"Reserved Instance ({ta.get('OfferingClass', 'standard')})",
                             term_years=years, payment_option=ta["PurchaseOption"], hourly_rate_usd=round(eff, 6)))
    return rows


def parse_aws_sp_rates(search_results: list[dict], shapes_by_aws: dict, retrieved: str) -> list[PriceRow]:
    rows = []
    for r in search_results:
        if "BoxUsage" not in r.get("usageType", ""):
            continue  # skip dedicated host / dedicated instance usage
        props = {p["name"]: p["value"] for p in r.get("properties", [])}
        inst = props.get("instanceType")
        shape = shapes_by_aws.get(inst)
        if not shape:
            continue
        off = r["savingsPlanOffering"]
        years = round(int(off["durationSeconds"]) / 31536000)
        label = "Compute Savings Plan" if off["planType"] == "Compute" else "EC2 Instance Savings Plan"
        rows.append(PriceRow(provider="AWS", shape_class=shape["shape_class"], sku=inst, region=REGIONS["aws"]["code"],
                             vcpu=shape["vcpu"], memory_gib=shape["memory_gib"], pricing_model="commitment",
                             commitment_type=label, term_years=years, payment_option=off["paymentOption"],
                             hourly_rate_usd=float(r["rate"]), source_api="AWS Savings Plans API",
                             retrieved_at=retrieved))
    return rows


def fetch_aws(shapes: list[dict]) -> list[PriceRow]:
    import boto3  # pip install boto3 ; needs AWS credentials (any account)
    retrieved = now_iso()
    pricing = boto3.client("pricing", region_name="us-east-1")
    rows: list[PriceRow] = []
    for s in shapes:
        filters = [
            {"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in {
                "instanceType": s["aws_instance"], "location": REGIONS["aws"]["location"],
                "operatingSystem": "Linux", "tenancy": "Shared", "preInstalledSw": "NA",
                "capacitystatus": "Used", "licenseModel": "No License required"}.items()
        ]
        token = None
        while True:
            kw = dict(ServiceCode="AmazonEC2", Filters=filters, MaxResults=100)
            if token:
                kw["NextToken"] = token
            resp = pricing.get_products(**kw)
            for item in resp["PriceList"]:
                rows += parse_aws_product(item, s, retrieved)
            token = resp.get("NextToken")
            if not token:
                break
    sp = boto3.client("savingsplans", region_name="us-east-1")
    by_aws = {s["aws_instance"]: s for s in shapes}
    token = None
    while True:
        kw = dict(savingsPlanTypes=["Compute", "EC2Instance"], products=["EC2"], serviceCodes=["AmazonEC2"],
                  savingsPlanPaymentOptions=["No Upfront", "Partial Upfront", "All Upfront"],
                  filters=[{"name": "region", "values": [REGIONS["aws"]["code"]]},
                           {"name": "instanceType", "values": list(by_aws)},
                           {"name": "productDescription", "values": ["Linux/UNIX"]},
                           {"name": "tenancy", "values": ["shared"]}],
                  maxResults=1000)
        if token:
            kw["nextToken"] = token
        resp = sp.describe_savings_plans_offering_rates(**kw)
        rows += parse_aws_sp_rates(resp.get("searchResults", []), by_aws, retrieved)
        token = resp.get("nextToken")
        if not token:
            break
    return rows


# AWS, no credentials: the public JSON price files that aws.amazon.com's own
# pricing pages load (on-demand page and Savings Plans page). Same numbers the
# pages show; undocumented paths, so the documented API above is the fallback.
AWS_PUBLIC = "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps"


def _aws_location_path() -> str:
    from urllib.parse import quote
    return quote(REGIONS["aws"]["location"])


def parse_aws_public_ondemand(data: dict, shapes_by_aws: dict, retrieved: str) -> list[PriceRow]:
    rows = []
    entries = data.get("regions", {}).get(REGIONS["aws"]["location"], {})
    for e in entries.values():
        inst = e.get("Instance Type")
        shape = shapes_by_aws.get(inst)
        if not shape or e.get("Operating System", "Linux") != "Linux" or e.get("Pre Installed S/W", "NA") != "NA":
            continue
        rows.append(PriceRow(provider="AWS", shape_class=shape["shape_class"], sku=inst, region=REGIONS["aws"]["code"],
                             vcpu=shape["vcpu"], memory_gib=shape["memory_gib"], pricing_model="on_demand",
                             commitment_type="On-demand", term_years=0, payment_option="n/a",
                             hourly_rate_usd=float(e["price"]),
                             source_api="AWS public price file (EC2 on-demand pricing page)", retrieved_at=retrieved))
    return rows


def parse_aws_public_sp(data: dict, shape: dict, retrieved: str) -> list[PriceRow]:
    rows = []
    entries = data.get("regions", {}).get(REGIONS["aws"]["location"], {})
    for name, e in entries.items():
        if e.get("ec2:Tenancy", "Shared") != "Shared":
            continue
        label = "Compute Savings Plan" if name.startswith("ComputeSavingsPlans") else (
            "EC2 Instance Savings Plan" if name.startswith("EC2InstanceSavingsPlans") else None)
        if not label:
            continue
        rows.append(PriceRow(provider="AWS", shape_class=shape["shape_class"], sku=shape["aws_instance"],
                             region=REGIONS["aws"]["code"], vcpu=shape["vcpu"], memory_gib=shape["memory_gib"],
                             pricing_model="commitment", commitment_type=label,
                             term_years=int(e["LeaseContractLength"]), payment_option=e["PurchaseOption"],
                             hourly_rate_usd=float(e["price"]),
                             source_api="AWS public price file (Savings Plans pricing page)", retrieved_at=retrieved))
    return rows


def fetch_aws_public(shapes: list[dict]) -> list[PriceRow]:
    retrieved = now_iso()
    loc = _aws_location_path()
    by_aws = {s["aws_instance"]: s for s in shapes}
    r = http().get(f"{AWS_PUBLIC}/ec2/USD/current/ec2-ondemand-without-sec-sel/{loc}/Linux/index.json", timeout=120)
    r.raise_for_status()
    rows = parse_aws_public_ondemand(r.json(), by_aws, retrieved)
    for s in shapes:
        url = (f"{AWS_PUBLIC}/computesavingsplan/USD/current/compute-instance-savings-plan-ec2-calc/"
               f"{s['aws_instance']}/{loc}/Linux/NA/Shared/index.json")
        r = http().get(url, timeout=60)
        if r.status_code != 200:
            print(f"aws: no Savings Plans file for {s['aws_instance']} ({r.status_code})", file=sys.stderr)
            continue
        rows += parse_aws_public_sp(r.json(), s, retrieved)
    return rows


# ------------------------------------------------------------------------- Azure
# Azure Retail Prices API: public, no authentication.

def parse_azure_items(items: list[dict], shape: dict, retrieved: str) -> list[PriceRow]:
    rows = []
    base = dict(provider="Azure", shape_class=shape["shape_class"], sku=shape["azure_sku"],
                region=REGIONS["azure"]["code"], vcpu=shape["vcpu"], memory_gib=shape["memory_gib"],
                source_api="Azure Retail Prices API", retrieved_at=retrieved)
    for it in items:
        name = f'{it.get("productName", "")} {it.get("skuName", "")}'
        if "Windows" in name or "Spot" in name or "Low Priority" in name:
            continue
        if it.get("armSkuName") != shape["azure_sku"]:
            continue
        t = it.get("type")
        if t == "Consumption" and it.get("unitOfMeasure") == "1 Hour":
            rows.append(PriceRow(**base, pricing_model="on_demand", commitment_type="Pay-as-you-go",
                                 term_years=0, payment_option="n/a", hourly_rate_usd=float(it["retailPrice"])))
            for spl in it.get("savingsPlan", []) or []:
                yrs = 1 if spl["term"].startswith("1") else 3
                rows.append(PriceRow(**base, pricing_model="commitment", commitment_type="Savings plan",
                                     term_years=yrs, payment_option="Monthly",
                                     hourly_rate_usd=float(spl["retailPrice"])))
        elif t == "Reservation":
            yrs = 1 if it["reservationTerm"].startswith("1") else 3
            hourly = float(it["retailPrice"]) / (HOURS_PER_YEAR * yrs)  # reservation price is for the full term
            rows.append(PriceRow(**base, pricing_model="commitment", commitment_type="Reservation",
                                 term_years=yrs, payment_option="Total for term, shown hourly",
                                 hourly_rate_usd=round(hourly, 6)))
    return rows


def fetch_azure(shapes: list[dict]) -> list[PriceRow]:
    retrieved = now_iso()
    rows: list[PriceRow] = []
    for s in shapes:
        flt = (f"serviceName eq 'Virtual Machines' and armRegionName eq '{REGIONS['azure']['code']}' "
               f"and armSkuName eq '{s['azure_sku']}'")
        url = AZURE_API
        params = {"api-version": "2023-01-01-preview", "$filter": flt}
        items = []
        while url:
            r = http().get(url, params=params, timeout=60)
            r.raise_for_status()
            data = r.json()
            items += data.get("Items", [])
            url, params = data.get("NextPageLink"), None
        rows += parse_azure_items(items, s, retrieved)
    return rows


# --------------------------------------------------------------------------- GCP
# Cloud Billing Catalog API: needs a free API key (set GCP_API_KEY).
# Compute Engine bills N2 as per-vCPU-hour + per-GiB-hour, so any shape is
# vcpu * core_rate + memory * ram_rate. Sustained-use discounts are a billing
# rule, not a SKU, so they are applied in the compare step.

def _gcp_unit_price(sku: dict) -> float:
    rates = sku["pricingInfo"][0]["pricingExpression"]["tieredRates"]
    p = rates[-1]["unitPrice"]
    return int(p.get("units", 0) or 0) + p.get("nanos", 0) / 1e9


def parse_gcp_skus(skus: list[dict], family: str, region: str) -> dict:
    """Return {(usage_type, 'cpu'|'ram'): unit_price} for a machine family in a region."""
    out = {}
    fam = family.upper()
    for sku in skus:
        if region not in sku.get("serviceRegions", []):
            continue
        desc = sku.get("description", "")
        usage = sku.get("category", {}).get("usageType")
        if usage == "OnDemand":
            if re.match(rf"^{fam} Instance Core running in", desc):
                out[("OnDemand", "cpu")] = _gcp_unit_price(sku)
            elif re.match(rf"^{fam} Instance Ram running in", desc):
                out[("OnDemand", "ram")] = _gcp_unit_price(sku)
        elif usage in ("Commit1Yr", "Commit3Yr"):
            if re.search(rf"\b{fam} Cpu\b", desc) and "Memory-optimized" not in desc:
                out[(usage, "cpu")] = _gcp_unit_price(sku)
            elif re.search(rf"\b{fam} Ram\b", desc) and "Memory-optimized" not in desc:
                out[(usage, "ram")] = _gcp_unit_price(sku)
    return out


def gcp_rows_from_rates(rates: dict, shape: dict, retrieved: str) -> list[PriceRow]:
    rows = []
    for usage, model, ctype, yrs in [("OnDemand", "on_demand", "On-demand", 0),
                                     ("Commit1Yr", "commitment", "Resource CUD", 1),
                                     ("Commit3Yr", "commitment", "Resource CUD", 3)]:
        cpu, ram = rates.get((usage, "cpu")), rates.get((usage, "ram"))
        if cpu is None or ram is None:
            continue
        rows.append(PriceRow(provider="GCP", shape_class=shape["shape_class"], sku=shape["gcp_machine"],
                             region=REGIONS["gcp"]["code"], vcpu=shape["vcpu"], memory_gib=shape["memory_gib"],
                             pricing_model=model, commitment_type=ctype, term_years=yrs,
                             payment_option="Monthly" if yrs else "n/a",
                             hourly_rate_usd=round(shape["vcpu"] * cpu + shape["memory_gib"] * ram, 6),
                             source_api="Google Cloud Billing Catalog API", retrieved_at=retrieved))
    return rows


def fetch_gcp(shapes: list[dict]) -> list[PriceRow]:
    key = os.environ.get("GCP_API_KEY")
    if not key:
        raise RuntimeError("set GCP_API_KEY (free Cloud Billing API key) to fetch Google Cloud prices")
    retrieved = now_iso()
    skus, token = [], None
    while True:
        params = {"key": key, "currencyCode": "USD", "pageSize": 5000}
        if token:
            params["pageToken"] = token
        r = http().get(GCP_API, params=params, timeout=120)
        r.raise_for_status()
        data = r.json()
        skus += data.get("skus", [])
        token = data.get("nextPageToken")
        if not token:
            break
    rows = []
    for s in shapes:
        rates = parse_gcp_skus(skus, s["gcp_family"], REGIONS["gcp"]["code"])
        rows += gcp_rows_from_rates(rates, s, retrieved)
    return rows


# --------------------------------------------------------------------------- OCI
# Oracle public price list API: no authentication. Flex shapes bill per OCPU-hour
# (1 OCPU = 2 vCPU on x86) plus per GB-hour of memory. Oracle publishes no
# per-shape commitment prices; Universal Credits discounts are negotiated.

def _oci_payg(item: dict) -> float | None:
    for loc in item.get("currencyCodeLocalizations", []):
        if loc.get("currencyCode") != "USD":
            continue
        prices = [p for p in loc.get("prices", []) if p.get("model") == "PAY_AS_YOU_GO"]
        prices.sort(key=lambda p: p.get("rangeMin") or 0)
        if prices:
            return float(prices[0]["value"])
    return None


def parse_oci_items(items: list[dict], series: str) -> dict:
    out = {}
    for it in items:
        # Oracle names vary: some carry an "OCI - " prefix or doubled spaces.
        name = re.sub(r"\s+", " ", it.get("displayName", "")).strip()
        name = re.sub(r"^OCI - ", "", name)
        if name == f"Compute - Standard - {series} - OCPU":
            out["ocpu"] = _oci_payg(it)
        elif name == f"Compute - Standard - {series} - Memory":
            out["mem"] = _oci_payg(it)
    return out


def oci_rows_from_rates(rates: dict, shape: dict, retrieved: str) -> list[PriceRow]:
    if rates.get("ocpu") is None or rates.get("mem") is None:
        return []
    ocpu = shape["vcpu"] / 2
    return [PriceRow(provider="OCI", shape_class=shape["shape_class"],
                     sku=f"VM.Standard.{shape['oci_series']}.Flex {ocpu:g} OCPU / {shape['memory_gib']:g} GB",
                     region=REGIONS["oci"]["code"], vcpu=shape["vcpu"], memory_gib=shape["memory_gib"],
                     pricing_model="on_demand", commitment_type="Pay-as-you-go", term_years=0,
                     payment_option="n/a",
                     hourly_rate_usd=round(ocpu * rates["ocpu"] + shape["memory_gib"] * rates["mem"], 6),
                     source_api="Oracle Cloud price list API", retrieved_at=retrieved)]


def fetch_oci(shapes: list[dict]) -> list[PriceRow]:
    retrieved = now_iso()
    r = http().get(OCI_API, params={"currencyCode": "USD"}, timeout=120)
    r.raise_for_status()
    items = r.json().get("items", [])
    rows = []
    for s in shapes:
        rows += oci_rows_from_rates(parse_oci_items(items, s["oci_series"]), s, retrieved)
    return rows


# ----------------------------------------------------------------------- compare

def monthly_cost(rate: float, od_rate: float, is_commit: bool, committed: float, used: float,
                 hours: float, od_discount: float = 0.0) -> float:
    """Commitments are billed in full whether used or not; usage above the
    commitment is billed at on-demand (after any automatic discount)."""
    od_eff = od_rate * (1 - od_discount)
    if not is_commit:
        return used * hours * od_eff
    return committed * hours * rate + max(used - committed, 0) * hours * od_eff


def compare(rows: list[dict], committed: float, used: float, hours: float, gcp_sud: float,
            oci_commit_discount: float, months: int) -> list[dict]:
    od = {(r["provider"], r["shape_class"]): float(r["hourly_rate_usd"])
          for r in rows if r["pricing_model"] == "on_demand"}
    out = []
    # Add an OCI commitment row if a negotiated discount is supplied.
    extra = []
    if oci_commit_discount > 0:
        for (prov, sc), rate in od.items():
            if prov == "OCI":
                base = next(r for r in rows if r["provider"] == "OCI" and r["shape_class"] == sc)
                extra.append({**base, "pricing_model": "commitment",
                              "commitment_type": f"Universal Credits (assumed {oci_commit_discount:.0%} off)",
                              "term_years": 1, "hourly_rate_usd": rate * (1 - oci_commit_discount)})
    for r in rows + extra:
        key = (r["provider"], r["shape_class"])
        if key not in od:
            continue
        rate, od_rate = float(r["hourly_rate_usd"]), od[key]
        is_commit = r["pricing_model"] == "commitment"
        disc = gcp_sud if r["provider"] == "GCP" else 0.0
        cost = monthly_cost(rate, od_rate, is_commit, committed, used, hours, disc)
        unused = max(committed - used, 0) * hours * rate if is_commit else 0.0
        out.append({
            "shape_class": r["shape_class"], "provider": r["provider"], "sku": r["sku"],
            "option": r["commitment_type"], "term_years": r["term_years"], "payment_option": r["payment_option"],
            "hourly_rate_usd": round(rate, 6), "on_demand_rate_usd": round(od_rate, 6),
            "discount_vs_on_demand": round(1 - rate / od_rate, 4),
            "break_even_utilization": round(rate / (od_rate * (1 - disc)), 4) if is_commit else "",
            "monthly_cost_usd": round(cost, 2), "unused_commitment_usd_per_month": round(unused, 2),
            "effective_cost_per_used_hour": round(cost / (used * hours), 6) if used else "",
            "cost_over_period_usd": round(cost * months, 2),
        })
    for sc in {o["shape_class"] for o in out}:
        group = sorted([o for o in out if o["shape_class"] == sc], key=lambda o: o["monthly_cost_usd"])
        for i, o in enumerate(group, 1):
            o["rank_in_shape"] = i
    out.sort(key=lambda o: (o["shape_class"], o["rank_in_shape"]))
    return out


def sensitivity(rows: list[dict], committed: float, hours: float, gcp_sud: float) -> list[dict]:
    od = {(r["provider"], r["shape_class"]): float(r["hourly_rate_usd"])
          for r in rows if r["pricing_model"] == "on_demand"}
    out = []
    for pct in [x / 10 for x in range(1, 16)]:
        used = committed * pct
        for r in rows:
            key = (r["provider"], r["shape_class"])
            if key not in od:
                continue
            disc = gcp_sud if r["provider"] == "GCP" else 0.0
            cost = monthly_cost(float(r["hourly_rate_usd"]), od[key], r["pricing_model"] == "commitment",
                                committed, used, hours, disc)
            out.append({"shape_class": r["shape_class"], "usage_vs_commitment": pct, "provider": r["provider"],
                        "option": r["commitment_type"], "term_years": r["term_years"],
                        "payment_option": r["payment_option"], "monthly_cost_usd": round(cost, 2)})
    return out


# --------------------------------------------------------------------------- CLI

def write_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        print(f"no rows for {path}")
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {path}")


def carry_forward(snapshot_dir: str, failed: list[str]) -> list[dict]:
    """For each failed provider, return its rows from the newest dated snapshot that has them."""
    import glob
    names = {"aws": "AWS", "azure": "Azure", "gcp": "GCP", "oci": "OCI"}
    files = sorted(glob.glob(os.path.join(snapshot_dir, "*", "prices_normalized.csv")), reverse=True)
    files.append(os.path.join(snapshot_dir, "prices_normalized.csv"))
    out = []
    for p in failed:
        prov = names.get(p, p)
        for path in files:
            if not os.path.exists(path):
                continue
            with open(path, newline="") as fh:
                rows = [r for r in csv.DictReader(fh) if r["provider"] == prov]
            if rows:
                print(f"{p}: carried forward {len(rows)} rows from {path} "
                      f"(retrieved {rows[0]['retrieved_at']})", file=sys.stderr)
                out += rows
                break
        else:
            print(f"{p}: no earlier snapshot to carry forward", file=sys.stderr)
    return out

def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="pull list prices from official APIs")
    f.add_argument("--providers", default="aws,azure,gcp,oci")
    f.add_argument("--shapes", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "shapes.csv"))
    f.add_argument("--out", default="prices_normalized.csv")
    f.add_argument("--carry-forward", help="snapshot directory (e.g. data/): if a provider fails, reuse its most "
                   "recent good rows from dated snapshots, keeping their original retrieved_at")
    f.add_argument("--aws-source", choices=["public", "api"], default="public",
                   help="public: AWS's public price files, no login, on-demand + Savings Plans. "
                        "api: AWS Price List and Savings Plans APIs (needs credentials), adds Reserved Instances")
    c = sub.add_parser("compare", help="compare options for a commitment and usage level")
    c.add_argument("--prices", default="prices_normalized.csv")
    c.add_argument("--committed", type=float, default=10, help="committed capacity, in instances")
    c.add_argument("--used", type=float, default=8, help="average instances actually running")
    c.add_argument("--hours", type=float, default=HOURS_PER_MONTH)
    c.add_argument("--gcp-sud", type=float, default=0.20, help="GCP sustained-use discount on on-demand (0-0.2)")
    c.add_argument("--oci-commit-discount", type=float, default=0.0, help="negotiated OCI discount, if known")
    c.add_argument("--months", type=int, default=36)
    a = ap.parse_args(argv)

    if a.cmd == "fetch":
        shapes = load_shapes(a.shapes)
        fetchers = {"aws": fetch_aws_public if a.aws_source == "public" else fetch_aws,
                    "azure": fetch_azure, "gcp": fetch_gcp, "oci": fetch_oci}
        rows: list[PriceRow] = []
        failed: list[str] = []
        for p in a.providers.split(","):
            p = p.strip()
            t = time.time()
            try:
                got = fetchers[p](shapes)
                print(f"{p}: {len(got)} price rows in {time.time() - t:.1f}s")
                rows += got
            except Exception as e:  # keep going so one provider does not block the others
                print(f"{p}: FAILED ({e})", file=sys.stderr)
                failed.append(p)
        out_rows = [asdict(r) for r in rows]
        if failed and a.carry_forward:
            out_rows += carry_forward(a.carry_forward, failed)
        write_csv(a.out, out_rows)
        rows = out_rows
        if not rows:
            sys.exit(1)
    else:
        with open(a.prices, newline="") as fh:
            rows = list(csv.DictReader(fh))
        res = compare(rows, a.committed, a.used, a.hours, a.gcp_sud, a.oci_commit_discount, a.months)
        write_csv("comparison.csv", res)
        write_csv("sensitivity.csv", sensitivity(rows, a.committed, a.hours, a.gcp_sud))
        for sc in sorted({r["shape_class"] for r in res}):
            best = next(r for r in res if r["shape_class"] == sc and r["rank_in_shape"] == 1)
            print(f"{sc}: cheapest is {best['provider']} {best['option']} "
                  f"({best['term_years']}y, {best['payment_option']}) at ${best['monthly_cost_usd']:,.0f}/month")


if __name__ == "__main__":
    main()
