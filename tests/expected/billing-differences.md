# Worksheet: Billing Revision Differences and Unallocated Splits

This worksheet derives by hand the expected results of two calculations: the difference between two complete bills (`reconciliation/revision_difference.py`) and the split of unallocated amounts by sign (`reconciliation/unallocated_split.py`). It was written before either was coded, and no figure was produced by running project code. Amounts are USD and exact unless a line says otherwise.

**Rules the figures rest on.**

- A difference is always the later bill minus the earlier bill.
- A charge group is every line of one bill with the same charge type, or with the same charge key: native type, currency, usage window, usage type, operation, resource, region and unit, with moments compared as instants.
- In a complete bill, a group with no line is known to be absent: it is not present, and its total is exactly 0. In a bill that is missing or incomplete, every total is unknown and nothing is compared.
- A key found in one bill only says that the other bill has no line of that grain. It does not say that a charge was cancelled or newly incurred, because a bill can split, group or re-date its rows. Line identities are never matched between bills.
- A difference exists only between bills in the same currency and on the same established amount basis. Otherwise each complete bill keeps its own total and there is no difference.
- The unallocated split sums positive and negative line amounts apart. It never divides an amount between reasons.

## Contents

1. [Worked Bills](#1-worked-bills)
2. [Amount Basis](#2-amount-basis)
3. [Presence, Unknown Bills and Signs](#3-presence-unknown-bills-and-signs)
4. [Precision](#4-precision)
5. [Unallocated Splits](#5-unallocated-splits)

## 1. Worked Bills

Amounts are read from each scenario's CUR files.

**The demo, provisional to final.** The provisional bill has usage 0.792, 0.868, 1.62 and 0.840015 and a fee of 0.75. The final bill has the same five amounts and a credit of -1.00. The provisional usage windows end on 2026-10-31 and the final ones on 2026-11-01. The fee's window is the same in both.

- **W1.** Earlier total: 0.792 + 0.868 = 1.66; + 1.62 = 3.28; + 0.840015 = 4.120015; + 0.75 = 4.870015.
- **W2.** Later total: 4.870015 - 1.00 = 3.870015. Difference: 3.870015 - 4.870015 = -1.00.
- **W3.** By charge type. Usage: 4.120015 in both, change 0. Fee: 0.75 in both, change 0. Credit: not present earlier with total 0, present later with total -1.00, change -1.00 - 0 = -1.00. Sum of changes: 0 + 0 - 1.00 = -1.00, as W2.
- **W4.** By charge key there are 10 groups. The fee is in both, change 0. The four earlier usage keys are in the earlier bill only, with changes -0.792, -0.868, -1.62 and -0.840015. The four later usage keys are in the later bill only, with changes 0.792, 0.868, 1.62 and 0.840015. The credit is in the later bill only, change -1.00. Sum: -4.120015 + 4.120015 + 0 - 1.00 = -1.00, as W2. W3 shows usage did not change, so these eight keys are re-dated rows, not cancelled and new charges.

**`correction-after-final`, final to correction.** 0.30 and 0.32 against 0.30 and 0.30, all usage with equal windows.

- **W5.** Totals 0.62 and 0.60, difference -0.02. By type: usage 0.62 to 0.60, change -0.02. By key: input 0.30 to 0.30, change 0; output 0.32 to 0.30, change -0.02; both in both bills.

**`delivered-cur-export`, provisional to final.** 0.28 and 0.28 against 0.3000000000 and 0.3000000003. Both bills state a net unblended basis. Every later row is a different source row from every earlier row, and both charges are in both bills.

- **W6.** Totals 0.28 + 0.28 = 0.56 and 0.3000000000 + 0.3000000003 = 0.6000000003. Difference 0.0400000003. By key: input 0.28 to 0.30, change 0.02; output 0.28 to 0.3000000003, change 0.0200000003. Sum: 0.02 + 0.0200000003 = 0.0400000003.

**`revisions-listed-out-of-order`.** First provisional 0.10 and 0.10, second provisional 0.30 and 0.30, final 0.30 and 0.30.

- **W7.** First provisional to final: 0.20 to 0.60, difference 0.40, each key 0.10 to 0.30, change 0.20. Second provisional to final: 0.60 to 0.60, difference 0.

## 2. Amount Basis

- **W8.** Under `aws-cur2-bedrock/2026-11`, the basis is the one the revision states: `net_unblended_cost` or `unblended_cost`. A revision that states none has no established basis.
- **W9.** Under `synthetic-cur2-bedrock/v1`, the profile itself fixes the basis: a line's amount is its net cost when the row states one, and otherwise its unblended cost. That rule is the same for every revision under the profile, so it is a basis of its own. It is not either delivered basis. A stated basis under this profile contradicts it and is refused.
- **W10.** Any other profile has no established basis.
- **W11.** Net 0.90 against unblended 1.00: totals 0.90 and 1.00, no difference, reason `basis_differs`.
- **W12.** Two bills with no established basis, each 1.00: totals 1.00 and 1.00, no difference, reason `basis_not_established`. Two absent bases are not an equal basis. One established and one not gives the same reason.
- **W13.** Currencies USD 1.00 and EUR 1.00: totals 1.00 and 1.00, each in its own currency, no difference, reason `currency_differs`. A single bill holding lines in two currencies has no total and is refused.

## 3. Presence, Unknown Bills and Signs

- **W14.** A complete empty bill against usage 0.30 and 0.20: earlier total known 0, later total 0.50, difference 0.50. The usage type is not present earlier with total 0, and present later with 0.50.
- **W15.** Two complete empty bills: totals 0 and 0, difference 0, no groups.
- **W16.** A missing earlier bill: its total is unknown, the later complete bill keeps its total 0.50, there is no difference and no group, reason `earlier_bill_missing`. An incomplete bill holding lines worth 0.30 gives the same, with `earlier_bill_incomplete`; 0.30 is not its total. The later side has the matching reasons.
- **W17.** A present group can total zero: lines 0.40 and -0.40 of one type give present, total 0, and so does a single line of 0.00. That differs from an absent group only in presence.
- **W18.** Signed credits. Earlier usage 1.25 and credit -1.25, total 0. Later usage 1.25 and credit -0.25, total 1.00. Difference 1.00. Usage change 0, credit change -0.25 - (-1.25) = 1.00.
- **W19.** A removed credit. Earlier usage 1.00 and credit -0.40, total 0.60. Later usage 1.00. Difference 0.40. The credit is present earlier with -0.40, absent later with 0, change 0 - (-0.40) = 0.40.
- **W20.** One key with several rows. Earlier 0.10 and 0.20, later 0.30, same key: both 0.30, change 0, one group, two line ids and one.
- **W21.** Offset spelling. One row's usage starts at 2026-10-01T00:00:00Z and the other's at 2026-10-01T02:00:00+02:00, the same instant, so they are one key.

## 4. Precision

- **W22.** 0.3000000000 to 0.3000000003: difference 0.0000000003, which is not zero.
- **W23.** 123456789012345678901234567890.0000000001 to 123456789012345678901234567890.0000000003: difference 0.0000000002. Both amounts have 40 digits.
- **W24.** A bill of 1 followed by 60 zeros plus a line of 0.0000000001, 71 digits in all, against the same bill without the small line: difference -0.0000000001.
- **W25.** 0.0000000001 and -0.0000000001 in one bill total exactly 0.

## 5. Unallocated Splits

- **W26.** The demo. Unallocated line amounts are 0.0396, 0.0434, 0.081, 0.042001, 0 for the fee and -1.00 for the credit. Positive: 0.0396 + 0.0434 = 0.083; + 0.081 = 0.164; + 0.042001 = 0.206001. Negative: -1.00. Total: 0.206001 - 1.00 = -0.793999. Four positive lines, one negative, one zero.
- **W27.** `unclassified-charge`. The tax leaves 0.06 and the unknown charge 0.05, and two usage lines 0. Positive 0.11, negative 0, total 0.11.
- **W28.** Offsetting: 0.40 and -0.40. Positive 0.40, negative -0.40, total 0. The zero total hides 0.40 on each side, which the split shows.
- **W29.** A complete empty bill: no lines, positive 0, negative 0, total 0.
- **W30.** Only credits: -0.25 and -0.50. Positive 0, negative -0.75, total -0.75.
- **W31.** Tiny: 0.0000000001 and -1.00. Positive 0.0000000001, negative -1.00, total -0.9999999999.
- **W32.** Large and tiny: 1 followed by 60 zeros, and 0.0000000001. The positive sum has 71 digits and is exact.
- **W33.** Lines 0.40 and -0.15 total 0.25. A stated total of 0.26 contradicts them and is refused, as is a line in a second currency or a repeated line id.
