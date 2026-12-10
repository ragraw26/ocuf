# OCUF: open data and tools for cloud commitment savings

Federal budget rules often keep U.S. agencies from the cheaper 3-year cloud commitments that private buyers use. On official prices, the same computing capacity costs about 40 to 49 percent more on a 1-year commitment than on a 3-year commitment. This project measures that premium from **official public list prices** every week, across AWS, Microsoft Azure, Google Cloud and Oracle Cloud, and provides a commitment planner that helps federal buyers capture the savings their budget and contract rules allow.

Commitment utilization measurement is established work: this project builds on the open [FOCUS](https://focus.finops.org) billing specification and existing FinOps tooling, and does not claim those as new.

- **Live dashboard:** https://ragraw26.github.io/ocuf/
- **Cross-provider mapping** (each provider's commitment fields and the FOCUS columns used): [docs/provider-mapping.md](docs/provider-mapping.md)

## Funds monitor: cloud spend against federal obligations (prototype)

Cloud bills move with usage, but federal funds are fixed by appropriation. `ocuf_funds.py` reads a FOCUS billing export, maps each charge to a funding line through a `funding_line` tag, and reports for each line the spend to date against the amount obligated, the pace against time elapsed, the projected spend at the end of the period of availability, and the date the obligation runs out if it does. Each line gets a status (ANTI-DEFICIENCY RISK, WATCH, EXPIRING BALANCE or ON TRACK) with the authority it rests on, plus any steady on-demand compute that the commitment planner could cover. Spend with no funding tag is reported separately, because it cannot be checked against any obligation.

```bash
python examples/funds/make_synthetic.py   # invented demo data
python ocuf_funds.py monitor --billing examples/funds/billing_focus.csv \
    --funding examples/funds/funding_lines.json --out examples/output/funds --page docs/funds.html
```

Demo page: `docs/funds.html` (synthetic data). Operational analysis, not legal advice: the budget office and counsel decide any response.

## Federal commitment planner (prototype v0)

`ocuf_planner.py` recommends a commitment mix for a U.S. federal buyer that stays inside stated budget and contract constraints, using the official prices in the weekly snapshot.

Inputs (JSON): provider, instance, commitment type, appropriation type (`annual`, `multi-year`, `no-year`), years the funds remain available, base period of performance remaining, the longest term the contract vehicle permits (0, 1 or 3), expected and low-case steady usage, and the number of monthly tranches.

Outputs (JSON and Markdown): recommended term, payment option and stagger; annual cost all on-demand, in year one and at steady state; the gap to a 3-year benchmark; unused-commitment risk; the constraints applied, each with the authority it rests on; and a separate list of points that **require counsel review**.

```bash
python ocuf_planner.py plan --scenario examples/planner_scenario.json \
  --prices data/2026-11-30/prices_normalized.csv --out examples/output/planner_annual
```

Encoded constraints: no upfront payment (31 U.S.C. 3324(a)); annual funds limited to 12-month terms (41 U.S.C. 3902); multiple-year or no-year funds may match term to fund availability (GAO B-317636); term capped at the remaining base period of performance; vehicle limits; commitment sized to the low-case forecast. The planner is economic and operational analysis, **not legal advice**: whether a commitment is a severable service, and how a given appropriation may be used, must be confirmed by the agency's counsel or contracting officer.

Sample outputs: [`examples/output/planner_annual.md`](examples/output/planner_annual.md), [`examples/output/planner_noyear.md`](examples/output/planner_noyear.md).

## Commitment utilization (v0.2)

`ocuf_utilization.py` measures committed capacity against actual use, **on one definition for every provider**, from billing data in the open [FOCUS](https://focus.finops.org) format that AWS, Microsoft and Google Cloud all export.

**Definitions** (per commitment, per day):

| Measure | Definition |
|---|---|
| Committed value | EffectiveCost of all rows for the commitment (Used + Unused) |
| Used value | EffectiveCost of rows with `CommitmentDiscountStatus = Used` |
| Unused value | EffectiveCost of rows with `CommitmentDiscountStatus = Unused` |
| Utilization | Used value / committed value |
| Coverage | List cost of usage covered by commitments / list cost of all compute usage |

**Classification** (rolling windows; thresholds `--target` 0.90 and `--floor` 0.60 are adjustable):

| Status | Rule | What to do |
|---|---|---|
| Healthy | 30-day and 7-day utilization at or above target | Nothing |
| Temporary dip | Only the last week is low; or the month is low but the last 3 days are back at target; or the 30-day trend is clearly rising | Watch; do not resize |
| At risk | 30-day utilization between floor and target, flat or falling | Review before renewal; consider exchange or reallocation |
| Stranded | 30-day utilization below floor, flat or falling | Act now: reassign workloads, exchange, or resell where the provider allows |

For each commitment it also reports unused cost to date and, given the term end date, **projected unused cost to the end of the term**.

```bash
python ocuf_utilization.py synth --out examples                  # synthetic FOCUS data, 6 known scenarios
python ocuf_utilization.py analyze --focus examples/focus_synthetic.csv \
       --commitments examples/commitments.csv --out examples/output
```

Result on the bundled synthetic data (180 days, three providers):

| Status | Commitment | 30-day utilization | Projected unused to term end |
|---|---|---|---|
| Stranded | aws-sp-stranded | 10% | $148,486 |
| At risk | gcp-cud-atrisk | 70% | $54,238 |
| At risk | gcp-cud-seasonal | 73% | $22,516 |
| Temporary dip | azure-ri-dip | 80% | $5,459 |
| Healthy | aws-sp-healthy | 97% | $7,484 |
| Healthy | azure-ri-ramping | 97% | $614 |

All data in `examples/` is **synthetic**. It is generated with known patterns so the method can be tested against known answers. It describes no real organization.

Known limits: seasonal workloads need 12 or more months of history to separate a seasonal low from a decline (the seasonal scenario above is flagged At risk in its low phase); projections use the 30-day rate and will overstate waste for a commitment that is mid-recovery.

To run it on real data, export your bill in FOCUS format (AWS Data Exports, Azure Cost Management exports, or Google Cloud's FOCUS BigQuery view) and pass it with `--focus`. Term end dates come from your commitment records (FOCUS 1.3 and later carry them in the Contract Commitment dataset).

## What it compares

`shapes.csv` maps each comparable shape across the four clouds. Edit it to add shapes.

| Shape class | AWS | Azure | Google Cloud | Oracle Cloud |
|---|---|---|---|---|
| gp-4x16 (4 vCPU / 16 GiB) | m7i.xlarge | Standard_D4s_v5 | n2-standard-4 | E5.Flex 2 OCPU / 16 GB |
| ...and 2x8, 8x32, 16x64 general purpose, 4x32 and 8x64 memory optimized | | | | |

Pricing options collected:

- **AWS:** on-demand, Reserved Instances (standard and convertible, every payment option), Compute and EC2 Instance Savings Plans
- **Azure:** pay-as-you-go, 1- and 3-year savings plans, 1- and 3-year reservations
- **Google Cloud:** on-demand, 1- and 3-year resource-based committed use discounts (sustained-use discount applied in `compare`)
- **Oracle Cloud:** pay-as-you-go flex pricing. Oracle publishes no per-shape commitment prices, so pass a negotiated discount with `--oci-commit-discount` if you have one.

## Data sources (official, public list prices)

| Provider | API | Access |
|---|---|---|
| AWS | Price List Query API and Savings Plans offering-rates API (boto3) | Any AWS credentials; the APIs are free |
| Azure | Retail Prices API, `prices.azure.com` | No authentication |
| Google Cloud | Cloud Billing Catalog API | Free API key in `GCP_API_KEY` |
| Oracle Cloud | Public price list API, `apexapps.oracle.com/.../cetools/api/v1/products` | No authentication |

The pipeline uses official APIs rather than scraping pricing web pages: they are stable, permitted by each provider's terms, and citable. It uses no account-specific, negotiated or private pricing.

## Run it

No login is needed for AWS, Azure or Oracle:

```bash
pip install -r requirements.txt
python ocuf_pricing.py fetch --providers aws,azure,oci
```

- AWS defaults to `--aws-source public`: the public price files that AWS's own on-demand and Savings Plans pricing pages load. Use `--aws-source api` (with AWS credentials) to also get Reserved Instances from the documented Price List API.
- Google Cloud needs a free API key: `export GCP_API_KEY=...` (Google Cloud console > APIs & Services > Credentials, with the Cloud Billing API enabled).

```bash
python ocuf_pricing.py fetch                       # all four -> prices_normalized.csv
python ocuf_pricing.py compare --committed 10 --used 8
                                                   # -> comparison.csv, sensitivity.csv
```

Try `compare` right away with the bundled sample (one shape, prices collected Nov 2026 from third-party aggregators):

```bash
python ocuf_pricing.py compare --prices sample_prices.csv
```

Fetch a subset with `--providers azure,oci`. A failing provider is reported and the rest still run.

## Weekly automation (GitHub Actions)

`.github/workflows/weekly-prices.yml` runs every Monday: it runs the tests, fetches prices, reruns the comparison, and commits a dated snapshot to `data/YYYY-MM-DD/`, with the latest copy in `data/`. Over time this builds a public, timestamped price history.

1. Push this folder to a GitHub repository.
2. Optional: add a `GCP_API_KEY` repository secret (Settings > Secrets and variables > Actions) to include Google Cloud.
3. Run it once by hand from the Actions tab ("Run workflow") to check it works.

## How the model works

- A commitment is billed in full whether it is used or not. Usage above the commitment is billed at on-demand rates.
- **Monthly cost:** `committed x hours x commitment rate + max(used - committed, 0) x hours x on-demand rate`
- **Unused commitment:** `max(committed - used, 0) x hours x commitment rate`
- **Break-even utilization:** `commitment rate / effective on-demand rate`. Above it, the commitment beats on-demand.
- **Upfront payments** are amortized over the term to give an effective hourly rate. Azure reservation prices, published as a total for the term, are converted the same way.
- `sensitivity.csv` repeats the cost for usage from 10% to 150% of the commitment, for every option.

## Output columns (`prices_normalized.csv`)

`provider, shape_class, sku, region, vcpu, memory_gib, pricing_model, commitment_type, term_years, payment_option, hourly_rate_usd, source_api, retrieved_at`

## Tests

```bash
python -m pytest -q tests
```

The tests check parsing and model logic against the documented response shapes of each API. After your first live `fetch`, spot-check a few rows against each provider's pricing page.

## Limits

- Linux, shared tenancy, no licensed software.
- One region per provider (edit `REGIONS` in `ocuf_pricing.py`).
- The Google Cloud sustained-use discount is a parameter, default 20% (full-month usage).
- Compute only: storage, network and support are not included.
