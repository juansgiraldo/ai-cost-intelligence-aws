# Worksheet: Scenario `duplicate-evidence-files`

**What it shows.** The same Bedrock invocation record is delivered twice, in two different log files. It is one request, so it must be priced once, weighted once and attributed once. The estimate therefore equals the bill, and nothing requires review.

This worksheet derives every figure in `duplicate-evidence-files.json` by hand from the files in `examples/scenarios/duplicate-evidence-files/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Evidence.** One usage source, `bedrock-invocation-logs`, declared complete, with two files. One billing revision, `cur-2026-10-final`, declared complete and final.

| Record | Request id ends | Time | Caller role | Input | Output |
| --- | --- | --- | --- | --- | --- |
| part-1 line:1 | ...0001 | 2026-10-06T10:00:00Z | support-assistant-app | 100,000 | 25,000 |
| part-1 line:2 | ...0002 | 2026-10-20T15:30:00Z | contract-analyzer-app | 200,000 | 50,000 |
| part-2 line:1 | ...0002 | 2026-10-20T15:30:00Z | contract-analyzer-app | 200,000 | 50,000 |
| part-2 line:2 | ...0003 | 2026-10-27T09:15:00Z | support-assistant-app | 100,000 | 25,000 |

---

## 1. Evidence

- **W1.** All 4 lines are valid, in the source account and inside the period, so the source has 4 records, 4 accepted, 0 excluded and 0 relevant rejections. It is declared complete and has no relevant rejection, so it is complete, and usage is complete. → `evidence.usage_sources.bedrock-invocation-logs.*`, `evidence.usage_complete`
- **W2.** part-2 line:1 is byte-for-byte identical to part-1 line:2: same account, region and request id (so the same usage observation identity) and the same payload. It is a replay, not a second request. The deduplication core keeps the copy whose lineage sorts first. Both have the same ingestion time (the as-of), so the file path decides, and `...-part-1.jsonl` sorts before `...-part-2.jsonl`. part-1 line:2 is kept and part-2 line:1 is the replay. → `evidence.replays.R2`
- **W3.** Deduplication receives 4 observations and keeps 3. There is 1 replay and there are 0 conflicting identities. → `evidence.deduplication.*`

## 2. Requests

- **W4.** There is no gateway source, so each of the 3 kept records forms its own group, `single_source`, with the provider record as primary. That gives 3 requests, 0 unresolved. They are R1 (...0001), R2 (...0002) and R3 (...0003), in event-time order. → `evidence.consolidation.*`, `requests.*.consolidation_status`

| Line | Request | Input: tokens × price ÷ 1,000,000 | Output: tokens × price ÷ 1,000,000 | Total |
| --- | --- | --- | --- | --- |
| W5 | R1 | 100,000 × 1.00 = 0.10 | 25,000 × 4.00 = 0.10 | 0.20 |
| W6 | R2 | 200,000 × 1.00 = 0.20 | 50,000 × 4.00 = 0.20 | 0.40 |
| W7 | R3 | 100,000 × 1.00 = 0.10 | 25,000 × 4.00 = 0.10 | 0.20 |

- **W8.** All 3 requests are priced and none is incomplete. The estimated usage cost is 0.20 + 0.40 + 0.20 = 0.80. Had the replay been counted as a request, the estimate would have been 0.80 + 0.40 = 1.20. → `estimates.*`, `financial.period.estimated_usage_cost`

## 3. Billing

- **W9.** The revision has 2 rows, both Bedrock usage in scope and invoiced (SYN-INV-2026-10-0001), so 2 accepted lines with status `final`. It is the only revision: chain position 1, applied with no expected head, active, no previous revision, nothing removed, not superseded. The bill is final, not provisional, not adjusted and not stale. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W10 | small-input | row:1 | Usage, variable_usage | 400000 | 0.40 |
| W11 | small-output | row:2 | Usage, variable_usage | 100000 | 0.40 |

- **W12.** Actual usage cost 0.40 + 0.40 = 0.80. There are no other charges, so the total is also 0.80. → `billing.actual_usage_cost`, `billing.actual_total_cost`
- **W13.** Cross-check against the logs, counting the replay once: input 100,000 + 200,000 + 100,000 = 400,000 tokens and output 25,000 + 50,000 + 25,000 = 100,000 tokens, which match W10 and W11.

## 4. Comparison and Bridge

- **W14.** Usage is complete, nothing is unresolved and every request is priced, so the period is `compared`. Variance 0.80 - 0.80 = 0, variance percent 0 × 100 ÷ 0.80 = 0. That is within the absolute tolerance of 0.01, so the comparison is `matched`. → `financial.period.*`
- **W15.** No other charges: identified 0, unclassified 0. Usage difference 0, total difference 0.80 - 0.80 = 0, residual 0 - 0 = 0. Usage is within tolerance and there is no discrepancy, so the bridge does not require review. → `financial.bridge.*`
- **W16.** No review condition holds, so review is not required and there are no reasons. → `review.*`

## 5. Ownership

- **W17.** R1 and R3 were called through the role session `assumed-role/support-assistant-app/...`, which normalizes to `arn:aws:iam::123456789012:role/support-assistant-app`. Mapping own-001 (caller_identity, in force from 2026-01-01) resolves both to support-assistant. R2's role `contract-analyzer-app` resolves through own-002 to contract-analyzer. That is 3 attributed, 0 unattributed, 0 in conflict. → `requests.*.ownership`, `ownership.*`

## 6. Allocation

The policy divides variable usage by `pooled_estimated_cost_share` in units of 0.01, and leaves everything else unallocated by default.

- **W18.** The weights are support-assistant 0.20 + 0.20 = 0.40 (R1, R3) and contract-analyzer 0.40 (R2). There is no ownerless weight (0 unattributed, 0 conflict), and the total is 0.80. Each owner's fraction is 0.40 ÷ 0.80 = one half. Had the replay been counted, contract-analyzer would have weighed 0.80 against 0.40. → `allocation.basis.*`
- **W19.** small-input is 0.40, or 40 units. contract-analyzer gets 40 × 0.40 ÷ 0.80 = 20 units = 0.20, and support-assistant 20 units = 0.20. Nothing is left over and nothing is unallocated. → `allocation.lines.small-input.*`
- **W20.** small-output is also 40 units, split the same way: 0.20 and 0.20. → `allocation.lines.small-output.*`
- **W21.** Owner totals: contract-analyzer 0.20 + 0.20 = 0.40 and support-assistant 0.20 + 0.20 = 0.40, all usage-weighted, with 0 direct. Allocated 0.40 + 0.40 = 0.80 and unallocated 0. Conservation: 0.80 + 0 = 0.80, the total bill (W12). Every line is fully allocated. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
