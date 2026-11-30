# Cross-provider commitment mapping

How each cloud provider represents commitments in its own billing data, how that maps to the open FOCUS specification, and how OCUF derives one comparable set of measures from it.

> Field names below are taken from each provider's public billing documentation as of November 2026. Providers rename and add fields; check the current documentation before relying on an exact column name.

## 1. The commitment products being compared

| Provider | Commitment product | What is committed | Flexibility | FOCUS `CommitmentDiscountCategory` |
|---|---|---|---|---|
| AWS | Compute Savings Plans | $/hour of spend, 1 or 3 years | Any instance family, size, region, OS; also Fargate and Lambda | Spend |
| AWS | EC2 Instance Savings Plans | $/hour of spend, 1 or 3 years | One instance family in one region; any size or OS | Spend |
| AWS | Reserved Instances (standard, convertible) | Instance capacity, 1 or 3 years | Standard: fixed family and region; convertible: exchangeable | Usage |
| Microsoft Azure | Savings plan for compute | $/hour of spend, 1 or 3 years | Across VM series and regions | Spend |
| Microsoft Azure | Reservations | VM capacity, 1 or 3 years | Within a size family and region; exchangeable | Usage |
| Google Cloud | Resource-based committed use discounts | vCPU and memory in a region, 1 or 3 years | One machine series in one region | Usage |
| Google Cloud | Flexible (spend-based) committed use discounts | $/hour of spend, 1 or 3 years | Across machine series and regions | Spend |
| Oracle Cloud | Universal Credits (annual commitment) | Annual spend, negotiated | Any OCI service | Spend (account-level) |

## 2. How each provider reports use of a commitment

| Provider | Native data source | Key native fields | Native utilization definition |
|---|---|---|---|
| AWS | Cost and Usage Report 2.0 / Data Exports | `line_item_line_item_type` (`SavingsPlanCoveredUsage`, `SavingsPlanRecurringFee`, `DiscountedUsage`, `RIFee`), `savings_plan_savings_plan_a_r_n`, `savings_plan_used_commitment`, `savings_plan_total_commitment_to_date`, `reservation_reservation_a_r_n`, `reservation_unused_amortized_upfront_fee_for_billing_period`, `reservation_unused_recurring_fee` | Savings Plans: used commitment / total commitment, by hour. RIs: used hours / purchased hours |
| Microsoft Azure | Cost Management exports (amortized cost) | `ChargeType` (`Usage`, `UnusedReservation`, `UnusedSavingsPlan`, `Purchase`), `PricingModel` (`Reservation`, `SavingsPlan`, `OnDemand`, `Spot`), `BenefitId`, `BenefitName` | Reservations: used hours / reserved hours, shown daily. Savings plans: benefit used / hourly commitment |
| Google Cloud | Cloud Billing export to BigQuery | Commitment fee SKUs (for example "Commitment v1: N2 Cpu in Americas for 1 Year"); `credits.type` (`COMMITTED_USAGE_DISCOUNT`, `COMMITTED_USAGE_DISCOUNT_DOLLAR_BASE`) | Resource CUDs: committed vCPU and memory used / committed. Flexible CUDs: eligible spend covered / commitment |
| Oracle Cloud | Cost reports; FOCUS reports | Account-level commitment balance and consumption | Credits consumed / credits committed for the year |

Each provider's definition is reasonable on its own. They are not comparable: they differ in unit (hours, dollars, vCPUs), time grain (hour, day), cost basis (list, discounted, amortized), and scope (resource, subscription, account).

## 3. The FOCUS columns OCUF reads

FOCUS normalizes all of the above into the same columns. OCUF uses only these:

| FOCUS column | Role in OCUF |
|---|---|
| `ProviderName` | Grouping and reporting |
| `ChargePeriodStart` | Daily time grain |
| `ChargeCategory` | Only `Usage` rows are measured; `Purchase` rows are the commitment purchase itself |
| `CommitmentDiscountId` | One commitment, across all its rows |
| `CommitmentDiscountType`, `CommitmentDiscountCategory` | Product type and Spend vs Usage commitment |
| `CommitmentDiscountStatus` | `Used` or `Unused`: the field that makes one formula possible |
| `EffectiveCost` | Amortized cost, so upfront and monthly payments are comparable |
| `ListCost` | Coverage, at on-demand-equivalent prices |
| `ServiceCategory` | Restricting coverage to compute |

FOCUS 1.3 and later also carry a Contract Commitment dataset with each commitment's term; OCUF uses it, or a small commitments file, for term end dates.

## 4. OCUF measures, identical for every provider

| OCUF measure | Formula (per commitment, per day) |
|---|---|
| Committed value | Σ `EffectiveCost` where `CommitmentDiscountId` = c and `CommitmentDiscountStatus` ∈ {Used, Unused} |
| Used value | Σ `EffectiveCost` where status = Used |
| Unused value | Σ `EffectiveCost` where status = Unused |
| Utilization | Used value / committed value |
| Coverage | Σ `ListCost` of Used rows / Σ `ListCost` of all compute usage rows (Unused rows excluded) |
| Status | Healthy, Temporary dip, At risk, or Stranded, from 3-, 7- and 30-day utilization and the 30-day trend (see README) |
| Projected unused cost | Committed cost per day × days left in term × (1 − 30-day utilization) |

Because every measure is in amortized dollars, an AWS Savings Plan, an Azure reservation and a Google Cloud CUD can be ranked, summed and compared directly. That comparison is not available from any provider's own tools.

## 5. Native-to-OCUF crosswalk

| OCUF input | AWS (CUR 2.0) | Azure (amortized export) | Google Cloud (BigQuery export) |
|---|---|---|---|
| Commitment ID | `savings_plan_savings_plan_a_r_n` / `reservation_reservation_a_r_n` | `BenefitId` | Commitment ID on the commitment fee SKU |
| Used value | Effective cost of `SavingsPlanCoveredUsage` / `DiscountedUsage` rows | Cost of `Usage` rows with `PricingModel` = `Reservation` or `SavingsPlan` | Commitment fee attributed to covered usage |
| Unused value | Unused commitment / unused RI fee fields | `UnusedReservation` / `UnusedSavingsPlan` rows | Commitment fee not offset by `COMMITTED_USAGE_DISCOUNT` credits |
| Status field in FOCUS | `CommitmentDiscountStatus` | `CommitmentDiscountStatus` | `CommitmentDiscountStatus` |

The recommended path is to export FOCUS directly (AWS Data Exports, Azure Cost Management, Google Cloud's FOCUS view in BigQuery) rather than mapping native columns by hand.

## 6. Known gaps

- **Oracle Universal Credits** are an account-level spend commitment, not attached to individual resources. OCUF can measure annual credit consumption, but not per-workload utilization.
- **Spend commitments** (Savings Plans, savings plans, flexible CUDs) apply to whichever eligible usage runs first, so "stranded" means the account no longer has enough eligible usage, not that one workload left.
- **Shared commitments** across accounts or subscriptions need `BillingAccountId` / `SubAccountId` to attribute use; OCUF v0.2 measures at the commitment level.
