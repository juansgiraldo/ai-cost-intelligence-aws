# Worksheet: Scenario `usage-declared-incomplete`

**What it shows.** The invocation log export is declared incomplete in the manifest, because its last days had not been delivered. Every record that did arrive is valid. The bill is larger than the logs, but the run must not report that gap as a variance. Usage is incomplete, so nothing is compared, and the pooled allocation divides nothing.

This worksheet derives every figure in `usage-declared-incomplete.json` by hand from the files in `examples/scenarios/usage-declared-incomplete/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Evidence.** One usage source, `bedrock-invocation-logs`, declared **incomplete**. One billing revision, `cur-2026-10-final`, declared complete and final.

| Request | Record | Time | Caller role | Input | Output |
| --- | --- | --- | --- | --- | --- |
| R1 (...0001) | line:1 | 2026-10-06T10:00:00Z | support-assistant-app | 100,000 | 25,000 |
| R2 (...0002) | line:2 | 2026-10-20T15:30:00Z | contract-analyzer-app | 200,000 | 50,000 |

---

## 1. Evidence and Requests

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections. The source is declared incomplete, so it is incomplete with the reason `declared_incomplete`, although none of its records was rejected. Usage for the period is therefore incomplete. → `evidence.usage_sources.*`, `evidence.usage_complete`
- **W2.** 2 observations, 2 kept, 0 replays, 0 conflicts. There are 2 `single_source` requests, nothing unresolved. → `evidence.deduplication.*`, `evidence.consolidation.*`

## 2. Pricing

- **W3.** R1: 100,000 × 1.00 ÷ 1,000,000 = 0.10 plus 25,000 × 4.00 ÷ 1,000,000 = 0.10, total 0.20. R2: 200,000 × 1.00 ÷ 1,000,000 = 0.20 plus 50,000 × 4.00 ÷ 1,000,000 = 0.20, total 0.40. Both are `priced`. → `requests.*.estimate`
- **W4.** 2 priced, 0 incomplete. Each request has a known estimate, but the period's estimated usage cost is not produced, because usage is incomplete: a sum over part of the period's requests is not the period's estimate. → `estimates.*`

## 3. Billing

- **W5.** 2 invoiced Bedrock usage rows, both accepted with status `final`. Chain position 1, applied, active, nothing removed. Final, not provisional, not adjusted, not stale. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W6 | small-input | row:1 | Usage, variable_usage | 400000 | 0.40 |
| W7 | small-output | row:2 | Usage, variable_usage | 100000 | 0.40 |

- **W8.** Actual usage cost 0.40 + 0.40 = 0.80, and the total is 0.80. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 4. Comparison, Bridge and Review

- **W9.** Usage is incomplete, so the period status is `incomplete_usage`. There is no estimate total and no comparison, and the comparison is unavailable for the reason `incomplete_usage`. The billed figures are still known: 0.80 and 0.80. → `financial.*`
- **W10.** Bridge: identified 0, unclassified 0. The differences and the residual are unknown, whether usage is within tolerance is unknown, and review is required. → `financial.bridge.*`
- **W11.** The only review condition is incomplete usage, so the reasons are `usage_incomplete`. → `review.*`
- **W12.** For a reader: the logs hold 100,000 + 200,000 = 300,000 input tokens and 25,000 + 50,000 = 75,000 output tokens. The bill charges 400,000 and 100,000, so it covers 100,000 input and 25,000 output tokens that the delivered logs do not show. Comparing anyway would report 0.80 - 0.60 = 0.20 as a variance. It is not a variance. It is evidence that has not arrived, which is exactly what the declaration says.

## 5. Ownership

- **W13.** R1 resolves through own-001 to support-assistant, and R2 through own-002 to contract-analyzer, by caller_identity. That is 2 attributed. → `requests.*.ownership`, `ownership.*`

## 6. Allocation

- **W14.** The pooled cost share is built only from complete evidence. Usage is incomplete, so the basis is not usable, and its blocking reason is `incomplete_usage`. Every estimate is priced, so `incomplete_estimates` does not apply. → `allocation.basis.*`
- **W15.** Both usage lines are `blocked`. Their whole amounts, 0.40 and 0.40, are unallocated with the reason `incomplete_usage`. → `allocation.lines.*`
- **W16.** Allocated 0. Unallocated 0.40 + 0.40 = 0.80, which equals the total bill. No owner receives anything. → `allocation.*`
