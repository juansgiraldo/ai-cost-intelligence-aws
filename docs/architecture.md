# Architecture

This document explains how the program works today, and how that work fits the AWS platform it is designed to become. Section 2 describes the local workflow that exists and is tested, and section 4 the local analyst that answers questions about its results. Sections 5 and 6 describe the AWS design, which is not implemented. Each statement about AWS is a statement of intent, and `docs/implementation-status.md` records, component by component, what exists and what does not.

---

## 1. Principles

The design rests on a few rules that hold both locally and in the intended AWS platform. The code already enforces each of them.

**Usage and billing are separate facts.** Gateway events and provider invocation logs establish what ran. The bill establishes what was charged. Pricing the recorded usage gives an estimate, never a charge, and the estimate is compared with the bill only when both sides are complete. Allocation divides actual billed amounts, never estimates.

**Authority depends on the question.** No source is trusted for everything. The provider's invocation log is primary for what the model processed, the gateway is the best evidence of which application made a request, and the bill is the only authority on money. When the gateway and the provider log describe the same request and disagree, the provider record is kept and the disagreement is reported as a finding that requires review, even when the bill matches.

**Nothing is invented.** A value the evidence does not state stays unknown and is never shown as zero. Ownership is decided only from explicit identity evidence, and a conflict is reported, never settled by picking one mapping. A charge with no defensible owner stays unallocated, and allocated plus unallocated always equals the bill.

**Incompleteness is carried, not hidden.** A relevant record that cannot be read makes its source incomplete. Incomplete usage is never compared with the bill as if it were complete, and every rejected, excluded or replayed record stays visible in the report with its location in the original file.

**Facts first, interpretation later.** Every figure is produced by deterministic rules over declared inputs, in exact decimal arithmetic. The analyst sits at the very end, explaining figures it cannot change: a model may choose which facts to read and cite, but the program checks every citation and writes every figure.

---

## 2. The Local Workflow

One run reads one scenario directory and produces one result. It keeps no state between runs, so for a given version of the program the result depends only on the files in the directory. The steps, in the order the runner performs them:

```mermaid
flowchart LR
    M["scenario.json<br>+ reference files"] --> L["Load and validate"]
    E["Evidence files<br>logs, gateway events, bills"] --> P["Parse each record"]
    L --> P
    P --> D["Deduplicate<br>and consolidate"]
    D --> PR["Price each request"]
    P --> B["Replay the<br>bill revisions"]
    PR --> R["Reconcile the period<br>and build the cost bridge"]
    B --> R
    D --> O["Resolve ownership"]
    R --> A["Allocate the active bill"]
    O --> A
    A --> REP["JSON report, Markdown report,<br>run manifest"]
```

**Load the scenario.** The manifest, `scenario.json`, declares the billing scope (provider, accounts, period, currency), which evidence files belong to which source, whether each source is complete, and which bill revision supersedes which. The loader reads it and the four reference files (rate card, model catalog, ownership mappings and allocation policy) strictly. A contradiction in the configuration, such as a revision declared final that holds uninvoiced lines, stops the run with the file and field named, and nothing is written.

**Parse the evidence.** Each parser gives every record exactly one outcome. An accepted record becomes a canonical usage observation or billing line with a reference back to its file and line or row. A record that is provably outside the scope, such as a previous month's invocation or a non-Bedrock cost row, is excluded and costs nothing. A record that cannot be read or judged is a relevant rejection, and it makes its source incomplete whatever the manifest declared.

**Deduplicate and consolidate usage.** Records are given stable identities. The same record delivered twice is a replay and is counted once, while two records with one identity and different contents are a conflict that leaves usage unresolved. The provider record and the gateway record of the same request are then consolidated into one request, the provider's quantities kept and any disagreement flagged.

**Price each request.** Each request's input and output tokens are priced at the rate in force at its event time. A missing or ambiguous rate leaves that component, the request and the period estimate unknown.

