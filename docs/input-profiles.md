# Input Profiles

This document defines the files a scenario is made of and what every field means financially: the scenario manifest, the three evidence sources (Bedrock invocation logs, in a synthetic and a delivered form, LiteLLM gateway events and the Cost and Usage Report, as a synthetic subset and as a delivered CUR 2.0 export) and the four reference files (rate card, model catalog, ownership references and allocation policy). The configuration loader and the source parsers implement these profiles, and the hand-calculated expected results in `tests/expected/` are derived from them, so a change to a profile is a change to the expected answers.

**Most profiles here are synthetic.** The synthetic evidence profiles are modeled on public documentation of the real formats, but have not been compared against real exports. Field names that mirror a real format are a deliberate resemblance, not a claim of compatibility. Until a profile has been verified against real or officially documented records, it carries `synthetic` in its identifier, and so does each version bump it receives. There are three exceptions. The delivered Bedrock log profile, `bedrock-model-invocation-log/1.0` (section 4.2), has been checked against AWS's published log records and an AWS sample of a delivered log file. The delivered CUR profile, `aws-cur2-bedrock/2026-11` (section 6.2), follows AWS's documentation of CUR 2.0 data exports and their delivery manifest, but no real CSV export has been seen, so its CSV conventions are stated assumptions. The LiteLLM payload profile, `litellm-standard-logging-payload/1.111.1` (section 5.2), was checked against payloads that LiteLLM 1.111.1 itself wrote, run locally against a stand-in for Bedrock. None has been checked against an export or a gateway log from a real account; `docs/source-compatibility.md` records how far the evidence goes. The bundled demonstration data uses fictional account numbers, synthetic model identifiers and synthetic prices, none of which are AWS prices.

---

## 1. Conventions Shared by All Profiles

**Encoding and money.** Files are UTF-8. JSON files must never contain a floating-point number: amounts, rates, quantities that can be fractional, and tolerances are written as decimal strings such as `"0.80"`, and loaders parse them straight into Decimal, rejecting any JSON value that would pass through binary floating point. Whole counts such as token counts are JSON integers. In CSV files every cell is text, and amounts are parsed from that text directly into Decimal, so `0.8400150000` keeps every digit. Trailing zeros carry no meaning: `0.792` and `0.7920000000` are the same amount, and expected results compare amounts by decimal value, not by spelling. Signs are preserved exactly as the source states them, so credits and refunds stay negative.

**Time.** Timestamps are ISO 8601 with an explicit offset or `Z`. A timestamp without timezone information is invalid, never assumed to be UTC. Validity windows such as `effective_from` and `effective_to` are half-open: the start is included and the end is excluded. The same holds for the billing period, so a record at exactly `2026-11-01T00:00:00Z` lies outside October.

**Nulls, absent fields and empty cells.** An absent JSON field, a JSON `null` and an empty CSV cell all mean *unknown*. Unknown is never converted to zero. A missing token count stays unknown, and the pricing core reports a missing quantity rather than pricing it at nothing. An empty `line_item_net_unblended_cost` means that measure is absent, not that the net cost is zero. The one exception, stated where it applies, is a field whose absence the profile defines as a value.

**Lineage and determinism.** A run is a pure function of its scenario directory, so nothing may depend on the clock or on where the directory lives. Every record's lineage is derived from the manifest as follows:

| Lineage field | Value |
| --- | --- |
| `raw_batch_id` | the usage source's `source_id`, or the billing revision's `revision_id` |
| `raw_object_uri` | the file path relative to the scenario directory, exactly as the manifest writes it |
| `raw_record_locator` | `line:N` for JSON Lines, counting from 1; `row:N` for CSV, counting data rows from 1 after the header. For a compressed file, `line:N` counts the lines of the decompressed content. `file` locates a rejection of a whole file none of whose records could be read |
| `raw_record_hash` | lowercase hex SHA-256 of the record's exact bytes, without the line terminator. For a compressed file, these are the decompressed bytes of the line; for a whole-file rejection, the file's bytes as stored |
| `source_schema_version` | the profile identifier, for example `synthetic-cur2-bedrock/v1` |
| `ingested_at` | the manifest's `as_of` |

Every canonical record's `normalized_at` is also the manifest's `as_of`. Because a replayed record keeps its identity but has a different file or line, it gets the same usage observation identity and different lineage, which is exactly what the deduplication core needs to classify it as a replay.

**Strict reading of JSON files.** The manifest and reference files are read strictly, and the first problem stops the run with an error naming the file and the field, for example `reference/rate-card.json: rates[0].unit_price: ...`. Each object must contain exactly the fields its profile lists. A field the profile does not define is an error rather than being ignored, because it is usually a misspelling of a field whose default would then apply silently. A key repeated within one object is an error. A decimal string is an optional minus sign, digits and an optional fractional part. Exponents, plus signs and surrounding spaces are rejected, and so is a JSON number, including an integer, where a decimal string is required. A timestamp has the form `YYYY-MM-DDTHH:MM`, optionally followed by seconds and a fraction, and then `Z` or an offset such as `+02:00`. Identifiers are non-empty and have no surrounding whitespace. Scenario-relative paths use forward slashes, contain no empty, `.` or `..` segment, and must name an existing, readable file. A symbolic link is followed only when its target, and every link along the way, stays inside the scenario directory, so the directory alone always reproduces the run. A file that cannot be read is an input error naming that file, for evidence files as well as reference files. Some configurations are valid but risky. These are overlapping rates and an allocation default other than `unallocated`. The run accepts them and returns a warning for each one, so the report can show it.

---

## 2. Scenario Manifest (`scenario-manifest/v1` and `/v2`)

The manifest is the file named `scenario.json` at the root of a scenario directory. It declares everything the evidence cannot establish for itself: which files belong to the run, which billing revision replaces which, and whether each source is complete and each revision final. Each scenario covers exactly one billing scope (one provider channel, payer account, source account and billing period) and one currency.

| Field | Meaning |
| --- | --- |
| `manifest_version` | `scenario-manifest/v1` or `scenario-manifest/v2`; see the version 2 paragraph below. |
| `scenario_id` | A stable name for the scenario, used in reports. |
| `description` | Free text for readers. It has no effect on processing. |
| `synthetic` | `true` when the evidence is synthetic. Reports repeat it. |
| `as_of` | The single timestamp that becomes every record's ingestion and normalization time. |
| `scope` | `provider`, `channel`, `payer_account_id`, `source_account_id`, `billing_period_start`, `billing_period_end`. Only `aws` and `bedrock` are accepted. |
| `currency` | Three uppercase letters. Every in-scope billing line and every rate used must carry it. |
| `pricing` | `pricing_policy_id`; `required_metrics`, a non-empty list of distinct pricing metrics; `contract_version`, a string or `null`; `absolute_tolerance` and `relative_tolerance`, non-negative decimal strings, the relative one a fraction where `0.01` means 1 percent. |
| `reference` | Scenario-relative paths to `rate_card`, `model_catalog`, `ownership` and `allocation_policy`. |
| `usage_sources` | A list of usage sources, each with `source_id`, `profile`, a non-empty list of `files` and `declared_complete`. |
| `billing_revisions` | A list of billing revisions, each with `revision_id`, `profile`, `source_version`, `file`, `declared_complete`, `declared_final` and `supersedes`. |

Every field in the table is required. `contract_version` and `supersedes` may be `null`, but they may not be omitted, so the first revision of a chain states explicitly that it supersedes nothing. Both lists must be non-empty. Account identifiers are twelve digits. A usage source's `profile` must be one of the four usage profiles below, and a revision's `profile` must be one of the two CUR profiles of section 6. Every revision of a scenario must use the same CUR profile, because the two identify billing lines differently. Every `source_id` and `revision_id` must be distinct, across both lists, because each becomes the lineage batch identifier of its records. Every `source_version` must be distinct, because it determines the billing snapshot identity, and two revisions with one identity could not replace each other. An evidence file may be declared only once, because a file read twice would make each of its records look like a replay. The four reference paths must also be distinct.

