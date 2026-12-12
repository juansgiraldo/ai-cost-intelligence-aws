# Report Format

A run produces two reports from one structured result: a versioned JSON document for programs and a Markdown document for people. Both present the run and neither calculates anything financial. Every amount in them is an amount the run already holds: the period reconciliation, the cost bridge, the request estimates, the billing lines and the allocation. The reporting layer derives only counts of records, requests and lines, and labels that classify outcomes the run has already decided. The Markdown report is rendered from the JSON document alone, never from the run result, so the two cannot disagree. Every figure shown in the Markdown is a value the JSON holds.

Rendering is a pure function of the result. It reads neither the clock nor the filesystem, the result holds no absolute path, and rendering the same result always gives the same text.

---

## 1. Rendering Entry Points

| Function | Returns |
| --- | --- |
| `build_report(result)` | The JSON report document as plain Python data: dictionaries, lists, strings, integers, booleans and `None`. It refuses to hold a float or a Decimal. |
| `render_json_report(result)` | The serialized JSON report. |
| `serialize_report(document)` | The serialized form of a document already built. |
| `render_markdown_report(result)` | The Markdown report, rendered from `build_report(result)`. |
| `render_markdown(document)` | The Markdown report rendered from a JSON report document, for example one parsed back from a file. It refuses a document of another format. |
| `decimal_text(value)` | The exact fixed-point text of a Decimal, as the JSON report writes amounts. |
| `display_amount(text)` | The Markdown display of an exact decimal string. |
| `build_run_manifest(result, report_document=..., outputs=..., implementation_version=...)` | The run manifest document (section 5), from the result, its JSON report document and the exact bytes of each published report. |
| `serialize_run_manifest(manifest)` | The serialized run manifest, encoded as the JSON report is. |

Rendering only reads the result. The document holds no reference into it, so changing a document afterwards changes nothing in the result. Writing the reports to files and choosing where they go is left to the caller. The `ai-cost-intelligence` command is one such caller, described in the command-line document.

**Files and code:** `src/ai_cost_intelligence/reporting/` (`json_report.py`, `markdown_report.py`, `run_manifest.py`, `__init__.py`); `RunResult` and `run_scenario` in `application/runner.py`; tests in `tests/integration/test_reports.py`.

---

## 2. Encoding Conventions

**Format and order.** The document's `report_format` is `ai-cost-intelligence-report/v1` for a run of a `scenario-manifest/v1` scenario, and `ai-cost-intelligence-report/v2` for a run of a `scenario-manifest/v2` scenario. Version 2 differs only where section 3.5 says, so a version 1 run publishes exactly the bytes it did before version 2 existed. A change to the meaning of any field changes the version. The serialized form sorts keys, indents by two spaces, keeps non-ASCII characters as UTF-8 and ends with one newline. Lists have a stable order, stated with each list below.

**Exact decimals.** Amounts, rates, tolerances, quantities that can be fractional, percentages and weights are JSON strings in fixed-point decimal form, such as `"-0.793999"`. They are never JSON numbers. Each is written from the Decimal's own sign, digits and exponent, so the ambient Decimal context cannot change it and nothing is rounded. The digits the run holds are kept as they are, trailing zeros included: a CUR amount parsed from `0.7920000000` is written `"0.7920000000"`, and an allocation share built in micro-dollar units is written `"0.554400"`. Readers compare amounts by decimal value, not by spelling. The one change of spelling is a negative zero, which is written without its sign.

**Other types.** Counts, such as records, lines, requests and token quantities, are JSON integers. Flags are JSON booleans. Timestamps are ISO 8601 text with an explicit offset, written with the offset the source gave them.

**Unknown values.** A value that is unknown, or that could not be produced, is `null`, never zero and never an empty string. An empty list means that nothing of that kind exists. A section that cannot exist, such as the period or the allocation without a complete bill, is `null` as a whole, and a separate field says why.

**Files and code:** `decimal_text`, `timestamp_text`, `serialize_report` in `reporting/json_report.py`.

