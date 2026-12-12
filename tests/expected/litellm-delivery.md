# Worksheet: LiteLLM Logging Payloads

This worksheet derives by hand the expected outcomes of the LiteLLM payload profile, `litellm-standard-logging-payload/1.111.1`, which `docs/input-profiles.md` section 5.2 defines. W1 to W13 concern the committed captures in `tests/fixtures/source-samples/litellm/`, read unchanged. W14 to W41 concern copies of a captured payload altered in code by `tests/unit/test_parsers_litellm_payload.py`. W42 to W48 concern the packaged demo, whose gateway events `tests/integration/test_litellm_delivery.py` rewrites as payloads. Every altered or rewritten record is synthetic. The captures are local emitter observations against a stand-in for Bedrock, never real traffic.

Unless stated otherwise, the declared gateway has namespace `capture-proxy`, version 1.111.1 and the governed field `application_id` of the administrator metadata. Its four routed deployments are all in account 123456789012:

| Routed `model_id` | Model group | Region |
| --- | --- | --- |
| `77c237f3…` | `claude-haiku` | `us-east-1` |
| `dd58746d…` | `claude-haiku-us-profile` | `us-east-1` |
| `438248c5…` | `claude-primary` | `us-east-1` |
| `ef9a8980…` | `claude-backup` | `us-west-2` |

The first capture is judged in November 2026 and the scenario capture in December 2026, the months they were recorded in.

## Contents

