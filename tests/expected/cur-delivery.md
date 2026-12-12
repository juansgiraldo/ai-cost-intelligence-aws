# Worksheet: Delivered CUR 2.0 Executions

This worksheet derives by hand the expected outcomes of the delivered CUR profile, `aws-cur2-bedrock/2026-11`, which `docs/input-profiles.md` section 6.2 defines. Every chunk and manifest it describes is synthetic. They are built in code by `tests/unit/test_parsers_cur_delivery.py` and `tests/integration/test_cur_delivery.py`, never copied from a real export, and kept apart from the official samples in `tests/fixtures/source-samples/`.

All cases share one scope: payer `210987654321`, source account `123456789012`, Amazon Bedrock, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded). The expected partition is therefore `BILLING_PERIOD=2026-10`, from the scope's start month.

## Contents

1. [The Demo as Delivered Executions](#1-the-demo-as-delivered-executions)
2. [Delivery Checks](#2-delivery-checks)
3. [Staleness](#3-staleness)
4. [Columns and Cost Basis](#4-columns-and-cost-basis)
5. [Discounts and Unsupported Types](#5-discounts-and-unsupported-types)
6. [Charge Classification](#6-charge-classification)
7. [Repeated Identities](#7-repeated-identities)
8. [Correction and Restatement of a Final Bill](#8-correction-and-restatement-of-a-final-bill)

## 1. The Demo as Delivered Executions

The packaged demo's two bills are re-expressed as two export executions in a `scenario-manifest/v2` scenario. Every row keeps its cells. The provisional bill becomes execution `11111111-0000-4000-8000-000000000001` in one chunk of 6 rows. The final bill becomes execution `22222222-0000-4000-8000-000000000002` in two chunks: rows 1 to 4 of the demo file in chunk `00001`, rows 5 to 7 in chunk `00002`. In the *net* variant, each row's `line_item_net_unblended_cost` is set equal to its `line_item_unblended_cost`, as for an account with no discount. In the *unblended* variant, the net-cost column is removed from the header and every row.

- **W1.** Provisional: the manifest states 6 rows and the one chunk holds 6 data records. Final: the manifest states 7 rows, and the chunks hold 4 + 3 = 7. Both counts match. Every listed URI is declared once, carries `BILLING_PERIOD=2026-10` and has the revision's execution id. Every chunk header equals the manifest's columns. All five checks pass for both revisions.
- **W2.** Provisional chunk `00001` row:5 and final chunk `00001` row:3 have product `AmazonS3`, so both are excluded as `other_service`. The other 5 provisional and 6 final rows are in scope and accepted. Nothing is rejected, so both revisions are complete.
- **W3.** Net variant: each accepted line's amount is its net cost, which equals its unblended cost, so each equals the demo's line. The final bill totals 0.792 + 0.868 + 1.62 + 0.840015 + 0.75 − 1.00. In steps: 0.792 + 0.868 = 1.66; + 1.62 = 3.28; + 0.840015 = 4.120015; + 0.75 = 4.870015; − 1.00 = 3.870015. Unblended variant: each amount is the unblended cost, the same figures.
- **W4.** The usage evidence is the demo's, and every billed amount equals the demo's (W3), so the period comparison, the cost bridge and the allocation amounts equal the demo's, which `tests/expected/demo.md` derives. Line identities differ, so lines are matched by source row, not by id.
- **W5.** Review reasons: the demo's `consolidation_discrepancy` and `usage_variance_outside_tolerance` in both variants. The unblended variant adds `unblended_cost_basis`, because its active bill comes from an export without the net-cost column.
- **W6.** Each line's identity is the delivered identity of the final execution, partition `BILLING_PERIOD=2026-10` and its `identity_line_item_id`, `syn-f-0001` to `syn-f-0007` without `syn-f-0003`, the excluded row.
- **W7.** The final execution replaces the provisional one. Source rows are identified within their execution, so all 5 provisional lines are replaced source rows. Under the synthetic profile the demo reports only 4 removed lines, because the fee's grain survives; the difference is the identity policy, not the charges.
- **W8.** Charge comparison of the final against the provisional bill, by structured key. The fee keeps its key and amount 0.75: `in_both`, same amounts. The four token charges change their usage end from 2026-10-31 to 2026-11-01, so their four provisional keys are `only_in_previous` and their four final keys are `only_in_this`. The credit has no provisional counterpart: `only_in_this`. That is 1 + 4 + 4 + 1 = 10 keys.
- **W9.** Reordering the declared files of the final revision, or of the manifest's `dataFiles`, changes no outcome: chunks are read in path order and matched by URI.

## 2. Delivery Checks

Each case below changes one thing in a delivered revision whose rows are all valid and in scope. Each check failure is one relevant rejection located at the delivery manifest (`manifest`), unless stated otherwise. A relevant rejection makes the revision incomplete.

| Line | Change | Rejection | Field |
| --- | --- | --- | --- |
| W10 | `dataFiles` lists a third URI the scenario does not declare | `delivery_file_mismatch` | `dataFiles` |
| W11 | A declared URI is absent from `dataFiles` | `delivery_file_mismatch` | `dataFiles` |
| W12 | `dataFiles` lists one URI twice | `delivery_file_mismatch` | `dataFiles` |
| W13 | Both declared URIs end in the same basenames as `dataFiles`, under another folder | four `delivery_file_mismatch`: two listed URIs that no chunk declares, and two declared URIs the manifest does not list | `dataFiles` |
| W14 | `rowCount` is one more than the records | `delivery_row_count_mismatch` | `additionalInfo.rowCount` |
| W15 | `rowCount` is one less than the records, and the extra record is another service's row | `delivery_row_count_mismatch` | `additionalInfo.rowCount` |
| W16 | `executionId` names another execution | `delivery_execution_mismatch` | `executionId` |
| W17 | Every URI is in `BILLING_PERIOD=2026-09` | `billing_period_mismatch` per listed URI | `dataFiles` |
| W18 | A chunk is cut off before its gzip end | `unreadable_file` at the chunk's `file` locator, and `delivery_row_count_mismatch`, because the count cannot be confirmed | none, then `additionalInfo.rowCount` |
| W19 | A chunk's header lists the columns in another order | `delivery_column_mismatch` at the chunk's `header` | none |
| W20 | The manifest is not JSON | `invalid_delivery_manifest`, and each chunk is rejected unread | none |

- **W21.** W15 shows that the count covers every record before scope is judged: the out-of-scope row is excluded, yet it still counts against `rowCount`.
- **W22.** In W13, matching by basename would wrongly pass. URIs are compared whole, so it fails.
- **W23.** The loader refuses, as manifest errors, two files of one revision sharing a path or a URI, one URI declared by two revisions, a `uri` that is not an `s3://` object URI, a missing `delivery_manifest`, and a revision chain that mixes the synthetic and delivered profiles. A declared chunk absent from the scenario directory is an input error that stops the run, unlike W10, where the scenario never declared the listed chunk.

## 3. Staleness

The three chains use the delivered demo of section 1, net variant. An incomplete revision is made by raising its manifest's `rowCount` by one (W14).

- **W24.** Provisional complete, then final incomplete. Only the provisional revision is applied. It is active and stale because of the final, so `stale_active_revision` is a review reason.
- **W25.** Provisional complete, final incomplete, then a third execution that supersedes the final and repeats its rows, complete. The third is applied, replacing the provisional revision, which was actually active. It is active and not stale. Its declared predecessor is the final revision and its actual predecessor is the provisional one.
- **W26.** Only the final revision, incomplete. No revision is applied, so billing is incomplete and nothing is compared or allocated.

## 4. Columns and Cost Basis

- **W27.** An export with neither `line_item_net_unblended_cost`, `line_item_resource_id` nor any discount column, and no discount row: the cost basis is `unblended_cost`. Each line's amount is its unblended cost and its net unblended cost is unknown. Its resource id is unknown, because the export does not carry it, not because resources were disabled.
- **W28.** The same export with the net-cost column: the cost basis is `net_unblended_cost`, and each amount is the net cell.
- **W29.** A row whose net cell is empty, in an export that has the column: `missing_net_cost` on `line_item_net_unblended_cost`. The unblended cost is not used and zero is not assumed.

## 5. Discounts and Unsupported Types

The usage row in each case costs 1.20 unblended.

- **W30.** Net basis, usage row with net 1.08, and a `Discount` row with unblended −0.12 and net 0: both are accepted. The discount line's amount is its net 0, its unblended cost stays −0.12, and its charge type is `discount`. The bill totals 1.08 + 0 = 1.08.
- **W31.** Net basis, the same `Discount` row with net −0.12: `unsupported_discount_representation` on the net-cost field.
- **W32.** Unblended basis with a `Discount` row: `unsupported_discount_representation` on `line_item_line_item_type`.
- **W33.** Unblended basis with `discount_total_discount` of −0.12 on the usage row: `unsupported_discount_representation` on that column. A value of 0, or an empty cell, shows no discount and is accepted.
- **W34.** A `SavingsPlanCoveredUsage` row: `unsupported_line_item_type`.

## 6. Charge Classification

- **W35.** A usage row with product `AmazonBedrockService` is in scope and accepted, like `AmazonBedrock`.
- **W36.** `Tax` 0.10 is `tax`, `Credit` −0.50 is `credit` with credit amount −0.50, and `Refund` −0.20 is `adjustment`. Each keeps its native type and sign.
- **W37.** A row of native type `SomethingNew` is `other`, an unclassified charge.
- **W38.** A Bedrock row whose `bill_billing_entity` is `AWS Marketplace`: `unsupported_marketplace_charge`. A Marketplace row with another product code is excluded as `other_service`.

## 7. Repeated Identities

- **W39.** Two usage rows identical in every exported cell except `identity_line_item_id`, as when rows split by IAM principal are exported without the principal column: both are accepted as two lines with distinct identities, and the bill counts both amounts. The synthetic profile would reject both, because their grain is the same.
- **W40.** The same `identity_line_item_id` on an in-scope row of chunk `00001` and one of chunk `00002`: both rows are rejected as `duplicate_line_identity`, and neither amount reaches the bill.
- **W41.** An in-scope row sharing its `identity_line_item_id` with another service's row: the in-scope row is rejected as `duplicate_line_identity`, and the other row stays excluded.

## 8. Correction and Restatement of a Final Bill

- **W42.** The delivered demo, net variant, plus a third execution that supersedes the final one, repeats its rows and charges 0.80 instead of 0.840015 for the large-model output tokens. Its invoiced lines are `adjusted`, it is active and not stale, and the charge comparison shows that key `in_both` with different amounts, 0.840015 against 0.80, while the other 5 keys are `in_both` with the same amounts. The active total is 3.870015 − 0.840015 + 0.80 = 3.83.
- **W43.** The delivered demo, net variant, plus a third execution that supersedes the final one and repeats its rows unchanged, except that each usage start and end is written at offset −05:00: 2026-10-01T00:00:00Z becomes 2026-09-30T19:00:00-05:00 and 2026-11-01T00:00:00Z becomes 2026-10-31T19:00:00-05:00. These are the same instants, so every usage start still falls in the billing period and all 6 in-scope rows are accepted. Charge keys write their moments in UTC, so each of the 6 keys is `in_both` with the same amounts, and no key is `only_in_previous` or `only_in_this`. Each line keeps the −05:00 text the export wrote. The active total is unchanged at 3.870015.
