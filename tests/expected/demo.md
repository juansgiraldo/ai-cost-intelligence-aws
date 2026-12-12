# Worksheet: Demo Scenario `demo-bedrock-2026-10`

This worksheet derives, by hand, every figure in `demo.json` from the files in `src/ai_cost_intelligence/demo_data/` and the rules in `docs/input-profiles.md`. It was written before any parser or runner existed, and no figure was produced by running project code. Each numbered line (W1, W2, ...) states one derivation and the `demo.json` path it fills. Amounts are USD and exact. No figure is rounded anywhere on this sheet.

The scenario covers the billing scope AWS Bedrock, payer 210987654321, source account 123456789012, billing period 2026-10-01T00:00:00Z (included) to 2026-11-01T00:00:00Z (excluded), currency USD, as of 2026-11-05T00:00:00Z. The required pricing metrics are input and output tokens. The absolute tolerance is 0.01 and the relative tolerance 0.01, which is 1 percent.

The rate card gives these prices, each per 1,000,000 tokens. Their validity windows are half-open, and none overlaps another for the same model and metric.

| Rate | Model | Metric | Price | Valid |
| --- | --- | --- | --- | --- |
| demo-small-input-2026-01 | synthetic-text-small | input | 0.80 | 2026-01-01 to 2026-10-20 |
| demo-small-input-2026-10-20 | synthetic-text-small | input | 0.60 | from 2026-10-20 |
| demo-small-output-2026-01 | synthetic-text-small | output | 4.00 | from 2026-01-01 |
| demo-large-input-2026-01 | synthetic-text-large | input | 3.00 | from 2026-01-01 |
| demo-large-output-2026-01 | synthetic-text-large | output | 15.00 | from 2026-01-01 |

---

## 1. Evidence

**Bedrock invocation logs.** File `a` holds 5 lines and file `b` holds 4 lines, so the source has 9 records.

- **W1.** `a` line:1 has the timestamp 2026-09-30T23:58:41Z, which is before the period start, so it is excluded as `outside_billing_period`. Its account is valid and in scope, so only its time proves it out of scope, which is positive evidence and therefore an exclusion, not a relevant rejection. → `evidence.excluded.bedrock-previous-month`
- **W2.** The other 8 lines are valid and in scope, so the source has 8 accepted, 1 excluded and 0 relevant rejections. It is declared complete and has no relevant rejection, so it is complete. → `evidence.usage_sources.bedrock-invocation-logs.*`
- **W3.** `b` line:1 is byte-for-byte identical to `a` line:3 (request ...0002). Both have the same identity (account, region and request id) and the same payload, so one is a replay. The deduplication core keeps the copy whose lineage sorts first. Both share `ingested_at` (the as-of), and the object URIs then decide: `...-a.jsonl` sorts before `...-b.jsonl`. It keeps `a` line:3, and `b` line:1 is the replay. → `evidence.replays.R2`

**LiteLLM gateway events.** The file holds 6 records.

- **W4.** Line:2 is a `custom_llm_provider` of `openai`, a valid value proving another provider, so it is excluded as `other_provider`. → `evidence.excluded.gateway-other-provider`
- **W5.** The other 5 lines are successful Bedrock events with account, region and provider request id present, so the source has 5 accepted, 1 excluded and 0 relevant rejections. It is complete. → `evidence.usage_sources.litellm-gateway.*`
- **W6.** Both usage sources are complete, so usage is complete. There are no relevant rejections anywhere. → `evidence.usage_complete`, `evidence.relevant_rejections`
- **W7.** Deduplication receives 8 + 5 = 13 observations. The gateway identities are all distinct event ids, and the only repeated provider identity is request ...0002 (W3). That gives 12 accepted, 1 replay and 0 conflicts. → `evidence.deduplication.*`

**CUR revisions.**

- **W8.** Provisional row:5 and final row:3 have the product code `AmazonS3`, which is valid and not Bedrock, so they are excluded as `other_service`. → `evidence.excluded.provisional-other-service`, `evidence.excluded.final-other-service`

## 2. Requests and Consolidation

The 7 accepted provider records are the 7 requests, R1 to R7, named by the last digit of their request id. Request ...0000 is the excluded record from W1. The 5 accepted gateway events carry the provider request ids of R1 to R5.