---

## 3. The JSON Document

The top-level keys follow the report's sections.

| Key | Contents |
| --- | --- |
| `report_format` | The format identifier. |
| `scenario` | `scenario_id`, `description`, `synthetic`, `as_of`, `currency` and the billing `scope` (provider, channel, payer and source accounts, billing period start and end). Version 2 adds `manifest_version`. |
| `references` | The four reference `files`; the rate card, model catalog and ownership versions; the pricing and allocation policy identifiers; the `pricing` settings (required metrics, contract version, absolute and relative tolerances); and `policies`, which names every rule identifier the run's results record: period reconciliation, cost bridge, consolidation, pricing arithmetic, pooled weighting and allocation rounding. A rule that did not run, for lack of a complete bill, is `null` or an empty list. |
| `warnings` | Every configuration warning, with code, file, field and message, sorted by file, field and code. |
| `flags` | Booleans for quick checks: `synthetic`, `requires_review`, `usage_complete`, `consolidation_unresolved`, `pricing_complete`, `billing_complete`, `billing_final`, `provisional_billing`, `adjusts_final_revision`, `stale_active_revision`, `compared`, `every_request_attributed`, `allocation_available`, and `every_line_fully_allocated`. That flag is `null` when there is no allocation. It is true only when every line has no unallocated reason and no unallocated amount, so offsetting unallocated charges and credits whose net is zero do not set it. |
| `review` | `requires_review`, `scope` (always `financial_reconciliation`) and the sorted review reason codes. |
| `financial` | The period comparison and the cost bridge (section 3.1). |
| `evidence` | Usage sources, excluded records, relevant rejections, deduplication and consolidation (section 3.2). |
| `requests` | Every consolidated request (section 3.3). |
| `ownership` | Ownership counts and summaries (section 3.4). |
| `billing` | The revision history and the active bill (section 3.5). |
| `allocation` | The division of the active bill, or `null` without a complete bill (section 3.6). |

### 3.1 Financial Summary

`financial.period` is the account-period reconciliation, or `null` when no revision is complete. It holds its `status`, the reconciliation policy, the snapshot it reconciled, `usage_complete`, `is_final`, `estimated_usage_cost` (`null` unless the period was compared), `actual_usage_cost`, `actual_total_cost`, the identities of the usage lines and other lines, and `comparison`. The comparison holds its `status` (`matched` or `variance`), the estimated and actual usage cost, `variance_amount` (actual minus estimate), `variance_percent` (of the estimate, `null` when the estimate is zero), both tolerances and the arithmetic policy.

`financial.comparison_available` says whether a comparison exists. When it does not, `comparison_unavailable_reason` names why: `no_complete_bill`, `incomplete_usage` (usage is incomplete or not fully consolidated) or `incomplete_pricing` (some request is not priced).

`financial.bridge` is the cost bridge, or `null` without a complete bill. It repeats the actual usage cost, total bill and estimate it bridges, and gives the identified and unclassified amounts, the usage difference, the total difference (bill minus estimate) and the `residual_amount`. The residual is the total difference not accounted for by identified charges, which is the usage difference plus any unclassified charges. The differences and the residual are `null` when there is no comparison. `identified_charges` and `unclassified_charges` list the lines behind each amount, by file and row, with their signed amounts. The components balancing to the total bill shows that the arithmetic is consistent. It does not show that the residual has been explained.

### 3.2 Evidence Quality

`evidence.usage_sources` lists each source in identifier order. Each entry gives its profile, whether it was declared complete and is complete, the `incomplete_reasons` (`declared_incomplete`, `relevant_rejections`) and counts of raw records, accepted observations, excluded records and relevant rejections, both in total and per file. `evidence.usage_records` totals those counts across sources. A LiteLLM payload source also carries `gateway`, its trusted declaration: the `namespace`, the `litellm_version`, each routed deployment's `model_id`, `model_group`, `account_id` and `region`, and the `application_identity` source with its `field` (or `null`). No other source carries the member, so every earlier report keeps its shape.

