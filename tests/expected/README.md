# Expected Results

This folder holds the independently specified answers that the application is tested against. Each scenario has two files: a worksheet (`<scenario>.md`) that derives every figure by hand from the scenario's input files and the rules in `docs/input-profiles.md`, and a compact JSON file (`<scenario>.json`) that records those figures for the tests. The worksheet is the authority. The JSON file is its transcription.

**Independence.** Expected figures are written before the code they test, and they are never produced by running project code. An expected file must never be regenerated from the program's output. When a test disagrees with an expectation, the disagreement is investigated, and the outcome is recorded either as a code fix or as a corrected worksheet line that explains what was wrong. This rule is what lets these files catch a defect in the runner, parsers or allocation policy instead of simply describing whatever those components do.

**Reading the JSON.** Amounts are decimal strings and are compared by decimal value, so `"4.00"` and `"4.000000"` are equal. They never pass through floating point. Counts and token quantities are JSON integers. `null` means unknown or not applicable, and never zero. Requests and billing lines are keyed by stable names from the worksheet, such as `R3` or `large-output`, rather than by identity hashes, so the expectations do not depend on identity code. Source references use the scenario-relative file path and the lineage locator (`line:N` or `row:N`) defined in the profiles.

**Traceability.** Each worksheet line is numbered (W1, W2, ...) and names the JSON paths it fills. `tests/unit/test_demo_expectations.py` and, for the example scenarios, `tests/unit/test_scenario_expectations.py` check mechanically that every number in the JSON also appears in the worksheet, that the recorded figures are arithmetically consistent with each other and with the reference files, and that every source reference points at the record it claims to. These checks guard the transcription. They do not replace the hand check of the worksheet itself.

**Review reasons.** The cost bridge records only whether review is required. The application derives the reasons (`ReviewReason` and `review_reasons` in `application/runner.py`), and expected files use this vocabulary, listing reasons in sorted order:

| Reason | Condition |
| --- | --- |
| `usage_incomplete` | Usage for the period is not complete, because a source is declared incomplete or has a relevant rejection. |
| `consolidation_unresolved` | Consolidation has a conflict, an unresolved group or an ambiguous group. |
| `pricing_incomplete` | At least one request estimate is not priced. |
| `billing_incomplete` | No complete billing revision exists. |
| `stale_active_revision` | A revision later in the chain than the active one is incomplete. |
| `period_not_compared` | The period status is `unmatched_usage` or `unmatched_billing`. |
| `usage_variance_outside_tolerance` | The usage comparison status is `variance`. |
| `unclassified_charges` | At least one unclassified charge has a non-zero amount. |
| `consolidation_discrepancy` | At least one consolidated request has differing provider and gateway fields. |
| `unblended_cost_basis` | The active bill comes from a delivered CUR export without a net-cost column, so discounts it does not show cannot be ruled out. |

Provisional billing is deliberately not a review reason. It is reported through its own flag, because finality and agreement are separate questions.

Review concerns the financial reconciliation only. Ownership conflicts and unattributed requests are not review reasons. They stay visible in the ownership results with their status and reason, and a run that does not require review must not present them as resolved. The same holds for allocation: an amount left unallocated carries its own reason from the allocation policy profile (`docs/input-profiles.md`, section 10), and those reasons never become review reasons.

**Example scenarios.** The small scenarios in `examples/scenarios/` keep their worksheets and figures in `scenarios/`, one pair per scenario directory. Their JSON files use the format `scenario-expectations/v1`, except a scenario with a `scenario-manifest/v2` manifest, which uses `scenario-expectations/v2`. That is v1 with each revision's `removed_lines` replaced by `replaced_source_rows`, plus its `delivery_rejections`, `line_identity`, `cost_basis`, `delivery` checks and `charge_comparison` (each charge by usage type, with its status, `same_amounts` and both sides' amounts), and `billing.active_cost_basis`. It follows the conventions above and is organized like the JSON report: `review`, `flags`, `evidence`, `requests`, `estimates`, `ownership`, `billing`, `financial` and `allocation`, keyed by worksheet names such as `R2` or `small-output`. A section or value that cannot exist is `null`, exactly as the report must show it. `exit_code`, `summary_contains` and `markdown_contains` state what the command must return, print and explain. `tests/integration/test_scenarios.py` runs each scenario through the installed command and compares the published reports with these files. `docs/testing.md` explains what each scenario demonstrates.

| Scenario | Worksheet | Expected figures |
| --- | --- | --- |
| `demo-bedrock-2026-10` | `demo.md` | `demo.json` |
| Delivered CUR executions, built in code | `cur-delivery.md` | none: the tests state the outcomes, each naming its worksheet line |
| `duplicate-evidence-files` | `scenarios/duplicate-evidence-files.md` | `scenarios/duplicate-evidence-files.json` |
| `gateway-disagrees-bill-matches` | `scenarios/gateway-disagrees-bill-matches.md` | `scenarios/gateway-disagrees-bill-matches.json` |
| `missing-price` | `scenarios/missing-price.md` | `scenarios/missing-price.json` |
| `usage-declared-incomplete` | `scenarios/usage-declared-incomplete.md` | `scenarios/usage-declared-incomplete.json` |
| `malformed-record-in-complete-source` | `scenarios/malformed-record-in-complete-source.md` | `scenarios/malformed-record-in-complete-source.json` |
| `revisions-listed-out-of-order` | `scenarios/revisions-listed-out-of-order.md` | `scenarios/revisions-listed-out-of-order.json` |
| `correction-after-final` | `scenarios/correction-after-final.md` | `scenarios/correction-after-final.json` |
| `unclassified-charge` | `scenarios/unclassified-charge.md` | `scenarios/unclassified-charge.json` |
| `ownership-conflict` | `scenarios/ownership-conflict.md` | `scenarios/ownership-conflict.json` |
| `provisional-only` | `scenarios/provisional-only.md` | `scenarios/provisional-only.json` |
| `delivered-cur-export` | `scenarios/delivered-cur-export.md` | `scenarios/delivered-cur-export.json` |
| `delivered-litellm-gateway` | `scenarios/delivered-litellm-gateway.md` | `scenarios/delivered-litellm-gateway.json` |
| Billing revision differences and unallocated splits | `billing-differences.md` | none: the tests state the outcomes, each naming its worksheet line |
| Analyst evaluation cases and tool tests: four copies of the demo and one of the delivered export, count differences, variance labels, orderings, amount bases and long lists | `analyst-cases.md` | `tests/analyst/cases/*.json`, one file per case, each naming the worksheet lines its figures come from, and `tests/analyst/test_bases_and_pages.py` |
| LiteLLM payloads, captured and built in code | `litellm-delivery.md` | none: the tests state the outcomes, each naming its worksheet line |