| Request | Provider record | Gateway record | Event time (provider) | Model | Input | Output | Gateway output |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R1 | a line:2 | line:1 | 2026-10-03T14:05:11Z | small | 150,000 | 32,000 | 32,000 |
| R2 | a line:3 | line:3 | 2026-10-09T09:42:37Z | small | 240,000 | 50,000 | 50,000 |
| R3 | a line:4 | line:4 | 2026-10-14T16:20:03Z | large | 40,000 | 16,000 | 15,200 |
| R4 | a line:5 | line:5 | 2026-10-18T11:11:48Z | large | 300,000 | 20,000 | 20,000 |
| R5 | b line:2 | line:6 | 2026-10-22T13:30:22Z | small | 500,000 | 100,000 | 100,000 |
| R6 | b line:3 | none | 2026-10-27T02:15:09Z | large | 200,000 | 20,000 | none |
| R7 | b line:4 | none | 2026-10-29T19:47:55Z | small | 100,000 | 35,000 | none |

The gateway's input tokens equal the provider's for R1 to R5. Both sides resolve to the same canonical model and model channel through the catalog.

- **W9.** R1, R2, R4 and R5 have one provider record and one gateway record with the same account, region and request id, and every compared field agrees. They are `correlated`, with no differing fields. → `requests.R1/R2/R4/R5.consolidation_status`, `differing_fields`
- **W10.** R3 has the same pairing, but its output tokens are 16,000 at the provider and 15,200 at the gateway. Only `output_tokens` differs, so it is a `discrepancy`. The provider record is primary, so 16,000 is priced. → `requests.R3.consolidation_status`, `requests.R3.differing_fields`, `requests.R3.gateway_output_tokens`
- **W11.** R6 and R7 have only a provider record, so each is `single_source` with the provider as primary. → `requests.R6/R7.consolidation_status`
- **W12.** That makes 7 groups: 4 correlated, 1 discrepancy, 2 single_source, and 0 unresolved, ambiguous or distinct_requests. With no conflicts (W7), `has_unresolved` is false. → `consolidation.*`

## 3. Pricing

Each component is tokens × price ÷ 1,000,000, at the rate valid at the provider event time. R1 and R2 are before 2026-10-20, so their small-model input uses 0.80. R5 and R7 are after it, so they use 0.60.

| Line | Request | Input: tokens × price ÷ 1,000,000 | Output: tokens × price ÷ 1,000,000 | Total | Paths |
| --- | --- | --- | --- | --- | --- |
| W13 | R1 | 150,000 × 0.80 = 0.12 | 32,000 × 4.00 = 0.128 | 0.12 + 0.128 = 0.248 | `requests.R1.input_amount`, `output_amount`, `estimate_total` |
| W14 | R2 | 240,000 × 0.80 = 0.192 | 50,000 × 4.00 = 0.2 | 0.192 + 0.2 = 0.392 | `requests.R2.*` |
| W15 | R3 | 40,000 × 3.00 = 0.12 | 16,000 × 15.00 = 0.24 | 0.12 + 0.24 = 0.36 | `requests.R3.*` |
| W16 | R4 | 300,000 × 3.00 = 0.9 | 20,000 × 15.00 = 0.3 | 0.9 + 0.3 = 1.2 | `requests.R4.*` |
| W17 | R5 | 500,000 × 0.60 = 0.3 | 100,000 × 4.00 = 0.4 | 0.3 + 0.4 = 0.7 | `requests.R5.*` |
| W18 | R6 | 200,000 × 3.00 = 0.6 | 20,000 × 15.00 = 0.3 | 0.6 + 0.3 = 0.9 | `requests.R6.*` |
| W19 | R7 | 100,000 × 0.60 = 0.06 | 35,000 × 4.00 = 0.14 | 0.06 + 0.14 = 0.2 | `requests.R7.*` |

- **W20.** Every request has both quantities and exactly one matching rate per metric, so all 7 are priced and 0 are incomplete. The estimated usage cost is 0.248 + 0.392 + 0.36 + 1.2 + 0.7 + 0.9 + 0.2 = 4.00. Summed in steps: 0.248 + 0.392 = 0.64; + 0.36 = 1.00; + 1.2 = 2.20; + 0.7 = 2.90; + 0.9 = 3.80; + 0.2 = 4.00. → `estimates.*`, `period.estimated_cost`

## 4. Billing

**Provisional revision** (`cur2-2026-10-v1`): 6 rows, of which 1 is excluded (W8) and 5 accepted. Every row has an empty invoice id, so all 5 lines are provisional. That is consistent with `declared_final: false`.

