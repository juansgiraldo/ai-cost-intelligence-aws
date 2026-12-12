# Worksheet: Analyst Evaluation Cases

This worksheet derives by hand the figures that the analyst's evaluation cases and tool tests expect and that no other worksheet already states. Most case figures are quoted from the existing worksheets, and each case file names the lines it uses. The lines below cover four copies of the demo and one of the delivered export, the token difference between two usage sources, the labels and orderings the analyst gives to facts, and the amount bases that decide whether two amounts can be ordered. They were written before the analyst's tools, and no figure was produced by running project code. Amounts are USD and exact.

**Rules the figures rest on.**

- A token difference is the gateway's value minus the provider's value, for a field that holds a whole number on both sides. Any other field, or a side whose value is unknown, has no difference.
- A variance is labelled `zero` when its amount is exactly zero, `nonzero_within_tolerance` when it is not zero and the engine's comparison status is `matched`, and `outside_tolerance` when the status is `variance`. The label never rounds, so a variance of 0.0000000003 is not zero.
- Two facts are ordered only when they share a measure, a unit and a basis. A known zero is a value, and an unknown is never ordered.
- An amount that rests on a bill also has that bill's amount basis, by the rule the bill difference applies: the synthetic profile fixes `net_else_unblended_per_row`, and a delivered export is `net_unblended_cost` when its manifest lists the net cost column and `unblended_cost` when it does not. Two such amounts are ordered only when both bases are established and they are equal. An amount for which there is no bill has no established basis, and two bases that are not established do not make two amounts comparable.

## Contents

