# The Analyst

The analyst answers questions about one reconciliation in the terminal. A model chooses which read-only analytical tools to call. The tools return facts that the reconciliation engine calculated, each with its evidence. The model then states its answer as typed statements that cite those facts. The program checks each statement against the facts the model actually received and writes every figure itself, so no amount in an answer comes from the model. A conversation can continue with follow-up questions, the model can ask for a clarification, and a conversation can be stored in a local session database and resumed later.

Two kinds of model are available. A scripted model plays a JSON file and contacts nothing; it is how the analyst is demonstrated and tested. An Amazon Bedrock model sends requests to AWS, only for inputs declared synthetic, only after you agree, and only when you configure it explicitly. **No real model has been run against this program.** The Bedrock adapter is tested only with stubbed responses, and every transcript in this guide comes from a scripted model.

`docs/command-line.md` section 8 is the reference for every `ask` option, message and exit status. This guide explains how the parts fit together, walks from installation to a stored conversation, and states the limits in one place.

---

## Contents

1. [What the Analyst Does](#1-what-the-analyst-does)
2. [From Installation to a Conversation](#2-from-installation-to-a-conversation)
3. [Tools, Facts and Evidence](#3-tools-facts-and-evidence)
4. [Answers and Their Checks](#4-answers-and-their-checks)
5. [What a Model Receives](#5-what-a-model-receives)
6. [Conversations and Their Limits](#6-conversations-and-their-limits)
7. [Stored Conversations](#7-stored-conversations)
8. [Amazon Bedrock](#8-amazon-bedrock)
9. [Limits and What Is Not Claimed](#9-limits-and-what-is-not-claimed)
10. [How the Analyst Is Tested](#10-how-the-analyst-is-tested)

---

## 1. What the Analyst Does

The analyst reads one input: a scenario directory, which it runs in memory exactly as `run` would without publishing anything, or a published run directory, which it accepts only after the run manifest's digests and the report's structure, references and internal agreement check out. Either way the tools read the same JSON report document and never open the evidence files again. The analyst writes nothing except the session database you name and the files SQLite and its lock keep beside it, and the input directory is unchanged afterwards.

A question goes through a LangGraph graph. Every model request is counted before it is sent. The model's response is sorted: analytical calls are run in order and their results returned to the model, a `submit_answer` call is checked as an answer, an `ask_clarification` call pauses the question for your reply, and anything malformed is answered with a request to repair it while the question's budget allows. Follow-up questions are asked in the same conversation, so the model can cite facts it received for earlier questions. A clarification and its reply belong to the question that asked for it and share its budget.

The analyst only reads. It has no tool that changes evidence, policies, reports or financial results, and the financial core is unchanged by it. Questions outside what the report can answer, such as a forecast, a change to the data or a calculation no tool provides, are answered with an `unsupported` statement rather than an invented figure.

**Files and code:** `src/ai_cost_intelligence/analyst/` (`source.py`, `tools.py`, `facts.py`, `answer.py`, `conversation.py`, `limits.py`, `render.py`, `preview.py`); `src/ai_cost_intelligence/analyst/agent/` (`graph.py`, `state.py`, `terminal.py`); `src/ai_cost_intelligence/reporting/published_run.py`.

---

## 2. From Installation to a Conversation

The commands below run from the root of a checkout, as the README's quick start leaves you, because the example scripts live in `examples/scripted-models/` and are not part of the installed package. Each was run from a fresh, non-editable installation, and every transcript is the program's own output. Paths and thread ids will differ on your machine.

**Install.** The base installation has no third-party dependencies and is enough to inspect a report. Conversations need the `agent` extra, and Bedrock needs the `bedrock` extra, which includes it. This program is not published on a package index, so the extras are installed from the top directory of a checkout at the same version as the installed command; without them, `ask` prints that instruction with the version. The constraint files pin the versions the tests run with:

```sh
python -m pip install .                                        # base: reports, --tool, --preview-data
python -m pip install -c constraints/agent.txt ".[agent]"      # adds conversations and sessions
python -m pip install -c constraints/bedrock.txt ".[bedrock]"  # adds the Bedrock adapter
ai-cost-intelligence demo --output ./output/demo
```

**Inspect a report without a model.** These need no extra, no model and no network:

```sh
ai-cost-intelligence ask --published ./output/demo --tool financial_summary
ai-cost-intelligence ask --published ./output/demo --tool request_detail --arg request=R2
ai-cost-intelligence ask --published ./output/demo --preview-data
```

`--tool` prints one analytical tool's result exactly as a model receives it: JSON holding facts and rows made of amounts, counts, codes, dates, fact ids, evidence ids and handles such as `R2`, which stand for report text. `--preview-data` reads every tool over every argument value and every page and lists each distinct fact and row a model could be given. For the demo that is 296 facts and 69 rows. It is an upper bound on the report-derived data a conversation could send, not a picture of any one request.

**Run the scripted demonstration.** One question, answered by `examples/scripted-models/demo-variance.json`:

```sh
ai-cost-intelligence ask --published ./output/demo --model scripted:examples/scripted-models/demo-variance.json --question "What is the variance?"
```

Its standard output is shown in `docs/command-line.md` section 8, and a test checks that the command still prints exactly that. The script decides nothing: it makes one tool call and then submits the answer written in the file. What the demonstration shows is the program's side, which counts the requests, runs the tool, checks the submitted statement against the fact the tool returned and writes the figure from that fact.

**Start a conversation.** Without `--question`, questions are read one per line, and a clarification the model asks for is answered by the next line. `--session-db` stores the conversation from the first question on. The script `examples/scripted-models/demo-conversation.json` answers the three questions below in this order; the transcript shows what you type after each prompt, and two lists of evidence references are cut short where marked:

```text
$ ai-cost-intelligence ask --published ./output/demo --model scripted:examples/scripted-models/demo-conversation.json --session-db ./sessions/analyst.db
Conversation about the published run /home/you/ai-cost-intelligence-aws/output/demo (declared synthetic)
  The manifest and both reports match by size and SHA-256 digest, so these files belong together. That shows consistency, not authenticity: it does not show who wrote the files or that the evidence behind them is genuine. The original evidence was not opened.
Model: scripted, from examples/scripted-models/demo-conversation.json. It plays a fixed script and contacts no model service; its answers are checked like any model's.
Session: kept as 7581f8b3855471441b6f6d1c6d407d0e in ./sessions/analyst.db from the first question on. It holds your questions as typed and the amounts, counts, codes and handles the tools returned, so treat it as private.
Limits: 8 model requests and 16 tool calls per question; 80 requests and 50 questions per conversation.
Type a question. Commands: :evidence E3, :activity, :sent, :quit.
> What is the variance?
Tool activity:
  Q1  financial_summary  ok  2 rows

Question 1: answered. Each statement was checked against the facts the tools returned, and its figures are written from them.
Reading conditions: none

S1  variance amount of period: 0.1200150000 USD [calculated difference; net cost where stated, else unblended, per row]  [E10, E3]

Model's explanation (not verified: only its form was checked, and it holds no numbers in digits):
  The estimate and the bill differ by the amount in [S1].

Financial review: REQUIRED (consolidation_discrepancy, usage_variance_outside_tolerance)
Ownership: 6 of 7 attributed, 1 unattributed, 0 in conflict
Allocation: not every line fully allocated

E10  report_section: pointer /financial/period/comparison/variance_amount
E3  report_section: pointer /billing/revisions/1/profile

> What changed when the bill was corrected?

Question 2: the analyst asks for a clarification before answering.
The analyst asks (the model's words, not verified):
  Which two bills should I compare?
Options:
  V1 (revision cur-2026-10-provisional)
  V2 (revision cur-2026-10-final)

reply> The first bill against the final one
Tool activity:
  Q2  revision_difference V1 (revision cur-2026-10-provisional) V2 (revision cur-2026-10-final)  ok  13 rows

Question 2: answered. Each statement was checked against the facts the tools returned, and its figures are written from them.
Reading conditions: none

S1  bill difference of V2 (revision cur-2026-10-final), V1 (revision cur-2026-10-provisional): -1.0000000000 USD [calculated difference; net cost where stated, else unblended, per row; by billing-revision-difference-v1], which is 3.8700150000 USD minus 4.8700150000 USD  [E24, E32, E33, E34, E35, E36, E20, E22, E3, E23, E26, E27, E28, E29, E30, E31, E25]
S2  charge type change of V2 (revision cur-2026-10-final), credit: -1.0000000000 USD [calculated difference; net cost where stated, else unblended, per row; by billing-revision-difference-v1], which is -1.0000000000 USD minus 0 USD  [E22, E3, E23, E26, E25]

Model's explanation (not verified: only its form was checked, and it holds no numbers in digits):
  The later bill [S1] differs from the earlier one by its credit [S2].

Financial review: REQUIRED (consolidation_discrepancy, usage_variance_outside_tolerance)
Ownership: 6 of 7 attributed, 1 unattributed, 0 in conflict
Allocation: not every line fully allocated

E24  revision: identifier cur-2026-10-final
E32  report_section: pointer /billing/revisions/1/lines
[... six billing-line references, each with its file, row and record hash ...]
E3  report_section: pointer /billing/revisions/1/profile
E23  revision: identifier cur-2026-10-provisional
E26  report_section: pointer /billing/revisions/0/lines
[... five more billing-line references ...]
E25  report_section: pointer /billing/revisions/0/profile

> :quit
```

The first answer states a figure the engine calculated. The second is a difference: the bill difference helper subtracted the earlier bill's total from the later one's, and the statement names that result and its two operands in order, so the program can print both. The model's prose appears under its own heading, and only its form was checked. `:evidence E33` prints any evidence reference again, `:activity` lists every tool call of the conversation, and `:sent` shows the requests this process handed to the model.

**Resume it.** `--list-sessions` reads the database without writing to it. `--resume` opens the conversation again on the same input, checks it, and continues:

```text
$ ai-cost-intelligence ask --session-db ./sessions/analyst.db --list-sessions
Conversations stored in ./sessions/analyst.db: 1
  7581f8b3855471441b6f6d1c6d407d0e  idle  published run /home/you/ai-cost-intelligence-aws/output/demo  2 question(s)  last outcome answered
$ ai-cost-intelligence ask --session-db ./sessions/analyst.db --resume 7581f8b3855471441b6f6d1c6d407d0e --model scripted:examples/scripted-models/demo-conversation.json
[... the same four opening lines as above ...]
Resumed: 2 question(s) asked and 5 model request(s) made so far, 0 with an unknown outcome.
Type a question. Commands: :evidence E3, :activity, :sent, :quit.
> Why is review required?
Tool activity:
  Q3  overview  ok  2 rows

Question 3: answered. Each statement was checked against the facts the tools returned, and its figures are written from them.
Reading conditions: none

S1  financial review status, financial review of run: required  [E42]
S2  financial review status, review reason of run, consolidation_discrepancy: consolidation_discrepancy  [E43]
S3  financial review status, review reason of run, usage_variance_outside_tolerance: usage_variance_outside_tolerance  [E44]

Model's explanation (not verified: only its form was checked, and it holds no numbers in digits):
  Review is required for the two reasons in [S2] and [S3].

Financial review: REQUIRED (consolidation_discrepancy, usage_variance_outside_tolerance)
Ownership: 6 of 7 attributed, 1 unattributed, 0 in conflict
Allocation: not every line fully allocated

E42  report_section: pointer /review/requires_review
E43  report_section: pointer /review/reasons/0
E44  report_section: pointer /review/reasons/1

> :quit
```

The resumed conversation counts the five requests already made, because a script's step n answers the conversation's n-th request, whichever process makes it. A one-shot `--question` with `--session-db` that needs a clarification exits with status 7 and prints the command that continues it; add `--question` with your reply to that command, or run it without `--question` and type the reply. `--forget THREAD` deletes a conversation's rows.

**Configure Bedrock.** These commands have the form a Bedrock conversation takes. **They have not been run against the live service**, and running them may incur charges to your AWS account:

```sh
# Not run live: a conversation, which asks you to agree before anything is sent.
ai-cost-intelligence ask --published ./output/demo --model bedrock:us.anthropic.claude-sonnet-4-6 --region us-east-1

# Not run live: one question, agreed to in advance with --yes.
ai-cost-intelligence ask --published ./output/demo --model bedrock:us.anthropic.claude-sonnet-4-6 --region us-east-1 --yes --question "What is the variance?"
```

Before anything is sent, the command describes what it would send and asks. The text below was produced by the first command with `no` typed at the prompt, with the network blocked; no credential was looked up and nothing was sent:

```text
Hosted model: Amazon Bedrock, Claude Sonnet 4.6 through the inference profile us.anthropic.claude-sonnet-4-6 in us-east-1. Hosted: requests leave this machine.
Each request sends the fixed instructions and tool definitions, your questions and replies as typed, the model's own earlier turns, and the tool results it asks for. Tool results hold amounts, counts, codes, dates, fact ids and handles; report text such as account ids, ARNs, names, file names, descriptions and tags is never sent.
From this input, at most 296 distinct facts and 69 rows could be sent; ask --preview-data shows every one.
Limits: 8 requests per question and 80 per conversation (80 left), 16 tool calls per question.
Requests: 4096 output tokens at most, tool choice auto, thinking off, temperature 0, no streaming. Each is sent once and never retried; a connection may take 10 s to open and a response 180 s to arrive.
The configuration was checked offline against an allowlist verified on 2026-12-09. That does not show that your account may use this model, that it is available in us-east-1, or where a profile routes requests.
Credentials come from the standard AWS chain and are never printed or stored.
Send requests to Amazon Bedrock? Type yes to agree: no
Not agreed. Nothing was sent.
```

Section 8 summarizes the Bedrock configuration, and `docs/command-line.md` section 8 gives it in full.

**Files and code:** `examples/scripted-models/demo-variance.json` and `demo-conversation.json`; `src/ai_cost_intelligence/cli.py` (the `ask` parser and `_ask`); `src/ai_cost_intelligence/analyst/agent/terminal.py`; `src/ai_cost_intelligence/analyst/agent/scripted.py` (`load_script`); `pyproject.toml` (the `agent` and `bedrock` extras); `constraints/`.

---

## 3. Tools, Facts and Evidence

There are twelve analytical tools. They take handles, codes and continuation tokens as arguments, never a path or free text, except `find`.

| Tool | Returns |
| --- | --- |
| `overview` | The input, its scope and period, the three separate statuses (financial review, ownership, allocation) and the conditions that weaken any reading. |
| `financial_summary` | The period's estimate, usage cost and bill, the comparison and its variance, the bridge amounts and the charges behind them. |
| `discrepancies` | Requests whose usage sources disagree, with each field's difference, and requests that are unresolved, replayed or in conflict. |
| `request_detail` | One request's quantities, consolidation, estimate components and ownership. |
| `billing_history` | Every billing revision in chain order, with its status and amount basis, and no totals. |
| `revision_difference` | Totals of two bills, the later minus the earlier, and changes by charge type and charge key; by default the active bill against the bill it replaced. |
| `ownership` | Ownership decisions, their mappings and conflicts, for every request, one request or one status. |
| `allocation` | How the active bill is allocated: totals, owners, reasons, weights and the unallocated amounts split by sign. |
| `allocation_line` | One billing line's allocation rule, outcome, shares and weights. |
| `source_completeness` | Each usage source and billing revision's completeness, rejected records and exclusions. |
| `compare_facts` | Whether one fact is greater than, less than or equal to another, refused for facts of different measures, units, bases or amount bases and for unknowns. |
| `find` | Handles whose report text equals or contains a text the model sends, such as a name from your question. |

**Facts.** A fact is one value about one subject: an amount, a count, a percentage, a moment or a code, or an explicit unknown with the reason it is unknown. A known zero is `0` and an unknown is `null` with a reason; the two are never confused. Each fact names its measure, unit and basis (a billed charge, an estimate, a calculated difference and so on), whether the engine stored it or a named calculation derived it, and the evidence it rests on. An amount that rests on a bill also names that bill's amount basis, and two amounts are ordered only when both bases are established and equal. Fact ids such as `F9` are numbered in the order results reach the model, so they belong to one conversation.

**Calculations.** Figures come from the report as it states them, or from four named calculations: the bill difference and the split of unallocated amounts by sign, both in the reconciliation core, and the token-count difference and the ordering of two facts in the analyst. Nothing is rounded, and a saved figure is never repaired or recomputed.

**Handles and evidence.** Report text, such as account ids, ARNs, names, file names, locators, hashes, request and line ids, descriptions, tags, usage types and model names, never appears in a tool result. A handle such as `R2`, `V1` or `O1` stands for it, and only the local registry resolves it. Evidence ids such as `E10` point to a section of the report, a request, a billing line or source record with its file, row and record hash, or a mapping, revision, source or policy by its identifier. They are resolved and shown in full only on your terminal.

**Results.** A result is `ok`, `unavailable` (the report cannot give the answer, such as a bill difference when there is no complete bill), `not_found` (a handle or fact names nothing in this conversation) or `invalid_argument`. Long results come a page at a time, at most 50 rows and 24 KiB, with a continuation token for the next page. Reading conditions, such as incomplete usage or a stale bill, travel with every result they weaken and are printed with every answer.

**Files and code:** `src/ai_cost_intelligence/analyst/tools.py` (`Analyst`, `TOOLS`); `facts.py` (`Fact`, `to_model`, the registries); `calculations.py`; `src/ai_cost_intelligence/reconciliation/revision_difference.py` and `unallocated_split.py`; `src/ai_cost_intelligence/analyst/schemas.py` (the tool definitions a model receives).

---

## 4. Answers and Their Checks

A model answers by calling `submit_answer` with typed statements and optional prose. Each statement names facts the model has received:

| Statement | States |
| --- | --- |
| `value` | A known fact, repeating its subject, measure, qualifier, unit, basis and amount basis. |
| `unknown` | A fact whose value is unknown, with the fact's own reason. |
| `difference` | A difference a calculation produced, with its two operands in order. |
| `comparison` | A `compare_facts` result, with its two operands in order. |
| `status` | One of the three separate statuses (financial review, ownership, allocation), with a fact of that kind. |
| `unsupported` | That the request is outside what the analyst does: a forecast, a change to the data, a calculation no tool provides, a causal explanation, or something outside the report. |

Every field is checked together against the fact: a right number under the wrong subject, qualifier, unit, basis or amount basis matches nothing. A fact counts as delivered only once a result holding it reached the model, in this question or an earlier one, so a fact from an unread page, a withheld result or a refused call cannot be cited. The program then writes each statement's sentence from the fact itself, with its exact digits and sign, so the model never writes a figure. Prose may refer to statements as `[S1]`. It may not hold a number written in digits, other than a date or a digit inside an identifier such as `R7`. Nothing else about it is checked, and it is printed under a heading that says so.

An answer that fails its checks is returned to the model with the reasons, as codes and positions only, and the model may try again up to two times within the question's requests. A question can end answered, waiting for a clarification, refused by the model, or without a verified answer because a limit was reached, a request failed or its outcome is unknown. Without a verified answer, the facts gathered so far are printed as unverified. The three statuses are printed after every answer, each on its own line, so a clean reconciliation never hides an ownership or allocation gap.

Report text and model text reach the terminal escaped: control characters, escape sequences and invisible formatting characters, such as direction overrides, show as codes such as `\u202e`.

**Files and code:** `src/ai_cost_intelligence/analyst/answer.py` (`check_answer`); `render.py` (`render_answer`, `render_unverified`, `escape`); `schemas.py` (`submit_answer`, `ask_clarification`).

---

## 5. What a Model Receives

Each request carries the fixed instructions, the tool definitions, your questions and clarification replies **as typed**, the model's own earlier turns, and the tool results it asked for. The instructions and tool definitions are fixed text that holds no report data. Tool results hold only amounts, counts, codes, dates, fact ids, evidence ids, handles and continuation tokens, and the program refuses to build a result holding anything else, so report text cannot reach a model through a tool. `find` adds only which handles' text matches a text the model sends, and `compare_facts` only the order of two listed facts.

Your own words are the exception. A question or reply that names an account, an application or a person is sent as typed. Type only what you are willing to send. `--preview-data` shows every fact and row a model could be given from an input, but not your questions, and `:sent` shows each request this process actually handed to the model, recorded at the hand-over. It is the content the model is given, not the provider's wire format, and it never shows reasoning.

A hosted model is used only for inputs declared synthetic, only after the disclosure in section 2, and only once you agree. LangSmith tracing is switched off for every request, whatever the environment says, and the tests check that nothing is attempted with tracing variables set.

**Files and code:** `src/ai_cost_intelligence/analyst/agent/instructions.py`; `src/ai_cost_intelligence/analyst/facts.py` (`to_model`); `src/ai_cost_intelligence/analyst/preview.py`; `src/ai_cost_intelligence/analyst/agent/terminal.py` (`render_sent`, the consent gate); `src/ai_cost_intelligence/analyst/agent/graph.py` (tracing).

---

## 6. Conversations and Their Limits

| Limit | Value |
| --- | ---: |
| Questions per conversation | 50 |
| Model requests per conversation | 80 |
| Model requests per question, including repairs, reminders, clarification turns and the last request | 8 |
| Analytical tool calls per question, invalid calls included | 16 |
| Repairs of a refused answer per question | 2 |
| Rows per result page | 50 |
| Bytes per result | 24 KiB |
| Bytes of results per question | 200 KiB |
| Output tokens per request | 4,096 |

Every model request is counted when it is reserved, before it is sent, whatever it is for, and the last request of a question tells the model it is the last. A result too large to deliver is withheld, and the model receives a short notice instead. When a limit is reached the question ends with that limit's code; nothing is cut silently.

Requests are never retried. A request whose outcome cannot be known, because the user stopped the command while it was out or a connection failed after it may have reached the provider, stays counted, is recorded as `request_outcome_unknown` and is never sent again, in this run or a resumed one. A question that stopped part way continues first when its conversation is resumed. Ctrl-C ends the command at once with status 130, and nothing more is asked or sent. If the program reading standard output closes it, as `head` does, the command stops quietly with status 141 at the next thing it writes: nothing more is read, asked or sent, and a stored conversation is released with every answered question kept. `docs/command-line.md` section 8 gives the details.

Input that is not text is refused before it reaches the conversation: a line of standard input that is not valid in its encoding is not used, replaced or normalized, and a clarification it was meant to answer stays pending; a `--question` that is not text exits with status 2.

**Files and code:** `src/ai_cost_intelligence/analyst/limits.py` (`Limits`, `Budget`); `src/ai_cost_intelligence/analyst/conversation.py`; `src/ai_cost_intelligence/analyst/agent/graph.py`; `src/ai_cost_intelligence/analyst/agent/terminal.py` (`read_line`).

---

## 7. Stored Conversations

Without `--session-db`, a conversation is held in memory and nothing is written. With it, the conversation is stored in that SQLite file from the first question on, through LangGraph's SQLite checkpointer. The database holds your questions as typed, the model's turns, and the amounts, counts, codes and handles the tools returned, so treat it as private. It does not hold report text: the registries that resolve handles are rebuilt from the report on resume and checked against stored digests. The text of a failed step's exception is not stored either.

The files written are the database, SQLite's own companions beside it and one lock file. They are created owner-only where the platform supports permissions, and none may lie inside the input directory. Checkpoints are serialized strictly, with nothing pickled. A database is marked with its own application id and format version, and a file without both is refused, never written, reset or migrated. One process at a time may use a conversation; the lock is a POSIX byte-range lock on the lock file, released when the process ends, however it ends.

Resuming never sends a request by itself. It opens the input the conversation began with, read again through the same checks, and rebuilds the conversation by replaying every logged tool call against it. It refuses to continue when the input changed, was republished or is missing, when the replay does not reproduce a logged result, when the registries do not match their stored digests, or when the questions, answers and counters recorded in the checkpoint do not agree with one another. Nothing is repaired, reset or skipped. `--forget` deletes a conversation's rows; SQLite may keep the old bytes in free pages or its write-ahead log until they are overwritten, so this is not secure erasure.

**Files and code:** `src/ai_cost_intelligence/analyst/agent/session.py`; `store.py` (the database, its serializer and `ThreadLock`); `resume.py` (the checks); `src/ai_cost_intelligence/analyst/conversation.py` (`Conversation.rebuild`).

---

## 8. Amazon Bedrock

`bedrock:PROFILE --region REGION` uses Bedrock's Converse API through LangChain's `ChatBedrockConverse`. Nothing about the model or the Region is read from the environment, and both are checked offline against a small allowlist before the input is read: Claude Sonnet 4.6 and Claude Haiku 5.5 through named geographic inference profiles, each from the source Regions its official model card lists, or an application inference profile ARN with `--base-model` declaring the model it was made from. Bare model ids and global profiles are refused. These checks do not show that your account may use the model, that it is available in the Region, or where a profile routes requests, and no call is made to find out.

After you agree, and not before, credentials are looked up through the standard AWS chain. They are never printed or stored. Each request allows 4,096 output tokens, uses tool choice `auto`, turns extended thinking off, does not stream, and is sent exactly once: botocore is limited to one attempt, and neither LangChain nor this program retries or falls back to another model. A response is checked before anything keeps it or any tool runs, for size, encoding, nesting, numbers, Unicode text and shape; one that fails ends the question as a model error, stays counted and is never sent again. An error Bedrock returns is shown as its code, HTTP status, request id and a fixed hint, never the service's own message. Requests may be charged to your AWS account.

**Files and code:** `src/ai_cost_intelligence/analyst/providers/bedrock_config.py` (the allowlist, verified 9 December 2026); `src/ai_cost_intelligence/analyst/providers/bedrock.py`; `src/ai_cost_intelligence/analyst/bounded_json.py`; `docs/command-line.md` section 8.

---

## 9. Limits and What Is Not Claimed

- **No real model has been tested.** Every conversation in the test suite and in this guide uses a scripted model, and the Bedrock adapter has been tested only with stubbed responses. A stubbed response shows that the library accepts the requests and that the adapter reads the responses; it does not show how the live service or a real model behaves, how well a real model chooses tools, or what a conversation costs.
- **The input is only as good as its source formats.** The analyst explains the report and nothing more. The report rests on input profiles that are synthetic, or on delivered formats checked against official examples, official documentation or locally run software, never against a real account's export. `docs/source-compatibility.md` gives the evidence level of each conclusion, and `docs/implementation-status.md` lists the unsupported cases, such as cached-token Bedrock records, reservation and Savings Plans rows, other providers and other currencies.
- **A published run's checks show consistency, not authenticity.** Matching digests show that the report, its Markdown and its manifest belong together and agree. They do not show who wrote them or that the evidence behind them is genuine, because anyone who can change a report can change its digests. The evidence is never opened again.
- **Statement checks do not verify prose.** The program checks every statement's facts and writes every figure, but the model's prose is checked only for its form. Numbers written as words are not caught, and what the prose claims, including any explanation of cause, is not verified. The tools check consistency with the report, so an answer is not a financial audit.
- **Your words leave the machine with a hosted model.** Report-derived text stays local, but questions and clarification replies are sent as typed and stored as typed in a session database.
- **Budgets end questions.** A question that needs more than 8 requests or 16 tool calls, or results larger than the size limits allow, ends without a verified answer; the limits are fixed in this version.
- **Unknown outcomes are not resolved.** A request whose outcome is unknown is never resent, so a question may end without an answer even though the provider may have produced one and may have charged for it.
- **Sessions are local, private and unencrypted.** A session database is a plain SQLite file protected only by its owner-only permissions. Deleting a conversation is not secure erasure. A database from another format is refused rather than migrated.
- **Platform.** The package supports Python 3.11. The tests run on Linux in CI, and the package is developed and tested on macOS; Windows is not tested, and stored conversations need POSIX file locks, so `--session-db` is refused where they are unavailable.
- **Output recovery is still manual.** `demo` and `run` restore the previous output after ordinary errors, but publication is not crash-safe. After a killed run, recovery follows the manual procedure in `docs/command-line.md` section 4, and no command performs it. The analyst reads published runs and never repairs one.

**Files and code:** `docs/source-compatibility.md`; `docs/implementation-status.md`; `docs/command-line.md` sections 4 and 8.

---

## 10. How the Analyst Is Tested

The tests run in four environments: the base installation, an environment with the `agent` extra, one with the `agent` and `ui` extras, and one with the `bedrock` extra, each a separate CI job. In every one, the network and LangSmith tracing are blocked and any attempt fails the test. Twenty-three evaluation cases ask questions over the demo, the example scenarios and edited copies of the demo; their expected facts were derived by hand in `tests/expected/analyst-cases.md` before the tools were written, and each case lists what an answer must and must not say. The same cases are asked through the real graph with a scripted model, and each forbidden claim is attempted as prose: one holding a number in digits is refused, and any other can appear only under the heading that says the prose was not verified, never as a statement. Other tests drive the graph through follow-ups, clarifications, repairs, limits, failures and stops; store conversations in one process and resume, tamper with or stop them from another; run the installed `ask` command from outside the repository; and run the Bedrock adapter against a real botocore client whose responses are stubbed. `docs/testing.md` section 7 describes them.

**Files and code:** `tests/analyst/`; `tests/agent/`; `tests/integration/test_ask_command.py` and `ask_support.py`; `tests/unit/test_bedrock_config.py`; `tests/expected/analyst-cases.md`; `.github/workflows/ci.yml`.
