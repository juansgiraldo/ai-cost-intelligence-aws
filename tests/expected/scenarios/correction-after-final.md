# Worksheet: Scenario `correction-after-final`

**What it shows.** The invoiced bill charges 5,000 output tokens more than the logs record. The provider then issues an invoiced correction that supersedes it. A final bill can be corrected, so the correction is applied normally. Its lines take the status `adjusted`, and the report says that the active bill corrects a previously final one.

This worksheet derives every figure in `correction-after-final.json` by hand from the files in `examples/scenarios/correction-after-final/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out).

**Billing revisions**, both declared complete and final:

| Revision | Source version | Supersedes | Invoice | Input line | Output line |
| --- | --- | --- | --- | --- | --- |
| cur-2026-10-final | cur2-2026-10-v1 | none | SYN-INV-2026-10-0001 | 300000 tokens, 0.30 | 80000 tokens, 0.32 |
| cur-2026-10-correction | cur2-2026-10-v2 | cur-2026-10-final | SYN-INV-2026-10-0002 | 300000 tokens, 0.30 | 75000 tokens, 0.30 |

---

## 1. Usage, Pricing and Ownership

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 0.10 + 0.10 = 0.20 and R2 is 0.20 + 0.20 = 0.40, both priced, so the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** R1 resolves through own-001 to support-assistant and R2 through own-002 to contract-analyzer, by caller_identity. 2 attributed. → `requests.*.ownership`, `ownership.*`

## 2. The Revision Chain

- **W4.** final supersedes nothing and is position 1. The correction supersedes final and is position 2. Each has 2 accepted rows, 0 excluded and 0 relevant rejections, and each is complete. → `billing.revisions.*`
- **W5.** final's lines are invoiced, and it supersedes nothing, so its 2 lines are `final`. → `billing.revisions.cur-2026-10-final.line_statuses`
- **W6.** The correction supersedes a revision declared final, so it adjusts a final revision, and its 2 invoiced lines take the status `adjusted`. → `billing.revisions.cur-2026-10-correction.line_statuses`
- **W7.** final is applied with no expected head. The correction is applied with final as its head, replaces it and becomes active. A final bill being superseded is a normal correction, not an error. → `billing.revisions.*.applied`, `previous_revision`, `superseded_by`, `billing.active_revision`
- **W8.** Both revisions bill the same two grains over the same usage window, so the correction keeps both line identities. It changes the output amount and removes nothing. → `billing.revisions.cur-2026-10-correction.removed_lines`
- **W9.** The active bill is the correction, declared final, so it is final and adjusts a final revision. Its state is `adjusted`. It is not provisional and not stale. → `billing.state`, `billing.is_final`, `billing.adjusts_final_revision`, `billing.provisional`, `billing.stale`

| Line | Key | Row of the correction | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W10 | small-input | row:1 | Usage, variable_usage, adjusted | 300000 | 0.30 |
| W11 | small-output | row:2 | Usage, variable_usage, adjusted | 75000 | 0.30 |

- **W12.** Actual usage cost 0.30 + 0.30 = 0.60, and the total is 0.60. The superseded output charge of 0.32 does not enter any figure. → `billing.actual_usage_cost`, `billing.actual_total_cost`
- **W13.** For a reader: the logs hold 25,000 + 50,000 = 75,000 output tokens. final billed 80,000, which is 5,000 too many, and 5,000 × 4.00 ÷ 1,000,000 = 0.02 too much (0.32 against 0.30). Had final stayed active, the variance would have been 0.62 - 0.60 = 0.02, which exceeds both the absolute tolerance of 0.01 and the relative tolerance of 0.60 × 0.01 = 0.006.

## 3. Comparison, Bridge and Review

- **W14.** The period is `compared` against the corrected bill. Variance 0.60 - 0.60 = 0, percent 0 × 100 ÷ 0.60 = 0, `matched`. The period is final. → `financial.period.*`
- **W15.** No other charges: identified 0, unclassified 0, usage difference 0, total difference 0, residual 0. Usage is within tolerance and review is not required. A correction is not a review reason. → `financial.bridge.*`, `review.*`

## 4. Allocation

- **W16.** The allocation divides the correction. Weights: support-assistant 0.20 and contract-analyzer 0.40, total 0.60. Each 0.30 line is 30 units: contract-analyzer gets 20 units = 0.20, and support-assistant 10 units = 0.10. → `allocation.*`
- **W17.** Totals: contract-analyzer 0.40 and support-assistant 0.20. Allocated 0.60, unallocated 0. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
