# OCUF pricing pipeline

Pulls **public list prices** for comparable virtual machines from the official pricing APIs of AWS, Microsoft Azure, Google Cloud and Oracle Cloud, puts them in one normalized table, and compares on-demand against commitment options at any commitment and usage level.

This is the first building block of the Open Commitment Utilization Framework (OCUF).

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
