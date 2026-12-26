# Implementation Status

This document records what exists in the repository and what does not. It maps each part of the architecture described in `docs/architecture.md` to the code that implements it, or states that none does. It is meant to stop the design from being read as a description of working software.

---

## 1. How to Read the Status

Each component has one of four statuses.

| Status | Meaning |
| --- | --- |
| **Implemented and tested** | The code exists, runs locally and is covered by automated tests whose expected figures were calculated by hand. |
| **Implemented on synthetic formats** | The code exists and is tested, but the file formats it reads are synthetic profiles modeled on public documentation and have not been compared with real records. |
| **Planned, not implemented** | Described in the architecture. No code for it exists in this repository. |
| **Not planned** | Outside the scope of the design as it stands. |

Nothing in this repository has been deployed to AWS or run against a real AWS account, real exports or real gateway traffic, and no real language model has been run against the analyst. "Tested" always means tested locally, offline, on synthetic data, with scripted or stubbed model responses.

---

## 2. The Local Workflow

| Component | Status | Code | Tests |
| --- | --- | --- | --- |
| Canonical usage, billing, pricing and reconciliation records | Implemented and tested | `contracts/` | `tests/unit/test_usage.py`, `test_billing.py`, `test_billing_snapshot.py`, `test_pricing_contract.py`, `test_lineage.py` |
| Stable usage and billing identities | Implemented and tested | `normalization/identity.py`, `billing_identity.py` | `tests/unit/test_identity.py` |
| Deduplication of replays, isolation of conflicts | Implemented and tested | `normalization/deduplication.py` | `tests/unit/test_deduplication.py` |
| Scenario manifest and reference-file loading | Implemented and tested | `application/inputs.py`, `scenario/` | `tests/unit/test_inputs.py` |
| Bedrock invocation log parser | Implemented on the synthetic format, and on gzip-compressed log files as Bedrock delivers them to S3, checked against AWS examples but not a real export | `normalization/parsers/bedrock.py` | `tests/unit/test_parsers_bedrock.py`, `tests/unit/test_parsers_bedrock_delivered.py`, `tests/integration/test_bedrock_delivered_logs.py` |
| LiteLLM gateway parsers | Implemented on the synthetic format, and on LiteLLM 1.111.1 proxy logging payloads in the reference callback's wrapper, checked against payloads LiteLLM wrote locally but not real gateway traffic | `normalization/parsers/litellm.py`, `normalization/parsers/litellm_payload.py` | `tests/unit/test_parsers_litellm.py`, `tests/unit/test_parsers_litellm_payload.py`, `tests/integration/test_litellm_delivery.py` |
| CUR 2.0 billing parsers | Implemented on the synthetic subset, and on CUR 2.0 export executions as delivered to S3 (gzip CSV chunks and their manifest), built to AWS documentation but not checked against a real export | `normalization/parsers/cur.py`, `normalization/parsers/cur_delivery.py` | `tests/unit/test_parsers_cur.py`, `tests/unit/test_parsers_cur_delivery.py`, `tests/integration/test_cur_delivery.py` |
| Provider and gateway consolidation | Implemented and tested | `reconciliation/consolidation.py` | `tests/unit/test_consolidation.py` |
| Effective-dated pricing | Implemented and tested | `reconciliation/pricing.py` | `tests/unit/test_pricing.py` |
| Billing revision replay, including corrections to a final bill | Implemented and tested | `reconciliation/billing_snapshots.py`, `application/runner.py` | `tests/unit/test_billing_snapshot.py`, `tests/integration/test_runner.py` |
| Period comparison and cost bridge | Implemented and tested | `reconciliation/period.py`, `comparison.py`, `explanations.py` | `tests/unit/test_reconciliation.py`, `tests/acceptance/test_account_period.py` |
| Ownership resolution | Implemented and tested | `attribution/ownership.py` | `tests/unit/test_ownership.py` |
| Allocation policy and arithmetic | Implemented and tested | `attribution/allocation_policy.py`, `reconciliation/allocation.py` | `tests/unit/test_allocation_policy.py`, `test_allocation.py` |
| Runner and financial review reasons | Implemented and tested | `application/runner.py` | `tests/integration/test_runner.py` |
| JSON report, Markdown report, run manifest | Implemented and tested | `reporting/` | `tests/integration/test_reports.py`, `test_cli.py` |
| Reading a published run back, with its digests and structure checked | Implemented and tested | `reporting/published_run.py`, `report_structure.py`, `report_validation.py` | `tests/integration/test_published_run.py` |
| Command line and output publication | Implemented and tested | `cli.py`, `__main__.py` | `tests/integration/test_cli.py`, `test_closed_output.py` |
| Packaged demonstration scenario | Implemented and tested | `demo_data/` | `tests/unit/test_demo_expectations.py`, `tests/integration/test_runner.py`, `test_reports.py` |
| Twelve example scenarios run through the installed command | Implemented and tested | `examples/scenarios/` | `tests/integration/test_scenarios.py`, `tests/unit/test_scenario_expectations.py` |
| Optional styled terminal presentation with Rich, for the run summary and the analyst's answers: styling applies only to an interactive terminal with the `ui` extra installed; `--plain`, `TERM=dumb`, a pipe, a file or a missing Rich give the plain output unchanged, and the published reports are the same either way | Implemented and tested | `ui/`, called from `cli.py` and `analyst/agent/terminal.py` | `tests/ui/`, `tests/unit/test_terminal_console.py` |
| Continuous integration: lint, format, tests, demo determinism, installed demo and `ask` without optional packages; the agent tests with the `agent` extra; the agent and styled-output tests with the `agent` and `ui` extras, with no styled-output test skipped; the agent and Bedrock tests with the `bedrock` extra and stubbed responses; the storage adapter tests with the `aws` extra, offline, with none skipped; the registration Terraform and Lambda package, built twice and compared, validated and tested against a mocked AWS provider and linted | Implemented | `.github/workflows/ci.yml` | Six jobs on every push and pull request, on Linux. |

