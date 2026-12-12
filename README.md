# AI Cost Intelligence on AWS

[![CI](https://github.com/juansgiraldo/ai-cost-intelligence-aws/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/juansgiraldo/ai-cost-intelligence-aws/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-blue)](LICENSE)
[![Status](https://img.shields.io/badge/Status-local%20implementation-orange)](docs/implementation-status.md)

Reconcile AI usage, ownership and provider billing into auditable financial intelligence.

Usage is operational truth. Billing is financial truth. Reconciliation connects them without inventing precision.

This project compares what AI workloads appear to have consumed with what a provider actually charged. It preserves the source evidence, explains disagreements, identifies application owners and distributes billed costs under explicit allocation policies.

**Available today:** a complete local Python workflow, a bundled demo and twelve runnable scenarios with hand-calculated expected answers, and a local analyst that answers questions about a run in the terminal from the engine's own figures. It runs offline after installation, without an AWS account, credentials, containers or cloud infrastructure; the one exception is an optional Bedrock model for the analyst, which you configure explicitly and agree to before anything is sent. The example data is synthetic. Most input profiles are synthetic too; three delivered formats are also read (Bedrock invocation logs, CUR 2.0 exports and LiteLLM 1.111.1 proxy logging payloads), checked against AWS's documentation and examples or against payloads LiteLLM wrote locally, but not against a real account's export or gateway traffic. AWS integration is planned.

## Why This Exists

Token counts multiplied by prices produce an estimate. A bill can also contain discounts, credits, fees, corrections and usage that the available logs do not explain.

The useful questions go beyond "How much did we spend?"

- Does the recorded usage explain the billed charges?
- Which evidence disagrees, and where did it come from?
- Is the evidence complete enough to compare at all?
- Which application owns the usage?
- Which costs can be allocated, and which must remain unallocated?

This reference implementation makes those decisions inspectable in code, source references, worked examples and reports.

## What It Does

| Capability | Behaviour |
| --- | --- |
| **Evidence Parsing** | Reads the documented synthetic Bedrock, LiteLLM and CUR profiles, Bedrock invocation log files in the gzip-compressed form AWS delivers, CUR 2.0 export executions as delivered (gzip CSV chunks checked against their AWS manifest), and LiteLLM 1.111.1 proxy logging payloads as its reference callback writes them, into validated records. The delivered formats are checked against AWS's examples and documentation or against payloads LiteLLM wrote locally, not against a real account's export or gateway traffic. |
| **Deduplication** | Counts equivalent replays once and preserves conflicting copies as unresolved evidence. |
| **Source Consolidation** | Connects gateway and provider observations without counting them as separate requests. |
| **Usage Pricing** | Applies dated rates and exposes missing or ambiguous pricing. |
| **Billing Revisions** | Replaces complete billing snapshots, including corrections to previously final bills. |
| **Financial Reconciliation** | Compares estimates with billed usage and separates identified charges from the unexplained residual. |
| **Ownership Resolution** | Uses evidence priority and mappings valid at the event time; conflicting ownership stays unresolved. |
| **Cost Allocation** | Divides actual charges under declared policies while preserving unallocated amounts. |
| **Auditable Reporting** | Produces JSON, Markdown and a run manifest containing input and report digests. |
| **Analyst** | Answers questions about a scenario or a published run in a terminal conversation. A model chooses read-only tools and cites the facts they return; the program checks every statement and writes every figure. |

## Quick Start

**Requirements:** Python 3.11 and Git. The current package supports Python `>=3.11,<3.12`.

```sh
git clone https://github.com/juansgiraldo/ai-cost-intelligence-aws.git
cd ai-cost-intelligence-aws

python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install .

ai-cost-intelligence demo --output ./output/demo
```

Open `output/demo/report.md` to read the results. The demo is bundled with the installed package, so the command also works outside the repository.

To replace previously generated reports:

```sh
ai-cost-intelligence demo --output ./output/demo --force
```

Without `--force`, the output directory must be new or empty. With it, only the three generated output files are replaced; unrelated files are kept.

The module entry point accepts the same arguments:

```sh
python -m ai_cost_intelligence demo --output ./output/another-demo
```

## Understanding the Demo

The synthetic demo combines provider logs, gateway observations and two billing revisions for one account and billing period. It deliberately includes a replay, a token disagreement, a price change, a fee, a credit and an unattributed request.

| Result | Amount (USD) |
| --- | ---: |
| Estimated Usage Cost | 4.00 |
| Actual Usage Charges | 4.120015 |
| Usage Variance | 0.120015 |
| Fee | 0.75 |
| Credit | -1.00 |
| Total Bill | 3.870015 |
| Unexplained Residual | 0.120015 |
| Allocated to Owners | 4.664014 |
| Unallocated | -0.793999 |

Financial review is required because provider and gateway token counts disagree for one request, and the usage variance exceeds tolerance. That is the intended result.

Six of the seven requests are attributed to an application. The seventh's only ownership mapping had expired, so its 0.206001 share of the usage charges stays unallocated. The policy also leaves the -1.00 credit unallocated, which is why the unallocated total is negative. Allocated plus unallocated always equals the total bill.

Exit status 0 means the reports were produced successfully. It does not mean every financial, ownership or allocation issue is resolved. The report presents those questions separately.

Follow the calculations in the [demo worksheet](tests/expected/demo.md) or inspect its [machine-readable expectations](tests/expected/demo.json).

## Run Another Scenario

```sh
ai-cost-intelligence run \
  --input ./examples/scenarios/ownership-conflict \
  --output ./output/ownership-conflict
```

Each example directory contains its own manifest, reference data and evidence. Each focuses on one main problem, with supporting changes where needed.

| Scenario | What It Demonstrates |
| --- | --- |
| [Duplicate Evidence Files](examples/scenarios/duplicate-evidence-files/) | Replayed usage is counted once. |
| [Gateway Disagrees, Bill Matches](examples/scenarios/gateway-disagrees-bill-matches/) | Matching money does not erase conflicting evidence. |
| [Missing Price](examples/scenarios/missing-price/) | An unpriced amount remains unknown. |
| [Usage Declared Incomplete](examples/scenarios/usage-declared-incomplete/) | Partial logs cannot support a complete financial comparison. |
| [Malformed Record](examples/scenarios/malformed-record-in-complete-source/) | A relevant unreadable record makes its source incomplete. |
| [Revisions Listed Out of Order](examples/scenarios/revisions-listed-out-of-order/) | Explicit replacement relationships determine billing history. |
| [Correction After Final](examples/scenarios/correction-after-final/) | An invoiced correction can replace a final bill. |
| [Unclassified Charge](examples/scenarios/unclassified-charge/) | Unknown charges remain visible and require review. |
| [Ownership Conflict](examples/scenarios/ownership-conflict/) | Conflicting ownership stays unresolved and its share stays unallocated. |
| [Provisional Bill Only](examples/scenarios/provisional-only/) | A complete provisional bill can be compared while retaining its provisional status. |
| [Delivered LiteLLM Gateway](examples/scenarios/delivered-litellm-gateway/) | LiteLLM's own logging payloads are placed by declared deployments, and only authenticated evidence decides ownership. |
| [Delivered CUR Export](examples/scenarios/delivered-cur-export/) | CUR 2.0 executions as delivered to S3 are checked whole, and a ten-decimal amount stays exact. |

The [scenario worksheets](tests/expected/scenarios/) explain the expected outcomes. To create your own scenario, follow the [input profiles](docs/input-profiles.md) and the [local usage guide](docs/local-usage.md); the command expects those profiles, rather than arbitrary raw provider exports.

## Ask Questions About a Run

The `ask` command explains one scenario or published run. Inspecting what a model could be given needs no model and no extra package:

```sh
ai-cost-intelligence ask --published ./output/demo --tool financial_summary
ai-cost-intelligence ask --published ./output/demo --preview-data
```

Conversations need the optional `agent` extra. A scripted model plays a JSON file from `examples/scripted-models/`, contacts nothing and decides nothing, so it demonstrates and tests the program's side: the tool calls, the checks on every statement and the figures written from the engine's facts.

```sh
python -m pip install -c constraints/agent.txt ".[agent]"

# One question, answered from a script.
ai-cost-intelligence ask --published ./output/demo \
  --model scripted:examples/scripted-models/demo-variance.json \
  --question "What is the variance?"

# A conversation with follow-ups and a clarification, stored so it can be resumed.
ai-cost-intelligence ask --published ./output/demo \
  --model scripted:examples/scripted-models/demo-conversation.json \
  --session-db ./sessions/analyst.db
ai-cost-intelligence ask --session-db ./sessions/analyst.db --list-sessions
ai-cost-intelligence ask --session-db ./sessions/analyst.db --resume THREAD \
  --model scripted:examples/scripted-models/demo-conversation.json
```

An Amazon Bedrock model is optional, needs the `bedrock` extra, an explicit model and Region from a documented allowlist, and your agreement before each conversation sends anything. It is used only for inputs declared synthetic. The adapter has been tested only with stubbed responses; the command below has not been run against the live service, and running it may incur AWS charges:

```sh
# Not run live.
python -m pip install -c constraints/bedrock.txt ".[bedrock]"
ai-cost-intelligence ask --published ./output/demo \
  --model bedrock:us.anthropic.claude-sonnet-4-6 --region us-east-1
```

Report text such as account ids, names and file names never reaches a model: tools return amounts, codes and handles that are resolved only on your machine. Your questions and clarification replies are sent as typed. The [analyst guide](docs/analyst.md) walks through each step with transcripts and states the limits, and the [command line reference](docs/command-line.md#8-asking-questions) lists every option and exit status.

## Output Files

| File | Purpose |
| --- | --- |
| `report.md` | A readable explanation of the financial results, evidence quality, billing history, ownership and allocation. |
| `report.json` | The versioned report for programmatic inspection, including detailed source references and decisions. |
| `run-manifest.json` | Implementation and policy versions, plus sizes and SHA-256 digests for consumed inputs and both reports. |

Amounts in JSON are decimal strings. Unknown values are `null`, never substituted with zero. Repeated runs using the same inputs and installed version produce byte-identical output.

Publication handles ordinary write failures and competing runs, but is not crash-safe. See [output handling and interrupted-run recovery](docs/command-line.md#4-where-output-is-saved) for the precise guarantees and manual recovery instructions.

## How It Works

| Stage | Responsibility |
| --- | --- |
| **Load Configuration** | Validate the scenario scope, references, evidence declarations and billing revision chain. |
| **Parse Evidence** | Read source records, retain lineage and distinguish accepted, excluded and rejected records. |
| **Establish Usage** | Deduplicate observations and connect provider and gateway evidence for each request. |
| **Price and Reconcile** | Apply dated rates, select the active complete bill and compare at the supported account-period scope. |
| **Resolve Ownership** | Evaluate trusted identity evidence and mappings at the request time. |
| **Allocate Charges** | Apply the declared policy to each active billing line. |
| **Produce Reports** | Explain the results and record the exact inputs and reports in the run manifest. |

The financial calculations live in a shared Python core. The local runner assembles that core with parsers, configuration, attribution and reporting. The [architecture guide](docs/architecture.md) describes each stage and how the local workflow relates to the intended AWS design.

## Design Principles

- **Keep estimates and actual charges distinct.** Neither substitutes for the other.
- **Preserve uncertainty.** Missing measurements, prices and ownership remain visible.
- **Track source evidence.** Records retain file references, record locators and hashes.
- **Make corrections explicit.** A replacement bill updates the active snapshot rather than adding its charges again.
- **Use exact monetary arithmetic.** Money uses `Decimal`, with allocation in declared monetary units.
- **Label allocation honestly.** Pooled cost shares are policy decisions, not measurements of each application's actual billed consumption.
- **Test against independent answers.** Worksheets and expected figures are maintained separately from program output.

## Project Structure

| Location | Contents |
| --- | --- |
| [`contracts/`](src/ai_cost_intelligence/contracts/) | Canonical financial and usage records, with validation. |
| [`normalization/`](src/ai_cost_intelligence/normalization/) | Source parsing, identity and deduplication. |
| [`reconciliation/`](src/ai_cost_intelligence/reconciliation/) | Consolidation, pricing, billing snapshots, reconciliation and allocation arithmetic. |
| [`attribution/`](src/ai_cost_intelligence/attribution/) | Ownership resolution and allocation policies. |
| [`scenario/`](src/ai_cost_intelligence/scenario/) | Shared declarations, model catalog and strict input helpers. |
| [`application/`](src/ai_cost_intelligence/application/) | Scenario loading and workflow orchestration. |
| [`reporting/`](src/ai_cost_intelligence/reporting/) | JSON, Markdown and run-manifest generation, and reading a published run back. |
| [`analyst/`](src/ai_cost_intelligence/analyst/) | The analyst: read-only tools, facts and evidence, typed answers and their checks, limits; `agent/` holds the LangGraph conversation and sessions, and `providers/` the Bedrock adapter. |
| [`cli.py`](src/ai_cost_intelligence/cli.py) | The command line, output publication and exit statuses. |
| [`examples/scenarios/`](examples/scenarios/) | Runnable synthetic examples. |
| [`examples/scripted-models/`](examples/scripted-models/) | Scripts for the analyst's offline scripted model. |
| [`tests/`](tests/) | Unit, acceptance and integration tests, plus independent expected answers. |
| [`docs/`](docs/) | Usage, input contracts, report format, CLI behaviour, testing, architecture and implementation status. |

## Development

Install the development tools in the active virtual environment:

```sh
python -m pip install -e ".[dev]"

make check
make test
```

Without `make`, run:

```sh
python -m ruff check .
python -m ruff format --check .
python -m pytest
```

The base runtime has no third-party dependencies. Development uses Ruff and pytest. Integration tests block network access, including in CLI subprocesses.

The analyst's conversation and Bedrock tests run in their own environments, with the pinned versions in `constraints/`:

```sh
make install-agent && make test-agent        # the agent extra
make install-bedrock && make test-bedrock    # the bedrock extra, with stubbed Bedrock responses
```

Use a separate virtual environment for each, so the base environment keeps proving that the package works without the extras.

For the test strategy, scenario coverage and known gaps, see the [testing guide](docs/testing.md).

## Current Scope and Planned AWS Work

The implemented workflow covers one AWS Bedrock billing scope and one currency per scenario, using the documented input profiles. All are synthetic except three delivered formats: Bedrock logs, checked against AWS examples; CUR 2.0 exports, which follow AWS's documentation of the delivery and its manifest; and LiteLLM 1.111.1 proxy logging payloads, checked against payloads LiteLLM wrote locally against a Bedrock stand-in. None has been checked against a real account's export or gateway traffic.

| Available Now | Planned AWS Integration and Extensions |
| --- | --- |
| Local scenario loading and evidence parsing | Validation of the input profiles against real or officially documented source formats |
| Deterministic financial reconciliation | Evidence arrival in S3, with ingestion state in DynamoDB |
| Ownership resolution and policy-based allocation | Step Functions orchestration, including re-runs when a bill is finalized or corrected |
| JSON, Markdown and run manifests | Iceberg persistence and Athena queries |
| Bundled demo and twelve worked scenarios | Live LiteLLM telemetry through OpenTelemetry and Kinesis/Firehose |
| A local analyst with scripted and Bedrock models, sessions and checked resume | An AWS-hosted analyst with read-only Athena tools |
| Offline tests and installation checks | Verification on a real AWS deployment |

Additional providers, currency conversion and dashboards are future extensions. The analyst's Bedrock adapter has been tested only with stubbed responses, and no real model has been run against it. The current repository does not provision those services or collect live provider traffic. Passing the synthetic scenarios does not establish compatibility with real exports or production readiness. The [implementation status](docs/implementation-status.md) lists every component of the design as implemented or planned.

## Documentation

| Guide | Read It To |
| --- | --- |
| [Local Usage](docs/local-usage.md) | Run scenarios, read the outputs, change a scenario's configuration and handle errors. |
| [Command Line](docs/command-line.md) | Install, run commands, ask questions, interpret exit codes and recover interrupted output. |
| [Input Profiles](docs/input-profiles.md) | Understand scenario configuration, source formats and financial rules. |
| [Report Format](docs/report-format.md) | Inspect the report schema and presentation conventions. |
| [Analyst](docs/analyst.md) | Ask questions about a run, from installation to a stored conversation, and understand what a model receives and the analyst's limits. |
| [Testing](docs/testing.md) | Understand verification, scenario coverage and its limits. |
| [Expected Answers](tests/expected/README.md) | Trace reported figures to independent worked calculations. |
| [Architecture](docs/architecture.md) | See how the local workflow works and how it maps to the intended AWS design. |
| [Implementation Status](docs/implementation-status.md) | Check what is implemented and tested, what is planned, and which formats are synthetic. |
| [Changelog](CHANGELOG.md) | Read the release notes. |

## Contributing

Issues are welcome: bug reports, questions and proposals. For a bug, include a minimal reproducing scenario, the observed behaviour and the expected result with its reasoning. For a proposed change to financial behaviour, explain the rule and the evidence supporting it, and say which worked examples it would affect.

External code contributions will not be merged until a contribution policy is established, so please open an issue rather than a pull request.

## License

Copyright (C) 2026 Juan Giraldo.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, version 3 only. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the [GNU Affero General Public License](LICENSE) for more details.

If you modify this program and let others interact with it over a network, the licence requires you to offer them the corresponding source code of your version.

Some test evidence under `tests/fixtures/source-samples/` comes from AWS and LiteLLM and keeps its own licence. [Third-party notices](THIRD-PARTY-NOTICES.md) lists each file and its terms.
