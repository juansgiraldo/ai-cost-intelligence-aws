# Worksheet: Scenario `delivered-litellm-gateway`

**What it shows.** The gateway evidence arrives as LiteLLM 1.111.1 logging payloads, written by the reference callback, from two gateway deployments. Each deployment has its own trusted declaration:

- **`litellm-east`** owns requests through governed administrator metadata.
- **`litellm-keys`** owns requests through an explicit key-to-application mapping.

A payload states neither account nor region. Each attempt therefore takes them from the routed deployment it names. A call that LiteLLM refused before dispatch is excluded, and a caller's own declaration of a different application does not decide ownership. The provider logs are gzip-compressed Bedrock invocation logs, so both evidence sources are in delivered formats. The figures equal those of `gateway-disagrees-bill-matches` without its disagreement: the estimate matches the bill, and nothing requires review.

This worksheet derives every figure in `delivered-litellm-gateway.json` by hand from the files in `examples/scenarios/delivered-litellm-gateway/` and the rules in `docs/input-profiles.md`, sections 4.2 and 5.2. No figure was produced by running project code. Amounts are USD and exact. Every file is synthetic. The payloads follow the layout of the committed LiteLLM capture, with fictional keys, hashes, call ids, request ids and addresses, and none comes from a real gateway.

**Scope.** AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), as of 2026-11-05T00:00:00Z. Required metrics: input and output tokens. Tolerances: absolute 0.01, relative 0.01. Monetary unit 0.01.

**Rates**, per 1,000,000 tokens, valid from 2026-01-01 with no end: `small-input-2026-01` 1.00 and `small-output-2026-01` 4.00, both for `synthetic-text-small`. The catalog lists the gateway model name `bedrock/synthetic.text-small-v1:0`.

**Gateway declarations.** Both use LiteLLM version 1.111.1, and each declares one routed deployment, model group `text-small`, in account 123456789012 and `us-east-1`:

| Source | Namespace | Routed `model_id` | Application identity |
| --- | --- | --- | --- |
| `litellm-east` | `litellm-east` | `ee6840ab…7c86a` | `admin_metadata`, field `application_id` |
| `litellm-keys` | `litellm-keys` | `013b87e9…b92ca` | `key_mapping` |

**Ownership references.** `own-001` maps the authenticated application identity `support-assistant` to support-assistant. `own-002` maps the key `api_key:litellm-keys/a740cb17…16c40d` to contract-analyzer. `own-003` maps the caller declaration `declared_application_id=contract-analyzer` to contract-analyzer.

**Evidence.**

| Record | File and line | Content |
| --- | --- | --- |
| Provider R1 | `bedrock/invocations-2026-10.jsonl.gz` line:1 | request `...0001`, 2026-10-06T10:00:00Z, the gateway's role, 100,000 in, 25,000 out |
| Provider R2 | the same, line:2 | request `...0002`, 2026-10-20T15:30:00Z, the gateway's role, 200,000 in, 50,000 out |
| Gateway R1 | `litellm/east-2026-10.jsonl` line:1 | success; `startTime` 1791280799.7; deployment `ee6840ab…`, group `text-small`; provider request `...0001`; `prompt_tokens` 100000, `completion_tokens` 25000, cache counts 0, `text_tokens` 100000; key `af405060…` whose metadata names `support-assistant`; the caller declares `contract-analyzer` |
| Refusal | `litellm/east-2026-10.jsonl` line:2 | failure; `startTime` 1791792900.25; group `text-large`, deployment `db96a52c…`, which the gateway does not declare; `ModelAccessDeniedProxyException`, code 403, empty `api_base` and provider, no provider request id |
| Gateway R2 | `litellm/keys-2026-10.jsonl` line:1 | success; `startTime` 1792510199.5; deployment `013b87e9…`, group `text-small`; provider request `...0002`; `prompt_tokens` 200000, `completion_tokens` 50000, cache counts 0, `text_tokens` 200000; key `a740cb17…` with no governed field |

One billing revision, `cur-2026-10-final`, declared complete and final, written in the v2 form with one file and no URI. It holds 300000 input tokens at 0.30 and 75000 output tokens at 0.30, both invoiced.

## Contents

