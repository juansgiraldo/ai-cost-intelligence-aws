# Worksheet: Scenario `delivered-cur-export`

**What it shows.** The bill arrives as two CUR 2.0 export executions in the form AWS delivers them to S3: gzip-compressed CSV chunks, each mapped to its S3 object URI, and the AWS manifest of each execution. The provisional execution has one chunk. The final execution is split across two chunks. Each execution is checked whole against its manifest before any of its rows can count. One final amount, 0.3000000003, has ten decimal places and is not a whole number of the demo's 0.000001 unit, so the allocation policy uses the unit 0.0000000001. That amount is carried exactly through parsing, comparison, allocation and both reports. The final bill replaces both source rows of the provisional one, yet both charges are still present: the report keeps replaced rows and compared charges apart.

This worksheet derives every figure in `delivered-cur-export.json` by hand from the files in `examples/scenarios/delivered-cur-export/` and the rules in `docs/input-profiles.md`, sections 2 and 6.2. No figure was produced by running project code. Amounts are USD and exact. Every file is synthetic: the chunks and manifests were written for this scenario in the delivered layout, never copied from a real export, and the bucket, account ids, execution ids and invoice id are fictional.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. The expected partition is `BILLING_PERIOD=2026-10`. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01. Monetary unit 0.0000000001.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`.

**Usage.** One source, `bedrock-invocation-logs`, declared complete: R1 (...0001, line:1, 2026-10-06T10:00:00Z, role support-assistant-app, 100,000 in, 25,000 out) and R2 (...0002, line:2, 2026-10-20T15:30:00Z, role contract-analyzer-app, 200,000 in, 50,000 out).

**Billing revisions.** Both use profile `aws-cur2-bedrock/2026-11` and are declared complete. Every chunk lives under `s3://example-bucket/cur/bedrock-cur/data/BILLING_PERIOD=2026-10/`, in a folder named by the execution's delivery time and id. Every chunk header has the same 23 columns, `line_item_net_unblended_cost` among them, in the order the manifests list.

| Revision | Execution id | Declared final | Supersedes | Chunks | Manifest `rowCount` |
| --- | --- | --- | --- | --- | --- |
| cur-2026-10-provisional | 6f1c2a10-0000-4000-8000-000000000001 | no | none | `00001`: 2 rows | 2 |
| cur-2026-10-final | 6f1c2a10-0000-4000-8000-000000000002 | yes | cur-2026-10-provisional | `00001`: 2 rows; `00002`: 1 row | 3 |

| Revision, chunk, row | Product | Usage type | Quantity | Unblended rate | Unblended and net cost | Invoice | `identity_line_item_id` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| provisional `00001` row:1 | AmazonBedrock | input tokens | 280000 | 0.000001 | 0.2800000000 | none | syn-dp-0001 |
| provisional `00001` row:2 | AmazonBedrock | output tokens | 70000 | 0.000004 | 0.2800000000 | none | syn-dp-0002 |
| final `00001` row:1 | AmazonBedrock | input tokens | 300000 | 0.000001 | 0.3000000000 | SYN-INV-2026-10-0001 | syn-df-0001 |
| final `00001` row:2 | AmazonS3 | storage | 1 | 0.023 | 0.0230000000 | SYN-INV-2026-10-0001 | syn-df-0002 |
| final `00002` row:1 | AmazonBedrock | output tokens | 75000 | 0.000004000000004 | 0.3000000003 | SYN-INV-2026-10-0001 | syn-df-0003 |

## Contents