**Version 2.** `scenario-manifest/v2` changes the billing revision entry, and lets a usage source of the LiteLLM payload profile carry its `gateway` declaration (section 5.2), which that profile requires and every other profile refuses. Instead of `file`, a revision has `files`, a non-empty list of objects each with a scenario-relative `path` and the `uri` under which AWS delivered the file, and `delivery_manifest`, the scenario-relative path of the execution's AWS `Manifest.json`, or `null`. The revision's profile decides what they must hold:

- Under the synthetic profile, `files` holds exactly one entry, whose `uri` is `null`, and `delivery_manifest` is `null`. Such a revision means exactly what the same revision means in version 1.
- Under the delivered profile, each `uri` is the full `s3://bucket/key` URI of a chunk, and `delivery_manifest` is required. No two entries of a revision share a path or a URI, and no URI may be declared twice in the scenario.

Each path, including each delivery manifest, counts as a declared evidence file, so it may be declared only once and must exist. A violation is a manifest error. A version 1 manifest gives each revision a single `file`, as in the table above, and the delivered profile requires version 2. A version 2 run publishes report format `ai-cost-intelligence-report/v2` (`docs/report-format.md`); a version 1 run keeps `ai-cost-intelligence-report/v1`, unchanged.

**Revision chain.** The `supersedes` fields form the revision history. Exactly one revision supersedes nothing, every other revision supersedes exactly one earlier revision, and no revision is superseded twice. The result must be a single linear chain. A fork, a cycle, or a reference to an unknown `revision_id` is a manifest error. Order is taken only from the chain: the order in which revisions are listed in the file carries no meaning, so a manifest that lists the final bill before the provisional one describes the same history.

**Completeness.** A usage source is complete only when it is declared complete *and* none of its records was rejected as relevant (section 3). Usage for the scenario is complete only when every usage source is complete. A billing revision is complete under the same two conditions. Only a complete revision can become the active bill, because the existing snapshot core accepts nothing else. Revisions are applied in chain order, each passing the previously applied revision as the head it expects. An incomplete revision is never applied, but it stays in the reported history with the reason it was not applied. If any revision later in the chain than the active one is incomplete, the active bill is stale: the run must name the older revision it is using, mark it stale and require review. An incomplete revision between two complete ones does not make the bill stale: the later complete revision replaces the bill that is actually active, which is not the one it declares it supersedes, and the history records both the declared and the actual predecessor. If no revision is complete, the run reports billing as incomplete and produces no comparison and no allocation, instead of failing. The usage evidence is still consolidated, each request is still priced and its owner resolved, but no estimate total, comparison or cost bridge is produced, because each would need a bill.

**Finality and corrections.** Finality describes a revision, not the end of the chain. `declared_final: true` states that the provider has invoiced that revision, and the loader rejects the manifest if a revision declared final contains any provisional line, as defined by the CUR profile below. **A final revision may be superseded.** A provider can correct an invoiced bill, and the snapshot core already replaces a complete revision with a later complete one regardless of finality. A correction that supersedes a final revision, directly or through intermediate revisions, is applied normally. Its invoiced lines take the billing status `adjusted` instead of `final`, and the report records that the active billing adjusts a previously final revision. A run is final when its active revision is declared final. A run whose active revision is provisional must carry an explicit provisional-billing flag. That flag is deliberately not a review reason, because finality and agreement are separate questions.

**Where the checks run.** The checks that need only the manifest and reference files run when the scenario is loaded. These cover the revision chain, the declarations and every rule in sections 7 to 10 that concerns a file's own contents. Two checks need the billing lines themselves:

- a line's status must agree with its invoice evidence. A line without an invoice id must be provisional, and a line with one must not be;
- a revision declared final must contain no provisional line, and an invoiced line must carry its revision's invoiced status;
- every amount must be a multiple of the monetary unit.

They therefore run on each revision's accepted lines once they are parsed, and the first offending line is reported by file and row.

**Files and code:** `src/ai_cost_intelligence/demo_data/scenario.json`; `load_scenario` and `ScenarioManifest` in `application/inputs.py`; `BillingRevisionDeclaration` (`chain_position`, `snapshot_id`, `adjusts_final_revision`, `invoiced_line_status`) and `check_billing_revision_lines` in `scenario/declarations.py`, also importable from `application/inputs.py`; `run_scenario`, `RunResult`, `BillingOutcome` (`active_revision_id`, `stale_because`, `state`), `BillingRevisionOutcome` (`previous_revision_id`, `removed_lines`, `incomplete_reasons`) and `ReviewReason` in `application/runner.py`; `BillingScope`, `billing_snapshot_id`, `apply_billing_snapshot` (`expected_current_snapshot_id`) and `BillingStatus.ADJUSTED`.

---

## 3. Rejected Records and Completeness

A parser either accepts a record or rejects it, and it never drops one silently. Every rejected record is reported with its file, locator, reason and the class below. The class decides whether the rejection affects completeness.

**Irrelevant (excluded).** The record's own *valid* fields prove that it lies outside the scenario: another provider, another service, another account, or a time outside the billing period. Excluded records are listed in the report and have no effect on completeness, because they could never have contributed to this scope's figures.

**Relevant.** The record lies inside the scope but cannot be accepted, for example because a token count is negative, an amount is not a number, or the currency differs from the scenario currency. A record is also relevant when the fields needed to decide its scope are themselves missing or unreadable, such as a line that is not valid JSON, a timestamp that cannot be parsed or an absent account. Such a record might belong to the scope, so it is treated as if it does. The test is deliberately one-sided: a record is excluded only on positive evidence that it is out of scope.

A relevant rejection always costs completeness. If it is in a usage source, that source becomes incomplete whatever the manifest declared. If it is in a billing revision, that revision becomes incomplete and therefore cannot replace the active bill. Listing a relevant rejection in the report is required, but it is not sufficient. The rest of the evidence must never be presented as a complete financial picture. The report names each relevant rejection and the completeness it cost.

Unknown values are not rejections. A record with an absent token count or an unrecognized model is accepted with that value unknown, and the consequence appears downstream as a missing quantity or missing rate in pricing.

**How a parser decides.** A record must first be readable as its profile's record type: a line that is not valid UTF-8 or not a JSON object, a CSV row that cannot be read or has the wrong number of columns, a Bedrock line with the wrong `schemaType`, or a line whose format marker names a version the profile does not support, is a relevant rejection, because none of its fields can be trusted to decide anything. Once a record is readable, exclusion is judged before anything else, using only the scope fields that parse cleanly. A valid field proving the record out of scope excludes it even if other fields are broken, because a record that could never contribute to the scope's figures cannot cost completeness. A scope field that is missing or invalid never excludes, so if nothing valid proves the record out of scope, that missing or invalid field makes it a relevant rejection. Every remaining check then applies. Evidence records may carry fields or columns the profile does not list; they are ignored, unlike in the manifest and reference files. A format marker is never ignored, because a record in another version could reuse familiar field names with different meanings and still be accepted as complete evidence. A JSON string field that is present must be non-empty with no surrounding whitespace, as must a non-empty CSV cell. A line or row that is entirely blank carries no evidence and is skipped. JSON Lines locators still count it, because they number physical lines, while CSV locators number data rows only.

A compressed file is first decompressed whole. If that fails, because the file is not compressed as its profile requires, is truncated or is corrupt, the file becomes a single relevant rejection (`unreadable_file`), located at `file` and hashed over the stored bytes, and none of its records is accepted, not even those that happen to decompress before the damage. Each exclusion names its reason as `other_provider`, `other_service`, `other_account`, `outside_billing_period` or `stopped_before_dispatch`. Each relevant rejection names its reason, the offending field where one is to blame, and a readable explanation. The raw record hash is kept for both, so the record can be found and checked against its file.

**Files and code:** `parsers/records.py` in `normalization/`: `ExclusionReason`, `RejectionReason`, `ExcludedRecord`, `RejectedRecord`, `UsageParseResult`, `BillingParseResult` and `usage_source_complete`, which requires a result for every declared file of the source.

---

## 4. Bedrock Invocation Logs

Two profiles read Bedrock model invocation logs with the same field rules. The synthetic profile reads plain JSON Lines, as the demonstration and example scenarios use. The delivered profile reads the compressed files Bedrock writes to Amazon S3.

