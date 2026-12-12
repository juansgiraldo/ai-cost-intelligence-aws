# Worksheet: Scenario `malformed-record-in-complete-source`

**What it shows.** The invocation log is declared complete, but one line inside the billing period is cut off and cannot be read. A record that cannot be read might belong to the period, so it is a relevant rejection. It makes the source incomplete whatever the manifest says, and the rest of the evidence is not presented as a complete picture. A second line, from the previous month, is excluded on positive evidence and costs nothing.

This worksheet derives every figure in `malformed-record-in-complete-source.json` by hand from the files in `examples/scenarios/malformed-record-in-complete-source/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Evidence.** One usage source, `bedrock-invocation-logs`, declared complete, with one file of 4 lines. One billing revision, `cur-2026-10-final`, declared complete and final.

| Line | What it is |
| --- | --- |
| line:1 | Request ...0000 at 2026-09-30T22:10:00Z, account 123456789012: valid, but in September |
| line:2 | R1, request ...0001 at 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out |
| line:3 | Cut off after the caller ARN began. It is not valid JSON. Its visible text names a time of 2026-10-14T08:45:00Z |
| line:4 | R2, request ...0002 at 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out |

---

## 1. Evidence

- **W1.** line:1 is readable. Its account is the scope's account, and its valid timestamp, 2026-09-30T22:10:00Z, lies before the period start. That is positive evidence that it is out of scope, so it is excluded as `outside_billing_period` and has no effect on completeness. → `evidence.excluded.previous-month`
- **W2.** line:3 is not a JSON object, so none of its fields can be trusted to decide its scope. A record is excluded only on positive evidence, so it is a relevant rejection with the reason `unreadable_record` and no single field to blame. Its effect is `usage_source_incomplete`. → `evidence.relevant_rejections.truncated-line`
- **W3.** The source has 4 records: 2 accepted, 1 excluded and 1 relevant rejection. It was declared complete, but the relevant rejection makes it incomplete with the reason `relevant_rejections`. Usage is incomplete. → `evidence.usage_sources.*`, `evidence.usage_complete`
- **W4.** 2 observations, 2 kept, 0 replays, 0 conflicts. There are 2 `single_source` requests: R1 from line:2 and R2 from line:4. Nothing is unresolved. → `evidence.deduplication.*`, `evidence.consolidation.*`

## 2. Pricing

- **W5.** R1: 100,000 × 1.00 ÷ 1,000,000 = 0.10 plus 25,000 × 4.00 ÷ 1,000,000 = 0.10, total 0.20. R2: 200,000 × 1.00 ÷ 1,000,000 = 0.20 plus 50,000 × 4.00 ÷ 1,000,000 = 0.20, total 0.40. Both `priced`. → `requests.*.estimate`
- **W6.** 2 priced, 0 incomplete. No period estimate is produced, because usage is incomplete. → `estimates.*`

## 3. Billing

- **W7.** 2 invoiced Bedrock usage rows, both accepted with status `final`. Chain position 1, applied, active, nothing removed. Final, not provisional, not adjusted, not stale. → `billing.*`

| Line | Key | Row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W8 | small-input | row:1 | Usage, variable_usage | 400000 | 0.40 |
| W9 | small-output | row:2 | Usage, variable_usage | 100000 | 0.40 |

- **W10.** Actual usage cost 0.40 + 0.40 = 0.80, and the total is 0.80. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 4. Comparison, Bridge and Review

- **W11.** The period status is `incomplete_usage`: no estimate total and no comparison, unavailable for the reason `incomplete_usage`. Billed usage 0.80 and total 0.80 are still known. → `financial.*`
- **W12.** Bridge: identified 0, unclassified 0. The differences and the residual are unknown, and review is required. → `financial.bridge.*`
- **W13.** The only review condition is incomplete usage, so the reasons are `usage_incomplete`. The excluded September line adds no reason. → `review.*`
- **W14.** For a reader: the readable lines hold 300,000 input and 75,000 output tokens, and the bill charges 400,000 and 100,000. The difference, 100,000 input and 25,000 output tokens, is consistent with one unreadable October request, but the cut-off line does not prove it. That is why the rejected record must cost completeness instead of being dropped. Dropping it would have reported a variance of 0.80 - 0.60 = 0.20 against evidence that was known to be damaged.

## 5. Ownership

- **W15.** R1 resolves through own-001 to support-assistant, and R2 through own-002 to contract-analyzer, by caller_identity. That is 2 attributed. The rejected line has no request and no owner. → `requests.*.ownership`, `ownership.*`

## 6. Allocation

- **W16.** Usage is incomplete, so the pooled cost-share basis is not usable, and its blocking reason is `incomplete_usage`. → `allocation.basis.*`
- **W17.** Both usage lines are `blocked`, with 0.40 and 0.40 unallocated for the reason `incomplete_usage`. Allocated 0, unallocated 0.40 + 0.40 = 0.80, equal to the bill. → `allocation.*`