- **W21.** The provisional total is 0.792 + 0.868 + 1.62 + 0.840015 + 0.75 = 4.870015 (rows 1, 2, 3, 4 and 6). Summed in steps: 0.792 + 0.868 = 1.66; + 1.62 = 3.28; + 0.840015 = 4.120015; + 0.75 = 4.870015. → `billing.revisions.cur-2026-10-provisional.*`

**Final revision** (`cur2-2026-10-v2`): 7 rows, of which 1 is excluded (W8) and 6 accepted. Every row carries invoice SYN-INV-2026-10-0001, and the revision supersedes only a provisional revision, so all 6 lines are `final`, not `adjusted`. That is consistent with `declared_final: true`.

- **W22.** The chain is provisional (position 1) followed by final (position 2). Both are complete. The provisional revision is applied first, with expected head none. The final revision is applied next, with the provisional revision as its expected head, and becomes active. → `billing.revisions.*.chain_position`, `applied`, `previous_revision`, `superseded_by`, `billing.active_revision`
- **W23.** The provisional usage rows (rows 1 to 4) end at 2026-10-31T00:00:00Z, while the final usage rows end at 2026-11-01T00:00:00Z. The usage end is part of the line identity, so those 4 provisional lines have no counterpart in the final revision and are removed when it is applied. The fee row has the same grain in both revisions (usage 2026-10-01 to 2026-11-01, same product, usage type, operation, resource, region and unit), so it keeps its identity and is not removed. The credit exists only in the final revision. The shorter provisional window is a synthetic construction chosen to exercise line removal, not a model of how AWS revises usage windows. → `billing.revisions.cur-2026-10-final.removed_lines`
- **W24.** The active revision is declared final, so the run is final. It is not provisional, it does not adjust a final revision, and no later revision is incomplete. → `billing.is_final`, `provisional_billing`, `adjusts_final_revision`, `stale_active_revision`, `period.is_final`

| Line | Key | Row | Native type | Charge type | Quantity | Net amount (unblended; net column empty) |
| --- | --- | --- | --- | --- | --- | --- |
| W25 | small-input | row:1 | Usage | variable_usage | 990000 | 0.792 |
| W26 | small-output | row:2 | Usage | variable_usage | 217000 | 0.868 |
| W27 | large-input | row:4 | Usage | variable_usage | 540000 | 1.62 |
| W28 | large-output | row:5 | Usage | variable_usage | 56001 | 0.840015 |
| W29 | fee | row:6 | Fee | fee | 1 | 0.75 |
| W30 | credit | row:7 | Credit | credit | unknown | -1.00 |

- **W31.** The actual usage cost is 0.792 + 0.868 + 1.62 + 0.840015 = 4.120015. → `billing.actual_usage_cost`, `billing.charges_by_type.variable_usage`, `period.actual_usage_cost`
- **W32.** The actual total cost is 4.120015 + 0.75 + (-1.00) = 3.870015. → `billing.actual_total_cost`, `billing.revisions.cur-2026-10-final.total`, `period.actual_total_cost`

## 5. Period Comparison

- **W33.** Usage is complete (W6), consolidation has nothing unresolved (W12), every estimate is priced (W20), and there are both estimates and usage charges, so the status is `compared`. → `period.status`, `period.usage_complete`
- **W34.** The variance is the actual usage cost minus the estimate: 4.120015 - 4.00 = 0.120015. → `period.variance_amount`
- **W35.** The variance percent is 0.120015 × 100 ÷ 4.00 = 12.0015 ÷ 4 = 3.000375. This is exact, with no rounding. → `period.variance_percent`
- **W36.** The variance of 0.120015 exceeds the absolute tolerance of 0.01, and it also exceeds the relative tolerance of 4.00 × 0.01 = 0.04. The status is therefore `variance`. → `period.comparison_status`, `period.absolute_tolerance`, `period.relative_tolerance`

## 6. Cost Bridge