### 4.1 Synthetic Log (`synthetic-bedrock-invocation-log/v1`)

**Shape.** JSON Lines, one invocation per line, modeled on Amazon Bedrock model invocation logging with `schemaType` `ModelInvocationLog` and `schemaVersion` `1.0`. Request and response bodies are omitted, because cost reconciliation does not use them. Each line becomes one request-grain usage observation from the `cloud_invocation_log` source. This is the provider-side record and is primary in consolidation.

| Field | Canonical field | Notes |
| --- | --- | --- |
| `schemaType`, `schemaVersion` | none | Record type and format marker. Both required, as `ModelInvocationLog` and the string `1.0`, and checked before exclusion. Another version is a relevant rejection (`unsupported_format_version`). |
| `timestamp` | `window_start`, `window_end` | Both set to the timestamp; request grain. |
| `accountId` | `source_account_id` | Twelve digits. |
| `region` | `source_region` | |
| `requestId` | `provider_request_id`, `source_record_id` | |
| `operation` | `operation` | For example `Converse` or `InvokeModel`. |
| `modelId` | `provider_model_id` | `canonical_model_id` and `model_channel_id` come from the model catalog; both stay null for an unlisted model. |
| `identity.arn` | `caller_identity_arn` | Kept exactly as written; ownership normalizes it (section 9). |
| `input.inputTokenCount` | `input_tokens` | Non-negative integer, or absent for unknown. |
| `output.outputTokenCount` | `output_tokens` | Same rule. |
| `input.cacheReadInputTokenCount` | `cache_read_tokens` | Optional; absent means unknown. |
| `input.cacheWriteInputTokenCount` | `cache_write_tokens` | Optional; absent means unknown. |
| `requestMetadata` | `request_metadata_json` | Optional string map, stored as compact JSON with sorted keys. |

The observation's `provider` is `aws`, its `channel` is `bedrock` and its `request_count` is 1. Its `error_count` is unknown, because the log does not state one. Its identity is `bedrock_usage_id(account_id, region, request_id)`, so a redelivered copy of the same invocation has the same identity.

**Relevance.** A line is excluded when its valid `accountId` differs from the scope's source account, or when its valid `timestamp` falls outside the billing period. Late-delivered records from the previous month are the common case. A line is a relevant rejection when it is not valid JSON, when `schemaType` is not `ModelInvocationLog`, when `schemaVersion` is missing or is anything other than the string `1.0` (Bedrock always writes it, so its absence is not tolerated), when `timestamp`, `accountId`, `region` or `requestId` is missing or invalid, or when a token count is present but is not a non-negative integer. A JSON `null` token count is unknown, like an absent one. `identity`, `input` and `output` must be objects when present, and `requestMetadata` must map strings to strings.

**Files and code:** demo files `sources/bedrock/invocations-2026-10-a.jsonl` and `-b.jsonl`; `parse_bedrock_invocation_log` in `normalization/parsers/bedrock.py`; `bedrock_usage_id`, `UsageObservation`, `ObservationSource.CLOUD_INVOCATION_LOG`.

### 4.2 Delivered Log File (`bedrock-model-invocation-log/1.0`)

**Packaging.** Each declared file is one log file exactly as Bedrock delivers it to Amazon S3: gzip-compressed, newline-delimited JSON, one invocation record per line. Precisely:

- The file must begin with the gzip signature and consist of one or more complete gzip members (RFC 1952). Their decompressed contents are concatenated, and zero bytes after the last member are ignored.
- The decompressed content is UTF-8 JSON Lines under the conventions of section 1. Lines end at a newline, a carriage return before it is part of the terminator, blank lines are skipped but counted, and the last line needs no terminator.
- An uncompressed file, an empty file, a truncated file, a member that fails its CRC or length check, corrupt compressed data, or anything other than zero bytes after the last member makes the whole file one relevant rejection (`unreadable_file`), and no record of it is accepted.
- A batch written as one JSON array, or as records not separated by newlines, is not supported. Its lines would be relevant rejections.

The folder layout of the S3 delivery is not interpreted: a file is read only because the manifest declares it.

**Lineage.** `raw_object_uri` is the compressed file as the manifest declares it, and the run manifest's digest is of the compressed bytes as stored, so a run names exactly the delivered object it read. `raw_record_locator` is `line:N`, counting the lines of the decompressed content from 1, and `raw_record_hash` is the SHA-256 of that decompressed line without its terminator. A record can therefore be checked by decompressing the file and hashing line N. The same record keeps its hash if the file is recompressed or decompressed, and has the same hash as under the synthetic profile. A whole-file rejection is located at `file` and hashed over the compressed bytes. `source_schema_version` is `bedrock-model-invocation-log/1.0`.

**Records.** Every field rule of section 4.1 applies unchanged: the same record type and `schemaVersion` `1.0` check before exclusion, the same canonical fields, the same relevance rules and the same identity, `bedrock_usage_id(account_id, region, request_id)`. Packaging therefore never changes an observation's identity: a record read from a compressed file has the same identity as the same record read uncompressed. In addition:

- **Failed invocations.** A record whose `errorCode` is present and not null is a relevant rejection (`unsupported_failure_record`), after exclusion has been judged. No failed-call record has been verified, so how its token counts should be read is unknown. A `null` `errorCode` is not a failure.
- **Fields left unread.** `inferenceRegion` is ignored. It names where a cross-region request ran, and is never read as `routing_type`. The request and response bodies, and any references to bodies stored separately, are ignored too.
- **Cached invocations.** A record whose `input.cacheReadInputTokenCount` or `input.cacheWriteInputTokenCount` is a positive integer is a relevant rejection (`unsupported_cached_invocation`), after exclusion has been judged. This is a deliberate limitation of this profile version. AWS documents that the Converse API's `inputTokens` excludes cached tokens, but not whether an invocation log's `inputTokenCount` does (`docs/source-compatibility.md`, section 1). Pricing assumes that input and cache tokens are separate quantities, so if the logged input count does include the cached tokens, accepting the record would charge them twice while the estimate looked complete. Refusing the record instead makes its source incomplete, so the period is not compared with the bill until the meaning is verified. The synthetic profile still accepts cache counts.
- **Measurements.** An absent or `null` token count is unknown, and an explicit `0` is zero. A cache count of `0`, absent or `null` is not a cached invocation: the record is accepted, with that count zero or unknown respectively. An invalid cache count is an `invalid_quantity` rejection, as for any token count.
- **Models.** `modelId` resolves through the model catalog by exact match, whatever its form: a model id, a system inference profile id such as `us.anthropic...`, or a full foundation-model, inference-profile or application-inference-profile ARN. An ARN is never taken apart to find a listed id inside it, so each form a scenario's logs use must be listed under `provider_model_ids` (section 8). An unlisted form is accepted with the canonical model unknown.

**Files and code:** `parse_bedrock_model_invocation_log` in `normalization/parsers/bedrock.py`; `gzip_content` and `unreadable_usage_file` in `normalization/parsers/records.py`; the committed AWS sample `tests/fixtures/source-samples/bedrock/aws-samples-log-lake-20250618T191959438Z.json.gz`.

---

## 5. LiteLLM Gateway Evidence

### 5.1 Synthetic Gateway Event (`synthetic-litellm-gateway-event/v1`)

**Shape.** JSON Lines, one completed gateway call per line. It is a simplified, flattened stand-in for LiteLLM's standard logging payload. The real payload differs: it nests these values differently and carries floating-point fields such as `response_cost`, which this profile omits. The real mapping is decided when the profile is verified. Each line becomes one request-grain observation from the `gateway` source, which in consolidation corroborates the provider record without replacing it.