`evidence.excluded_records` and `evidence.relevant_rejections` list every such record, usage sources first and then billing revisions in chain order. Each record names its `origin` (a usage source or billing revision), its `source` (batch, scenario-relative file, locator and raw record hash), its reason code and detail. A rejection also names the offending field, where there is one, and its `completeness_effect`: `usage_source_incomplete` or `billing_revision_incomplete`.

`evidence.deduplication` separates raw records from unique evidence. `observations_parsed` counts the accepted observations entering deduplication, `unique_observations` those kept, `replays` the redelivered copies set aside, and `conflicting_identities` the identities whose copies disagree, with `conflicting_observations` counting those copies. `replay_records` names the kept and replayed record of each replay, and `conflict_records` names every record of each conflict.

`evidence.consolidation` counts consolidated `requests`, the `requests_with_provider_record` (groups holding at least one provider record) and the `requests_with_primary_record` (groups whose provider record was chosen as primary, the only ones an estimate is made for). The two differ when an ambiguous group holds a provider record that could not be made primary. It also gives `status_counts` for every consolidation status, `has_unresolved`, the requests without a primary record (each with its status, reason, `provider_records` and `gateway_records`) and the requests whose provider and gateway records disagree.

### 3.3 Requests

`requests` lists every consolidation group, ordered by the event time of its primary record and then by its observation identities. Groups without a primary record come last. Each request has a `label` (`R1`, `R2`, ...) in that order, which the rest of the document and the Markdown report use to refer to it. Each entry holds its group key, primary observation, provider request id, event time, provider and canonical model, token `quantities` (`null` when unknown), and its `consolidation`: status, reason, policy, compared and differing fields, and, for a discrepancy, each differing field's primary and other value. `observations` lists every observation in the group with its source record. `estimate` holds the request's estimate status, total (`null` unless priced) and one component per metric, with its quantity, status (`priced`, `missing_quantity`, `missing_rate` or `ambiguous_rate`), amount, the rate used and any candidate rates. It is `null` when the group has no primary record, and `estimate_unavailable_reason` then gives why: the consolidation reason (`provider_evidence_not_available` for gateway-only evidence, `multiple_observations_from_same_source` for an ambiguous group, `missing_request_scope` or another reason), `no_primary_record` when none is given, or `estimate_not_in_result` when a primary record has no estimate. `consolidation` also counts the group's `provider_records` and `gateway_records`. `ownership` is the ownership resolution (section 3.4).

### 3.4 Ownership

Each ownership resolution, on a request or on a tagged billing line, records its `status` (`attributed`, `unattributed`, `conflict`), its `reason` when not attributed, the readable `explanation`, `evaluated_at`, the `application_id`, `product_id` and `team_id` where known, the deciding `evidence_class` and `mapping_ids`, the `conflicting_application_ids`, all `evidence` found (class, key, record, field and value) and all `matched_mappings`, whether in force or not, with their validity windows.

The top-level `ownership` section counts attributed, unattributed and conflicting requests, counts the unattributed reasons, and lists the `applications` with the products, teams and number of requests attributed to them. A `null` in a product or team list means that some request's product or team is unknown. It also lists the unattributed and conflicting requests by label. Ownership is separate from financial review: unattributed and conflicting requests are never review reasons, and a run that needs no review has not resolved them.

### 3.5 Billing History

`billing` gives the `state` of the active bill (`final`, `provisional`, `adjusted` or `incomplete`), whether a complete bill exists, the active revision and snapshot, the number of active lines, `is_final`, `provisional`, `adjusts_final_revision`, and `stale` with `stale_because`, the later incomplete revisions the active bill may be out of date against. `active_line_count` is `0` for a complete bill with no in-scope lines, and `null` when there is no complete bill. A complete empty bill is therefore distinguishable from an unknown one.