All paths under `src/ai_cost_intelligence/` are given relative to that directory. The expected figures behind the tests are in `tests/expected/`, and `docs/testing.md` explains how they were derived and which rules each scenario covers.

---

## 3. The Local Analyst

The analyst answers questions about one scenario or published run. `docs/analyst.md` describes it.

| Component | Status | Code | Tests |
| --- | --- | --- | --- |
| Opening a scenario in memory or a published run after its checks | Implemented and tested | `analyst/source.py`, `reporting/published_run.py` | `tests/integration/test_published_run.py`, `tests/analyst/test_tools.py` |
| Twelve read-only analytical tools, facts, handles and evidence references | Implemented and tested | `analyst/tools.py`, `facts.py`, `calculations.py` | `tests/analyst/test_tools.py`, `test_bases_and_pages.py`, `tests/unit/test_analyst_facts.py` |
| Bill difference and unallocated split helpers in the financial core | Implemented and tested | `reconciliation/revision_difference.py`, `unallocated_split.py` | `tests/unit/test_revision_difference.py`, `test_unallocated_split.py`, worksheet `tests/expected/billing-differences.md` |
| Twenty-three evaluation cases with hand-derived expected facts | Implemented and tested | `tests/analyst/cases/` | `tests/analyst/test_cases.py`, `tests/agent/test_agent_cases.py`, worksheet `tests/expected/analyst-cases.md` |
| Typed answers, their checks, limits and local rendering | Implemented and tested | `analyst/answer.py`, `conversation.py`, `limits.py`, `render.py`, `schemas.py` | `tests/analyst/test_answers.py`, `test_call_log.py`, `test_conversation_rebuild.py`, `test_schema_agreement.py`, `tests/unit/test_analyst_limits.py`, `test_analyst_schemas.py` |
| `--tool` and `--preview-data`, without optional packages | Implemented and tested | `analyst/preview.py`, `cli.py` | `tests/integration/test_ask_command.py` |
| LangGraph conversation: follow-ups, clarification, repair, limits, stops | Implemented and tested with a scripted model | `analyst/agent/graph.py`, `state.py`, `scripted.py`, `instructions.py` | `tests/agent/test_agent_graph.py`, `test_response_text.py`, `test_input_text.py` |
| SQLite sessions with locking and checked resume | Implemented and tested | `analyst/agent/session.py`, `store.py`, `resume.py` | `tests/agent/test_sessions.py`, `test_session_store.py`, `test_resume_checks.py` |
| The `ask` command's conversations, sessions and `:sent` | Implemented and tested with a scripted model | `analyst/agent/terminal.py`, `cli.py` | `tests/agent/test_ask_conversation.py` |
| Bedrock configuration, checked offline | Implemented and tested; the allowlist was checked against the official model cards on 9 December 2026 | `analyst/providers/bedrock_config.py` | `tests/unit/test_bedrock_config.py` |
| Bedrock adapter through `ChatBedrockConverse`, with consent and response checks | Implemented and tested with stubbed responses only; never run against the live service | `analyst/providers/bedrock.py`, `bounded_json.py`, `agent/choice.py` | `tests/agent/test_bedrock_adapter.py`, `test_ask_bedrock.py`, `tests/unit/test_bounded_json.py` |
| Other model providers, such as OpenRouter | Planned, not implemented | None. The graph accepts any LangChain chat model. | None. |