| Field | Canonical field | Notes |
| --- | --- | --- |
| `schema` | none | Format marker. Optional, because the gateway's logging callback is configured by the operator and may not write one, but when present it must be exactly `synthetic-litellm-gateway-event/v1`. An event announcing any other format is a relevant rejection (`unsupported_format_version`), checked before exclusion. |
| `deployment_id`, `event_id` | `usage_observation_id` | `litellm_usage_id(deployment_id, event_id)`. `event_id` is also the `source_record_id`. |
| `start_time` | `window_start`, `window_end` | Request grain. `end_time` is informational. |
| `status` | `error_count` | `success` gives 0, `failure` gives 1, and absent leaves it unknown. Each event is one request. |
| `failure_stage` | none | For failures only: `before_dispatch`, `provider` or `unknown`. Absent means `unknown`. See below. |
| `custom_llm_provider` | `provider`, `channel` | `bedrock` maps to `aws` and `bedrock`. |
| `model` | `provider_model_id` | Canonical identifiers come from the catalog's `gateway_model_names`. |
| `provider_account_id`, `provider_region`, `provider_request_id` | `source_account_id`, `source_region`, `provider_request_id` | Required to pair the event with the provider log. |
| `usage.prompt_tokens`, `usage.completion_tokens` | `input_tokens`, `output_tokens` | `null` means unknown. |
| `usage.cache_read_input_tokens`, `usage.cache_creation_input_tokens` | `cache_read_tokens`, `cache_write_tokens` | `null` means unknown. |
| `metadata.application_id` | `application_id_raw` | Only when `metadata.application_id_source` is `virtual_key`, see below. |
| `metadata.agent_run_id`, `trace_id`, `span_id`, `environment` | `agent_run_id`, `trace_id`, `span_id`, `environment_raw` | |

**Strength of the application identity.** An application identity counts as authenticated only when the gateway derived it from the virtual key that authenticated the call (`application_id_source` is `virtual_key`). A value the caller merely declared (`header`) is not stored in `application_id_raw`. It is kept in `request_metadata_json` as `declared_application_id`, and ownership may use it only as weakest-class tag evidence. An application identity with any other source, or none, is treated the same way, because nothing shows it was authenticated. The demo uses only `virtual_key`.

**The provider log is the control.** A Bedrock gateway event with no matching provider record leaves the consolidation unresolved and the period's usage incomplete, by design. Scenarios that are meant to reconcile must pair every successful Bedrock gateway event with a provider record. A gateway call that never reached the provider cannot incur a Bedrock charge, but the absence of a `provider_request_id` does not prove that. The gateway may have lost the response, timed out after dispatch or failed to capture the identifier, and the provider may still have processed and billed the request. A failed call is therefore excluded only on explicit evidence from the gateway that it stopped the call before dispatch, recorded as `failure_stage: before_dispatch` (for example, an authentication, budget or rate-limit refusal). Every other failure is relevant evidence. A failure with a provider request id is accepted like any other event. A failure without one is a relevant rejection (`failure_without_provider_request`), so usage cannot be presented as complete while it is unexplained. A failure recorded as `before_dispatch` that nevertheless carries a provider request id contradicts itself, because only a dispatched call has one. It is a relevant rejection (`contradictory_dispatch`), not an exclusion.

**Relevance.** An event is excluded when its valid `custom_llm_provider` is not `bedrock`, when its valid `provider_account_id` differs from the scope's source account, when its valid `start_time` lies outside the billing period, or when it is a failure whose `failure_stage` is `before_dispatch` and that has no provider request id. It is a relevant rejection when it is not valid JSON, when its `schema` marker is present but is not exactly `synthetic-litellm-gateway-event/v1`, when `deployment_id`, `event_id`, `start_time` or `custom_llm_provider` is missing or invalid, when `status` or `failure_stage` holds a value the profile does not define, when any other Bedrock event, successful or failed, lacks account, region or provider request id, or when a token count is present but not a non-negative integer.

**Files and code:** demo file `sources/litellm/gateway-events-2026-10.jsonl`; `parse_litellm_gateway_events` in `normalization/parsers/litellm.py`; `litellm_usage_id`, `ObservationSource.GATEWAY`, `consolidate_bedrock_requests`.

---

### 5.2 Delivered Logging Payload (`litellm-standard-logging-payload/1.111.1`)

**Packaging.** Each declared file is UTF-8 JSON Lines, uncompressed, in exactly the form the reference capture callback writes (`tests/fixtures/source-samples/litellm/capture/capture_callback.py`). Each line is an object with exactly two members: `callback`, `success` or `failure`, and `standard_logging_object`, the payload LiteLLM 1.111.1 handed to its logging callbacks, unchanged. A line with any other shape is `wrong_record_type`, and so is a line whose callback disagrees with the payload's `status`. LiteLLM's own storage integrations, such as its S3 output, are not this profile. OpenTelemetry spans are not read, because their export was observed to lose calls. JSON fractions such as `startTime` and LiteLLM's cost estimate are read as their exact text and never as floats. Fields the profile does not list are ignored, and `response_cost` is always ignored.

**What a payload is.** A payload records one provider attempt, or one refusal, not a request. A retried or fallen-back request can log a failure for one attempt and a success for another under the same call id, and attempts in no payload at all. Every line is therefore judged on its own evidence. No rule links lines into a retry chain, requires a companion failure, or counts unlogged attempts. LiteLLM's retry and fallback counters are kept as reported and decide nothing.

**The gateway declaration.** A payload states neither account nor region, so the usage source declares them, under `gateway`:

| Field | Meaning |
| --- | --- |
| `namespace` | A stable name for the proxy. It scopes every observation identity and key id from this source. Two sources may not share one, and it may not equal a routed `model_id`. |
| `litellm_version` | Exactly `1.111.1`. The payload carries no version of its own. |
| `routed_models` | An object keyed by each router deployment's `model_id`, the hash LiteLLM logs, giving its `model_group`, its twelve-digit `account_id` and its AWS `region`. At least one is required. |
| `application_identity` | `{"source": "admin_metadata", "field": "<name>"}` or `{"source": "key_mapping"}`. |

These are declarations the evidence cannot verify, and the reports say so.

**How a line is judged.** In this order:

1. **Readability.** The wrapper and the status, as above.
2. **Exclusions.** A valid `custom_llm_provider` other than `bedrock` is `other_provider`. A valid `startTime` outside the billing period is `outside_billing_period`. A failure matching a verified refusal signature (below) is `stopped_before_dispatch`. A declared deployment in another account is `other_account`.
3. **Placement.** The payload's `model_id` must name a declared deployment, or the line is an `invalid_field` rejection, and its `model_group` must equal the declared group. A public endpoint host `bedrock-runtime.<region>.amazonaws.com`, or its FIPS form, in `api_base` must name the declared region. Any other host is not interpreted. An `api_base` that is not a valid URL is `invalid_field`.
4. **Attempt evidence.** A success needs its provider request id, `hidden_params.additional_headers["llm_provider-x-amzn-requestid"]`, or it is `missing_field`. A failure takes `error_information.error_provider_request_id`, which must agree with an unprefixed `x-amzn-requestid` header when both are present. A failure with neither, and no verified refusal signature, is `failure_without_provider_request`.
5. **Support.** These are each a relevant rejection, because they were not captured:
   - a route other than `converse` in `api_base`: `unsupported_route`;
   - a call type other than `completion` or `acompletion`: `unsupported_call_type`;
   - a streamed call: `unsupported_streaming`;
   - a LiteLLM response-cache hit: `unsupported_response_cache_hit`.
6. **Fields.** As below.

**Verified refusals.** A failure is excluded as stopped before dispatch only when it matches one of two signatures, each captured with no attempt at the provider stand-in. The first is `error_class` `ModelAccessDeniedProxyException` with code `403`. The second is `ValueError` with an empty code and a message beginning `Rejected Request: user_api_key_auth_metadata is not allowed in request body`. In addition, `api_base` and `error_information.llm_provider` must be empty, `status_fields.llm_api_status` must be `failure`, and no provider request id may appear anywhere. A signature match that names a provider request id is `contradictory_dispatch`. Every other failure stands on its provider evidence.

**Fields.**