1. [Evidence](#1-evidence)
2. [Consolidation](#2-consolidation)
3. [Pricing and Ownership](#3-pricing-and-ownership)
4. [Billing, Comparison and Allocation](#4-billing-comparison-and-allocation)

## 1. Evidence

- **W1.** The 2 provider lines decompress, are valid and in scope: 2 records, 2 accepted, 0 excluded, 0 relevant rejections, complete. Neither states a cache count. → `evidence.usage_sources.bedrock-invocation-logs.*`
- **W2.** Gateway R1 is a success. 1791280799.7 epoch seconds is 2026-10-06T09:59:59.700000Z, inside October. Its deployment is declared, in account 123456789012, so it is placed in `us-east-1`, and its group `text-small` agrees. It names provider request `...0001`. Its route is `converse`, and its endpoint host names `us-east-1`, the declared region. The prompt count 100000 equals the uncached 100000 plus cache counts 0 and 0, so input is 100000. The cache counts are 0, which is unknown, not measured. Output is 25000.
- **W3.** The refusal is a failure matching the verified signature: `ModelAccessDeniedProxyException` with code 403, an empty `api_base` and provider, a failed provider status and no provider request id. It is excluded as `stopped_before_dispatch` before placement, so its undeclared deployment costs nothing. `litellm-east`: 2 records, 1 accepted, 1 excluded, 0 relevant rejections, complete. → `evidence.usage_sources.litellm-east.*`, `evidence.excluded.refusal`
- **W4.** Gateway R2 is accepted like R1, in the `litellm-keys` deployment: input 200000, output 50000, cache unknown. `litellm-keys`: 1 record, 1 accepted, 0 excluded, 0 relevant rejections, complete. Usage is complete. → `evidence.usage_sources.litellm-keys.*`, `evidence.usage_complete`
- **W5.** Deduplication receives 2 + 1 + 1 = 4 observations. Each gateway identity is its namespace, call id and provider request id, so all 4 are distinct: 4 kept, 0 replays, 0 conflicts. → `evidence.deduplication.*`

## 2. Consolidation

- **W6.** Each gateway attempt carries the account 123456789012, region `us-east-1` and request id of one provider record, so each pair is one request. The compared fields are those known on both sides: request count, input and output tokens, canonical model and model channel. Neither side has a known cache count, and the provider log states no error count.
- **W7.** R1: 100000 and 25000 on both sides, the same model: `correlated`. R2: 200000 and 50000 on both sides: `correlated`. 2 requests, 2 correlated, none unresolved. → `requests.*.consolidation_status`, `evidence.consolidation.*`

## 3. Pricing and Ownership

- **W8.** R1 is 100,000 × 1.00 ÷ 1,000,000 = 0.10 plus 25,000 × 4.00 ÷ 1,000,000 = 0.10, so 0.20. R2 is 0.20 + 0.20 = 0.40. Both are priced, and the estimate is 0.60. → `requests.*.estimate`, `estimates.*`
- **W9.** R1's evidence has three classes:
  - authenticated application identity `support-assistant`, from the governed metadata field;
  - the key `litellm-east/af405060…`, which no mapping names;
  - the caller's declaration `contract-analyzer`, which `own-003` maps.

  The strongest class with a matching mapping decides: application identity, through `own-001`. R1 is attributed to support-assistant, and the weaker declaration does not create a conflict. → `requests.R1.ownership`
- **W10.** R2's deployment declares `key_mapping`, so it carries no application identity. Its key `litellm-keys/a740cb17…` matches `own-002` in the `provider_project` class. R2 is attributed to contract-analyzer. 2 attributed, 0 unattributed, 0 in conflict. → `requests.R2.ownership`, `ownership.*`

## 4. Billing, Comparison and Allocation

- **W11.** The revision supersedes nothing and is position 1. It has 2 records, 2 accepted, 0 excluded, 0 relevant rejections, and is complete, applied and active. Its 2 invoiced lines are `final`, and it replaced nothing. In the v2 report its line identity is `charge_grain`, and it has no delivery checks, cost basis or charge comparison. The active cost basis is unknown, because the bill is synthetic. → `billing.*`
- **W12.** Actual usage cost 0.30 + 0.30 = 0.60, and the total is 0.60. The period is `compared`: variance 0.60 − 0.60 = 0, percent 0, `matched`. Identified 0, unclassified 0, residual 0. No reason applies, so review is not required. → `financial.*`, `review.*`
- **W13.** The pooled allocation weights support-assistant 0.20 and contract-analyzer 0.40, total 0.60. Each 0.30 line divides into contract-analyzer 0.20 and support-assistant 0.10. Totals: contract-analyzer 0.40 and support-assistant 0.20. Allocated 0.60, unallocated 0. → `allocation.*`