**Replay the bill revisions.** The revisions are taken in the order of their declared `supersedes` chain, never in listing order. An incomplete revision is skipped and never applied. Each complete revision replaces the bill that is actually active at that point, which is not always the revision it declares it supersedes: when an incomplete revision has been skipped, the next complete revision replaces the last bill that was applied. The replacement goes through the core's guard, which is given the active bill's snapshot identity as the expected head and refuses the replacement if the active bill is any other. The bill left active at the end is stale only when incomplete revisions remain later than it in the chain. An incomplete revision that a later complete one bypasses does not make the active bill stale. A final bill can be corrected, and a correction's lines are marked adjusted.

**Reconcile and bridge.** The period's estimated usage cost is compared with the active bill's usage lines, within declared absolute and relative tolerances, if both sides are complete. The cost bridge then separates identified charges (fees, taxes, credits, discounts) from unclassified ones, so that the residual between the bill and the estimate is visible rather than absorbed.

**Resolve ownership.** Each request is attributed to an application through the mappings in force at its event time. The strongest class of evidence that matches decides: an authenticated gateway application identity, then a provider project or API key, then the IAM caller, then tags. Requests with no mapping are unattributed, and requests with conflicting mappings of equal strength are in conflict.

**Allocate.** The allocation policy maps each charge type to a rule. Usage lines are typically divided in proportion to each owner's share of the period's estimates, a tagged fee can go directly to the owner its tag names, and charge types without a rule fall to the policy's default, which should leave them unallocated. The shares of unattributed or conflicting requests stay unallocated with a reason. Incomplete usage, or usage that could not be consolidated into single requests, blocks both pooled methods, so the lines they cover stay wholly unallocated. A missing estimate blocks only the estimated-cost share: the request-count share counts consolidated requests without using their prices, so it remains usable when a price is missing. Amounts are divided in whole monetary units so that nothing is lost to rounding. The usage-weighted methods pool the whole period's requests across every model, so a share is an accounting division of the bill, not a measurement of what an owner consumed of a particular model.

**Report.** The run's structured result becomes a versioned JSON report, a Markdown report rendered from that JSON, and a run manifest recording the digest of every file consumed and both reports. The command publishes the three together into the output directory and prints a summary. The run also derives the reasons financial review is required, such as incomplete usage, a variance outside tolerance or a disagreement between sources. Review concerns the reconciliation only, so ownership and allocation gaps are reported separately and never hidden by a clean reconciliation.

**Files and code:** `src/ai_cost_intelligence/application/runner.py` (`run_scenario`, `run_inputs`, `review_reasons`); `application/inputs.py`; `normalization/parsers/`; `normalization/identity.py` and `deduplication.py`; `reconciliation/` (`consolidation.py`, `pricing.py`, `billing_snapshots.py`, `period.py`, `explanations.py`, `allocation.py`); `attribution/ownership.py` and `allocation_policy.py`; `reporting/`; `cli.py`.

---

## 3. Code Organization

The package is divided by responsibility, and dependencies point in one direction only: each package uses those listed before it and never those after it.

