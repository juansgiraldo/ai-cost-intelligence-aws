# Worksheet: Scenario `ownership-conflict`

**What it shows.** Two ownership mappings, both in force, name different applications for the same batch role. The request that role made is in conflict. The conflict is not settled by picking one mapping. The financial reconciliation is clean, so no financial review is required, but the conflict stays visible and the request's share of the bill stays unallocated.

This worksheet derives every figure in `ownership-conflict.json` by hand from the files in `examples/scenarios/ownership-conflict/` and the rules in `docs/input-profiles.md`. No figure was produced by running project code. Amounts are USD and exact.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role session `assumed-role/document-batch-worker/batch-1020`, 200,000 in, 50,000 out).

**Ownership mappings**, all caller_identity:

| Mapping | Key | Application | In force |
| --- | --- | --- | --- |
| own-001 | arn:aws:iam::123456789012:role/support-assistant-app | support-assistant | from 2026-01-01 |
| own-002 | arn:aws:iam::123456789012:role/document-batch-worker | contract-analyzer | from 2026-01-01 |
| own-003 | arn:aws:iam::123456789012:role/document-batch-worker | research-assistant | from 2026-09-01 |

**Billing.** One revision, `cur-2026-10-final`, declared complete and final: small-input 300000 tokens 0.30 (row:1) and small-output 75000 tokens 0.30 (row:2), both invoiced.

---

## 1. Evidence, Pricing and the Financial Result

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 0.10 + 0.10 = 0.20 and R2 is 0.20 + 0.20 = 0.40, both priced, so the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** The bill has 2 `final` lines, chain position 1, applied and active. It is final, not provisional, not adjusted, not stale. Actual usage 0.30 + 0.30 = 0.60, and the total is 0.60. → `billing.*`
- **W4.** The period is `compared`. Variance 0.60 - 0.60 = 0, percent 0, `matched`. Bridge: identified 0, unclassified 0, usage difference 0, total difference 0, residual 0, within tolerance, no review. → `financial.*`
- **W5.** No review condition holds, so financial review is not required. Ownership conflicts are never review reasons. → `review.*`

## 2. Ownership

- **W6.** R1's role session normalizes to the role `support-assistant-app`, which own-001 maps, in force on 2026-10-06. R1 is attributed to support-assistant by caller_identity. → `requests.R1.ownership`
- **W7.** R2's role session `arn:aws:sts::123456789012:assumed-role/document-batch-worker/batch-1020` normalizes to `arn:aws:iam::123456789012:role/document-batch-worker`. Both own-002 and own-003 match that key and are in force at R2's event time, 2026-10-20T15:30:00Z (own-003 started on 2026-09-01). caller_identity is the strongest class with a match, and its matches name two applications. R2 is therefore a `conflict` with the reason `conflicting_mappings`, decided by caller_identity on own-002 and own-003. The disagreeing applications are contract-analyzer and research-assistant, and no application is chosen. → `requests.R2.ownership`
- **W8.** That gives 1 attributed, 0 unattributed and 1 in conflict. → `ownership.*`

## 3. Allocation

- **W9.** Weights: support-assistant 0.20 (R1). R2's 0.40 has no owner, so it goes to the ownerless weight as the conflict part. The unattributed part is 0, and the total is 0.20 + 0.40 = 0.60. → `allocation.basis.*`
- **W10.** small-input is 0.30, or 30 units. support-assistant gets 30 × 0.20 ÷ 0.60 = 10 units = 0.10. The ownerless weight's 30 × 0.40 ÷ 0.60 = 20 units = 0.20 stay unallocated with the reason `ownership_conflict`. small-output is split identically. → `allocation.lines.*`
- **W11.** support-assistant receives 0.10 + 0.10 = 0.20. contract-analyzer and research-assistant receive nothing, because the conflict is not resolved in favour of either. Allocated 0.20, unallocated 0.20 + 0.20 = 0.40. Conservation: 0.20 + 0.40 = 0.60. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
- **W12.** No financial review is required, yet not every request is attributed and not every line is fully allocated. The report must say both. → `flags.*`