`billing.revisions` is in chain order. Each revision gives its declaration (position, profile, source version, file, snapshot identity, declared completeness and finality, the revision it supersedes, whether it adjusts a final revision and the status its invoiced lines take), whether it is complete and why not, whether it was `applied` and with what status, whether it is `active`, whether it `makes_active_bill_stale`, the `previous_revision_id` it actually replaced, `replaced_previous_other_than_declared` when that differs from its declared predecessor because an incomplete revision in between was bypassed, the revision that later replaced it, the `bypassed_by_revision_id` (for a revision that was not applied, the first later revision that was, or `null` when none was, as when no revision is complete), record and line counts, a count of its lines by billing status, the `removed_lines` of the bill it replaced, and all of its accepted `lines`. Lines are in file and row order.

**Version 2 revisions.** In a v2 report, `billing` adds `active_cost_basis`, the active delivered revision's cost basis or `null`. Each revision replaces `file` with `files`, a list of `path` and `uri`, and adds:

- `delivery_manifest`, its AWS manifest's path or `null`;
- `line_identity`: `source_row` under the delivered CUR profile, where a line is identified within its own export execution, or `charge_grain` under the synthetic profile;
- `delivery`, for a delivered revision: what its manifest states (execution, export ARN, columns, listed data files, row count), the data records the chunks were counted to hold, and `checks`, each `true`, `false` or `null` when it could not be made: `execution_matches`, `files_match`, `partition_matches`, `row_count_matches` and `columns_match`;
- `cost_basis`: `net_unblended_cost`, `unblended_cost` or `null`;
- `raw_records`, counting the chunks' record outcomes only, and `delivery_rejections`, counting the rejections located at the delivery manifest;
- `replaced_source_rows` in place of `removed_lines`: short references to the previous bill's lines whose identities the revision does not contain. Under `source_row` identity that is every line of the previous bill, so a replaced row says nothing about whether its charge still exists;
- `charge_comparison`, for an applied revision that replaced another, else `null`: the `previous_revision_id`, the `key_fields` and `charges`. Each charge groups the lines of both bills that share one structured key (native type, currency, usage window, usage type, operation, resource, region and unit), with the usage window's moments written in UTC so that one instant spelled with two offsets gives one key, while the lines themselves keep their original offsets. Each charge has `status` `in_both`, `only_in_previous` or `only_in_this`, `same_amounts` for a key in both (whether the two sides hold the same amounts, compared as sorted lists), and both sides' line references. The key is not unique, and a key on one side only is not proof that a charge was cancelled or newly incurred, because rows can be split or grouped differently. No amount is computed.

Each billing line gives its identity, snapshot, source record, native and canonical charge types, billing status, invoice, usage window, usage dimensions, quantity and unit, currency, `net_amount` and every source measure the line carries (unblended, net unblended, gross, discount, credit and tax amounts), its cost-allocation tags as recorded, and the provider's line item id. Unknown fields are `null`. No total is given for a revision that is not active, because the report adds no arithmetic.

### 3.6 Allocation

`allocation` names the policy, monetary unit, currency, the revision and snapshot it divides, and `stale` with `stale_because`, so an allocation of an older bill is never read as the newer one. It gives `total_amount`, `allocated_total` and `unallocated_total` exactly. The unallocated total can be negative when unallocated credits exceed the unallocated positive amounts. It also gives the sorted `unallocated_reasons`, the number of lines carrying each reason, and `by_owner`, each owner's `direct`, `usage_weighted` and `total` amounts.

`allocation.bases` holds one entry per pooled method that some line used: the method, its `weighting_policy_id` (the account-period pooled policy), the weight unit (the currency, or `requests`), whether it is `usable`, its `blocking_reasons`, its `ownerless_reasons`, the `weights` the allocation core received, the owned, unattributed and conflict parts and their total (`null` when blocked), and every request's contribution by label, with its consolidation, ownership and estimate status and its `weight` (`null` when unknown).