| Package | Responsibility |
| --- | --- |
| `contracts/` | The canonical records: usage observations, billing lines and snapshots, rates, reconciliation groups and results, lineage. Pure data with validation, no I/O. |
| `scenario/` | The vocabulary of a scenario's files that both the loader and the parsers need: the declarations, the model catalog and the strict JSON reader. |
| `normalization/` | Stable identities for usage and billing, deduplication, and the parsers that turn evidence files into canonical records. |
| `ingestion/` | Raw object registration as `docs/raw-object-registration.md` specifies it: the event contract, routes, identity, checksums, conflicts, repair, the claim condition, and the handling of one SQS batch of notifications, message by message. Storage and object reads go through protocols, implemented here in memory. It imports nothing but the standard library, the stable identity and the source declarations, and nothing else in the package imports it except `storage/` and `entrypoints/`. |
| `storage/` | The registration protocols implemented on AWS: an S3 reader and a DynamoDB registry that turns each conditional update into one DynamoDB condition expression. Only `clients.py` imports the AWS SDK, which needs the `aws` extra; nothing else in the package imports `storage/` except `entrypoints/`. |
| `entrypoints/` | The Lambda functions. One registers raw objects, handing each SQS batch to `ingestion/` and answering with the messages to retry; two more, invoked only by an operator, repair a registration or complete its deferred digest on an explicit request. Each reads its table, routes and Region from the environment and builds the S3 reader and DynamoDB registry on its first invocation. They import the SDK clients only when they build them, and nothing in the package imports them. |
| `reconciliation/` | Consolidation, pricing, revision replay, period comparison, the cost bridge and the allocation arithmetic. |
| `attribution/` | Ownership resolution and the allocation policy, which decides what may be divided and on which basis. |
| `application/` | Scenario loading and the runner that connects every step above. It reads files but writes nothing. |
| `reporting/` | The JSON report, the Markdown report and the run manifest, all built in memory, and reading a published run back. |
| `analyst/` | The analyst's plain-Python core: the read-only tools over one report document, facts, handles and evidence, typed answers and their checks, limits and local rendering. It needs no third-party package. |
| `analyst/agent/` | The LangGraph conversation, the scripted model, the terminal and the SQLite session store. It needs the `agent` extra. |
| `analyst/providers/` | The Bedrock configuration, checked offline without any package, and the Bedrock adapter, which needs the `bedrock` extra. |
| `ui/` | Optional styled terminal output for the summary and the analyst's answers. It needs the `ui` extra, and only on a terminal. |
| `cli.py` | The command line, publication of the output files and the exit statuses. |

`contracts/`, the identity and deduplication modules and `reconciliation/` form the financial core. Everything else is built around it and adds no financial arithmetic of its own: the runner selects, looks up and labels, and the reports present exactly what the result holds. The runner reads bytes and performs no other I/O, which is what lets the same logic run later on bytes read from S3 instead of local files.

The analyst sits above `application/` and `reporting/` and changes neither; only `cli.py` and `ui/` import it, and `ui/` reads only its rendering and its read-only tools, never the agent or a provider. Only `ui/`'s layout modules import Rich; they are imported, by `cli.py` and the analyst's terminal, only once a stream is a terminal. Only `cli.py` and the Bedrock adapter import `analyst/agent/`, and `cli.py` does so only inside the command that needs it, so every other command, `--tool` and `--preview-data` included, runs without the optional packages. Only the Bedrock adapter and `storage/clients.py` import the AWS libraries.

**Files and code:** `src/ai_cost_intelligence/`; `tests/unit/test_layering.py`, which fails if `normalization/` or `scenario/` ever depends on `application/`, `reporting/` or `cli.py`, if the analyst's packages are imported where they do not belong, or if `ingestion/` or `storage/` imports anything beyond its allowed dependencies or reaches a network library outside `storage/clients.py`.

---

## 4. The Local Analyst

The analyst answers questions about one run in a terminal conversation. It reads one report document, built in memory from a scenario directory or read from a published run after its digests and structure are checked, and never opens the evidence again.

```mermaid
flowchart LR
    Q["Question or reply"] --> G["Graph: reserve and<br>send a model request"]
    G --> M["Model"]
    M -->|analytical calls| T["Read-only tools<br>over the report"]
    T -->|facts with handles,<br>evidence ids| G
    M -->|submit_answer| V["Check each statement<br>against delivered facts"]
    M -->|ask_clarification| C["Pause for the user"]
    V --> R["Render locally:<br>figures from facts,<br>evidence in full"]
    G -.->|checkpoints| S[("Optional SQLite<br>session database")]
```

**Tools and facts.** Twelve read-only tools return facts: values with their subject, measure, unit, basis and evidence, taken from the report or from four named calculations, two of them in the reconciliation core. Report text never appears in a result; handles stand for it and are resolved only locally.