---

## 4. The AWS Architecture

Every component in this table is described in the architecture and none is implemented on AWS. The raw object registration logic, its storage adapters for S3 and DynamoDB, the Lambda functions that run them and the readiness check for one CUR export execution alone exist as code, tested offline: the logic against in-memory stand-ins, the adapters against a local model of DynamoDB's documented condition semantics and against the AWS SDK with its network transport replaced, and the functions through the same SDK clients. The right-hand column names the existing code each one is intended to reuse, so the gap between design and code is visible in both directions.

| Layer | Component | Status | Existing code it would reuse |
| --- | --- | --- | --- |
| Ingestion | S3 raw evidence buckets, with versioning and retention | Planned, not implemented | None. The run manifest's input digests are the local stand-in for raw-object identity. |
| Ingestion | Bedrock model invocation logging and CUR 2.0 data export delivery | Planned, not implemented | The Bedrock and CUR parsers, once their profiles are verified. |
| Ingestion | LiteLLM with OpenTelemetry, Kinesis and Firehose | Planned, not implemented | The LiteLLM parser, once its profile is verified. |
| Ingestion | EventBridge rules and a Lambda function registering raw objects in DynamoDB | Planned, not implemented | The registration logic in `ingestion/`, specified in `docs/raw-object-registration.md`: event contract, routes, identity, bounded hashing, conflicts and holds, controlled repair, digest completion and the claim condition. It is tested offline in `tests/ingestion/` against in-memory stand-ins for S3 and DynamoDB. The storage adapters in `storage/` read S3 and keep the registry in DynamoDB, translating each conditional update into one DynamoDB condition expression; the same registration tests run again through that translation in `tests/storage/`, and `tests/aws_adapters/` checks the requests the AWS SDK would send, with no network. The Lambda function in `entrypoints/aws_lambda/register_raw_object.py` registers each SQS batch message by message through `ingestion/batch.py` and answers with a partial batch response, tested offline in `tests/ingestion/test_batch.py` and, through the SDK clients, in `tests/aws_adapters/`. The functions in `entrypoints/aws_lambda/operate_registration.py` run a repair or a digest completion on an operator's explicit request through `ingestion/operations.py`, tested the same way in `tests/ingestion/test_operations.py` and `tests/aws_adapters/test_operator_functions.py`. The infrastructure is written but never applied (see Infrastructure), and none of it has been run on AWS. |
| Ingestion | Completeness established from source evidence, batch selection and leases | Partly implemented, offline only | Readiness of one CUR 2.0 export execution, in `processing/readiness.py`: from the execution's own manifest, read by the CUR delivery parser's reader, and the registrations of the versions it lists, it answers ready, with the exact versions selected, waiting, with the files not yet registered, or blocked, with each file on hold, with a deferred digest, outside the execution, registered in more than one version, under a classification the active routes no longer give or under a bucket owner other than the one configured, or with a manifest that contradicts itself. It writes and claims nothing, and is tested offline in `tests/processing/` over registrations made by the registration logic against in-memory stand-ins. Usage windows, claiming with leases and running the parsers on selected objects are not implemented. The completeness rule for relevant rejections stays in the runner; locally, completeness is declared in the manifest. |
| Ingestion | Pull adapters for providers without native delivery | Planned, not implemented | None. |
| Normalization | Glue jobs normalizing usage and billing into Iceberg tables | Planned, not implemented | Parsers, identities and deduplication. |
| Attribution | Glue job resolving ownership from governed reference tables | Planned, not implemented | Ownership resolution. |
| Reconciliation | Glue job writing trusted consolidation, reconciliation and allocation facts | Planned, not implemented | Consolidation, pricing, revision replay, period comparison, cost bridge, allocation. |
| Reconciliation | Reconciliation at the finest grain both sources support, such as hourly CUR lines | Planned, not implemented | None. Locally, reconciliation is at account and billing-period grain. |
| Orchestration | Step Functions workflows, retries, replays and re-running a period when a bill is finalized or corrected | Planned, not implemented | The runner, called per affected period. |
| Reporting | Reporting marts for spend drivers, channel economics and waste | Planned, not implemented | None. |
| Reporting | Athena queries and QuickSight dashboards | Planned, not implemented | None. |
| Reporting | Bedrock-based analyst with read-only, parameterized Athena tools | Planned, not implemented | The local analyst's graph, tool contracts, answer checks and Bedrock adapter. |
| Infrastructure | Terraform for every AWS resource, IAM, KMS and governed catalog access | Partly implemented, never applied | Raw object registration only: `infra/terraform/registration/` creates the raw buckets, the registry table, the EventBridge rule, the main queue and both dead-letter queues, the three Lambda functions with separate roles and timeouts, the key, log groups, metric filters and alarms, among them one on events EventBridge failed to send to its dead-letter queue, and `scripts/build_lambda_package.py` builds the reproducible package, as `docs/registration-infrastructure.md` describes. It is validated and tested only offline, against a mocked AWS provider; nothing has been planned against AWS, applied or deployed, and every setting in it is an unmeasured proposal. The operator's access policy is attached to the operator role, and `docs/registration-operations.md` writes down reading registrations, invoking the operator functions and recovering both dead-letter queues; `docs/sandbox-validation.md` plans one bounded validation, with its proposed spend ceiling, stop conditions and teardown, not yet run. The rest is planned. |
| Scope | Providers other than Bedrock, and multi-currency with an explicit FX policy | Planned, not implemented | The canonical records already carry provider, channel and currency. |
| Scope | Multi-tenancy, authentication and commercial features | Not planned | None. |

