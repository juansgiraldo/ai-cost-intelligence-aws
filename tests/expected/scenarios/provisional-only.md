# Worksheet: Scenario `provisional-only`

**What it shows.** The period has not been invoiced yet, so the only bill is provisional. A complete provisional bill can be compared and allocated. The report flags it as provisional, but provisional billing is not a financial review reason, because finality and agreement are separate questions. The same evidence declared final would be a contradiction in the configuration, and the run would stop with an input error.

This worksheet derives every figure in `provisional-only.json` by hand from the files in `examples/scenarios/provisional-only/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out).

**Billing.** One revision, `cur-2026-10-provisional`, source version cur2-2026-10-v1, declared complete and **not** final, superseding nothing. Its 2 rows have an empty invoice id.

---

## 1. Usage, Pricing and Ownership

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 0.10 + 0.10 = 0.20 and R2 is 0.20 + 0.20 = 0.40, both priced, so the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** R1 resolves through own-001 to support-assistant and R2 through own-002 to contract-analyzer, by caller_identity. 2 attributed. → `requests.*.ownership`, `ownership.*`

## 2. Billing

- **W4.** Both rows are in-scope Bedrock usage with an empty invoice id, so both lines are `provisional`. That agrees with `declared_final: false`. The revision is complete. It is chain position 1, applied with no expected head, and active, with nothing removed and nothing superseding it. → `billing.revisions.*`
- **W5.** The active revision is not declared final, so the bill's state is `provisional`. It is not final, it is flagged provisional, it does not adjust a final revision, and it is not stale, because no later revision exists. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W6 | small-input | row:1 | Usage, variable_usage, provisional | 300000 | 0.30 |
| W7 | small-output | row:2 | Usage, variable_usage, provisional | 75000 | 0.30 |

- **W8.** Actual usage cost 0.30 + 0.30 = 0.60, and the total is 0.60. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 3. Comparison, Bridge and Review

- **W9.** The period is `compared`, and it is not final. Variance 0.60 - 0.60 = 0, percent 0 × 100 ÷ 0.60 = 0, `matched`. → `financial.period.*`
- **W10.** Bridge: identified 0, unclassified 0, usage difference 0, total difference 0, residual 0. Usage is within tolerance and the bridge requires no review. → `financial.bridge.*`
- **W11.** No review condition holds. Provisional billing is reported through its own flag and is not a review reason, so review is not required. → `review.*`, `flags.provisional_billing`

## 4. Allocation

- **W12.** The allocation divides the provisional revision. Weights: support-assistant 0.20 and contract-analyzer 0.40, total 0.60. Each 0.30 line is 30 units: contract-analyzer 20 units = 0.20, and support-assistant 10 units = 0.10. → `allocation.*`
- **W13.** Totals: contract-analyzer 0.40 and support-assistant 0.20. Allocated 0.60, unallocated 0. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`

## 5. The Invalid Variant

- **W14.** If the manifest declared this revision final, its first accepted line, row:1, would have no invoice id and would therefore be provisional. A revision declared final may contain no provisional line. This is a contradiction between the scenario's declarations and its evidence, not a fact about the evidence, so the run stops with an input error naming `sources/cur/cur2-2026-10-provisional.csv`, `row:1` and the field `billing_status`. The command exits with status 1 and writes nothing. This differs from every valid scenario above, which publishes its reports and exits 0 even when review is required. → `invalid_variant.*`