1. [Usage, Pricing and Ownership](#1-usage-pricing-and-ownership)
2. [Delivery Checks](#2-delivery-checks)
3. [The Revision Chain](#3-the-revision-chain)
4. [Replaced Rows and Compared Charges](#4-replaced-rows-and-compared-charges)
5. [Comparison, Bridge and Review](#5-comparison-bridge-and-review)
6. [Allocation](#6-allocation)

## 1. Usage, Pricing and Ownership

- **W1.** 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. 2 observations, 2 kept, 0 replays, 0 conflicts. 2 `single_source` requests. → `evidence.*`
- **W2.** R1 is 100,000 × 1.00 ÷ 1,000,000 = 0.10 plus 25,000 × 4.00 ÷ 1,000,000 = 0.10, so 0.20. R2 is 0.20 + 0.20 = 0.40. Both are priced, so the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W3.** R1 resolves through own-001 to support-assistant and R2 through own-002 to contract-analyzer, by caller_identity. 2 attributed. → `requests.*.ownership`, `ownership.*`

## 2. Delivery Checks

- **W4.** Provisional: the manifest's `executionId` equals the declared source version. Its `dataFiles` lists exactly the one declared URI, which is in `BILLING_PERIOD=2026-10`. The chunk holds 2 data records and `rowCount` is 2. The header equals the manifest's columns. All five checks pass, and nothing is rejected at the manifest. → `billing.revisions.cur-2026-10-provisional.delivery`, `delivery_rejections`
- **W5.** Final: the same holds with 2 declared URIs listed exactly, both in `BILLING_PERIOD=2026-10`, and 2 + 1 = 3 data records against a `rowCount` of 3. The out-of-scope row counts, because the count covers every record before scope is judged. All five checks pass. → `billing.revisions.cur-2026-10-final.delivery`, `delivery_rejections`
- **W6.** Both manifests list `line_item_net_unblended_cost`, so both revisions' cost basis is `net_unblended_cost`, and each line's amount is its net cell. Each line is identified by its source row within its execution, so the line identity is `source_row`. No discount row or non-zero discount column appears. → `billing.revisions.*.cost_basis`, `line_identity`, `billing.active_cost_basis`

## 3. The Revision Chain

- **W7.** Provisional supersedes nothing and is position 1. Final supersedes it and is position 2. → `billing.revisions.*.chain_position`
- **W8.** Provisional: 2 records, both in scope, 2 accepted, 0 excluded, 0 relevant rejections, complete. Its rows carry no invoice id and it is declared not final, so its 2 lines are `provisional`. → `billing.revisions.cur-2026-10-provisional.*`
- **W9.** Final: 3 records. Chunk `00001` row:2 has product `AmazonS3`, so it is excluded as `other_service`. 2 accepted, 1 excluded, 0 relevant rejections, complete. Its rows are invoiced and it supersedes a revision that was not declared final, so its 2 lines are `final`. → `billing.revisions.cur-2026-10-final.*`, `evidence.excluded`
- **W10.** Provisional is applied with no expected head. Final is applied with provisional as its head, replaces it and becomes active. The active bill is final, not provisional, adjusts no final revision and is not stale. Its state is `final`. → `billing.*`

| Line | Key | File and row | Type | Quantity | Net amount |
| --- | --- | --- | --- | --- | --- |
| W11 | small-input | final `00001` row:1 | Usage, variable_usage, final | 300000 | 0.3000000000 |
| W12 | small-output | final `00002` row:1 | Usage, variable_usage, final | 75000 | 0.3000000003 |

- **W13.** 0.3000000003 is 3,000,000,003 units of 0.0000000001, a whole number, so it is accepted. In units of 0.000001 it is 300,000.0003, not a whole number, so the demo's unit would refuse it. For a reader: 75,000 × 0.000004000000004 = 0.3000000003, so the amount agrees with the row's rate.
- **W14.** Actual usage cost 0.3000000000 + 0.3000000003 = 0.6000000003, and the total is 0.6000000003. The excluded storage charge of 0.023 enters no figure. → `billing.actual_usage_cost`, `billing.actual_total_cost`

## 4. Replaced Rows and Compared Charges

- **W15.** Applying final replaces the whole provisional bill. Its rows are identified within execution ...0001, so both are replaced source rows: provisional `00001` row:1 and row:2. Provisional replaced nothing. → `billing.revisions.*.replaced_source_rows`
- **W16.** The replaced rows do not mean the charges disappeared. Comparing charges by structured key: the input-token charge has the same native type, currency, usage window, usage type, operation, empty resource, region and unit in both bills, so its key is `in_both`, with 0.28 before and 0.3000000000 now. The output-token charge is likewise `in_both`, 0.28 before and 0.3000000003 now. Neither has the same amounts. No key is in one bill only. Provisional has no charge comparison, because it replaced no bill. → `billing.revisions.*.charge_comparison`

## 5. Comparison, Bridge and Review

- **W17.** The period is `compared`. Variance 0.6000000003 − 0.60 = 0.0000000003. Percent 0.0000000003 × 100 ÷ 0.60 = 0.00000005. The variance is within the absolute tolerance of 0.01, so the status is `matched`. → `financial.period.*`
- **W18.** No other charges: identified 0, unclassified 0. Usage difference 0.0000000003, total difference 0.6000000003 − 0.60 = 0.0000000003, residual 0.0000000003 − 0 = 0.0000000003. Usage is within tolerance. No reason applies, so review is not required. The net basis adds no `unblended_cost_basis` reason. → `financial.bridge.*`, `review.*`

## 6. Allocation

- **W19.** The allocation divides the final bill with unit 0.0000000001. Weights: support-assistant 0.20 and contract-analyzer 0.40, total 0.60, a ratio of 1 to 2. → `allocation.basis`
- **W20.** small-input, 0.3000000000: support-assistant 0.3000000000 × 0.20 ÷ 0.60 = 0.10 and contract-analyzer 0.20. → `allocation.lines.small-input`
- **W21.** small-output, 0.3000000003, which is 3,000,000,003 units. Divided 1 to 2 that is 1,000,000,001 units and 2,000,000,002 units exactly: support-assistant 0.1000000001 and contract-analyzer 0.2000000002, nothing left over. → `allocation.lines.small-output`
- **W22.** Totals: support-assistant 0.10 + 0.1000000001 = 0.2000000001, and contract-analyzer 0.20 + 0.2000000002 = 0.4000000002. Allocated 0.6000000003, unallocated 0. → `allocation.by_owner.*`, `allocation.allocated_total`, `allocation.unallocated_total`
