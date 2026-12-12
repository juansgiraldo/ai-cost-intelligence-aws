# Source Compatibility

The synthetic input profiles in `docs/input-profiles.md` are modeled on public documentation of Bedrock invocation logs, LiteLLM logging payloads and the AWS Cost and Usage Report 2.0. This document compares them with what those systems publish or emit: what each source actually supplies, what the synthetic parser assumes, where the two differ, and how far compatibility has been shown. For Bedrock, the comparison led to a second profile, `bedrock-model-invocation-log/1.0`, which reads log files as they are delivered; section 1 records what it demonstrates. For CUR 2.0 it led to `aws-cur2-bedrock/2026-11`, which reads one export execution as delivered; section 3 records what it demonstrates. The samples it relies on, their provenance and the capture procedure are in `tests/fixtures/source-samples/`. Every claim links to the official page or the version-pinned source code it rests on; the links are collected under [Sources](#5-sources).

**Evidence levels.** Each conclusion names the strongest evidence behind it:

- **Official example:** compatibility with an example the producer publishes.
- **Local emitter observation:** observation of the actual producing software, run locally with mocked provider responses.
- **Sanitized real export:** validation against a sanitized export from a real account. **No conclusion here reaches this level.** Every statement about real exports remains unverified until one is available.

**At a glance.**

| Source | What was compared | Strongest evidence | Result |
| --- | --- | --- | --- |
| Bedrock invocation log | Five published records in four files, run through the synthetic parser unchanged; the committed AWS sample file, read as delivered by the delivered-log profile | Official example | The record fields are compatible. Four records were accepted, and the fifth carries AWS's placeholder account id. The synthetic profile cannot read the gzipped files S3 delivers; the delivered-log profile reads the AWS sample as delivered and gives the same records as its decompressed lines. Full ARN model ids resolve when the catalog lists them. Failed calls and cached requests are not covered by any example obtained, and the delivered-log profile refuses both kinds of record. |
| LiteLLM logging payload | Eleven payloads emitted by LiteLLM 1.111.1, proxy and SDK, run through the synthetic parser unchanged; twelve more from a scenario capture of retries, a fallback, a reused call id and metadata conflicts; all read by the delivered-payload profile | Local emitter observation | The synthetic profile is incompatible: all eleven were rejected. The real payload is a different structure, carries no AWS account or region, and on the Bedrock Converse route counts cached tokens inside its prompt tokens. The delivered-payload profile reads proxy payloads in the reference callback's wrapper, placing each attempt by a declared deployment, separating cached tokens and excluding only the two refusals captured before dispatch. |
| CUR 2.0 | The official column dictionary, export layout, manifest and Bedrock billing pages; synthetic executions built to that documentation | Official documentation only | The synthetic profile is mostly compatible at the column level, but several differences would exclude or reject real Bedrock charges. The delivered-export profile reads chunked gzip deliveries with their manifest, both Bedrock product codes and optional columns, and refuses what the documentation leaves open. Row-level compatibility could not be shown, because no example rows were found in the material searched. |

## 1. Bedrock Model Invocation Logs

**Provenance and versions.** The Bedrock User Guide documents the record on its [model invocation logging][bedrock-logging] page, with one reference example, and shows two smaller examples on the [per-request metadata][bedrock-request-metadata] and [distillation data preparation][bedrock-distillation] pages. Every record states `schemaType` `ModelInvocationLog` and `schemaVersion` `"1.0"`. No other version appeared in the pages and samples examined, and no JSON Schema for the record was found in the Bedrock User Guide or API reference. The AWS sample repository [sample-log-lake-for-compliance][log-lake-sample] adds a gzipped two-record file. All were retrieved on 30 November 2026.

**Packaging and encoding.** According to the [logging page][bedrock-logging], S3 delivery writes "gzipped JSON files, each containing a batch of invocation log records", under `{prefix}/AWSLogs/{account}/BedrockModelInvocationLogs/`. The page does not say whether records are newline-separated, or how files are named. The AWS sample file is newline-delimited JSON with an hour-partitioned key, which is secondary evidence only. CloudWatch Logs delivery writes one record per log event. Request and response bodies over 100 KB, and binary data, go to separate objects under a `data` prefix, and the record keeps a reference to them.

**Record fields.** The [logging page][bedrock-logging] documents:

- `schemaType`, `schemaVersion`, `timestamp`, `accountId`, `region`, `requestId`, `operation`, `modelId` and `identity.arn`;
- `requestMetadata`, an optional caller-supplied string map of at most 16 entries, described on the [per-request metadata page][bedrock-request-metadata];
- `input.inputBodyJson`, `input.inputTokenCount`, `output.outputBodyJson` and `output.outputTokenCount`;
- `input.inputContentType` and `output.outputContentType`, which appear in the examples.

Timestamps are UTC with a `Z` suffix and whole seconds. The AWS sample [sample-bedrock-invocation-analytics][invocation-analytics-sample], a secondary source, also shows:

- `inferenceRegion`;
- `errorCode`, with the value `null`;
- `input.inputBodyS3Path` and `output.outputBodyS3Path`;
- `input.cacheReadInputTokenCount` and `input.cacheWriteInputTokenCount`.

The [per-request metadata page][bedrock-request-metadata] states that each record "carries the input, output, cache-read, and cache-write token counts", but does not name the cache fields.

**What the synthetic parser does with them.** Five published records in four files were run through the unchanged synthetic parser:

- The reference example, the abbreviated metadata example and both records of the sample file were accepted, once the sample file had been decompressed.
- The distillation example was rejected (`invalid_field`, `accountId`), because AWS printed `XXXXX` in place of an account.
- The sample file as delivered, still gzipped, produced seven relevant rejections (`unreadable_record`), which make the whole source incomplete.

Unknown fields such as `inferenceRegion` and the bodies are ignored, as the profile intends. The timestamp form, `identity.arn` and `requestMetadata` match, and so do the cache field names that the secondary format notes list, though no committed example carries them.

**Differences from the synthetic profile.**

- **Gzipped batches.** The synthetic parser reads plain JSON Lines. A delivered `.json.gz` file is unreadable to it, which is safe, because the source is reported incomplete, but blocks reconciliation until the file is decompressed. The delivered-log profile reads it, as described below.
- **`modelId` forms.** It can hold a full ARN: an inference profile, a foundation model or, by the documentation's wording, an application inference profile. It can also hold a system inference profile id such as `us.anthropic...`. The catalog lookup is exact, so any form the catalog does not list leaves the request unpriced. That is visible and safe, but it means real logs need every form listed.
- **Cache fields.** The committed examples do not carry them, and only the secondary format notes name them. An absent field and an explicit zero are both handled correctly today: absent stays unknown.
- **Failed and throttled calls.** The logging page does not say whether they are logged. None of the three official examples and none of the five AWS sample repositories examined contains a failed or throttled call; one sample's format description lists `errorCode` as `null`. The synthetic parser ignores `errorCode`, so a logged failure would be accepted as one request with whatever token counts it carries. The delivered-log profile refuses such a record instead.

**Cached tokens.** The [prompt caching page][bedrock-prompt-caching] documents the Converse API response: when caching is enabled, `inputTokens` "represents only the non-cached input tokens", and `cacheReadInputTokens` and `cacheWriteInputTokens` count the cached parts, so the total input is their sum. The same page documents the opposite for Bedrock's OpenAI-compatible Responses API, whose `input_tokens` includes the cached tokens. The meaning of an input-token count therefore depends on the API, and that is documented only for API responses. How an invocation log represents a cached request is still unverified: whether `inputTokenCount` follows the Converse definition for every operation, and the names of the cache fields. Only the secondary source states that `inputTokenCount` "already excludes cached portion", and no example obtained shows a cached request with non-zero cache counts. The synthetic profile is correct for cached requests only if the log follows the Converse definition. The delivered-log profile does not rely on that assumption: it refuses any record with a positive cache count until a cached request's log record has been verified.

**The delivered-log profile.** `bedrock-model-invocation-log/1.0` reads log files as Bedrock delivers them to S3. It keeps the synthetic profile's field rules and adds the packaging and one rule; `docs/input-profiles.md` section 4.2 defines it precisely. Its tests demonstrate:

- **The delivered packaging.** The committed AWS sample file is read as stored, without being decompressed first. Both records are accepted. Their business fields equal those read from the decompressed lines under the synthetic profile, and so do their identities, locators and record hashes. Only the file named in the lineage and the profile differ. The run manifest's digest is of the compressed file.
- **Damage is never partial.** An uncompressed, empty, truncated or corrupt file is one relevant rejection of the whole file. A truncated file whose first part decompresses into complete records still yields none of them, so a damaged file can never pass for a shorter, complete one.
- **Model ARNs.** The sample's inference-profile ARN resolves when the catalog lists that ARN, and stays unknown when the catalog lists only the profile id inside it.
- **Unchanged results.** The demonstration scenario, with its Bedrock logs compressed and declared under this profile, produces the same consolidation, estimates, ownership, bill comparison and allocation as the original, through the runner and the command line.
- **Explicit gaps.** Records reporting a failure in `errorCode` are relevant rejections, so a source that logs failures is reported incomplete rather than read on an unverified interpretation. Records with a positive cache-read or cache-write count are relevant rejections too, because whether their input count includes the cached tokens is unverified; pricing them could count those tokens twice. A source with cached requests is therefore reported incomplete, and its period is not compared with the bill. Zero cache counts are accepted as zero, and absent ones stay unknown. `inferenceRegion` is not read as a routing type.

What it does not demonstrate: that real delivered files are always newline-delimited, since only the AWS sample shows it; how real files are named; how a cached or failed request is logged; and anything about a real account's export.

**Canonical fields.** Every field the profile maps has a direct equivalent, as `docs/input-profiles.md` section 4 lists. `inferenceRegion` has no canonical field. The closest is `routing_type`, which it would misuse.

**Uncertain or unsupported.**

- **Cached requests in logs:** as above.
- **Large bodies:** the reference fields for bodies moved to S3 are undocumented, though they are irrelevant to cost.
- **Coverage:** batch inference, agents and knowledge bases are not covered by the documentation.

**Compatibility shown:** official example. The record-level fields of documented Bedrock invocation logs are compatible with both profiles. The delivered-log profile reads the gzip-compressed, newline-delimited packaging of the AWS sample and resolves ARN-form model identifiers listed in the catalog. Failed invocations and cached requests are not shown, and the delivered-log profile refuses both.

## 2. LiteLLM Logging Payloads

**Provenance and versions.** LiteLLM 1.111.1 ran locally on 30 November 2026, as both the proxy (the gateway) and the SDK, against a local server answering in the shape of the Bedrock Runtime Converse and InvokeModel APIs. No model was called. The proxy used a throwaway PostgreSQL container, so that virtual keys and teams behave as in a real gateway. The payloads are LiteLLM's [`StandardLoggingPayload`][ll-payload], the object its documented logging integrations receive. These captures validate LiteLLM's own output at version 1.111.1. They validate nothing about Bedrock's behavior or billing, because Bedrock's answers were mocked. The capture is scripted, in an environment pinned package by package; `tests/fixtures/source-samples/litellm/capture/README.md` gives the procedure. Implementation details below link to LiteLLM's source at the `v1.111.1` tag, commit `5da7b23`. The installed files were checked to be identical to the tagged ones.

**Packaging and encoding.** The payload is an in-process object. Its file form depends on the logging integration an operator configures. The `s3` integration in this version names each object `{prefix}{YYYY-MM-DD}/{file name}.json`, or `{prefix}{YYYY-MM-DD}/{HH}/...` with hourly partitioning, one call per object ([source][ll-s3-key]). That layout is read from the source code but not observed. A second implementation, `s3_v2`, was not examined. Other integrations send the payload to databases or observability services. The synthetic profile's `schema` field has no counterpart, so a file carries no format marker.

**What the payload supplies.**

| Information | Where it is | Observed behavior |
| --- | --- | --- |
| Call identity | `litellm_call_id` (a UUID); `id` is the response id on success and repeats the call id on failure | Present on every call. The proxy takes a client's `x-litellm-call-id` header as the call id ([source][ll-call-id]). A request refused during authentication is logged under a new call id instead ([source][ll-refusal-call-id]), so its payload cannot be joined to the client's request by any id the client sent. |
| Time | `startTime`, `endTime` | Unix epoch seconds as floating-point numbers, with no time zone. |
| Outcome | `status` (`success` or `failure`); `error_information` | A failure carries `error_code`, `error_class` and a normalized error. A provider failure also carries `error_provider_request_id` ([source][ll-error-request-id]). |
| Provider, model and route | `custom_llm_provider` (`bedrock`); `model` (`bedrock/<id>` through the proxy, `invoke/<id>` for the SDK's InvokeModel route); `model_group` (the proxy's model name); `api_base` | The Bedrock model id or inference profile id is embedded in `model`. The Bedrock API route shows as the last path segment of `api_base` (`/converse` or `/invoke`), which is empty when the proxy refuses a call before dispatch. |
| Provider request id | `hidden_params.additional_headers["llm_provider-x-amzn-requestid"]` on success; `error_information.error_provider_request_id`, and an unprefixed `x-amzn-requestid` header, on a provider failure | Only as a passed-through HTTP response header, which LiteLLM prefixes with `llm_provider-` ([source][ll-provider-headers]). It is absent when the proxy refuses a call before dispatch. |
| AWS account and region | Not present | The only trace is the host in `api_base`, which for real endpoints names the region but never the account. |
| Tokens | `prompt_tokens`, `completion_tokens`, `total_tokens`; detail in `metadata.usage_object` (`cache_read_input_tokens`, `cache_creation_input_tokens`, `prompt_tokens_details.text_tokens`) | On the Converse route, `prompt_tokens` **includes** cached tokens: LiteLLM adds Bedrock's `cacheReadInputTokens` and `cacheWriteInputTokens` to `inputTokens` and keeps the uncached count as `text_tokens` ([source][ll-converse-usage]). Bedrock reported 40 input, 1,000 cache-read and 200 cache-write tokens, and LiteLLM logged `prompt_tokens` 1240. A cache count Bedrock omits is logged as 0 ([source][ll-usage-count]), so a logged 0 means zero or not reported. A failure logs zero tokens. |
| Authenticated caller | `metadata.user_api_key_hash`, `user_api_key_alias`, `user_api_key_team_id`, `user_api_key_team_alias`, `user_api_key_auth_metadata` | Set from the virtual key that authenticated the call ([source][ll-key-metadata]). `user_api_key_auth_metadata` holds the metadata an administrator set on the key, with the team's metadata merged in. In the capture the key was created with `application_id: support-assistant`, and that value is logged there. The refusal's payload carried the key's metadata without the team's. A master-key call has the hash `litellm_proxy_master_key` and no alias. |
| Caller-declared data | `metadata.requester_metadata` (the request's `metadata` body and its HTTP headers); `request_tags`; `end_user` | Whatever the caller sent, kept apart from the key's metadata. In the capture the caller declared `application_id: declared-by-caller`, which is logged only here. Nothing shows it is true. |
| Trace | `trace_id` | The W3C trace id from an incoming `traceparent` header ([source][ll-traceparent]), or a random UUID. No span id is logged. The refused request was logged with a random trace id although it sent a `traceparent`. |
| Cost | `response_cost` | LiteLLM's own float estimate, 0.0 for models missing from its price map. |

**What the current parser does with them.** All eleven payloads, five from the proxy and six from the SDK, were rejected with `missing_field` on `start_time`. The synthetic profile's flat fields do not exist in the real payload:

- `deployment_id`, `event_id` and `start_time`;
- `provider_account_id`, `provider_region` and `provider_request_id`;
- the `usage` object;
- `metadata.application_id_source`.

**Differences from the synthetic profile.**

- **Structure and names.** The profile is a flattened stand-in, and the real payload is nested and named differently.
- **Account and region.** The payload never states the AWS account. Consolidation needs account, region and provider request id on both sides of a request, so the gateway's account and region would have to be declared for each gateway deployment rather than read from the record. The region could instead be taken from the endpoint host.
- **Cached tokens are double counted if mapped naively.** On the Converse route, `prompt_tokens` includes cache-read and cache-write tokens, while the canonical observation treats input and cache tokens as separate quantities. Mapping `prompt_tokens` to input tokens, as the synthetic profile does, would price the cached tokens twice and make every cached request disagree with the provider log. The uncached count can be recovered by subtracting the cache counts, or read from `text_tokens`, but only where this was observed: LiteLLM 1.111.1, Bedrock, the Converse route. The InvokeModel route was captured only without cache tokens, and other providers, routes and versions were not captured at all, so for them the uncached input stays unknown. LiteLLM's zero for an omitted cache count is indistinguishable from a real zero, so a logged zero cannot establish that no cached tokens were used.
- **No dispatch stage.** There is no `failure_stage`. The observed refusal before dispatch had an empty `api_base`, no provider request id and the error class `ModelAccessDeniedProxyException`, normalized to `403_MODEL_ACCESS_DENIED` ([class][ll-model-access], [code][ll-error-normalization]). The provider throttle had a provider request id. The current rule depends on explicit evidence of non-dispatch, so it would need a defined list of proxy-side refusals, specific to the LiteLLM version.
- **Failure tokens.** Failures log zero tokens. Zero cannot be told apart from "not recorded", so failure token counts should be treated as unknown.
- **Application identity.** The payload separates three kinds of ownership evidence, and they carry different weight:
  - **Governed key metadata.** `user_api_key_auth_metadata` comes from the virtual key and its team, set through the proxy's key management when the key is created or updated, never by the request. A field in it, such as `application_id`, is authenticated evidence only if the deployment governs that field: only trusted administrators may set it, it is set on every key, and team metadata, which the scenario capture showed overriding the key's value and supplying a value the key lacks, never sets it. Who may set key metadata depends on the deployment's key-management permissions.
  - **The key itself.** `user_api_key_hash` identifies the authenticated key. A deployment-scoped mapping from key to application, declared outside the payload, is authenticated evidence that does not depend on how metadata is merged.
  - **Labels and declarations.** The key alias and team alias are administrator-chosen labels that can be renamed. They are useful for display, not as identity. A caller's own `requester_metadata.application_id` is declared identity, weaker evidence, which matches the profile's existing distinction.
- **Floating-point cost.** `response_cost` is a float. It is ignored, as it is today.

**Retries, fallbacks, reused call ids and metadata.** A second capture, on 1 December 2026, sent ten requests through the proxy with router retries and a fallback configured. The stub logged every provider attempt with the request id it issued and the region in the attempt's SigV4 signature, so each payload could be compared with the attempts it describes. `tests/fixtures/source-samples/README.md` records its provenance. What it showed, for LiteLLM 1.111.1 and the cases sent only:

- **A call id is not one payload.** A request throttled twice and then answered made three provider attempts and two payloads, both under the client's call id. The first is a failure naming the first attempt's request id, written when that attempt failed. The second is a success naming the third attempt's request id, with its own, later `startTime`. The second attempt appears in no payload. A request throttled three times made three attempts and one failure payload, which names the first attempt, not the last.
- **A fallback changes the model group within one call id.** A request to a group whose deployment always fails made three attempts there and then one in the fallback group, signed for `us-west-2`. It produced a failure payload in the first group, naming its first attempt, and a success payload in the fallback group. The second and third attempts appear in no payload. Each payload's `model_group` and `model_id` describe the deployment of the attempt it names.
- **The counters do not count attempts.** The retried success carried `x-litellm-attempted-retries` 2, which matched its three attempts. The fallback success carried retries 0 and fallbacks 1, although four attempts were made. Failure payloads carry no counters.
- **A reused client call id is accepted.** Two separate requests sent with the same `x-litellm-call-id` both succeeded and were logged under that one call id, with different provider request ids and contents. LiteLLM neither refused nor renamed the second.
- **Team metadata overrides key metadata.** With `application_id` set to one value on the key and another on its team, `user_api_key_auth_metadata` carried the team's value. A key without the field, in that team, carried the team's value too. So the field shows administrator metadata after the merge, with no trace of which level set it.
- **Callers cannot set the authenticated fields.** A request body whose `metadata` contained `user_api_key_auth_metadata` was refused with HTTP 401 before any provider attempt. It was logged as a failure under a call id of LiteLLM's own, with `error_class` `ValueError`, an empty `error_code`, an empty `api_base` and the key's hash but no alias or key metadata. Caller-supplied `user_api_key_hash`, `user_api_key_alias` and `user_api_key_team_id`, in `metadata` or `litellm_metadata`, were not refused, changed none of the authenticated fields and appear nowhere in the payload. A caller's `application_id` in `metadata` appears only in `requester_metadata`, and under `litellm_metadata` it is not logged at all.
- **The deployment id is stable.** A deployment's `model_id` is the same in both captures for the same configuration, and it is present on failure payloads too.

**Canonical fields.** Every quantity the core needs has a canonical home:

- `litellm_call_id` maps to `source_record_id` and the observation identity;
- `startTime` maps to the request window;
- the provider request id maps to `provider_request_id`;
- tokens, once the cache is separated, map to the token fields;
- `user_api_key_hash` maps to `api_key_id`;
- an application named by a governed key-metadata field, or by a deployment-scoped key-to-application mapping, maps to `application_id_raw` as authenticated identity;
- the team id maps to `team_id_raw`;
- `trace_id` maps to `trace_id`;
- requester metadata maps to `request_metadata_json`, and a caller's own `application_id` remains declared identity.

Account and region have no source field and would come from a declaration. `span_id` and an authenticated `agent_run_id` have no source.

**Uncertain or unsupported.**

- **Not captured:** streaming responses, cache tokens on the InvokeModel route, the S3 or other storage integrations as actually written, load-balanced groups with several deployments, retries of errors other than a throttle or an unavailable service, and versions other than 1.111.1. Retries and fallbacks were captured only for the cases listed above, and nothing is generalized beyond them.
- **OpenTelemetry spans:** the span capture is incomplete, so the spans cannot yet be judged as a source.
- **Metadata merge:** observed once: the team's value wins over the key's for the same field. Whether this holds for every field and for nested values was not tested.
- **Real traffic:** whether real Bedrock responses always expose the `x-amzn-RequestId` header to LiteLLM is a property of Bedrock, which these captures cannot show.

**Compatibility shown:** local emitter observation, LiteLLM 1.111.1, Bedrock Converse and InvokeModel through mocked responses. The synthetic profile is not compatible with this output. The delivered-payload profile, `litellm-standard-logging-payload/1.111.1` (`docs/input-profiles.md` section 5.2), reads the proxy payloads of both captures in the reference callback's wrapper. Every committed payload has a tested outcome, including the six SDK payloads, which name no routed deployment and are refused. It does not read LiteLLM's own storage integrations, streamed calls, routes other than Converse or OpenTelemetry spans.

## 3. CUR 2.0 Data Exports

**Provenance and versions.** These pages were retrieved on 30 November 2026:

- the CUR 2.0 [table dictionary][cur2-table] and its column pages;
- the Data Exports [delivery][export-delivery] and [manifest][export-manifest] pages;
- the Data Exports API reference;
- the Bedrock [cost and usage report data][bedrock-cur-data] and [per-request metadata][bedrock-request-metadata] pages;
- two AWS blog posts on Bedrock cost attribution, [part 1][blog-granular] and [part 2][blog-part2];
- the AWS sample repository [sample-cur-iam-principal-bedrock-tracking][cur-iam-sample].

None of them contains an example data file or example rows. The [GetTable API reference][api-get-table] shows column descriptions only, the manifest page shows a manifest with no data, and the only Bedrock figures are aggregated query results in the two blog posts. CUR 2.0 has no schema version marker. Its columns are chosen by the export's SQL query and listed with types in each delivery's manifest.

**Packaging and encoding.** From the [delivery page][export-delivery] and the [manifest page][export-manifest]:

- **Formats:** gzip-compressed CSV or Parquet. The [S3 output configuration][api-s3-output] also accepts `ZIP` as a compression type.
- **Layout:** files are delivered under `{prefix}/{export}/data/BILLING_PERIOD=YYYY-MM/` as numbered chunks (`-00001`, `-00002` and so on), with a manifest under `metadata/` listing the data files and row count.
- **Undocumented:** the CSV header row, delimiter, quoting, character encoding and the written form of map columns.
- **Refreshes:** CUR 2.0 is refreshed "at least once a day" during the billing period, and may be updated "within the first two weeks after it ended". With the "overwrite" option, only the latest refresh is kept. With "create new export version", each refresh gets its own folder and manifest, identified by an `executionId`. The [finalized report page][cur-finalized] adds that a finalized month can still change for refunds, credits and support fees, which confirms that a final bill can be corrected.

**Columns.** All 23 columns the profile reads exist in CUR 2.0 under the same names.

- **Types:** usage amounts and costs are doubles, and rates are strings ([line item columns][cur2-line-item]).
- **Conditional columns:** `line_item_net_unblended_cost` "is only included in your report when your account has a discount in the applicable billing period" ([line item columns][cur2-line-item]). `line_item_resource_id` is added only by the `INCLUDE_RESOURCES` table configuration ([table dictionary][cur2-table]).
- **`resource_tags`:** a map of normalized tag keys ([resource tags columns][cur2-resource-tags]).
- **`identity_line_item_id`:** "unique in a given partition", with no guarantee across a delivery ([identity columns][cur2-identity]), which confirms that the profile was right to keep it out of identity.
- **Time grain:** each line's `identity_time_interval` is hourly or daily, depending on the export's `TIME_GRANULARITY` ([table dictionary][cur2-table], [identity columns][cur2-identity]).
- **No request identifier:** the [Bedrock CUR page][bedrock-cur-data] states that CUR "does not contain per-request line items": it aggregates Bedrock cost "by usage type, operation, and pricing/resource over an hour or a day", with no per-`requestId` identifier. Billing lines therefore cannot be joined to individual requests. That rules out a request-level join, not finer reconciliation: the same page recommends joining logs to CUR "at the model and usage-type grain". Reconciling a whole account and billing period at once is the current local simplification. As `docs/architecture.md` describes, the design reconciles at the finest grain both sources support, such as hourly lines by usage type, and `docs/implementation-status.md` records that as planned and not yet implemented.

**Differences from the synthetic profile.**

- **One revision is not one file.** A delivery is one or more compressed chunks plus a manifest. The profile reads one uncompressed CSV per revision. Parquet would need a new dependency.
- **Conditional columns break the header check.** A real export without discounts, or without resource ids, lacks a column the profile requires, so the whole file becomes one relevant rejection.
- **A second Bedrock product code.** AWS's [part 2 blog post][blog-part2] filters Bedrock costs on both `AmazonBedrock` and `AmazonBedrockService`, and the AWS sample [sample-cur-iam-principal-bedrock-tracking][cur-iam-sample] notes that the code "varies between accounts". The parser excludes `AmazonBedrockService` rows as another service. The rows would be listed among the exclusions, but the reconciliation would treat the bill as complete, and those charges would surface only as unexplained missing billed usage.
- **Marketplace models.** Some third-party Bedrock models are sold through AWS Marketplace and billed as Marketplace charges ([model product ids][bedrock-product-ids], [Bedrock FAQ][bedrock-faq]), and `bill_billing_entity` identifies Marketplace transactions ([bill columns][cur2-bill]). How those Bedrock rows look is undocumented. They may carry another product code, and would then be excluded the same way.
- **Line item types.** `Discount` and the subscription type are documented in the [CUR 2.0 line item columns][cur2-line-item], where the subscription type is spelled `FlateRateSubscription`, and in the [legacy CUR dictionary][cur-legacy-line-item], which spells it `FlatRateSubscription`. Both are missing from the charge-type table, so they become `other`. That is visible and safe. `EdpDiscount`, `PrivateRateDiscount`, `SppDiscount` and `DistributorDiscount` are in the table but appear in neither dictionary. The legacy dictionary says the `Discount` line item's name "may vary and require parsing based on the discount", which is the only documented basis for named discount types. Under AWS's discount automation, discounts sit in a `discount` map column instead of separate rows ([discount columns][cur2-discount], [table dictionary][cur2-table]).
- **Ownership evidence.** IAM principal tags are in a separate `tags` column ([tags column][cur2-tags]), and `line_item_iam_principal` holds the calling identity when the export enables it ([IAM principal cost allocation][iam-principal]). The profile reads neither.
- **Decimal and map forms.** How doubles are written in CSV is undocumented, so the profile's refusal of exponent notation might reject real amounts. The CSV form of `resource_tags` is also undocumented.

**The delivered-export profile.** `aws-cur2-bedrock/2026-11` (`docs/input-profiles.md`, section 6.2) answers the packaging and column differences above, and refuses, rather than guesses, what the documentation leaves open:

- **Delivery:** one execution's gzip CSV chunks are read together with its manifest, checked offline against the manifest's `executionId`, full `dataFiles` URIs, `BILLING_PERIOD` partition, `rowCount` and `columns`, and applied as one snapshot or not at all.
- **Columns:** an export's columns come from its query and table settings ([data query][export-query], [table dictionary][cur2-table]), so the net-cost, resource-id, billing-entity and discount columns are optional, and a missing one proves nothing.
- **Product codes:** both `AmazonBedrock` and `AmazonBedrockService` are in scope. Bedrock rows billed through `AWS Marketplace` are refused, because their shape is undocumented.
- **Discounts:** the [line item columns][cur2-line-item] define net unblended cost as the after-discount cost, but nothing documents the net value of a separate discount row, the sign of the discount columns, or when a net cell is empty. AWS's [Cloud Intelligence Dashboards guidance][cid-net] computes net cost with a fallback to unblended cost and counts discount rows as zero; that is a dashboard convention, not a statement of what the cells hold, so it is not applied. The profile accepts a discount row only when its exported net cost is exactly zero, refuses an empty net cell, and, without a net-cost column, accepts the bill only when no discount is visible, requiring review because the query may have left discounts out. Accounts in the discount automation program can switch to separate discount rows with the "manual discount format" ([creating a standard export][export-create]), which removes the discount columns.
- **Identity:** each row is identified by `identity_line_item_id` within its execution and partition. Because AWS documents the id as unique only within a partition ([identity columns][cur2-identity]), uniqueness is checked across the whole execution, and a repeated id rejects its in-scope rows.

The profile has been run only on synthetic executions built to this documentation, worked by hand in `tests/expected/cur-delivery.md`. The [manifest page's][export-manifest] example, committed as `tests/fixtures/source-samples/cur2/aws-docs-export-manifest.json`, has the shape the profile reads, but it describes a Parquet delivery with no data.

**Canonical fields.** Every column the profile maps has a canonical home, as `docs/input-profiles.md` section 6 lists. `bill_billing_entity`, `line_item_iam_principal` and the `tags` column have none today. `cost_allocation_tags_json` could hold the tags, but nothing marks a line as a Marketplace charge.

**Uncertain or unsupported.**

- **CSV details:** the dialect and header, the numeric precision and form, and the serialization of map columns.
- **Product codes:** which code appears for which models, and the shape of Marketplace rows.
- **Snapshots:** whether every export execution is a complete snapshot of the period.
- **Bedrock units:** the Bedrock `pricing_unit` values, and what `line_item_resource_id` holds for Bedrock.
- **Contradictory documentation:** the [per-request metadata page][bedrock-request-metadata] states that neither CUR version "includes a per-request identifier on its line items", and elsewhere suggests joining logs to CUR "on `requestId`", a column CUR does not have.

**Compatibility shown:** official documentation only. Column names and types are compatible, and the delivered-export profile accepts the conditional columns as optional. Row-level compatibility is not shown, and validation against a real export remains a gap: the CSV conventions of section 6.2 of the input profiles are assumptions until a real chunk is seen.

## 4. What Remains Unverified

These gaps stay open until a sanitized real export is available:

- **Real exports for every source.** No Bedrock log, CUR file or LiteLLM log from a real account has been examined.
- **Bedrock:** how logs represent cached requests and failed calls, which model-id forms real logs use, and whether every delivered file is newline-delimited JSON as the AWS sample is.
- **CUR:** the CSV dialect, the amount forms, the product codes, Marketplace rows, the snapshot behavior, the net value of discount rows, when net cells are empty, and whether `identity_line_item_id` is in practice unique across an execution.
- **LiteLLM:** whether real Bedrock responses expose the request id, cache tokens on routes other than Converse, the metadata merge order, and the storage integration files as written.

## 5. Sources

AWS pages were retrieved on 30 November 2026, and the data query, standard export and dashboard guidance pages on 1 December 2026. LiteLLM links point to tag `v1.111.1`, commit `5da7b2353e560e137bfff716fa7247692fed7883`. Sample repository links point to the commit retrieved.

### Bedrock

- [Model invocation logging][bedrock-logging]
- [Per-request metadata tagging][bedrock-request-metadata]
- [Model distillation data preparation, option 2][bedrock-distillation]
- [Prompt caching][bedrock-prompt-caching]
- [Understanding your Amazon Bedrock Cost and Usage Report data][bedrock-cur-data]
- [Model access product ids][bedrock-product-ids], [Bedrock FAQ][bedrock-faq]
- [aws-samples/sample-log-lake-for-compliance, the sample log file][log-lake-sample]
- [aws-samples/sample-bedrock-invocation-analytics, log format notes][invocation-analytics-sample]

### CUR 2.0 and Data Exports

- [CUR 2.0 table dictionary][cur2-table], [bill columns][cur2-bill], [line item columns][cur2-line-item], [identity columns][cur2-identity], [resource tags columns][cur2-resource-tags], [discount columns][cur2-discount], [tags column][cur2-tags]
- [Export delivery][export-delivery], [manifest][export-manifest], [data query][export-query], [creating a standard export][export-create], [GetTable API reference][api-get-table], [S3 output configuration][api-s3-output]
- [Cloud Intelligence Dashboards: net amortized cost][cid-net]
- [Viewing your finalized report][cur-finalized], [legacy line item columns][cur-legacy-line-item]
- [Using IAM principal for cost allocation][iam-principal]
- [AWS blog: granular cost attribution for Amazon Bedrock][blog-granular], [part 2 with Athena and CUDOS][blog-part2]
- [aws-samples/sample-cur-iam-principal-bedrock-tracking][cur-iam-sample]

### LiteLLM 1.111.1

- [`StandardLoggingPayload`][ll-payload]
- [Converse usage transform][ll-converse-usage] and [cache count default][ll-usage-count]
- [Provider header prefix][ll-provider-headers], [`error_provider_request_id`][ll-error-request-id]
- [Client call id][ll-call-id], [call id for refusals during authentication][ll-refusal-call-id], [trace id from `traceparent`][ll-traceparent]
- [Key and team metadata in the payload][ll-key-metadata]
- [`ModelAccessDeniedProxyException`][ll-model-access], [`403_MODEL_ACCESS_DENIED`][ll-error-normalization]
- [S3 object key][ll-s3-key]

[bedrock-logging]: https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html
[bedrock-request-metadata]: https://docs.aws.amazon.com/bedrock/latest/userguide/cost-mgmt-request-metadata.html
[bedrock-distillation]: https://docs.aws.amazon.com/bedrock/latest/userguide/distillation-data-prep-option-2.html
[bedrock-prompt-caching]: https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html
[bedrock-cur-data]: https://docs.aws.amazon.com/bedrock/latest/userguide/cost-mgmt-understanding-cur-data.html
[bedrock-product-ids]: https://docs.aws.amazon.com/bedrock/latest/userguide/model-access-product-ids.html
[bedrock-faq]: https://aws.amazon.com/bedrock/faqs/
[log-lake-sample]: https://github.com/aws-samples/sample-log-lake-for-compliance/blob/8dd5720d4b731854a617b5d164f694ff6751b140/log_lake/deploy_from_here/demo_data/bedrock/20250618T191959438Z_14e8eb987f077da5_bedrock_invocation_log.json.gz
[invocation-analytics-sample]: https://github.com/aws-samples/sample-bedrock-invocation-analytics/blob/9ad4766497a1ec5a63b6da4411710ba42f43c8cb/docs/bedrock-invocation-log-format.md
[cur2-table]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html
[cur2-bill]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-bill.html
[cur2-line-item]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
[cur2-identity]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-identity.html
[cur2-resource-tags]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-resource-tags.html
[cur2-discount]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-discount.html
[cur2-tags]: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-tag-columns.html
[export-delivery]: https://docs.aws.amazon.com/cur/latest/userguide/dataexports-export-delivery.html
[export-manifest]: https://docs.aws.amazon.com/cur/latest/userguide/dataexports-manifest.html
[export-query]: https://docs.aws.amazon.com/cur/latest/userguide/dataexports-data-query.html
[export-create]: https://docs.aws.amazon.com/cur/latest/userguide/dataexports-create-standard.html
[cid-net]: https://docs.aws.amazon.com/guidance/latest/cloud-intelligence-dashboards/net-amortized-cost.html
[api-get-table]: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_DataExports_GetTable.html
[api-s3-output]: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_DataExports_S3OutputConfigurations.html
[cur-finalized]: https://docs.aws.amazon.com/cur/latest/userguide/view-finalized-cur.html
[cur-legacy-line-item]: https://docs.aws.amazon.com/cur/latest/userguide/Lineitem-columns.html
[iam-principal]: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/iam-principal-cost-allocation.html
[blog-granular]: https://aws.amazon.com/blogs/machine-learning/introducing-granular-cost-attribution-for-amazon-bedrock/
[blog-part2]: https://aws.amazon.com/blogs/machine-learning/part-2-amazon-bedrock-cost-attribution-with-amazon-athena-and-cudos/
[cur-iam-sample]: https://github.com/aws-samples/sample-cur-iam-principal-bedrock-tracking/blob/6c56fabc47679fb875e141593d91c7dbb43dc85e/manual_setup.md
[ll-payload]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/types/utils.py#L3963
[ll-converse-usage]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/llms/bedrock/chat/converse_transformation.py#L2664-L2712
[ll-usage-count]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/llms/bedrock/chat/converse_transformation.py#L2625-L2640
[ll-provider-headers]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/litellm_core_utils/core_helpers.py#L774
[ll-error-request-id]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/litellm_core_utils/litellm_logging.py#L8229
[ll-call-id]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/proxy/common_request_processing.py#L427-L430
[ll-refusal-call-id]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/proxy/utils.py#L4567-L4572
[ll-traceparent]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/proxy/litellm_pre_call_utils.py#L215-L226
[ll-key-metadata]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/proxy/litellm_pre_call_utils.py#L2220-L2257
[ll-model-access]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/proxy/_types.py#L4096
[ll-error-normalization]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/litellm_core_utils/error_normalization.py#L37
[ll-s3-key]: https://github.com/BerriAI/litellm/blob/5da7b2353e560e137bfff716fa7247692fed7883/litellm/integrations/s3.py#L325-L343