| Canonical field | Source | Rule |
| --- | --- | --- |
| `usage_observation_id` | namespace, `litellm_call_id`, provider request id | `litellm_usage_id(namespace, event)`, the event being the JSON array `[call id, provider request id]` |
| `source_record_id` | `litellm_call_id` | |
| `window_start`, `window_end` | `startTime` | Unix seconds, at most six decimal places, converted by integer arithmetic on the digits, independent of any Decimal context; the attempt's start. A value after 9999-12-31T23:59:59.999999Z is `invalid_field` |
| `provider`, `channel` | `custom_llm_provider` | `bedrock` gives `aws`, `bedrock` |
| `source_account_id`, `source_region` | the declared deployment | Never the payload |
| `provider_request_id` | as above | |
| `provider_model_id` | `model` | Canonical ids from the catalog's `gateway_model_names` |
| `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens` | `prompt_tokens`, `completion_tokens` and `metadata.usage_object` | Below; all unknown on a failure |
| `request_count`, `error_count` | `status` | 1; 0 for success, 1 for failure |
| `api_key_id` | `metadata.user_api_key_hash` | `<namespace>/<hash>`; unset for the shared master key |
| `application_id_raw` | the governed field of `metadata.user_api_key_auth_metadata` | Only under `admin_metadata`, and never for the master key |
| `team_id_raw` | `metadata.user_api_key_team_id` | |
| `trace_id` | `trace_id` | A label, never identity |
| `request_metadata_json` | the caller's `application_id` and `agent_run_id`, `end_user`, the model group and `model_id`, the retry counters | `declared_application_id` is weakest-class evidence |

**Tokens.** On the Converse route LiteLLM's `prompt_tokens` includes both cache counts, so it is never the input. Every count present must be a non-negative integer (`invalid_quantity`). Each count logged twice must agree: the top-level and `usage_object` prompt and completion counts, and the cache counts and their `prompt_tokens_details` copies. Otherwise the line is `inconsistent_token_counts`. Uncached input is known only when the prompt count, both cache counts and `prompt_tokens_details.text_tokens` are present and the prompt count equals the other three added. It is then the text count, and a mismatch is `inconsistent_token_counts`. LiteLLM writes 0 for a count it did not receive, so a logged 0 is unknown, never a measured zero, for input, output and both cache counts. A positive cache count is measured. Input therefore never contains a cached token.

**Ownership.** Under `admin_metadata`, the declared field of `user_api_key_auth_metadata` is authenticated application identity. That object is the key's metadata merged with its team's, and the team's value wins, so the deployment asserts that administrators govern the field at both levels. Under `key_mapping`, no application identity is read, and the ownership references map `api_key:<namespace>/<hash>` with a `provider_project` mapping. The caller's own `requester_metadata.application_id` is only a declaration. Aliases are labels and are not read. A value the caller sends under `litellm_metadata` is not logged at all.

**Files and code:** `parse_litellm_standard_logging_payloads` in `normalization/parsers/litellm_payload.py`; `GatewayDeclaration`, `RoutedModel` and `ApplicationIdentitySource` in `scenario/declarations.py`; `json_number_text` in `scenario/json_input.py`; the captures and their validator in `tests/fixtures/source-samples/litellm/`; the example `examples/scenarios/delivered-litellm-gateway/`.

## 6. Cost and Usage Report

Two profiles read the Cost and Usage Report. The synthetic subset reads one plain CSV file per revision and identifies each line by its grain. The delivered profile reads one CUR 2.0 export execution, as AWS delivers it to S3, and identifies each line by AWS's own line item id.

### 6.1 Synthetic Subset (`synthetic-cur2-bedrock/v1`)

**Shape.** One CSV file per billing revision, with a header row and a subset of the AWS Data Exports CUR 2.0 columns. A real export covers every service, so a revision file legitimately contains rows that are not Bedrock. Each accepted row becomes one billing line at the CUR grain, and the accepted rows of one file form one billing snapshot whose `source_version` comes from the manifest.

| Column | Canonical field | Notes |
| --- | --- | --- |
| `bill_bill_type` | none | Informational. |
| `bill_billing_period_start_date`, `bill_billing_period_end_date` | `billing_period_start`, `billing_period_end` | Must equal the scope's period; see Relevance for a period that does not. |
| `bill_invoice_id` | `invoice_id`; billing status | Empty until AWS invoices the period; see below. |
| `bill_payer_account_id` | scope check | Must equal the scope's payer account. |
| `line_item_usage_account_id` | `source_account_id` | |
| `line_item_line_item_type` | `line_item_type`; `charge_type` | The native type is always kept. The charge type comes from the table below. |
| `line_item_usage_start_date`, `line_item_usage_end_date` | `usage_start`, `usage_end` | Part of the line's identity. |
| `line_item_product_code` | scope check | `AmazonBedrock` is in scope. |
| `line_item_usage_type`, `line_item_operation`, `line_item_resource_id` | `usage_type`, `operation`, `resource_id` | Empty cells are unknown. |
| `line_item_line_item_description` | none | Display text that AWS may change over time. It remains available in the original evidence through the record's lineage reference. The current reports do not display it, and it is never part of identity. |
| `line_item_usage_amount`, `pricing_unit` | `usage_quantity`, `usage_unit` | |
| `line_item_unblended_rate` | none | Informational. |
| `line_item_unblended_cost` | `unblended_cost` | |
| `line_item_net_unblended_cost` | `net_unblended_cost` | Present only when discounts apply. |
| `line_item_currency_code` | `currency` | |
| `product_region_code` | `source_region` | |
| `identity_line_item_id` | `provider_line_item_id` | Never part of identity. |
| `resource_tags` | `cost_allocation_tags_json` | A JSON object of user tags, stored compact with sorted keys; empty is unknown. |

**Billed amount and signs.** A line's `net_amount` is `line_item_net_unblended_cost` when that cell is present, and otherwise `line_item_unblended_cost`. Both source measures are also kept. Signs are preserved, so a credit has a negative net amount, and for credit rows `credit_amount` repeats it.

**Charge types.** The mapping below is based on public CUR semantics and has not yet been verified against real exports. A native type that is not in the table maps to `other`, which the cost bridge reports as unclassified rather than guessing.

| Native line item type | Charge type |
| --- | --- |
| `Usage`, `DiscountedUsage`, `SavingsPlanCoveredUsage` | `variable_usage`, except usage types containing `ProvisionedThroughput`, which are `provisioned_capacity` |
| `Fee`, `RIFee`, `SavingsPlanRecurringFee`, `SavingsPlanUpfrontFee` | `fee` |
| `Tax` | `tax` |
| `Credit` | `credit` |
| `Refund` | `adjustment` |
| `BundledDiscount`, `EdpDiscount`, `PrivateRateDiscount`, `SppDiscount`, `DistributorDiscount`, `SavingsPlanNegation` | `discount` |
| anything else | `other` |

**Line status and finality.** In CUR, the invoice identifier stays empty until AWS finalizes the month. A line with an empty `bill_invoice_id` is therefore `provisional`. A line with an invoice identifier is `final`, or `adjusted` when its revision supersedes a final revision (section 2). A revision declared final may not contain a provisional line.

**Identity.** The billing line identity is `bedrock_billing_line_id` over the scope, the native line item type, the currency, the usage start and end, and these native dimensions: `product_code`, `usage_type`, `operation`, `resource_id`, `source_region` and `usage_unit`. Amounts, invoice, status and the human-readable description are excluded, so the same grain keeps its identity across revisions, and a reworded description never makes an unchanged charge look like a new one. Any change of grain gives a new identity, including a change to the usage window. The older line is then reported as removed when the newer revision is applied. Two rows of one revision with the same identity are both relevant rejections, because they could be either a duplicate delivery or two distinct charges.

**Relevance.** A row is excluded when its valid product code is not `AmazonBedrock`, when its valid usage account differs from the scope's source account, or when its billing period shares no time with the scope's period. The billing period counts as evidence only as a whole, so it can exclude a row only when both of its dates are valid and its end falls after its start. A period with no length or with reversed dates is broken, not out of scope, and a period that overlaps the scope's without matching it contradicts the row's own scope (`billing_period_mismatch`). Both are relevant rejections. Were such rows excluded instead, a revision whose dates were all broken would read as a complete, empty snapshot and would remove every charge of the bill it replaced. It is a relevant rejection when the column count is wrong, when the product code, usage account, payer or either billing period date is empty or unparseable, when the payer differs from the scope's payer for an otherwise in-scope row, when the currency differs from the scenario currency, when the billed amount is missing or not a decimal, when a variable usage row lacks its usage window or its window does not lie within the billing period, or when its identity duplicates another row's. Any other mapped cell that is present but unparseable, such as a usage amount, a usage date or `resource_tags` that is not a JSON object of strings, is also a relevant rejection. `line_item_unblended_rate`, `line_item_line_item_description` and `bill_bill_type` are not interpreted, so they cannot cause one.