Writing AWS code and verifying it are separate. Any AWS component added to this repository will remain unverified until it has been exercised in a bounded deployment and the evidence of that run is recorded here.

---

## 5. Source Formats

Every input format but three is synthetic and carries `synthetic` in its profile identifier. The exceptions are the delivered Bedrock log format, the delivered CUR 2.0 export format and the delivered LiteLLM logging payload format. All are documented in `docs/input-profiles.md`, and `docs/source-compatibility.md` compares the evidence profiles with what the real sources publish or emit.

| Profile | Modeled on | Known differences |
| --- | --- | --- |
| `synthetic-bedrock-invocation-log/v1` | Amazon Bedrock model invocation logging, `ModelInvocationLog` schema version 1.0 | Request and response bodies are omitted. Not compared with real log objects. |
| `bedrock-model-invocation-log/1.0` | Bedrock invocation log files as delivered to Amazon S3: gzip-compressed JSON Lines | Checked against AWS's published records and an AWS sample of a delivered file, not against a real account's export. Failed-call records and records with positive cache counts are refused, because how logs record them is unverified. |
| `synthetic-litellm-gateway-event/v1` | LiteLLM's standard logging payload | A simplified, flattened stand-in. The real payload nests these values differently and carries floating-point fields that this profile omits. |
| `litellm-standard-logging-payload/1.111.1` | LiteLLM 1.111.1 proxy logging payloads, one per provider attempt or refusal, as the reference callback writes them | Checked against payloads LiteLLM 1.111.1 wrote locally against a Bedrock stand-in, not against a real gateway. Account, region, placement and identity source come from a trusted declaration. Only non-streamed Converse chat completions are read; LiteLLM's storage integrations and OpenTelemetry spans are not. |
| `synthetic-cur2-bedrock/v1` | A subset of AWS Data Exports CUR 2.0 columns | The charge-type mapping follows public CUR semantics and has not been checked against real exports. |
| `aws-cur2-bedrock/2026-11` | One CUR 2.0 export execution as delivered to Amazon S3: gzip CSV chunks and the execution's manifest, declared in `scenario-manifest/v2` | Built to AWS's documentation of the delivery, manifest and columns; no real CSV has been seen, so its CSV conventions are assumptions. Supports net or, with review, unblended cost; accepts discount rows only at exactly zero net cost; refuses reservation, Savings Plans and Bedrock Marketplace rows. |
| Rate card, model catalog, ownership references, allocation policy | No external format | Defined by this project. The demo's models, accounts and prices are fictional and are not AWS prices. |

