# Worksheet: Scenario `unclassified-charge`

**What it shows.** Besides the usage, the bill holds a tax line and a charge whose native line item type, `SyntheticUnlistedCharge`, is not in the charge-type table. Usage matches the estimate exactly. The tax is an identified charge. The unknown charge is reported as unclassified rather than guessed at. It is the residual that the bridge cannot explain, and it requires review.

This worksheet derives every figure in `unclassified-charge.json` by hand from the files in `examples/scenarios/unclassified-charge/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out).

**Billing.** One revision, `cur-2026-10-final`, declared complete and final, with 4 invoiced Bedrock rows.

---

## 1. Usage, Pricing and Ownership

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 0.10 + 0.10 = 0.20 and R2 is 0.20 + 0.20 = 0.40, both priced, so the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** R1 resolves through own-001 to support-assistant and R2 through own-002 to contract-analyzer, by caller_identity. 2 attributed. → `requests.*.ownership`, `ownership.*`

## 2. Billing

- **W4.** All 4 rows are accepted and invoiced, so all are `final`. Chain position 1, applied, active, final, not provisional, not adjusted, not stale. → `billing.*`

| Line | Key | Row | Native type | Charge type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- | --- |
| W5 | small-input | row:1 | Usage | variable_usage | 300000 | 0.30 |
| W6 | small-output | row:2 | Usage | variable_usage | 75000 | 0.30 |
| W7 | tax | row:3 | Tax | tax | unknown | 0.06 |
| W8 | unlisted-charge | row:4 | SyntheticUnlistedCharge | other | unknown | 0.05 |

- **W9.** `Tax` maps to the charge type `tax`. `SyntheticUnlistedCharge` is not in the table, so it maps to `other`. The quantity cells of rows 3 and 4 are empty, which means unknown, not zero. → `billing.lines.tax`, `billing.lines.unlisted-charge`
- **W10.** Actual usage cost 0.30 + 0.30 = 0.60. Total 0.60 + 0.06 + 0.05 = 0.71. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 3. Comparison and Bridge

- **W11.** The period is `compared`. Variance 0.60 - 0.60 = 0, percent 0 × 100 ÷ 0.60 = 0, `matched`. → `financial.period.*`
- **W12.** The other charges are the tax and the unknown charge. The tax has a non-empty native type and an identified charge type, so it is identified: the identified amount is 0.06. The unknown charge's type is `other`, which is never identified, so it is unclassified: the unclassified amount is 0.05. → `financial.bridge.identified_*`, `financial.bridge.unclassified_*`
- **W13.** The usage difference is the variance, 0. The total difference is the total bill minus the estimate: 0.71 - 0.60 = 0.11. The residual is the total difference minus the identified amount: 0.11 - 0.06 = 0.05, which is exactly the unclassified charge. The bridge balances: 0.06 + 0.05 + 0 = 0.11. → `financial.bridge.usage_difference`, `total_difference`, `residual_amount`
- **W14.** Usage is within tolerance, but an unclassified charge with a non-zero amount requires review. → `financial.bridge.usage_within_tolerance`, `financial.bridge.requires_review`
- **W15.** The only review condition is the unclassified charge, so the reasons are `unclassified_charges`. The tax is identified and adds no reason. → `review.*`

## 4. Allocation

- **W16.** Variable usage is divided by the pooled cost share. Weights: support-assistant 0.20 and contract-analyzer 0.40, total 0.60. Each 0.30 usage line is 30 units: contract-analyzer 20 units = 0.20, support-assistant 10 units = 0.10. → `allocation.lines.small-*`
- **W17.** The policy has no rule for `tax` or `other`, so both fall to the default method, `unallocated`. The tax's 0.06 and the unknown charge's 0.05 stay unallocated with the reason `policy_unallocated`. → `allocation.lines.tax`, `allocation.lines.unlisted-charge`
- **W18.** Totals: contract-analyzer 0.20 + 0.20 = 0.40 and support-assistant 0.10 + 0.10 = 0.20, both usage-weighted. Allocated 0.60. Unallocated 0.06 + 0.05 = 0.11. Conservation: 0.60 + 0.11 = 0.71, the total bill. Not every line is fully allocated. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