`allocation.lines` is in file and row order. Each line gives its identity, snapshot, revision, source record, charge type and amount, the `kind` the rule records (`direct`, `usage_weighted` or `unallocated`), the rule's `policy_method`, whether it came `from_default`, the tag keys, the `outcome`, the pooled basis and weighting policy it used, the `weights`, the `shares`, the `unallocated_amount` and its `unallocated_reasons`, the mappings behind a direct share, the tag ownership resolution for a direct line, the rounding policy and the readable explanation.

The `kind` follows the rule, so a usage-weighted line whose basis was blocked is still usage-weighted. The `outcome` says what actually happened:

| Outcome | Meaning |
| --- | --- |
| `allocated` | The line has no unallocated reason. |
| `ownerless_share_unallocated` | A usable pooled basis divided the line, and the share of its ownerless weight stays unallocated. |
| `blocked` | The pooled basis could not be built, so the whole line stays unallocated. |
| `owner_unresolved` | A direct rule found no single owner, so the whole line stays unallocated. |
| `unallocated_by_policy` | The rule leaves the line unallocated. |

An ownerless reason is listed whenever the unattributed or conflict weight is positive, even when rounding leaves that line's unallocated amount at zero. `ownerless_weight_without_unallocated_amount` marks exactly that case. The reason then records the evidence, ownerless usage in the weights, and not an amount. The report never divides an unallocated amount between its reasons.

Pooled shares are a declared accounting policy, not measured consumption: one set of weights from the whole period's requests across every model divides every line under the method, so a share is not an owner's use of that model or line.

**Files and code:** `build_report`, `AllocationOutcome` and `allocation_outcome` in `reporting/json_report.py`; `PolicyAllocation`, `LineAllocation` and `PooledBasis` in `attribution/allocation_policy.py`; `OwnershipResolution` in `attribution/ownership.py`; `BillingOutcome` and `ReviewReason` in `application/runner.py`.

---

## 4. The Markdown Report

**Layout.** The report opens with banners for anything that changes how its figures must be read. It shows one for synthetic data, one for a stale bill naming the older revision reported and the later revisions not applied, one when there is no complete bill, one for a provisional bill, one for an adjusted bill, and, in a v2 report, one for an active bill whose amounts are unblended costs. A summary table follows, with the financial review status, usage completeness, the bill, the estimate, actual usage charges, the variance, the total bill, the residual, ownership counts and allocation totals. Then come six sections: scope and provenance, financial summary, evidence quality, billing history, ownership and allocation. Supporting audit detail sits in subsections inside them: per-request estimates, excluded and rejected records, replays, discrepancies, removed lines, ownership explanations, pooled basis contributions and line explanations. Requests are referred to by label, and lines that share one explanation, such as every line of a pooled basis, are listed together under it, so no record is repeated. The full records of every revision, every observation and every match stay in the JSON report.

**Version 2.** A v2 report lists each revision's files, adds a delivery-checks table for delivered revisions with each chunk's S3 URI, and replaces the removed-lines subsection with two: the replaced source rows, with a statement that a replaced row is not evidence of a cancelled charge, and the charge comparison by structured key. Lines in its tables are named by file and row, because one revision can have several files.

**Amounts.** Amounts are shown exactly. Trailing zeros after the second decimal place are trimmed, so `0.7920000000` reads `0.792`, `4.000` reads `4.00` and `0` reads `0.00`. No digit that carries value is removed, so nothing is rounded and a nonzero amount, however small, never reads as zero. Negative amounts keep their minus sign. Tables state their currency in the column heading. The display works on the decimal text alone and never consults a Decimal context.

**Missing values.** *Unknown* marks a value the evidence does not state, such as a missing quantity or an unpriced estimate. *Not available* marks a figure that could not be produced, always with the reason, such as a comparison without a complete bill. *None* marks an empty list. Unknown is never shown as zero.

**Statuses.** The financial review status always appears with a statement that it concerns the financial reconciliation only, followed by whether ownership is fully resolved and whether every line is fully allocated. A blocked pooled line reads "Blocked: nothing allocated" beside its usage-weighted rule. An ownerless reason on a line whose unallocated amount rounded to zero is explained as evidence rather than money. A revision that was not applied is said to make the active bill stale when it follows the active one, to be bypassed only when a later revision was actually applied (which it names), and otherwise, when no revision is complete, to leave no complete active bill. A request without an estimate is explained from its consolidation status and reason and its count of provider records and gateway events, so an ambiguous group that holds a provider record is never described as having none.

