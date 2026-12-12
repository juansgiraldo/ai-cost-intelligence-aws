# Worksheet: Scenario `revisions-listed-out-of-order`

**What it shows.** The bill for the month arrives three times: two provisional revisions, then the invoiced final revision. The manifest lists them out of order: the second provisional bill first, then the final bill, then the first provisional bill. Order comes only from the `supersedes` chain, so the final bill is active, and the listing changes nothing.

This worksheet derives every figure in `revisions-listed-out-of-order.json` by hand from the files in `examples/scenarios/revisions-listed-out-of-order/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out).

**Billing revisions**, in the order the manifest lists them. All three are declared complete.

| Listed | Revision | Source version | Supersedes | Declared final | Invoice | Input line | Output line |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1st | cur-2026-10-provisional-2 | cur2-2026-10-v2 | cur-2026-10-provisional-1 | no | empty | 300000 tokens, 0.30 | 75000 tokens, 0.30 |
| 2nd | cur-2026-10-final | cur2-2026-10-v3 | cur-2026-10-provisional-2 | yes | SYN-INV-2026-10-0001 | 300000 tokens, 0.30 | 75000 tokens, 0.30 |
| 3rd | cur-2026-10-provisional-1 | cur2-2026-10-v1 | none | no | empty | 100000 tokens, 0.10 | 25000 tokens, 0.10 |

---

## 1. Usage, Pricing and Ownership

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 0.10 + 0.10 = 0.20 and R2 is 0.20 + 0.20 = 0.40 (input at 1.00 and output at 4.00 per million), both priced. The estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** R1 resolves through own-001 to support-assistant and R2 through own-002 to contract-analyzer, by caller_identity. 2 attributed. → `requests.*.ownership`, `ownership.*`

## 2. The Revision Chain

- **W4.** Exactly one revision supersedes nothing: provisional-1, which is position 1. provisional-2 supersedes it and is position 2. final supersedes provisional-2 and is position 3. The chain is linear, so it is valid, and the listing order (2, 3, 1) is ignored. → `billing.revisions.*.chain_position`
- **W5.** Each revision has 2 accepted Bedrock usage rows, 0 excluded and 0 relevant rejections, and is declared complete, so each is complete. → `billing.revisions.*.records`, `accepted_lines`, `complete`
- **W6.** The provisional revisions have empty invoice ids, so their lines are `provisional`, which agrees with their declarations. The final revision's lines are invoiced and it supersedes only provisional revisions, so they are `final`, not `adjusted`. → `billing.revisions.*.line_statuses`
- **W7.** The revisions are applied in chain order. provisional-1 is applied with no expected head. provisional-2 is applied with provisional-1 as its head and replaces it. final is applied with provisional-2 as its head and replaces it. All three are applied, and final is active. → `billing.revisions.*.applied`, `previous_revision`, `superseded_by`, `billing.active_revision`
- **W8.** All three revisions bill the same two grains: product, usage type, operation, region and unit, over the usage window 2026-10-01 to 2026-11-01. The line identities therefore carry across the revisions. Each replacement changes amounts and removes no line. → `billing.revisions.*.removed_lines`
- **W9.** The active revision is declared final, so the bill is final: not provisional, not adjusted, not stale. → `billing.state`, `billing.is_final`, `billing.provisional`, `billing.adjusts_final_revision`, `billing.stale`

| Line | Key | Row of the final revision | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W10 | small-input | row:1 | Usage, variable_usage, final | 300000 | 0.30 |
| W11 | small-output | row:2 | Usage, variable_usage, final | 75000 | 0.30 |

- **W12.** Actual usage cost 0.30 + 0.30 = 0.60, and the total is 0.60. Had the listing order been read as history, the last-listed revision, provisional-1, would be active with 0.10 + 0.10 = 0.20, and a false variance of 0.20 - 0.60 = -0.40 would follow. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 3. Comparison, Bridge and Review

- **W13.** The period is `compared`. Variance 0.60 - 0.60 = 0, variance percent 0 × 100 ÷ 0.60 = 0, `matched`. The period is final. → `financial.period.*`
- **W14.** No other charges: identified 0, unclassified 0, usage difference 0, total difference 0, residual 0. Usage is within tolerance and nothing requires review. → `financial.bridge.*`, `review.*`

## 4. Allocation

- **W15.** Weights: support-assistant 0.20 and contract-analyzer 0.40, total 0.60, no ownerless weight. Each 0.30 line is 30 units: contract-analyzer gets 30 × 0.40 ÷ 0.60 = 20 units = 0.20, and support-assistant 10 units = 0.10. The allocation divides the final revision. → `allocation.*`
- **W16.** Totals: contract-analyzer 0.20 + 0.20 = 0.40 and support-assistant 0.10 + 0.10 = 0.20. Allocated 0.60, unallocated 0. Every line is fully allocated. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