**Answers.** The model answers with typed statements that cite facts it has received. Each is checked against the fact it cites, and the program writes the sentence and its figure from the fact itself. Prose may join the statements, but only its form is checked.

**The graph.** A LangGraph graph routes each response: tool calls run and return results, a submitted answer is checked, a clarification pauses the question, and a malformed response is sent back for repair. Every model request passes one counted gate first, the limits hold across a question including its repairs and clarification, and no request is retried or sent twice.

**Sessions.** With a session database, LangGraph's SQLite checkpointer stores each conversation strictly, with nothing pickled. Resuming replays the logged tool calls against the same input and checks the rebuilt registries, the messages and the counters before anything continues.

**Models.** A scripted model plays a file and contacts nothing. The Bedrock adapter uses LangChain's `ChatBedrockConverse`, configured offline from an allowlist, used only for inputs declared synthetic and only after the user agrees; it has been tested only with stubbed responses. Both are LangChain chat models behind the same graph, so another provider would be another adapter. `docs/analyst.md` describes all of this in detail, with its limits.

**Files and code:** `src/ai_cost_intelligence/analyst/` (`tools.py`, `facts.py`, `answer.py`, `conversation.py`, `limits.py`, `render.py`); `analyst/agent/` (`graph.py`, `session.py`, `store.py`, `resume.py`, `terminal.py`, `scripted.py`); `analyst/providers/` (`bedrock_config.py`, `bedrock.py`); `docs/analyst.md`.

---

## 5. The Intended AWS Platform

The program is the deterministic centre of a larger design: an AWS data platform that turns gateway telemetry, provider usage and provider billing into a trusted, attributable and auditable view of AI spend. **None of the AWS components below is implemented.** They describe where the design is going, and they are listed here so that a reader can see which part of it the local code already answers for.

The design follows a layered lakehouse pattern. Each layer adds meaning while keeping lineage back to the original evidence:

| Layer | Intended AWS design | What the local code already provides |
| --- | --- | --- |
| **Ingestion** | LiteLLM emits OpenTelemetry through Kinesis and Firehose into S3. Bedrock model invocation logging and CUR 2.0 data exports deliver natively to S3. EventBridge, through an SQS queue, triggers a Lambda function that registers each raw object version in DynamoDB, with its checksums and processing state. Completeness is established per source, not assumed from object arrival. | Nothing on AWS. Locally, the manifest declares which files make up each source and whether it is complete, and the run manifest records the digest of every file consumed. |
| **Normalization** | Glue jobs select ready objects, parse them with source-specific modules, deduplicate and write normalized usage and billing to Iceberg tables in the Glue Data Catalog. | The parsers, identities and deduplication, as pure functions over bytes. They read the synthetic profiles and three delivered formats: Bedrock invocation log files, checked against AWS examples; CUR 2.0 export executions, which follow AWS's documentation of the delivery and its manifest; and LiteLLM 1.111.1 proxy logging payloads, checked against payloads LiteLLM wrote locally. None has been checked against a real account's export or gateway traffic. |
| **Attribution** | A Glue job resolves normalized records to application, product and team from governed ownership reference tables, leaving weak evidence unattributed. | Ownership resolution from a reference file, with the same evidence classes and conflict rules. |
| **Reconciliation** | A Glue job consolidates usage, reconciles estimates to billing at the finest grain both support, allocates actual charges under policy and writes trusted facts with Iceberg `MERGE`. Step Functions re-runs only the affected period when a bill is finalized or corrected. | Consolidation, pricing, revision replay, comparison, the cost bridge and allocation, at account and billing-period grain, for one scenario at a time. |
| **Reporting** | Reporting marts for spend drivers, channel economics and waste, served through Athena and QuickSight, and a Bedrock-based analyst limited to read-only, parameterized Athena tools. | The JSON and Markdown reports of a single run, and the local analyst over one run's report, whose graph, tool contracts and Bedrock adapter such an analyst could reuse. No marts, queries, dashboards or hosted analyst. |