1. [The Committed Captures](#1-the-committed-captures)
2. [Exact Timestamps and the Wrapper](#2-exact-timestamps-and-the-wrapper)
3. [Placement and Support](#3-placement-and-support)
4. [Failures and Refusals](#4-failures-and-refusals)
5. [Tokens and Ownership](#5-tokens-and-ownership)
6. [Attempt Identity](#6-attempt-identity)
7. [The Demo as Payloads](#7-the-demo-as-payloads)
8. [Exact Arithmetic and Invalid Values](#8-exact-arithmetic-and-invalid-values)

## 1. The Committed Captures

- **W1.** First capture, line 1, success: placed by `77c237f3…` in `us-east-1`. Its provider request is `62eb5956…`. The prompt count 150 equals the uncached 150 plus cache counts 0 and 0, so input is 150 and output 32. Both cache counts are logged 0, so both are unknown. `startTime` 1796066847.529946 is 2026-11-30T19:27:27.529946Z. Its application is `support-assistant`, from the governed field. Its key id is `capture-proxy/69e2dc3c…`. The caller's `declared-by-caller` is kept only as a declaration.
- **W2.** Line 2: 1240 = 40 + 1000 + 200, so input is 40, cache-read 1000, cache-write 200, output 32.
- **W3.** Line 3, a throttled failure, names provider request `5fe3ec02…` in both the error and the unprefixed header, which agree. It is accepted as an attempt with error count 1, and its tokens are unknown.
- **W4.** Line 4 matches the `ModelAccessDeniedProxyException` signature, with code 403, empty `api_base` and provider, a failed provider status and no provider request id. It is excluded as `stopped_before_dispatch`.
- **W5.** Line 5, the master key: the hash `litellm_proxy_master_key` is shared, so there is no key id, application or team. Input is 150.
- **W6.** Scenario capture, retry that succeeds, lines 1 and 2: a failure naming one provider request and a success naming another, under one call id. Each is accepted on its own evidence, with distinct identities. The success's retry counter, 2, is kept as reported and decides nothing.
- **W7.** Retries exhausted, line 3: one failure, accepted with error count 1.
- **W8.** Fallback, lines 4 and 5: the failure is placed by `438248c5…` in `us-east-1`, and the success by `ef9a8980…` in `us-west-2`.
- **W9.** Reused call id, lines 6 and 7: two successes under one call id, with distinct identities from their distinct provider requests.
- **W10.** Lines 8, 9, 11 and 12 carry `team-set-app` in the merged metadata, so that is their application. Line 11's caller declared `caller-declared-app`, which is kept as a declaration. Line 12 sent it under `litellm_metadata`, which LiteLLM does not log, so nothing is declared. No `caller-supplied` value reaches any observation.
- **W11.** Line 10 matches the `ValueError` signature, with an empty code and the message beginning `Rejected Request: user_api_key_auth_metadata is not allowed in request body`. It is excluded. The scenario capture totals 11 accepted, 1 excluded and 0 rejected.
- **W12.** The six SDK payloads have an empty `model_id`, so none can be placed: six `invalid_field` rejections on `model_id`. The SDK is not proxy traffic.
- **W13.** Under `key_mapping`, every scenario-capture observation has no application identity. Each keeps its key id `capture-proxy/<hash>`.

## 2. Exact Timestamps and the Wrapper

- **W14.** The digits are converted exactly: 1796066847.529946 gives …27.529946, 1796066847 gives …27, and 1796066847.5 gives …27.500000. The window start and end are equal.
- **W15.** A seventh fractional digit, exponent notation, a negative value, a string, `true` and `NaN` are each an `invalid_field` rejection on `startTime`. None is rounded or coerced.
- **W16.** Line 1 judged in December lies outside the period: excluded.
- **W17.** These are each rejected:
  - an extra wrapper member, a bare payload without the wrapper, and a `failure` callback on a `success` payload are `wrong_record_type`;
  - a status other than success or failure is `invalid_field`.

## 3. Placement and Support

- **W18.** A gateway declaring only `ef9a8980…` cannot place line 1, so it is an `invalid_field` rejection on `model_id`.
- **W19.** Line 1 with group `claude-backup` disagrees with its deployment's `claude-haiku`, so it is an `invalid_field` rejection on `model_group`.
- **W20.** A deployment declared in account 999999999999 places line 1 elsewhere, so it is excluded as `other_account`.
- **W21.** Region cross-checks:
  - an endpoint host `bedrock-runtime.us-west-2.amazonaws.com` contradicts the declared `us-east-1`, so it is an `invalid_field` rejection on `api_base`;
  - `bedrock-runtime.us-east-1.amazonaws.com` agrees;
  - a VPC endpoint host is not interpreted, so line 1 stays in `us-east-1`.
- **W22.** Each of these is a relevant rejection:
  - the `invoke` route: `unsupported_route`;
  - call type `aembedding`: `unsupported_call_type`;
  - `stream` true, or `model_parameters.stream` true: `unsupported_streaming`;
  - `cache_hit` true: `unsupported_response_cache_hit`.

## 4. Failures and Refusals

- **W23.** The throttled failure with a logged prompt count of 12 still has unknown tokens, and error count 1.
- **W24.** The failure with its unprefixed header naming another request id is an `invalid_field` rejection.
- **W25.** The access-denied refusal naming a provider request id is `contradictory_dispatch`.
- **W26.** The refusal is no longer excluded once any of these is altered: a dispatched `api_base`, another class, code 429, or a `ValueError` with another message. With no provider request id, each becomes `failure_without_provider_request`.
- **W27.** Scenario capture line 10, alone, is excluded (W11).
- **W28.** A success without the prefixed provider request id header is a `missing_field` rejection on that header.

## 5. Tokens and Ownership

- **W29.** P is the prompt total, R and W the cache-read and cache-write counts, and T the uncached text count:

  | P | R | W | T | Input | Cache-read | Cache-write |
  | --- | --- | --- | --- | --- | --- | --- |
  | 1240 | 1000 | 200 | 40 | 40 | 1000 | 200 |
  | 150 | 0 | 0 | 150 | 150 | unknown | unknown |
  | 1240 | 1000 | 0 | 240 | 240 | 1000 | unknown |
  | 150 | absent | 0 | 150 | unknown | unknown | unknown |
  | 150 | 0 | 0 | absent | unknown | unknown | unknown |
  | 0 | 0 | 0 | 0 | unknown | unknown | unknown |

- **W30.** Input is never P, and a logged 0 never becomes a measured zero.
- **W31.** 1240 against 50 + 1000 + 200 = 1250 is `inconsistent_token_counts` on `prompt_tokens`.
- **W32.** A `usage_object` completion count of 31 against the top-level 32 is `inconsistent_token_counts` on the `usage_object` copy.
- **W33.** A completion count of 0 is unknown. A completion count written `32.0` is `invalid_quantity`.
- **W34.** Changing `response_cost` changes neither the identity nor the content: the two observations are one, with no conflict.
- **W35.** A governed field that is absent, empty, a number or padded with spaces gives no application identity, and nothing else is substituted.
- **W36.** A caller's `application_id` that is an object is ignored: the record is accepted, with its governed application and no declaration.
- **W37.** A retry counter of 5 is kept as `"5"`, and a counter `"two"` is an `invalid_field` rejection.

## 6. Attempt Identity

- **W38.** Line 1's identity is `litellm_usage_id` over the namespace `capture-proxy` and the event `["b3086b51…","62eb5956…"]`, the call id and provider request id. Another namespace gives another identity.
- **W39.** The scenario capture split into two files, each in reverse order, gives the same 11 identities with the same contents and 1 exclusion. Only lineage differs.
- **W40.** Line 1 delivered in two files is one observation and one replay.
- **W41.** Line 1 and a copy with input 160 share one identity with different content: a conflict, and nothing is accepted for that identity.

## 7. The Demo as Payloads

- **W42.** The six gateway events become payloads in the captured layout, keeping every value:
  - epoch times exactly equal to their ISO times;
  - provider request ids as the prefixed header;
  - counts in both places, with cache counts 0 and text counts equal to the prompt counts;
  - the application in the administrator metadata;
  - deployments `text-small` and `text-large` in `us-east-1`, declared in account 123456789012.

  Every figure and review reason equals the demo's, including the demo's `consolidation_discrepancy` and `usage_variance_outside_tolerance`. So do every consolidation status, estimate and ownership result, and the allocation totals.
- **W43.** The gateway source has 5 accepted observations and 1 excluded as `other_provider`, the OpenAI call, as in the demo. Every cache count is unknown, and every observation carries its application.
- **W44.** The v2 report states the gateway's namespace, its routed deployments and its identity source, and the Markdown says they are declarations the evidence cannot verify. The Bedrock source carries no gateway entry.
- **W45.** The payloads split into two files, each in reverse order, give the same figures, requests and identities.
- **W46.** One payload delivered again in a third file adds one replay to the demo's existing replay, with no conflict and the same figures.
- **W47.** Each of these is a manifest error naming its field:
  - a missing gateway, or a gateway on another profile;
  - version 1.111.2;
  - a namespace equal to a routed id;
  - no routed models;
  - an invalid region;
  - `admin_metadata` without a field, or `key_mapping` with one;
  - an unknown source;
  - two sources sharing a namespace;
  - the profile under manifest v1.
- **W48.** The command runs the rewritten demo twice with byte-identical outputs, and the run manifest lists the payload file as evidence.

## 8. Exact Arithmetic and Invalid Values

- **W49.** The conversion is integer arithmetic on the validated digits. 1796066847.529946 splits into 1796066847 seconds and 529946 microseconds, giving 2026-11-30T19:27:27.529946Z. This holds under a Decimal context of 3 digits with rounding and inexactness trapped, which would have rounded the fraction to 0.530, and the caller's context is left as it was.
- **W50.** The latest moment a timestamp holds is 9999-12-31T23:59:59.999999Z, which is 253402300799.999999 epoch seconds. That value is a valid timestamp, excluded as outside the period. These are `invalid_field` rejections on `startTime`:
  - 253402300800;
  - 253402300800.000001;
  - a 5,000-digit whole part with a fraction, whose length alone shows it is too late.

  A 5,000-digit integer literal is refused earlier, by the JSON reader, as `unreadable_record`.
- **W51.** `http://[invalid/converse` and `https://[::1/model/x/converse` are not valid URLs: `invalid_field` rejections on `api_base`.
- **W52.** A file holding a too-late payload, the valid line 1 and a malformed-URL payload keeps line 1 as its only observation. The two others are relevant rejections on their own fields, so the source is not complete.
- **W53.** The demo's payload file with those two payloads added is published by the command with exit status 0. The gateway source keeps its 5 observations, records 2 relevant rejections on `startTime` and `api_base`, and is incomplete. Usage is incomplete, and review requires `usage_incomplete`.
- **W54.** A governed field name that contains a backtick, a line break before `# Injected heading`, or `<b>bold</b> ## not a heading | cell` is rendered with every Markdown and HTML character escaped and the line break as a space. It stays on the declaration's one line, readable, and creates no heading, code span, table cell or HTML.