- **W37.** The other charges are the fee and the credit. Both have a non-empty native type and an identified charge type, so both are identified and nothing is unclassified. The identified amount is 0.75 + (-1.00) = -0.25, and the unclassified amount is 0. → `bridge.identified_lines`, `bridge.unclassified_lines`, `bridge.identified_amount`, `bridge.unclassified_amount`
- **W38.** The usage difference equals the variance, 0.120015 (W34). → `bridge.usage_difference`
- **W39.** The total difference is the actual total minus the estimate: 3.870015 - 4.00 = -0.129985. → `bridge.total_difference`
- **W40.** The residual is the total difference minus the identified amount: -0.129985 - (-0.25) = 0.120015. As a check, the identified amount plus the unclassified amount plus the usage difference is -0.25 + 0 + 0.120015 = -0.129985, which equals W39, so the bridge balances. → `bridge.residual_amount`
- **W41.** Usage is outside tolerance (W36), so `usage_within_tolerance` is false and review is required. → `bridge.usage_within_tolerance`, `bridge.requires_review`

## 7. Review

- **W42.** Two review conditions hold: a consolidation discrepancy (R3, W10) and a usage variance outside tolerance (W36). The period is compared, the unclassified amount is zero and the active bill is not stale, so no other reason applies. The reasons are `consolidation_discrepancy` and `usage_variance_outside_tolerance`, in sorted order. → `review.*`

## 8. Attribution

Requests R1 to R5 went through the gateway. In the provider log, their caller is the gateway's own role, `assumed-role/litellm-gateway/...`, which has no mapping by design, so it contributes nothing.

- **W43.** R1, R2 and R3 carry the virtual-key application identity `support-assistant`. Mapping own-001 (application_identity, effective from 2026-01-01) resolves them to support-assistant. → `requests.R1/R2/R3.owner`, `attribution_status`, `attribution_class`, `mapping_id`
- **W44.** R4 and R5 carry `contract-analyzer`, which own-002 resolves to contract-analyzer. → `requests.R4/R5.*`
- **W45.** R6 has no gateway record. Its caller `arn:aws:sts::123456789012:assumed-role/contract-analyzer-batch/nightly-2026-10-27` normalizes to `arn:aws:iam::123456789012:role/contract-analyzer-batch`, which own-003 (caller_identity) resolves to contract-analyzer. → `requests.R6.*`
- **W46.** R7's caller is the IAM user `sandbox-developer`. Its only mapping, own-004, was valid from 2026-06-01 to 2026-10-01 (excluded), and R7 happened on 2026-10-29, so no mapping applies and R7 is unattributed. → `requests.R7.*`
- **W47.** That gives 6 attributed, 1 unattributed and 0 in conflict. The estimates by owner are contract-analyzer 1.2 + 0.7 + 0.9 = 2.80 and support-assistant 0.248 + 0.392 + 0.36 = 1.00, with 0.2 = 0.20 unattributed. The check 2.80 + 1.00 + 0.20 = 4.00 matches W20. → `attribution.*`

## 9. Allocation

The policy is demo-allocation-2026-10, with a monetary unit of 0.000001 (one micro-dollar). Every in-scope amount in both revisions (0.792, 0.868, 1.62, 0.840015, 0.75 and -1.00) is a whole number of micro-dollars, so the divisibility check passes.

- **W48.** For variable usage, the method is `pooled_estimated_cost_share`, an account-period pooled allocation: one set of weights from the whole month's estimates is applied to every usage line, whatever the model. Every request estimate is priced, so the weights are contract-analyzer 2.80, support-assistant 1.00 and unowned 0.20 (R7), for a total weight of 4.00. The fractions are 2.80 ÷ 4.00 = 0.7, 1.00 ÷ 4.00 = 0.25 and 0.20 ÷ 4.00 = 0.05. Because the weights are pooled, R7's unowned 5 percent applies to the large-model lines too, although R7 used only the small model. The resulting shares are a policy outcome, not each owner's measured use of each model. → `allocation.usage_weights`

Each usage line is split in micro-dollar units. A unit count is the amount ÷ 0.000001. Shares are floored, and any units left over go one at a time to the largest remainders. Ties go to named owners in alphabetical order, with the unowned share last.

| Line | Line, units | contract-analyzer (× 0.7) | support-assistant (× 0.25) | unowned (× 0.05) | Paths |
| --- | --- | --- | --- | --- | --- |
| W49 | small-input, 792,000 | 554,400 → 0.5544 | 198,000 → 0.198 | 39,600 → 0.0396 | `allocation.lines.small-input.*` |
| W50 | small-output, 868,000 | 607,600 → 0.6076 | 217,000 → 0.217 | 43,400 → 0.0434 | `allocation.lines.small-output.*` |
| W51 | large-input, 1,620,000 | 1,134,000 → 1.134 | 405,000 → 0.405 | 81,000 → 0.081 | `allocation.lines.large-input.*` |
| W52 | large-output, 840,015 | 588,010.5 → floor 588,010 | 210,003.75 → floor 210,003 | 42,000.75 → floor 42,000 | `allocation.lines.large-output.*` |

