# Changelog

## 0.2.0

The first public release. It reconciles AI usage, ownership and provider billing for one AWS Bedrock billing scope, locally and offline, publishes auditable reports, and includes a terminal analyst that answers questions about a scenario or a published run. No AWS infrastructure is deployed or required. The one AWS service the program can call is Amazon Bedrock, through the analyst's optional model adapter, and only after the user configures it and agrees to send requests; that adapter has not been run live.

**Licence.** The project is licensed under the GNU Affero General Public License, version 3 only (`AGPL-3.0-only`). Test evidence reproduced from AWS and LiteLLM under `tests/fixtures/source-samples/` keeps its own licence; `THIRD-PARTY-NOTICES.md` lists each file and its terms.

**Reconciliation.** One command, `ai-cost-intelligence`, reads a scenario directory holding Bedrock invocation logs, LiteLLM gateway events, a CUR billing subset in one or more revisions, a rate card, a model catalog, ownership mappings and an allocation policy. It estimates what the recorded usage should have cost, decides which bill revision is in force, compares the estimate with the billed usage, separates fees, taxes, credits and unclassified charges in a cost bridge, attributes each request to an owning application from explicit identity evidence, and divides the active bill between owners under the declared policy. It publishes a JSON report, a Markdown report rendered from it and a run manifest recording the SHA-256 digest of every input and both reports.

**Guarantees.**

- Unknown values stay unknown and are never shown as zero.
- A relevant record that cannot be read makes its source incomplete, and incomplete usage is never compared with the bill as if it were complete.
- The order of bill revisions comes only from their declared `supersedes` chain, and a final bill can be corrected.
- Ownership conflicts are reported, never settled by picking one mapping, and money that cannot be owned stays visibly unallocated. Allocated plus unallocated always equals the bill.
- Two runs on the same scenario with the same installed version publish byte-identical files, with no clock reading or absolute path in any of them. The run manifest records the installed version in `implementation.version`, so output from two versions always differs there and may differ in the reports.
- A reconciliation run (`demo` or `run`) needs no network, credentials, container or AWS account.

**Source formats.** Synthetic input profiles, modeled on public documentation of Bedrock invocation logs, LiteLLM logging payloads and the AWS Cost and Usage Report 2.0, sit beside three formats as their producers deliver them: Bedrock invocation log files in the gzip-compressed form delivered to S3, CUR 2.0 export executions delivered to S3 as gzip CSV chunks checked against their AWS manifest, and LiteLLM 1.111.1 proxy logging payloads placed by declared gateway deployments. Delivered CUR exports are declared in `scenario-manifest/v2` and reported in `ai-cost-intelligence-report/v2`; a `scenario-manifest/v1` scenario publishes `ai-cost-intelligence-report/v1`. `docs/source-compatibility.md` records the evidence behind each delivered format.

**Reading a published run.** A published run can be read back and is accepted only when its manifest, reports, references and internal agreement check out. Matching digests show that the files belong together, not that they or the evidence behind them are authentic.

**The analyst.** The `ask` command answers questions about a scenario or a published run.

- `--tool` and `--preview-data` show what a model could be given, without any model or optional package.
- Conversations run through a LangGraph graph with follow-up questions and clarification. A model chooses among twelve read-only tools and answers with typed statements that cite the facts it received; the program checks every statement and writes every figure from the engine's facts. The model's prose is checked for its form only.
- Conversations can be stored in an opt-in SQLite session database and resumed after the call log is replayed and checked against the same input.
- A scripted model plays a JSON file for offline demonstrations and tests; two example scripts are in `examples/scripted-models/`.
- An Amazon Bedrock model is available through `ChatBedrockConverse`, configured offline from a documented allowlist, used only for inputs declared synthetic and only after the user agrees, with one attempt per request.
- The conversation layer needs the optional `agent` extra and Bedrock the `bedrock` extra, each with pinned versions in `constraints/`. The base installation has no third-party dependencies, and `demo` and `run` work without either extra. When an extra is missing, `ask` and `ask --help` say to install it from a checkout of the same version with its constraints file, because the package is not published on a package index.
- Report text never reaches a model; questions and clarification replies are sent as typed.
- `ask` has its own exit statuses: 6 (no verified answer), 7 (clarification needed), 8 (session error) and 130 (stopped by the user).

`docs/analyst.md` walks from installation to a stored conversation and lists the analyst's limits.

**Closed output.** Every command stops quietly with status 141 when the program reading its standard output closes it, as `head` does. `ask` reads, asks and sends nothing more and releases a stored conversation; `demo` and `run` have already published their files by then. `--help` and `--version` stop the same way. Invalid arguments remain a usage error (2), and any other failure to write standard output is an internal error (4).

**What is included.**

- The `ai-cost-intelligence` command with `demo`, `run` and `ask`, also available as `python -m ai_cost_intelligence`.
- A packaged demonstration scenario that works from any directory.
- Twelve example scenarios in `examples/scenarios/`, each with a hand-written worksheet of expected results.
- Documentation of the input formats, the report format, the command line, the analyst, local usage, testing, source compatibility, the architecture and the implementation status.
- A test suite that runs every scenario twice through the installed command, offline, against the hand-calculated answers.

**Known limitations.**

- The demo's prices are not AWS prices, and every input except the three delivered formats is synthetic.
- Only Bedrock text-token usage is reconciled, at account and billing-period grain, in a single currency.
- Reconciliation runs are stateless: each processes one scenario directory and keeps nothing between runs. Only the analyst persists anything, and only when asked: an opt-in local SQLite database of conversations, which reconciliation runs never read.
- Publication restores the previous output after ordinary errors but is not crash-safe. Recovery after a killed run is manual and documented in `docs/command-line.md`.
- The AWS components of the architecture (S3 ingestion, DynamoDB state, Glue jobs, Iceberg tables, Step Functions, Athena and dashboards) are not implemented, so no AWS infrastructure is deployed. The analyst is a local command, not the AWS-hosted analyst the architecture describes; its optional Bedrock adapter is a client of Amazon Bedrock, not deployed infrastructure. `docs/implementation-status.md` lists what is planned.
- Several financial rules are tested only on modified copies of the demo or on records built in code, not by an example scenario of their own. Section 6 of `docs/testing.md` names them.

**Evidence limits.** No live model has been run. The Bedrock adapter has been tested only against stubbed responses, and every conversation in the tests and documentation uses a scripted model or those stubbed responses. The delivered Bedrock and CUR formats are checked against AWS's documentation and published examples, and the LiteLLM format against payloads LiteLLM 1.111.1 wrote locally against a stub; none has been checked against a real account's export or live gateway traffic.