Verifying a profile means comparing it with real or officially documented records, then either changing the parser under a new profile version or documenting the difference as a limitation. Until that happens, real exports should be expected to need parser changes before they can be read.

---

## 6. Known Gaps in the Implemented Workflow

**Test coverage.** Every financial rule in the input profiles is covered by automated tests, but not every rule has an example scenario with its own worksheet. These are tested only on modified copies of the demo or on records built in code: a stale bill behind an incomplete later revision, a bypassed middle revision, a period with no complete bill, a rejected billing row, a conflicting replay, a gateway call with no provider record, a complete bill without usage lines, direct allocation by tag beyond the demo's fee, the request-count share, and overlapping rates. Section 6 of `docs/testing.md` names the tests for each.

**Publication.** Writing the three output files restores the previous output after ordinary errors, but it is not crash-safe. If the process is killed partway through, a lock and private backup directories stay behind, and recovery is manual. `docs/command-line.md` gives the procedure. There is no command that performs it.

**Scope.** Only Bedrock text-token usage, input and output tokens, at account and billing-period grain, in one currency, one scenario per run, with no state kept between runs.

**The analyst.** No real model has been run against it, so nothing is known about how a real model chooses tools, how often its answers pass the checks, or what a conversation costs. The Bedrock adapter is tested only with stubbed responses. The model's prose is checked for its form only. Stored conversations need POSIX file locks and have been tested on Linux and macOS only, and a session database from another format is refused rather than migrated. `docs/analyst.md` section 9 lists the analyst's limits.

**Type checking.** The code carries type annotations and a `py.typed` marker. CI type checks only the registration package, `ingestion/`, its storage adapters, `storage/`, the Lambda functions, `entrypoints/`, and the readiness check, `processing/`, with mypy in strict mode; no type checker runs on the rest of the code.

**Not claimed.** This repository makes no claim of compatibility with real AWS or LiteLLM exports, of production readiness, of performance at scale, of any measured cost savings, or of the quality of answers a real model would give.