The checks for W49 to W51 are 554,400 + 198,000 + 39,600 = 792,000; 607,600 + 217,000 + 43,400 = 868,000; and 1,134,000 + 405,000 + 81,000 = 1,620,000. Every quota is a whole number, so no remainder is distributed.

- **W53.** For large-output, the floors sum to 588,010 + 210,003 + 42,000 = 840,013, which leaves 840,015 - 840,013 = 2 units. The remainders are 0.5 (contract-analyzer), 0.75 (support-assistant) and 0.75 (unowned). The two largest are tied at 0.75: support-assistant takes the first unit as a named owner, and unowned takes the second. contract-analyzer gets nothing extra. The result is contract-analyzer 588,010 → 0.58801, support-assistant 210,004 → 0.210004, and unowned 42,001 → 0.042001. As a check, 588,010 + 210,004 + 42,001 = 840,015. → `allocation.lines.large-output.*`
- **W54.** The unowned share of each usage line is unallocated with the reason `unattributed_usage`.
- **W55.** The fee is subject to the rule `direct_by_tag` on `user_application`. Its tag `user_application=contract-analyzer` matches own-005 (tag class, effective at the line's usage start of 2026-10-01). That is exactly one owner, so contract-analyzer receives the full 0.75 directly, and 0 is unallocated. → `allocation.lines.fee.*`
- **W56.** The credit has no rule, so it falls to the default method, `unallocated`. The full -1.00 is unallocated with the reason `policy_unallocated`. → `allocation.lines.credit.*`
- **W57.** contract-analyzer's usage-weighted total is 0.5544 + 0.6076 + 1.134 + 0.58801 = 2.88401. Its direct total is 0.75. Its overall total is 2.88401 + 0.75 = 3.63401. Summed in steps: 0.5544 + 0.6076 = 1.162; + 1.134 = 2.296; + 0.58801 = 2.88401. → `allocation.by_owner.contract-analyzer.*`
- **W58.** support-assistant's usage-weighted total is 0.198 + 0.217 + 0.405 + 0.210004 = 1.030004. Its direct total is 0, so its overall total is 1.030004. Summed in steps: 0.198 + 0.217 = 0.415; + 0.405 = 0.82; + 0.210004 = 1.030004. → `allocation.by_owner.support-assistant.*`
- **W59.** The allocated total is 3.63401 + 1.030004 = 4.664014. → `allocation.allocated_total`
- **W60.** The unallocated total is 0.0396 + 0.0434 + 0.081 + 0.042001 + 0 + (-1.00) = 0.206001 - 1.00 = -0.793999. The negative total is valid: 0.206001 of unowned usage minus the unallocated credit of 1.00. Nothing is lost, as W61 confirms. → `allocation.unallocated_total`
- **W61.** Conservation: 4.664014 + (-0.793999) = 3.870015, which equals the actual total cost (W32). Allocation never touches the bridge, so the residual stays 0.120015.

## 10. Independent Cross-Checks

These checks compare the billing evidence with the usage evidence directly. They confirm that the variance has the cause the scenario intends.

- **W62.** Small-model input tokens in the logs are 150,000 + 240,000 + 500,000 + 100,000 = 990,000, which matches the billed quantity (W25). Small-model output tokens are 32,000 + 50,000 + 100,000 + 35,000 = 217,000, which matches W26. Large-model input tokens are 40,000 + 300,000 + 200,000 = 540,000, which matches W27. Large-model output tokens are 16,000 + 20,000 + 20,000 = 56,000, against 56,001 billed (W28), one token more than the provider logs record.
- **W63.** The bill applied 0.80 per million to all small-model input. The rate card's reduction to 0.60 from 2026-10-20 covers R5 and R7, which used 500,000 + 100,000 = 600,000 tokens. That gives 600,000 × (0.80 - 0.60) ÷ 1,000,000 = 0.12. The extra billed large-output token adds 1 × 15.00 ÷ 1,000,000 = 0.000015. Together they are 0.12 + 0.000015 = 0.120015, which equals the variance (W34). This synthetic example decomposes the variance into a rate difference of 0.12 and a metered-quantity difference of 0.000015. These differences remain subject to review. The financial bridge's residual remains 0.120015.
