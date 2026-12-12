# Worksheet: Scenario `gateway-disagrees-bill-matches`

**What it shows.** The gateway and the provider log disagree on one request's output tokens. The bill agrees with the provider log, so the estimate matches the bill exactly. Financial review is still required, because a disagreement between two evidence sources is a finding in its own right, whatever the bill says.

This worksheet derives every figure in `gateway-disagrees-bill-matches.json` by hand from the files in `examples/scenarios/gateway-disagrees-bill-matches/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Evidence.** Two usage sources, both declared complete: `bedrock-invocation-logs` (one file) and `litellm-gateway` (one file). One billing revision, `cur-2026-10-final`, declared complete and final.

| Request | Provider record | Gateway record | Time (provider) | Application (virtual key) | Input | Provider output | Gateway output |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R1 (...0001) | line:1 | line:1 (gw-evt-0001) | 2026-10-06T10:00:00Z | support-assistant | 100,000 | 25,000 | 25,000 |
| R2 (...0002) | line:2 | line:2 (gw-evt-0002) | 2026-10-20T15:30:00Z | contract-analyzer | 200,000 | 50,000 | 48,000 |

---

## 1. Evidence

- **W1.** The 2 provider lines are valid and in scope: 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. → `evidence.usage_sources.bedrock-invocation-logs.*`
- **W2.** The 2 gateway events are successful Bedrock calls with account, region and provider request id present: 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. Usage is complete. → `evidence.usage_sources.litellm-gateway.*`, `evidence.usage_complete`
- **W3.** Deduplication receives 2 + 2 = 4 observations with 4 distinct identities: 4 kept, 0 replays, 0 conflicts. → `evidence.deduplication.*`

## 2. Consolidation

- **W4.** Each gateway event carries the account, region and request id of one provider record, so each pair is one request. The compared fields are those known on both sides: request count, input and output tokens, canonical model and model channel (the provider log states no error count, and neither side states cache tokens).
- **W5.** For R1 every compared field agrees, so it is `correlated`. → `requests.R1.consolidation_status`
- **W6.** For R2 only `output_tokens` differs: 50,000 at the provider, 48,000 at the gateway. It is a `discrepancy`. The provider record is primary, so 50,000 is priced. → `requests.R2.consolidation_status`, `requests.R2.differing_fields`, `requests.R2.differences`
- **W7.** 2 groups: 1 correlated, 1 discrepancy, nothing unresolved. → `evidence.consolidation.*`

## 3. Pricing

| Line | Request | Input: tokens × price ÷ 1,000,000 | Output: tokens × price ÷ 1,000,000 | Total |
| --- | --- | --- | --- | --- |
| W8 | R1 | 100,000 × 1.00 = 0.10 | 25,000 × 4.00 = 0.10 | 0.20 |
| W9 | R2 | 200,000 × 1.00 = 0.20 | 50,000 × 4.00 = 0.20 | 0.40 |

- **W10.** Both priced. Estimated usage cost 0.20 + 0.40 = 0.60. → `estimates.*`, `financial.period.estimated_usage_cost`

## 4. Billing

- **W11.** 2 invoiced Bedrock usage rows, both accepted with status `final`. Chain position 1, applied, active, nothing removed, not superseded. Final, not provisional, not adjusted, not stale. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W12 | small-input | row:1 | Usage, variable_usage | 300000 | 0.30 |
| W13 | small-output | row:2 | Usage, variable_usage | 75000 | 0.30 |

- **W14.** Actual usage cost 0.30 + 0.30 = 0.60, and the total is 0.60. Billed output is 75,000 tokens. That equals the provider's 25,000 + 50,000 = 75,000 and not the gateway's 25,000 + 48,000 = 73,000. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 5. Comparison, Bridge and Review

- **W15.** The period is `compared`. Variance 0.60 - 0.60 = 0, variance percent 0 × 100 ÷ 0.60 = 0, `matched`. → `financial.period.*`
- **W16.** No other charges: identified 0, unclassified 0, usage difference 0, total difference 0, residual 0. Usage is within tolerance, but the bridge requires review because a request has a discrepancy. → `financial.bridge.*`
- **W17.** The only review condition is the consolidation discrepancy of R2, so the reasons are `consolidation_discrepancy`. → `review.*`
- **W18.** Why tolerance alone would not catch it. Priced on the gateway's count, R2's output would be 48,000 × 4.00 ÷ 1,000,000 = 0.192, so R2 would be 0.20 + 0.192 = 0.392 and the estimate 0.20 + 0.392 = 0.592. The variance would then be 0.60 - 0.592 = 0.008, which is inside the absolute tolerance of 0.01. The disagreement is therefore surfaced by the discrepancy rule, not by the comparison.

## 6. Ownership

- **W19.** In the provider log both requests were called by the gateway's own role, `litellm-gateway`, which has no mapping by design and contributes nothing. The gateway authenticated each call's application through a virtual key. own-001 (application_identity) resolves R1 to support-assistant, and own-002 resolves R2 to contract-analyzer. That is 2 attributed, 0 unattributed, 0 in conflict. → `requests.*.ownership`, `ownership.*`

## 7. Allocation

- **W20.** Weights: support-assistant 0.20, contract-analyzer 0.40, no ownerless weight, total 0.60. → `allocation.basis.*`
- **W21.** small-input is 0.30, or 30 units. contract-analyzer gets 30 × 0.40 ÷ 0.60 = 20 units = 0.20 and support-assistant 30 × 0.20 ÷ 0.60 = 10 units = 0.10. That uses 20 + 10 = 30 units, so nothing is unallocated. small-output is split identically. → `allocation.lines.*`
- **W22.** Totals: contract-analyzer 0.20 + 0.20 = 0.40 and support-assistant 0.10 + 0.10 = 0.20, both usage-weighted. Allocated 0.60, unallocated 0. Conservation: 0.60 + 0 = 0.60. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