**Source text.** Text from evidence and reference files, such as descriptions, explanations, details, file names and identifiers, is put on one line, and its Markdown punctuation (backslash, backtick, `*`, `_`, brackets, angle brackets, `|`, `~`, `&` and `#`) is backslash-escaped. It never starts a line, so it cannot open a heading, break a table row, start emphasis or a link, or inject HTML. Identifiers made only of letters, digits and `._:/@+=,-` are shown as code. Others are shown as escaped text.

**Files and code:** `render_markdown`, `render_markdown_report` and `display_amount` in `reporting/markdown_report.py`.

---

## 5. The Run Manifest

The run manifest records what one run consumed and produced, so a reader can tell exactly which evidence and configuration a pair of reports rests on, and whether the files beside it belong together. Its `manifest_format` is `ai-cost-intelligence-run-manifest/v1`, and it is serialized as the JSON report is: sorted keys, two-space indent, UTF-8 and one final newline. It holds no clock reading and no absolute path.

| Key | Contents |
| --- | --- |
| `manifest_format` | The format identifier. |
| `implementation` | The `distribution` name, its installed `version` and the `report_format` of the reports it describes, `v1` or `v2`. |
| `scenario` | `scenario_id`, `synthetic`, `as_of` and `currency`, exactly as the JSON report states them. |
| `references` | The JSON report's `references` section unchanged: the reference files, their versions, the pricing settings and every policy identifier the run applied. |
| `inputs` | Every scenario file the run consumed, sorted by path: its scenario-relative `path`, its `role` (`manifest`, `reference` or `evidence`), its `size` in bytes and the `sha256` digest of its contents. |
| `outputs` | `report.json` and `report.md`, each with its `size` and `sha256`. |

**Which bytes are digested.** Each input digest is of the exact bytes that were parsed, taken when they were read: the manifest and reference files when the scenario was loaded, and each evidence file when its parser received it. No file is read again to compute a digest, so a file that changes on disk after it was used is recorded as it was used. A file read twice during a run must be identical both times, or the run stops with an input error. A rejected or excluded record is still part of its file's digest, because the whole file was consumed.

**Checking a set.** The three files form one complete set when the `outputs` digests match the reports beside the manifest. Because publication moves the manifest in last, a missing or mismatching manifest marks an incomplete set.

**Reading a set back.** `load_published_run(directory)` reads a published run, of either report format, into a validated report document. It refuses a directory that holds the publication lock, a missing or unreadable file, a size or digest that does not match, and a document that is not strict JSON in a supported format. It also refuses a well-hashed report that contradicts itself: a missing member, a wrong type, an unknown code, a reference to nothing, an identifier repeated within its scope, or one fact stated in two ways, in the report or between the report and the manifest. A billing line identity is unique within one revision and may repeat across revisions. A member the reader does not know is left out, and a different `implementation.version` is accepted. Each file is read once, the bytes digested are the bytes parsed, nothing is written, and the scenario and its evidence are not opened.

Matching digests establish that the files are consistent with each other. They do not establish authenticity: anyone who can change a report can also change its digest. The loader compares amounts the report states twice but adds nothing up, so it does not show that a total is the sum of its parts. It checks that each ownership decision follows from the matched mappings the report lists, by the ownership engine's order of evidence. It cannot show that the report lists every mapping in the original ownership references.

---

## 6. Limitations

The report presents only what the run result holds. The CUR line description is not part of the canonical billing line, so the report does not show it. It remains available in the original evidence through each line's lineage reference. No total is given for a revision that is not active, and charges are not totalled by charge type beyond the bridge's own usage, identified and unclassified amounts, because the report adds no arithmetic. Timestamps keep their source offsets rather than being converted to one zone.