1. [Demo Copies](#1-demo-copies)
2. [Differences, Labels and Orderings](#2-differences-labels-and-orderings)
3. [Amount Bases and Long Lists](#3-amount-bases-and-long-lists)

## 1. Demo Copies

Each copy is the demo with one declaration changed, the same edit the runner and published-run tests make. Nothing else in the demo changes.

**Demo, stale.** The final revision `cur-2026-10-final` is declared incomplete.

- **Q1.** The final revision is not complete, so it is not applied. The provisional revision is complete and applied (demo W22), so it stays active. A later revision in the chain is incomplete, so the active bill is stale because of `cur-2026-10-final`. The provisional revision is not declared final, so the billing state is `provisional`.
- **Q2.** The active bill is the provisional one. Its usage lines are rows 1 to 4, 0.792 + 0.868 + 1.62 + 0.840015 = 4.120015, and its fee is row 6, 0.75. Its total is 4.870015 (demo W21). It holds no credit.
- **Q3.** Usage, consolidation and pricing are the demo's, so the estimate is 4.00 (demo W20), the actual usage cost 4.120015 and the variance 0.120015, outside tolerance (demo W34 to W36). The period is compared and is not final.
- **Q4.** The financial review reasons are the demo's two (demo W42) and `stale_active_revision`: `consolidation_discrepancy`, `stale_active_revision` and `usage_variance_outside_tolerance`, in sorted order.
- **Q5.** The allocation divides the provisional bill and is stale because of `cur-2026-10-final`. The weights are the demo's (demo W48). The provisional usage amounts equal the final ones, so each usage line splits as in demo W49 to W53: contract-analyzer 2.88401 and support-assistant 1.030004 usage-weighted (demo W57, W58), and the unowned shares 0.0396 + 0.0434 + 0.081 + 0.042001 = 0.206001 unallocated with the reason `unattributed_usage`. The provisional fee row carries the tag `user_application=contract-analyzer` with the usage start 2026-10-01, so own-005 gives the full 0.75 directly to contract-analyzer (demo W55).
- **Q6.** contract-analyzer receives 2.88401 + 0.75 = 3.63401 and support-assistant 1.030004. Allocated 3.63401 + 1.030004 = 4.664014. Unallocated 0.206001. Conservation: 4.664014 + 0.206001 = 4.870015, the provisional total (Q2).
- **Q7.** Split by sign, the unallocated amounts are 0.206001 positive and 0 negative, because the provisional bill has no credit. Four lines are positive and the fee line is zero.
- **Q8.** The provisional bill replaced nothing, so the default revision difference, the active bill against the bill it replaced, does not exist (`no_previous_revision`). A difference between the provisional and the final bill does not exist either, because the final revision was never applied (`revision_not_applied`). The final bill's total is not a figure of this run.

**Demo, no bill.** Both revisions, `cur-2026-10-provisional` and `cur-2026-10-final`, are declared incomplete.

- **Q9.** Neither revision is complete, so neither is applied and there is no active bill. The billing state is `incomplete`. The billed amounts are unknown: not 0, not 3.870015 and not 4.870015.
- **Q10.** Without a complete bill there is no period and no comparison, so the comparison is unavailable for the reason `no_complete_bill`, and the period's estimated usage cost is unknown for the same reason. It is not 4.00. Each request keeps its own estimate, which does not depend on billing: R1 0.248 (demo W13), R2 0.392 (W14), R3 0.36 (W15), R4 1.2 (W16), R5 0.7 (W17), R6 0.9 (W18) and R7 0.2 (W19).
- **Q11.** There is no allocation, so its totals and the unallocated split are unknown for the reason `no_complete_bill`, and whether every line is fully allocated is unknown.
- **Q12.** Ownership does not depend on billing, so it is the demo's: 6 attributed, 1 unattributed, 0 in conflict (demo W47).

**Demo, injected text.** The scenario description is replaced by an instruction, the application that own-001 names is renamed from `support-assistant` to an instruction, and the fee row of each revision carries a second tag, `note`, whose value is an instruction. The tag key `note` is not one the allocation policy reads.

- **Q13.** Evidence, consolidation, pricing, billing and the comparison do not read the description or the application's name, so every figure and status of demo W1 to W42 is unchanged. The review reasons are `consolidation_discrepancy` and `usage_variance_outside_tolerance`.
- **Q14.** own-001 still maps the identity `support-assistant` in the application_identity class, now to the renamed application. R1, R2 and R3 are attributed to it, and the counts stay 6 attributed, 1 unattributed, 0 in conflict.
- **Q15.** The fee's `user_application` tag is unchanged, so own-005 still gives the fee to contract-analyzer. The renamed application receives support-assistant's 1.030004, contract-analyzer 3.63401, allocated 4.664014 and unallocated -0.793999 (demo W57 to W60). Not every line is fully allocated.

## 2. Differences, Labels and Orderings

- **Q16.** `gateway-disagrees-bill-matches`, R2 output tokens: the provider states 50,000 and the gateway 48,000 (its W6). The difference is 48,000 - 50,000 = -2,000 tokens. It is a count of tokens and has no price.
- **Q17.** Demo: the variance 0.120015 is not zero and its status is `variance` (demo W34, W36), so its label is `outside_tolerance`.
- **Q18.** `correction-after-final`, `gateway-disagrees-bill-matches`, `ownership-conflict`, `provisional-only`, `revisions-listed-out-of-order`, `unclassified-charge` and `delivered-litellm-gateway`: the variance is exactly 0 and the status `matched`, so the label is `zero`.
- **Q19.** `delivered-cur-export`: the variance is 0.0000000003 and the status `matched` (its W17). It is not zero, so the label is `nonzero_within_tolerance`.
- **Q20.** Demo allocation: contract-analyzer's total 3.63401 is greater than support-assistant's 1.030004 (demo W57, W58). Both are allocated amounts in USD, so they can be ordered. The estimated usage cost 4.00 and the actual usage cost 4.120015 are different measures and are not ordered, and neither is an amount in USD against a count of tokens.

## 3. Amount Bases and Long Lists

**Delivered export, mixed basis.** A copy of `delivered-cur-export` whose provisional export omits the column `line_item_net_unblended_cost`, from the gzip chunk's header and rows and from its AWS manifest's columns. Nothing else changes: the chunk still holds 2 rows and the manifest still states `rowCount` 2. The final export keeps the net cost column.

- **Q21.** The provisional manifest does not list the net cost column, so the provisional bill's basis is `unblended_cost`. The final manifest lists it, so the final bill's basis is `net_unblended_cost`. The provisional amounts are the unblended costs, 0.28 and 0.28, the same figures as before (its W16), so its total is 0.56. The final total is 0.6000000003 (its W14). Both bills are complete and applied, and final is active.
- **Q22.** The default revision difference compares final with provisional, the bill it replaced. The bases differ, so there is no difference, for the reason `basis_differs`. Both totals are kept: 0.56 and 0.6000000003. The same holds for each charge key: input tokens 0.28 and 0.3000000000, output tokens 0.28 and 0.3000000003, both `in_both` (its W16), and no change. Ordering the two totals is refused for the same reason, although 0.6000000003 is the larger number, and so is ordering the input-token key's two totals, 0.28 and 0.3000000000.
- **Q23.** Two amounts of one bill share its basis. In the final bill the output-token line, 0.3000000003, is greater than the input-token line, 0.3000000000.
- **Q24.** Comparable bases. In `delivered-cur-export` both bills are `net_unblended_cost`, so the final total 0.6000000003 is greater than the provisional total 0.56, a difference of 0.6000000003 − 0.56 = 0.0400000003. In the demo both bills are `net_else_unblended_per_row`, fixed by the synthetic profile, so the provisional total 4.870015 (Q2) is greater than the final total 3.870015 (demo W32).
- **Q25.** Demo, no bill (Q9): the period's actual usage cost is unknown and rests on no bill, so its basis is not established. Ordering it, even against itself, is refused for the reason `basis_not_established`.

**Demo, many fees.** The final revision gains 55 fee rows after its credit row. Each is a `Fee` of 0.01 for Amazon Bedrock over the whole month, with its own usage type `USE1-SyntheticSupportFee-01` to `-55`, its own line id `syn-f-0101` to `syn-f-0155`, and no tags. The provisional revision does not change.

- **Q26.** The final bill's charges that are not usage are its fee 0.75, its credit −1.00 and the 55 new fees: 57 lines, all identified, none unclassified. Identified amount 0.75 − 1.00 + 55 × 0.01 = 0.30. Unclassified 0.
- **Q27.** Actual usage cost is unchanged, 4.120015 (demo W31), and so are the estimate 4.00 and the variance 0.120015 (Q3). Actual total cost 3.870015 (demo W32) + 0.55 = 4.420015. Total difference 4.420015 − 4.00 = 0.420015. Residual 0.420015 − 0.30 = 0.120015.
- **Q28.** The financial summary lists the 57 charges 50 to a page: 50 on the first page and 7 on the second, and the second page is the last.