The AWS design also calls for least-privilege IAM roles per job, KMS encryption, governed catalog access, Terraform for every resource, per-currency reconciliation with an explicit FX policy before any cross-currency total, and adapters for providers other than Bedrock. None of these exists in this repository.

The intended path from here is to keep the local workflow as the shared logic, and to add the AWS pieces around it as thin adapters: reading bytes from S3 instead of a directory, recording ingestion state in DynamoDB instead of a manifest, and writing results to tables instead of report files. Writing that code and verifying it on a real AWS deployment are separate steps. Until a bounded deployment has been exercised and its evidence recorded, AWS integration remains unverified.

---

## 6. Where the Local Release Differs From the Design

Some differences are deliberate simplifications that the design allows. Others are gaps that the AWS work must close.

**Completeness is declared, not established.** Locally, the manifest says whether a source is complete and which revision supersedes which. In the design, completeness comes from the sources themselves: a billing export is ready at its completed export boundary, and a usage window only when its source-specific rule is met. The rule that a relevant rejection makes a source incomplete is the same in both.

**Grain is coarser.** The local reconciliation compares usage and billing for a whole account and billing period. The design reconciles at the finest grain both sources support, such as hourly CUR lines by usage type. The period comparison is correct at its grain but cannot localize a variance in time.

**One run, no state.** Locally, each run is a pure function of one directory, and the bill's revision history is replayed in memory. The design keeps ingestion state, processes new evidence incrementally and re-runs only the affected period.

**Formats are synthetic or unverified.** The input profiles are modeled on public documentation of the Bedrock invocation log, the LiteLLM logging payload and the CUR 2.0 data dictionary, the delivered Bedrock log and CUR export profiles follow AWS's documented delivery formats, and the delivered LiteLLM profile follows payloads LiteLLM itself wrote locally, but none has been compared with real records. The design assumes real exports.

**Execution engine.** The design names Glue Spark for high volumes and allows a simpler engine at small volumes without changing the evidence and grain rules. The local code runs in one Python process.

**One provider and one currency.** Only Bedrock text-token usage, in a single currency, is reconciled. The design covers further providers and channels.

---

## 7. Decisions and Assumptions

**Decisions the code already embodies.** Usage and billing stay separate until reconciliation. The provider record is primary for quantities and the gateway for application identity. A final bill can be corrected by a later revision. A relevant rejected record reduces completeness instead of being merely listed. Provisional billing is flagged but is not by itself a reason for financial review, because finality and agreement are separate questions. Ownership and allocation gaps are never financial review reasons, and are always reported on their own. Allocation follows a declared rule per charge type, in whole monetary units, and fees, credits and other charges move only under an explicit rule; the design's preferred basis for usage, the estimated-cost share, is available alongside a request-count share. All arithmetic is exact decimal, and floating-point numbers are rejected at the input.

**Assumptions not yet tested.** That the synthetic profiles, and the delivered formats checked only against documentation, examples and locally written payloads, are close enough to what real accounts and gateways produce that verifying them will mean adjusting parsers rather than redesigning the canonical records. That account and billing-period grain is a useful first comparison for Bedrock, given that CUR carries no request ids. That the runner, which already does no I/O beyond reading bytes, can be called unchanged from AWS jobs. That a simpler execution engine than Spark is enough for a first AWS deployment at small volume.

---

## 8. Scope of This Document

This repository's documentation is self-contained: everything needed to install, run and understand the program, and the intended AWS design as far as it is settled, is described here and in the documents it links. The source-authority rules are stated in sections 6 and 7 and in `docs/source-compatibility.md`. Parts of the AWS design that have no code yet, such as batch selection, the table schemas and the reporting marts, are described only at the level of section 5. Each is documented in full alongside the code that implements it, and until then section 5 is the whole of what this repository says about it. The exception is raw object registration: its contract is specified in full in `docs/raw-object-registration.md`, its logic, adapters and Lambda functions are implemented and tested offline, and its Terraform and deployment package are described in `docs/registration-infrastructure.md`, validated offline and never applied.
