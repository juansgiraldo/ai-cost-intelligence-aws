# Worksheet: Scenario `missing-price`

**What it shows.** The rate card has no output-token price for the large model. One request therefore cannot be fully priced. Its estimate stays unknown and is never treated as zero, the period is not compared, and the cost-share allocation, which needs every estimate, divides nothing. The bill itself is still reported in full.

This worksheet derives every figure in `missing-price.json` by hand from the files in `examples/scenarios/missing-price/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end:

| Rate | Model | Metric | Price |
| --- | --- | --- | --- |
| small-input-2026-01 | synthetic-text-small | input | 1.00 |
| small-output-2026-01 | synthetic-text-small | output | 4.00 |
| large-input-2026-01 | synthetic-text-large | input | 3.00 |
| none | synthetic-text-large | output | missing |

**Evidence.** One usage source, `bedrock-invocation-logs`, declared complete. One billing revision, `cur-2026-10-final`, declared complete and final.

| Request | Record | Time | Caller role | Model | Input | Output |
| --- | --- | --- | --- | --- | --- | --- |
| R1 (...0001) | line:1 | 2026-10-06T10:00:00Z | support-assistant-app | small | 100,000 | 25,000 |
| R2 (...0002) | line:2 | 2026-10-20T15:30:00Z | contract-analyzer-app | large | 100,000 | 10,000 |

---

## 1. Evidence and Requests

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections. Declared complete, so complete, and usage is complete. → `evidence.*`
- **W2.** 2 observations, 2 kept, 0 replays, 0 conflicts. Each is a `single_source` group with the provider record primary: 2 requests, nothing unresolved. Both model ids are in the catalog, so R1 is `synthetic-text-small` and R2 is `synthetic-text-large`. → `evidence.deduplication.*`, `evidence.consolidation.*`, `requests.*`

## 2. Pricing

- **W3.** R1: input 100,000 × 1.00 ÷ 1,000,000 = 0.10, output 25,000 × 4.00 ÷ 1,000,000 = 0.10, total 0.20, `priced`. → `requests.R1.estimate`
- **W4.** R2 input: 100,000 × 3.00 ÷ 1,000,000 = 0.30, `priced` at large-input-2026-01. → `requests.R2.estimate.components.input_tokens`
- **W5.** R2 output: the quantity is known (10,000 tokens), but no rate exists for the large model's output tokens. The component is `missing_rate`, its amount is unknown, and no rate is named. → `requests.R2.estimate.components.output_tokens`
- **W6.** A request with an unpriced required component is `incomplete`, and its total is unknown. It is not 0.30, because the output component is not zero, only unpriced. → `requests.R2.estimate.status`, `requests.R2.estimate.total`
- **W7.** 1 request priced and 1 incomplete. The period's estimated usage cost is unknown. It is neither 0.20 nor 0.20 + 0.30 = 0.50. → `estimates.*`

## 3. Billing

- **W8.** The revision has 4 invoiced Bedrock usage rows, all accepted with status `final`. Chain position 1, applied, active, nothing removed. Final, not provisional, not adjusted, not stale. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W9 | small-input | row:1 | Usage, variable_usage | 100000 | 0.10 |
| W10 | small-output | row:2 | Usage, variable_usage | 25000 | 0.10 |
| W11 | large-input | row:3 | Usage, variable_usage | 100000 | 0.30 |
| W12 | large-output | row:4 | Usage, variable_usage | 10000 | 0.15 |

- **W13.** Actual usage cost 0.10 + 0.10 + 0.30 + 0.15 = 0.65, and the total is 0.65. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 4. Comparison, Bridge and Review

- **W14.** Usage is complete and consolidated, but one estimate is incomplete, so the period status is `incomplete_pricing`. There is no estimate total and no comparison. The comparison is unavailable for the reason `incomplete_pricing`. The billed figures are still known: usage 0.65 and total 0.65. → `financial.*`
- **W15.** The bridge has no other charges (identified 0, unclassified 0). The usage difference, total difference and residual are unknown, because each needs an estimate. Whether usage is within tolerance is unknown, and the bridge requires review. → `financial.bridge.*`
- **W16.** The only review condition is the incomplete estimate, so the reasons are `pricing_incomplete`. → `review.*`
- **W17.** For a reader, not for the expected figures: the bill charged the large-model output at 0.15 ÷ 10,000 = 0.000015 per token, which is 15.00 per million. This is the price the rate card lacks. The run does not borrow it from the bill, because an estimate made from the bill could not then be compared with it.

## 5. Ownership

- **W18.** R1's role `support-assistant-app` resolves through own-001 to support-assistant, and R2's role `contract-analyzer-app` through own-002 to contract-analyzer, both by caller_identity. That is 2 attributed. Ownership does not depend on prices. → `requests.*.ownership`, `ownership.*`

## 6. Allocation

- **W19.** Variable usage is divided by `pooled_estimated_cost_share`, which needs every request's estimate. R2's estimate is incomplete, so the basis is not usable, and its blocking reason is `incomplete_estimates`. No weights are built, and the weight total is unknown. → `allocation.basis.*`
- **W20.** Each of the 4 usage lines is `blocked`. Its whole amount is unallocated with the reason `incomplete_estimates`: 0.10, 0.10, 0.30 and 0.15. → `allocation.lines.*`
- **W21.** No owner receives anything. Allocated 0, unallocated 0.10 + 0.10 + 0.30 + 0.15 = 0.65, which conserves the total bill of 0.65 (W13). → `allocation.allocated_total`, `allocation.unallocated_total`, `allocation.by_owner`