A variable usage row whose usage window strays outside its billing period is rejected rather than accepted, which is a limitation of this profile. Real exports can bill usage late, and such a charge belongs to the bill it appears on, but period reconciliation compares each usage line with the usage observed inside its window, and a window outside the period has no observations to compare with. The row is kept as a rejection with its file, locator and hash, so the revision is reported incomplete instead of reconciling without it. Accepting late usage needs its own comparison rule and is not part of this profile.

**The header.** The first row names the columns. Every column in the table above must appear exactly once, in any order, and further columns are ignored. A file whose header is missing, repeats a column or lacks one cannot be read at all. It yields a single relevant rejection, located at `header`, and the revision is incomplete. This includes a file that starts with a byte-order mark, because the mark becomes part of the first column's name. That is safe but restrictive: a spreadsheet tool that saves CSV with a mark produces a file this profile refuses, and accepting a leading mark would be a usability improvement that changes no figure.

**Checks after parsing.** The accepted lines of a revision form its billing snapshot, which is complete only when the revision is declared complete and no row was rejected as relevant. The checks in section 2 that need the billing lines then run on those accepted lines. A line contradicting its revision's declarations, such as a provisional line in a revision declared final or an amount finer than the monetary unit, is an input error that stops the run, not a relevant rejection, because the scenario's own declarations disagree with its evidence.

**Files and code:** demo files `sources/cur/cur2-2026-10-provisional.csv` and `cur2-2026-10-final.csv`; `parse_cur_revision` and `CHARGE_TYPES` in `normalization/parsers/cur.py`; `check_billing_revision_lines`; `BillingLine`, `ChargeType`, `BillingStatus`, `BillingSnapshot`, `bedrock_billing_line_id` and its excluded fields in `normalization/billing_identity.py`.

### 6.2 Delivered Export Execution (`aws-cur2-bedrock/2026-11`)

**Packaging.** One billing revision is one execution of a CUR 2.0 data export. The revision declares every gzip-compressed CSV chunk the execution delivered, each with its full S3 URI, and the execution's `Manifest.json` (section 2, version 2). All the chunks are read, every check below runs across the whole execution, and only then is one snapshot built and applied, or not, in chain order. A chunk is never applied on its own, and an incomplete execution contributes no line to any snapshot, not even the rows of its intact chunks. Parquet, zip and uncompressed CSV are not read: a chunk that is not gzip, or is truncated or corrupt, is one relevant rejection (`unreadable_file`), and none of its rows is read.

**What rests on evidence, and what is assumed.** AWS documents the gzip compression and chunk naming, the `data/BILLING_PERIOD=YYYY-MM/` layout, the manifest fields `executionId`, `exportArn`, `columns`, `dataFiles` and `additionalInfo.rowCount`, the CUR 2.0 column names, and that the manifest is delivered only once every data file has been. No real CSV chunk has been seen, so the profile assumes the rest:

- each chunk is a complete CSV with its own header row;
- the content is UTF-8 without a byte-order mark, quoted as in RFC 4180, with LF or CRLF line ends;
- an empty cell means unknown;
- amounts are plain decimals without exponents, and timestamps take the form of section 1;
- `resource_tags` is a JSON object of strings.

A chunk that breaks an assumption produces relevant rejections, never a misread amount, and a header rejection says when the header differs from the assumed form.

**Delivery checks.** The manifest is read as evidence, entirely offline. Each failed check is a relevant rejection located at the delivery manifest (`manifest`), unless stated otherwise:

- **Readable manifest.** It must be a JSON object with a string `executionId`, a non-empty `columns` list of objects with a `name`, a `dataFiles` list of strings and a non-negative integer `additionalInfo.rowCount`. Otherwise it is `invalid_delivery_manifest`, and every chunk is rejected unread, because nothing can be checked.
- **Execution.** `executionId` must equal the revision's `source_version` (`delivery_execution_mismatch`). One execution is therefore one revision and one snapshot identity.
- **Files.** `dataFiles` may not list a URI twice, and its URIs and the declared URIs must be the same set, compared as whole strings, never by file name (`delivery_file_mismatch`). A chunk AWS listed but the scenario did not declare is an incomplete delivery, not an input error. A declared chunk that is missing from the scenario directory is still an input error that stops the run.
- **Partition.** Every listed URI must carry exactly one `BILLING_PERIOD=YYYY-MM` folder naming the scope's billing month (`billing_period_mismatch`, or `delivery_file_mismatch` without such a folder).
- **Rows.** The data records of all chunks, counted before any is judged excluded or rejected, must number `rowCount` (`delivery_row_count_mismatch`). The count checks the delivery, not the scope. When a chunk cannot be decompressed, the count is unknown and the check fails.
- **Columns.** Each chunk's header must equal the manifest's `columns`, in order (`delivery_column_mismatch`, located at the chunk's `header`); that chunk's rows are not read.

Nothing in the files proves that the export's query covered the source account or every row of it. A member-account export or a filtered query can deliver a complete-looking bill with no in-scope rows, so coverage stays a declaration (`declared_complete`).

**Columns.** An export's columns are whatever its SQL query selects, possibly renamed, and table settings add or remove columns. A missing column therefore proves nothing about the account. The profile requires the columns of the table in section 6.1 except `line_item_resource_id` and `line_item_net_unblended_cost`; a header lacking one is `invalid_header`. Those two, `bill_billing_entity` and the discount columns (`discount` and every `discount_*` column) are optional. An optional column that is absent is unknown on every line, and further columns are ignored.

**Cost basis.** The basis is chosen once per revision, from the manifest's columns, never row by row:

- **Net unblended cost**, when the export has `line_item_net_unblended_cost`. Each line's `net_amount` is its net cell, and its unblended cost is kept beside it. An empty net cell on an in-scope row is a relevant rejection (`missing_net_cost`): there is no fallback to the unblended cost and no assumed zero. A discount row (`Discount`, `BundledDiscount`, `EdpDiscount`, `PrivateRateDiscount`, `SppDiscount`, `DistributorDiscount`) is accepted only when its net cost is exactly zero, as exported, so it cannot count twice; it keeps its native type, its charge type `discount` and its signed unblended cost. A discount row with any other net cost is `unsupported_discount_representation`, because whether its discount is already in other rows' net cost is undocumented. Discount columns are not read under this basis.
- **Unblended cost**, when the export has no net-cost column. Each line's `net_amount` is its unblended cost. Any visible discount evidence in scope is `unsupported_discount_representation`: a discount row, a non-zero `discount_*` value, or a `discount` value other than empty or `{}`. Because a query can leave discounts out, an active bill on this basis adds the review reason `unblended_cost_basis`, and the reports state the basis and the uncertainty.

This validates two narrow cases, not every AWS discount configuration. AWS's dashboard guidance, which falls back from net to unblended cost and counts discount rows as zero, describes one view of cost, not the raw values in these cells, so neither of its conventions is applied.

**Charge types.** `Usage` is `variable_usage` (or `provisioned_capacity` for a `ProvisionedThroughput` usage type), `Fee` is `fee`, `Tax` is `tax`, `Credit` is `credit` with `credit_amount` repeating its amount, `Refund` is `adjustment`, and the discount types are `discount`. Reservation and Savings Plans types (`DiscountedUsage`, `RIFee`, `SavingsPlanCoveredUsage`, `SavingsPlanNegation`, `SavingsPlanRecurringFee`, `SavingsPlanUpfrontFee`) are `unsupported_line_item_type` rejections, because their amounts depend on amortization columns this profile does not read. Any other type is `other`, an unclassified charge. Signs are kept exactly as exported.

**Relevance.** Section 6.1's rules apply, with two differences. Rows with product code `AmazonBedrock` or `AmazonBedrockService` are in scope. An in-scope row whose `bill_billing_entity` is `AWS Marketplace` is `unsupported_marketplace_charge`, because the shape of Bedrock Marketplace rows is undocumented; a Marketplace row of another product is excluded as another service.

**Identity.** Each line's identity is `delivered_billing_line_id` over the scope, the execution, the chunk's `BILLING_PERIOD` partition and the row's `identity_line_item_id`, which is required. AWS documents that id as unique within a partition, and neither unique across a whole delivery nor stable between reports. The profile therefore checks it across every chunk of the execution: when an in-scope row shares its id with any other row, in or out of scope, every in-scope row of that id is `duplicate_line_identity`. Nothing is deduplicated or combined, and rows that differ only in a column the export leaves out keep their own lines. The identity names a source row, not a charge: the same charge in a later execution has a new identity. Replacing the active bill is unaffected, because a snapshot is always replaced whole, but every row of a replaced delivered bill is reported as a replaced source row. The v2 report compares charges between the two bills separately, by their structured key (`docs/report-format.md`), and a replaced row is never presented as proof that a charge was cancelled.

**Lineage.** `raw_object_uri` is the chunk's scenario-relative path, and the v2 report pairs it with the chunk's S3 URI. `raw_record_locator` is `row:N`, counting the chunk's data rows from 1, and `raw_record_hash` is the SHA-256 of the row's decompressed bytes. A whole-chunk rejection is located at `file` and hashed over the compressed bytes. `source_schema_version` is `aws-cur2-bedrock/2026-11`.

**Checks after parsing.** The checks of section 2 run on the accepted lines exactly as under section 6.1. An amount finer than the allocation policy's monetary unit stops the run, so a scenario reading real exports, whose amounts can carry many decimal places, needs a correspondingly fine monetary unit.

**Files and code:** `parse_cur_delivery`, `CHARGE_TYPES` and `REQUIRED_COLUMNS` in `normalization/parsers/cur_delivery.py`; `CostBasis` and `DeliveryCheck` in `normalization/parsers/records.py`; `delivered_billing_line_id` in `normalization/billing_identity.py`; `RevisionFile` and `BillingRevisionDeclaration.files` in `scenario/declarations.py`; the hand worksheet `tests/expected/cur-delivery.md`.

---

## 7. Rate Card (`synthetic-rate-card/v1`)

**Shape.** A JSON object with `profile`, `rate_card_version`, `synthetic` and a list of `rates`. Each rate has the fields of the `UsageRate` contract, with the same names: `rate_card_id`, `provider`, `channel`, `canonical_model_id`, `pricing_metric`, `unit_quantity`, `unit_price`, `currency` and `effective_from`. The optional fields are `effective_to` (null for open-ended), `is_active` (true when absent), the rate dimensions (`model_channel_id`, `source_region`, `operation`, `usage_type`, `service_tier`, `routing_type`, `pricing_dimension`, null meaning "any"), `pricing_source` and `contract_version`. The price applies per `unit_quantity` units. The demo's `"unit_quantity": "1000000"` with `"unit_price": "0.80"` reads as 0.80 USD per million tokens.

**Rules.** A price change is two rows whose validity windows meet without overlapping. Each request is priced at its provider event time against the row valid at that moment. Two rows that could both match the same request make that request's estimate ambiguous, which the core handles conservatively by refusing to price it. The profile therefore forbids overlapping rows, and the loader warns when it finds any. `rate_card_id` values are unique.

**Files and code:** `reference/rate-card.json`; `UsageRate`, `PricingMetric`, `RATE_DIMENSIONS`, `estimate_request`.

---

## 8. Model Catalog (`synthetic-model-catalog/v1`)

**Shape.** A JSON object with `profile`, `catalog_version`, `synthetic` and a list of `models`. Each model has `canonical_model_id`, `provider`, `channel`, `model_channel_id`, the `provider_model_ids` used in Bedrock logs, the `gateway_model_names` used by LiteLLM, and `billing_usage_types`, which maps CUR usage types to the pricing metric they bill.

**Rules.** A source model identifier may appear under at most one model, and the same holds for `canonical_model_id` and for each CUR usage type. Matching is exact. A Bedrock log may name one model by its model id, by an inference profile id or by a full ARN, so each form the logs use is listed separately. An identifier that is not listed is not an error. The observation is accepted with a null canonical model, so pricing reports a missing rate instead of inventing one. Both the provider and gateway parsers resolve through the same catalog, so the two sides of one request agree on `canonical_model_id` and `model_channel_id` unless the sources genuinely name different models.

**Files and code:** `reference/model-catalog.json`.

---

## 9. Ownership References (`synthetic-ownership-references/v1`)

**Shape.** A JSON object with `profile`, `ownership_version`, `synthetic` and a list of `mappings`. Each mapping has a `mapping_id`, an `evidence_class` and `evidence_key`, the `application_id`, `product_id` and `team_id` it resolves to, and a half-open `effective_from`/`effective_to` window. The application identifier is the owner used for allocation.

**Evidence classes**, strongest first:

1. **`application_identity`.** The key is an authenticated gateway application identifier, taken from `application_id_raw` of a gateway observation. A value in that field on any other kind of observation is not trusted.
2. **`provider_project`.** The key names its kind: `project:<id>` is compared with an observation's `source_project_id`, and `api_key:<id>` with its `api_key_id`. A project and an API key are different identifiers even when their text is identical, so `project:abc123` never matches an API key `abc123`, and the reverse. Bedrock records carry neither in v1.
3. **`caller_identity`.** The key is an IAM principal ARN. A caller ARN of the form `arn:aws:sts::<account>:assumed-role/<role>/<session>` is matched as `arn:aws:iam::<account>:role/<role>`, in the same partition, so sessions of one role share an owner. A session ARN does not carry the role's path, so a role is mapped by its ARN written without the path. AWS role names are unique within an account whatever their path, so that key is still exact. Keys are compared whole, so no shorter or longer role name can claim another role's sessions, and a session whose role has no mapping stays unattributed. Any other ARN, such as an IAM user, is matched exactly.
4. **`tag`.** The key is `<tag key>=<value>`, taken from a billing line's cost-allocation tags or a declared gateway application. A declared application is matched under the tag key `declared_application_id`, so `declared_application_id=support-assistant` names a value the caller supplied, not one the gateway authenticated. Provider-side request metadata, such as Bedrock's `requestMetadata`, is supplied by the caller and is not ownership evidence.

`mapping_id` values are unique, and every field is required. `product_id`, `team_id` and `effective_to` may be `null`: unknown for the first two, open-ended for the last. A `tag` key without `=` is an error. So is a `provider_project` key that does not start with `project:` or `api_key:` followed by an identifier, and a `caller_identity` key that is not an ARN, or that names a role session (`assumed-role/`) or a role with a path (`role/<path>/<role>`), because matching reduces sessions to their path-free role and such a key could never match. The error names the path-free role ARN to map instead. An IAM user ARN keeps its path, because it is matched exactly as written.

**Resolution rules.** Mappings are evaluated at the request's provider event time, or, for a billing line, at its usage start. Evidence from every observation in a consolidation group counts, so the application identity seen at the gateway owns the provider record of the same request. The strongest class that yields any matching mapping decides. If its matches name exactly one application, the request is attributed. If they name more than one, the result is a conflict, and a weaker class never overrides it. If no class matches, the request is unattributed. A shared principal, such as the gateway's own role, simply has no mapping. It must not be mapped to an owner, because every application's traffic passes through it.

A mapping matches only while it is in force at the evaluation time. A mapping whose key matches but whose window excludes that time, because it has expired or has not started, is reported with the result but cannot decide, so a weaker class with a mapping in force decides instead. The provider event time is the timestamp of the group's provider-primary record. A consolidation group without one, such as a gateway call with no provider record, an ambiguous group or a pair of distinct requests, does not establish a single request with a provider event time. Its ownership is not evaluated, and it is reported as unattributed with the reason `request_not_consolidated`. When several mappings in force name the same application, all of them support the attribution, and the product and team are reported only when those mappings agree on them.

Each result records the status (`attributed`, `unattributed` or `conflict`), the application, product and team where known, the deciding evidence class, the identifiers of the mappings behind the decision and, for a conflict, the applications that disagree. It also records every piece of evidence found, with the record and field it came from, and every mapping whose key matched, whether in force or not. An unattributed result names its reason: `no_ownership_evidence`, `no_mapping_in_force`, `request_not_consolidated`, or `no_evaluation_time` for a billing line without a usage start. A conflict carries the reason `conflicting_mappings`. Every result carries a readable explanation, and none depends on the order of the mappings, groups or observations.

**Files and code:** `reference/ownership.json`; `UsageObservation.application_id_raw`, `caller_identity_arn`; `RequestConsolidation`; `attribution/ownership.py`: `EvidenceClass`, `OwnershipMapping`, `resolve_ownership`, `resolve_request_ownership`, `resolve_billing_line_tags`, `caller_identity_key`, `provider_project_key`, `OwnershipResolution` and `RequestOwnership`.

---

## 10. Allocation Policy (`synthetic-allocation-policy/v1`)

**Shape.** A JSON object with `profile`, `allocation_policy_id`, `synthetic`, `monetary_unit`, `default_method` and a list of `rules`, at most one per charge type. Each rule names a `charge_type` and a `method`, plus `tag_keys` for `direct_by_tag`. Charge types without a rule use the default, which should be `unallocated`. That way fees, credits, taxes, discounts and adjustments move only under an explicit rule. Any other default is accepted with a warning. The default cannot be `direct_by_tag`, because there is nowhere to declare its tag keys, and `tag_keys` is accepted only on a `direct_by_tag` rule.

**Monetary unit.** Allocation splits amounts in whole multiples of `monetary_unit`. Every in-scope billing amount in every revision must be an exact multiple of it. The loader checks this before any processing and reports the first offending file and row as an input error. Rounding for display belongs only in the Markdown report.

**Methods.** Each billing line of the active bill is divided by the method of its charge type's rule, or by the default method when its charge type has no rule. Each line's allocation records its method (direct, usage-weighted or unallocated), its basis, and a reason for any unallocated amount. The recorded method follows the rule, not the outcome: a usage-weighted line whose weights could not be built is still recorded as usage-weighted, with its whole amount unallocated and the reason.

| Method | Recorded as | Weights |
| --- | --- | --- |
| `pooled_estimated_cost_share` | usage-weighted | Each owner's weight is the sum of the priced estimates of the requests attributed to that owner over the whole billing period. Unattributed and conflicting requests' estimates form a single weight with no owner, so their share stays unallocated (`unattributed_usage`, `ownership_conflict`). If any request estimate in the period is incomplete, the entire line stays unallocated (`incomplete_estimates`). If there are no priced requests, or their estimates sum to zero, it stays unallocated (`no_usage_basis`). |
| `pooled_request_share` | usage-weighted | The same, counting each consolidated request with a provider-primary record once instead of summing estimates. Provider and gateway records of one request, and redelivered copies, count once. Prices play no part, so missing prices do not prevent it. |
| `direct_by_tag` | direct | The line's cost-allocation tags with the listed keys are resolved through `tag` ownership mappings at the line's usage start (section 9). Exactly one owner receives the whole amount. No mapped tag leaves it unallocated (`untagged`), which covers a line without any listed tag, a tag no mapping names and a tag whose only mappings are not in force at the usage start. The ownership resolution kept with the line tells these apart. Two owners leave it unallocated (`tag_conflict`), and a line without a usage start is not evaluated at all (`no_evaluation_time`). Usage evidence plays no part. |
| `unallocated` | unallocated | The whole amount stays unallocated (`policy_unallocated`). |

**Incomplete evidence.** Pooled weights are built only from evidence that is complete, so partial evidence never looks like a complete division. Both pooled methods leave every line they cover unallocated when usage for the period is incomplete (`incomplete_usage`), or when any usage evidence is not consolidated into single requests: a deduplication conflict, an unresolved or ambiguous group, or any group without a provider-primary record (`unresolved_consolidation`). The estimated-cost share is also blocked by any incomplete estimate (`incomplete_estimates`), and a missing estimate is kept as unknown, never counted as zero. A line blocked for several reasons names all of them. `no_usage_basis` applies only when the evidence is complete and still yields no positive weight. The surviving requests are kept with the blocked basis, each with its consolidation status, owner and, where known, its contribution, so the report can show what was found without dividing by it. Without a complete bill nothing is allocated. When the active bill is stale, the allocation divides that older bill, names its revision and snapshot and lists the later revisions it may be out of date against. Allocation reasons are not review reasons: review concerns the financial reconciliation only.

**What each allocation records.** Each line keeps the billing line and its snapshot and revision, the policy identifier, the rule's method and whether it came from the default, the allocation core's result (the weights it received, every share and the unallocated amount), the reasons for any unallocated amount, a readable explanation and the basis behind it. For a usage-weighted line the basis is the period-wide pooled basis, which lists every consolidated request's contribution and keeps the unattributed and conflicting parts of the ownerless weight apart. For a direct line it is the tag ownership resolution with its evidence and matching mappings. Owner totals are reported by kind, direct and usage-weighted, and no amount is rounded.

**Pooled allocation and its limitation.** Both usage-weighted methods are account-period pooled allocations. One set of weights, built from the whole period's requests across every model, is applied to every usage line. It is a permitted and explicitly named accounting policy, but it is not a measurement of consumption: it spreads each model's charges across all owners in proportion to their total estimated spend. In the demo, the unattributed request used only the small model, yet its 5 percent pooled weight also takes 5 percent of the large-model charges. A share allocated this way must not be read as that owner's actual use of that model. An allocation that matches lines to the requests they bill would be a separate policy with its own method name.

Shares are computed by the core's largest-remainder rule in owner order, with the ownerless weight last. Allocated plus unallocated amounts therefore equal each line's amount exactly. Signs are kept, so a credit divided by a rule yields negative shares, and an unallocated total can be negative when an unallocated credit exceeds the ownerless share of the other charges, as in the demo. Weights and totals are exact sums, independent of the ambient Decimal context. Allocation never changes the period comparison, the billing history or the cost bridge.

**Files and code:** `reference/allocation-policy.json`; `attribution/allocation_policy.py`: `AllocationPolicy`, `AllocationRule`, `AllocationMethod`, `allocate_bill`, `pooled_basis`, `PolicyAllocation`, `LineAllocation`, `PooledBasis`, `RequestWeight`, `OwnerAllocation`, `AllocationKind`, `UnallocatedReason`; `RunResult.allocation` in `application/runner.py`; `allocate_billing_line`, `AllocationWeight`, `BillingAllocation`.

---

## 11. The Demonstration Scenario

The package ships one scenario, `demo-bedrock-2026-10`, which exercises every section of the report. It covers one fictional Bedrock account in October 2026:

- seven requests, five of which pass through the gateway;
- one invocation record redelivered in a second log object;
- one request whose gateway token count disagrees with the provider log;
- two owned applications and one request whose only ownership mapping had expired;
- a provisional bill superseded by the final invoiced bill. The provisional usage rows are given a deliberately shorter usage window, so their line identities change and applying the final bill removes them. This is a synthetic construction to exercise line replacement and removal, not a claim about how AWS revises a bill;
- a tagged fee allocated directly, and a credit that stays unallocated;
- a usage variance, because the rate card announced a price reduction from 20 October that the bill did not apply.

It also contains one excluded record of each kind: a previous-month invocation, a non-Bedrock gateway call and an S3 cost row. It deliberately contains no relevant rejection, because one would correctly void the comparison. That case has a scenario of its own, `examples/scenarios/malformed-record-in-complete-source/`, one of ten small example scenarios described in `docs/testing.md`. The hand-calculated answers are in `tests/expected/demo.md` and `tests/expected/demo.json`.

**Files and code:** `src/ai_cost_intelligence/demo_data/`; package data declared in `pyproject.toml`; read with `importlib.resources.files("ai_cost_intelligence") / "demo_data"`.
