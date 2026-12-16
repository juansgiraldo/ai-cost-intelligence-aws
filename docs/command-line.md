# Command Line

The `ai-cost-intelligence` command runs one scenario and publishes its JSON report, its Markdown report and a run manifest. Its `ask` command answers questions about a scenario or a published run, as section 8 describes. It runs entirely on your machine. It needs no AWS account, no credentials and no network access, and it starts no server or container. The one exception is an `ask` conversation with a Bedrock model, which you choose explicitly and agree to before anything is sent. The bundled demonstration scenario uses synthetic data only.

---

## 1. Installation

The package supports Python 3.11. Create a virtual environment with a Python 3.11 interpreter and install the package into it. Installing is the only step that uses the network, to fetch the build tools.

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install .            # or, for development: python -m pip install -e ".[dev]"
```

This installs the `ai-cost-intelligence` command. It has no third-party dependencies. Conversations with the `ask` command need the optional `agent` extra, and a Bedrock model the `bedrock` extra. This program is not published on a package index, so both are installed from a checkout of the source at the same version as the installed command, in the checkout's top directory, with the pinned versions the tests use: `python -m pip install -c constraints/agent.txt ".[agent]"` or `python -m pip install -c constraints/bedrock.txt ".[bedrock]"`. When an extra is missing, `ask` prints the same instruction with the installed version, and `ask --help` shows it too. `python -m ai_cost_intelligence` is equivalent and accepts the same arguments. `ai-cost-intelligence --help` lists the commands, `ai-cost-intelligence demo --help` and `ai-cost-intelligence run --help` describe each one, and `--version` prints the installed version.

**Styled terminal output.** The optional `ui` extra, installed from a checkout with `python -m pip install -c constraints/ui.txt ".[ui]"`, lays out the summary of `demo` and `run`, and the header, tool activity and answers of `ask`, with Rich, on each stream that is an interactive terminal. The figures are the report's exact texts, statuses, cost basis, reading conditions and evidence references stay visible, readable explanations come first with their codes dimmed after them, and nothing is shortened: long values wrap. `--plain`, `TERM=dumb`, a pipe or a file always print the plain text described in this document, byte for byte, and Rich is then never imported. On a terminal narrower than 80 columns the `ask` header is compact: it names the input and the model, says whether the input is declared synthetic, whether the model is scripted or hosted and whether the session is stored, and that the reports' digests show consistency, not authenticity; `--plain` prints the full header, limits included. A hosted model's disclosure and agreement, the conversation commands, `--tool`, `--preview-data` and the session listing always print plain text. Styling never changes the published files, the exit status or what is sent to a model.

---

## 2. Running the Demo

```sh
ai-cost-intelligence demo --output ./output/demo
```

The demo scenario ships inside the installed package, so this works from any directory, not only from a checkout of the repository. Its data is synthetic and deliberately contains findings, a pricing variance and a disagreement between provider and gateway token counts among them, so a successful demo run reports that financial review is required. From a checkout, `make demo` runs it into `output/demo` with `--force`, replacing the previous demo output.

---

## 3. Running Your Own Scenario

```sh
ai-cost-intelligence run --input ./path/to/scenario --output ./output/custom
```

`--input` names a scenario directory: a `scenario.json` manifest and the reference and evidence files it declares, as described in the input profiles. The scenario files are only read, never changed. Relative paths are resolved from the current directory, and paths containing spaces work when quoted.

---

## 4. Where Output Is Saved

`--output` is required. The command publishes three files into that directory, creating it and any missing parents first:

| File | Contents |
| --- | --- |
| `report.json` | The versioned JSON report, described in the report format document. |
| `report.md` | The Markdown report, rendered from the same JSON document. |
| `run-manifest.json` | The scenario, the implementation and policy versions, every scenario file the run consumed with its SHA-256 digest, and the digests of the two reports. |

All three are UTF-8, end with a newline and depend only on the scenario's contents and the installed version. They hold no clock reading and no absolute path, so running the same scenario again, from any directory or into any output directory, gives byte-identical files.

**Occupied directories.** Without `--force`, the output directory must be new or empty. A directory holding anything at all, even an unrelated or hidden file, is refused before the scenario runs, and nothing is changed. With `--force`, a non-empty directory is accepted: the three output files are replaced and every other file and directory in it is kept. Even with `--force`, a directory occupying one of the three names is never replaced. The output directory may never be the scenario directory or lie inside it, so a run can never overwrite or add to its inputs.

**How publication works.** The run finishes and all three files are rendered in memory before anything is written. The command then creates a lock file, `.ai-cost-intelligence.lock`, exclusively in the output directory. While it holds the lock, it checks the directory again, writes the three new files into a private staging directory (`.ai-cost-intelligence-staging-*`), moves any previous output files into a private backup directory (`.ai-cost-intelligence-previous-*`), and moves the new files into place, the run manifest last. Only then does it delete the backup and staging directories, release the lock and print its summary.

**What a failure leaves.** If an ordinary error interrupts publication, such as a full disk, a permission problem or a failed rename, the command withdraws the files it had placed, moves the previous files back, removes its own staging and backup directories and releases its lock. The directory then holds exactly what it held before the run, and the error says so. If restoring itself fails, the error names every file that could not be put back and where it is kept, and every file of this run that could not be withdrawn. Cleanup only ever removes the lock, staging and backup entries this run created and the files it placed. It never removes a file it did not write.

**What is not guaranteed.** Publication is not crash-safe. Moving the files in is a sequence of renames, not one atomic step. If the process is killed, or the machine loses power, partway through, the directory can hold a mixed or partial set, and the lock and private directories stay behind. After an interrupted forced replacement, the backup directory may then hold the only copy of the previous output. Nothing recovers from this automatically, and no later run deletes a backup directory; recovery is by hand, as described below. A set is complete exactly when the `outputs` digests in `run-manifest.json` match `report.json` and `report.md`. Because the manifest is moved in last and moved out first, a manifest that is missing or does not match means the set is incomplete. Readers looking at the directory during publication can briefly see the previous files missing.

**Competing runs.** Only one run can hold the lock. A second run writing to the same directory is refused with exit status 3, and it changes, overwrites and deletes nothing: not the files, not the other run's private directories, not its lock. A lock is removed only by the run that created it. Without `--force`, at most one of several simultaneous runs into a new directory succeeds. If a run was killed, its lock stays and later runs are refused, with and without `--force`, until the directory has been recovered by hand.

**Recovering an interrupted run.** A later run refused with *in use by another ai-cost-intelligence run* changes nothing, and its message lists any backup directories it finds. Recover in this order:

1. **Confirm that no writer is active.** Check that no `ai-cost-intelligence` process is still writing to the directory; the lock file holds the process id of the run that created it. If one is running, wait for it. Do not touch the lock until you are sure.
2. **Keep the backups.** Leave every `.ai-cost-intelligence-previous-*` directory where it is while you assess the output. The run moves the previous files into it one at a time, the run manifest first, so after an interruption the previous set can be split: the files already moved are in the backup, and the rest are still in the output directory. The backup can hold the only copy of the previous complete output.
3. **Validate the published files.** The files in the output directory form a complete set only when `run-manifest.json` is present and the `sha256` and `size` of each entry in its `outputs` match `report.json` and `report.md`. For example:

   ```sh
   python - output/custom <<'EOF'
   import hashlib, json, pathlib, sys
   d = pathlib.Path(sys.argv[1])
   if not (d / "run-manifest.json").is_file():
       sys.exit("run-manifest.json is missing: the set is incomplete")
   manifest = json.loads((d / "run-manifest.json").read_text("utf-8"))
   for row in manifest["outputs"]:
       path = d / row["path"]
       data = path.read_bytes() if path.is_file() else None
       ok = data is not None and len(data) == row["size"]
       ok = ok and hashlib.sha256(data).hexdigest() == row["sha256"]
       print(row["path"], "matches" if ok else "MISSING OR DOES NOT MATCH")
   EOF
   ```

   A missing manifest, a missing report or a mismatch means the set is incomplete. The same check, pointed at a backup directory, shows whether the backup alone holds a complete previous set.
4. **Recover a complete matching set before removing anything.** If the published set is incomplete, take the backup's `run-manifest.json`, which describes the previous set, and find the reports whose digests it lists, in the backup or still in the output directory. Put those three files in place in the output directory, or copy them somewhere safe, and validate them as in step 3. Alternatively, run the scenario again into a new, empty directory to produce the new output; that does not recover the previous output, so keep the backup.
5. **Then remove the recovery artifacts.** Once the output directory holds a complete matching set, or the backup's output has been copied elsewhere, delete the lock file and any `.ai-cost-intelligence-staging-*` directory, which holds only unpublished output of the interrupted run that running it again reproduces. Delete a backup directory only after its output has been restored or copied elsewhere, never while it holds output that exists nowhere else.

---

## 5. Success and Financial Review

The summary printed on success names the scenario and the three output paths, then gives the financial review status and, on separate lines, usage evidence, the billing state, billing evidence, ownership and allocation. These are separate questions, and each line answers only its own.

**Success means the output was published.** It does not mean the figures reconcile. The report is the product, so a run whose evidence is incomplete, whose bill is missing or stale, or whose estimate differs from the bill still succeeds and exits 0, and the report explains each limitation.

**Financial review** concerns the financial reconciliation only: incomplete usage or pricing, an unresolved or disagreeing request, no complete bill, a stale bill, a period that could not be compared, a variance outside tolerance or unclassified charges. *REQUIRED* lists the reasons. *Not required* does not mean ownership or allocation are resolved. Unattributed and conflicting requests, and amounts left unallocated, are reported on their own lines, and *NOT fully resolved* or *NOT every line fully allocated* is shown whenever they remain.

**Evidence lines.** *Usage evidence* counts the relevant rejected records of the usage sources only. *Billing evidence* counts the relevant rejected rows of the billing revisions separately, across all of them. A rejected billing row makes its revision incomplete, never the usage.

**Billing** is shown as final, *PROVISIONAL* or adjusted. *STALE* means that later revisions in the chain could not be applied because they are incomplete, and the summary names them. *NO COMPLETE BILL* means nothing was compared or allocated. Unknown values stay unknown in the reports and are never shown as zero.

---

## 6. Errors and Exit Status

This section covers `demo` and `run`. The `ask` command's statuses are in section 8.

Error messages go to standard error. The success summary goes to standard output.

**Closed output.** If the program reading standard output closes it before the summary has been written, as `head` does, the command stops quietly with status 141, the status a shell reports for a process ended by a closed pipe (SIGPIPE). The summary is printed only after publication, so the three files stay published. Only the failure of a write to standard output, or of its final flush, because its reader has gone (`EPIPE`) is treated so; any other failure to write standard output, such as a full disk, is still an internal error (4) with its traceback. The same holds for `--version` and for `--help` on every command, `ask` included: with its reader gone, each exits 141 without a message, while invalid arguments still exit 2 with their usage message on standard error.

| Exit status | Meaning | What changed |
| :---: | --- | --- |
| 0 | The output was published. Financial review may still be required. | The three output files. |
| 1 | The scenario is missing, is not a directory, or has an unreadable or invalid file. | Nothing. |
| 2 | The command line is invalid: no command, an unknown command or option, or a missing `--input` or `--output`. | Nothing. Nothing was run. |
| 3 | The output could not be published, or publishing it was refused. | Nothing, after the restore described above, unless the message says otherwise. |
| 4 | Internal error: an unexpected exception, which is a defect in the program. A traceback follows. | Nothing if it happened before or during publication, after the same restore. If it happened afterwards, while printing the summary, the published files stay. |
| 141 | Standard output was closed by the program reading it before the whole summary was written. Nothing is printed about it. | The three output files, which stay published. |

**Input errors (1)** name the scenario, then the scenario-relative file, the record where there is one (`line:N` in a JSON-lines file, `row:N` counting data rows in a CSV file) and the field, followed by the reason, for example:

```text
ai-cost-intelligence: error: invalid input in scenario ./my-scenario:
  sources/cur/cur2-2026-10-final.csv row:1: net_amount: 0.7920000001 is not a whole multiple of the allocation policy's monetary_unit 0.000001
Nothing was written.
```

Correct the named file and field and run again. A relevant record the parser cannot read does not stop the run; it makes its source incomplete, and the report lists it. Only contradictions in the configuration, and files that are missing or unreadable, stop the run. A file that changes while the run is reading it is also an input error.

**Output errors (3)** say which path failed and why. The common cases:

- *is not empty*: choose a new or empty output directory, or pass `--force` to replace the three output files there and keep everything else;
- *in use by another ai-cost-intelligence run*: wait for the other run; if none is active, follow *Recovering an interrupted run* in section 4, keeping every backup directory until its output has been recovered;
- *exists and is not a directory*: the output path names a file, so choose another path;
- *cannot create the output directory*, *cannot write in the output directory* or *Permission denied*: check that the parent directory exists, is a directory and is writable;
- *inside the scenario directory*: publish the output somewhere outside the scenario.

**Internal errors (4)** are never reported as bad input. Report them with the traceback and the command that produced them.

---

## 7. Decisions and Limitations

Publication restores the previous output after ordinary errors but is not crash-safe, as section 4 describes, and there is no automatic crash recovery: a run that finds a lock never removes it or any backup, and recovery is by hand. The run manifest records which version of this package produced the output, so output from different versions can differ in that field alone. A missing scenario directory is an input error (1), not a usage error (2), because the command line itself was valid.

**Files and code:** `src/ai_cost_intelligence/cli.py` (`main`, `publish_outputs`, `OUTPUT_FILES`, `LOCK_FILE`, the `EXIT_*` codes); `src/ai_cost_intelligence/__main__.py`; `src/ai_cost_intelligence/reporting/run_manifest.py`; the `[project.scripts]` entry in `pyproject.toml`; tests in `tests/integration/test_cli.py`, with the network guard in `tests/integration/conftest.py`.

---

## 8. Asking Questions

`ask` reads one scenario directory (`--input`, run in memory) or one published run (`--published`, read only after its digests check out) and publishes nothing. It has three uses: showing what a model could be given, without any model; a conversation with a model; and managing stored conversations. Every option combination is checked before anything is read, and a wrong one exits with status 2. This section is the reference for its options, messages and exit statuses; `docs/analyst.md` explains how the analyst works, walks from installation to a stored and resumed conversation, and states its limits.

**Without a model.** These need no model, no network and no optional package:

```sh
ai-cost-intelligence ask --published ./output/demo --tool request_detail --arg request=R2
ai-cost-intelligence ask --published ./output/demo --preview-data
```

`--tool NAME` prints one analytical tool's result exactly as a model receives it: JSON holding amounts, counts, codes, dates, fact ids and handles. `--arg K=V` gives an argument, such as `request=R2` or `after=rows:50` for the next page, and may be repeated. A refused call, such as an unknown handle, is printed as its result with status 0. Fact ids exist only within one conversation, so `compare_facts` can only refuse here. `--preview-data` reads every tool over every argument value and every page and prints each distinct fact and row a model could be given from this input. It is an upper bound on the report-derived data a conversation could send, not a picture of any one request: a conversation sends only the results the model asks for. It does not show questions, clarification replies or the model's own turns. Report text (account ids, ARNs, names, file names, locators, hashes, request and line ids, descriptions, tags, usage types and model names) is never sent; handles such as `R3` stand for it and are resolved only on your machine. `find` adds only which handles' text matches a text the model sends, and `compare_facts` only the order of two listed facts.

**A conversation.** A conversation needs the optional agent dependencies and a model named with `--model`; no model is ever chosen for you.

```sh
python -m pip install -c constraints/agent.txt ".[agent]"
ai-cost-intelligence demo --output ./output/demo
ai-cost-intelligence ask --published ./output/demo --model scripted:examples/scripted-models/demo-variance.json --question "What is the variance?"
```

There are two models. `scripted:FILE` plays the JSON script in `FILE`. It contacts no service and decides nothing: the example's answer comes from that file, not from a language model, and is checked exactly as any model's would be. `bedrock:PROFILE` sends requests to Amazon Bedrock, as described under **Bedrock** below. `openrouter:` models are refused with status 5 without contacting anything. With the example above, standard output reads:

```text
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
```

Every figure is written by the program from a fact a tool returned, and every report-derived or model-written text reaches the terminal escaped, so control and invisible formatting characters show as codes such as `\u202e`. With `--question`, the opening details and the tool activity go to standard error and the outcome to standard output, and the command never reads standard input. Without it, questions are read one per line from standard input, follow-ups answer in the context of earlier questions, and a clarification the model asks for is answered by the next line. Tool activity lists each tool, the handles it named, its status and rows; the model's interim text and any reasoning blocks are never printed. Lines starting with a colon are commands, never sent:

| Command | Shows |
| --- | --- |
| `:evidence E3 [E4 ...]` | Evidence references in full: report pointers, request labels, billing lines with file, locator and record hash. |
| `:activity` | Every tool call of the conversation. |
| `:sent` | The requests this process handed to the model, each recorded when it was handed over: the instructions, then the conversation's messages, questions as typed and replies included. It is the content the model is given, not the provider's wire format, and it never shows reasoning blocks. Each request says whether a response came back, the provider reported an error, or its outcome is unknown. Requests made before this process opened a stored conversation were not recorded, so they are counted and not shown. |
| `:quit` | Ends the conversation, as end of input does. |

**Input that is not text.** Questions, replies and `--question` must be text in the input's encoding, normally UTF-8. A line of standard input is read as bytes and decoded strictly, whatever your locale tells Python to do with bytes it cannot decode, so the C locale and a strict UTF-8 setting behave alike. A line that is not text is never used, replaced or normalized: the command prints, for example, `That line was not used, because it is not utf-8 text (byte 2 of the line, 0xff, cannot be decoded). Nothing was sent. Type it again.` and reads the next line. Nothing is stored and no model request is made or counted. If the line was a reply to a clarification, the message adds `The clarification still waits for a reply.`, and the clarification stays pending, in this run and in a stored conversation. A `--question` that is not text exits with status 2, `--question was not used, because it is not utf-8 text (byte 2, 0xff, cannot be decoded); nothing was read or sent`, before the input is read or a session database is created; a stored clarification it was meant to answer stays pending. Emoji and other characters outside ASCII are sent and stored exactly as typed.

**Scripts.** A script file is a JSON object with `"format": "ai-cost-intelligence-scripted-model/v1"` and a list of `steps`. Step n answers the conversation's n-th model request, counting requests made by earlier runs of a stored conversation. A step responds with any of `text`, `reasoning` (a block that is never shown), `calls` (each `{"name", "arguments", "id"}`; arguments given as a string are a call whose arguments did not parse) and `stop` (the provider's stop reason, such as `max_tokens` or `guardrail_intervened`), or fails the request with `"error": "model_error"`, `"error": "unknown"` (its outcome cannot be known) or `"interrupt": true` (the user stops while the request is out). An unknown `stop` value ends the question without using the response (`unknown_stop_reason`); `malformed_model_output` and `malformed_tool_use` are treated like a cut-off response, so the model is asked once more within the repair limit, and `model_context_window_exceeded` ends the question (`context_window_exceeded`). `expect` lists texts that must appear in the messages added since the model's last response. A request the script cannot answer, because it has run out or a text it expects is missing, fails as a model error, and standard error says why. Numbers in a script must be finite, integers must lie between -2^63 and 2^63 - 1, objects and lists may nest at most 32 levels deep, counting the script's own, and every string and member name must be Unicode text: an escape that leaves a lone UTF-16 surrogate, such as `\ud800`, is refused, while a surrogate pair such as `\ud83d\ude00` is the one character it encodes. A malformed script, including one that breaks these limits, is refused with status 5 before the input is read or a session database is created.

**Bedrock.** `bedrock:PROFILE --region REGION` uses Amazon Bedrock's Converse API through LangChain's `ChatBedrockConverse`. It needs the bedrock extra, which includes the agent extra: `python -m pip install -c constraints/bedrock.txt ".[bedrock]"` from a checkout. Without it the command says that the Bedrock dependencies are missing, gives that installation command with the installed version, and exits with status 5 before reading the input. The examples below show the form of the commands. They have not been run against the live service: the test suite runs them with every Bedrock response stubbed and nothing sent.

```sh
# Not run live: an interactive conversation, which asks you to agree before sending.
ai-cost-intelligence ask --published ./output/demo --model bedrock:us.anthropic.claude-sonnet-4-6 --region us-east-1

# Not run live: one question, agreed to in advance with --yes.
ai-cost-intelligence ask --published ./output/demo --model bedrock:us.anthropic.claude-sonnet-4-6 --region us-east-1 --yes --question "What is the variance?"

# Not run live: an application inference profile, declaring the model it was made from.
ai-cost-intelligence ask --published ./output/demo --region us-east-1 \
  --model bedrock:arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/a1b2c3d4e5f6 \
  --base-model anthropic.claude-sonnet-4-6
```

- *Configuration, checked offline.* There is no default model or Region, and neither is read from the environment. `PROFILE` must be a geographic inference profile on a small allowlist, recorded with its official model cards and the day it was verified in `src/ai_cost_intelligence/analyst/providers/bedrock_config.py`: Claude Sonnet 4.6 through `us.`, `eu.`, `au.` or `jp.anthropic.claude-sonnet-4-6`, and Claude Haiku 5.5 through `us.`, `ca.`, `eu.`, `au.` or `jp.anthropic.claude-haiku-5-5`, each from the source Regions its model card lists. Bare model ids are refused, because the model cards mark in-Region use as unsupported nearly everywhere, and global profiles are refused because their source Regions are not stated clearly. An application inference profile ARN must name the `--region` given and needs `--base-model`, the allowlisted model it was made from, because this program never asks AWS. These checks say nothing about whether your account may use the model, whether it is available in the Region, or where a profile routes requests. A configuration that fails them exits with status 2 before anything is read.
- *Agreement.* Only an input declared synthetic may be sent; any other exits with status 5 and nothing is sent. Before the first request the command shows the model and Region, what each request carries (the fixed instructions and tool definitions, your questions and replies, the model's earlier turns and the tool results it asks for, never report text), how many facts and rows this input could send, the request limits and the request settings. In a conversation it then asks `Send requests to Amazon Bedrock? Type yes to agree:`; any other answer, an answer that is not text (`That answer was not read, because ...`), or end of input, ends the command with status 0, nothing sent and no session stored. `--yes` agrees in advance, and `--question` requires it, so a one-shot question never waits for input. Agreement is asked again each time a stored conversation is resumed, and the continuation command a stored conversation prints never includes `--yes`.
- *Credentials.* After agreement, and not before, credentials are looked up through the standard AWS chain (environment, shared configuration, single sign-on, container or instance metadata). They are never printed or stored. If none are found the command exits with status 5 and nothing is sent. No call is made to look up a model or profile.
- *Requests.* Each request allows at most 4096 output tokens, uses tool choice `auto`, turns extended thinking off, sends temperature 0 to Claude Sonnet 4.6 and no temperature to Claude Haiku 5.5, and does not stream. A connection may take 10 seconds to open and a response 180 seconds to arrive. Each request is sent once: botocore is limited to one attempt, and neither LangChain nor this program retries or falls back to another model. Requests may be charged to your AWS account.
- *Responses and failures.* A response is checked before it is kept: its body must be UTF-8 JSON of at most 1 MiB with finite numbers, 64-bit integers, no repeated keys, at most 32 levels of nesting and only Unicode text in its strings and member names, and its content may hold only text, tool calls with object arguments and plain reasoning. A lone surrogate escape such as `\ud800` is refused rather than replaced, because the conversation must be stored exactly as it ran; emoji and other characters outside ASCII, written directly or as surrogate pair escapes, are kept unchanged. A response that fails ends the question as a model error before any tool it asks for runs, is not kept, stays counted and is never sent again. Reasoning is kept for the model and never shown. A response cut off by the output limit, or a malformed output or tool call Bedrock reports, is answered with a request to try again within the repair limit; a refusal or content filter is shown as a refusal; an exhausted context window and a stop reason this program does not know end the question without an answer. An error Bedrock returns ends the question with its error code, HTTP status, request id and a fixed hint, never the service's own message, and the request stays counted. A failure that does not show whether Bedrock received the request, such as a read timeout or a dropped connection, is recorded as `request_outcome_unknown` and that request is never sent again, in this run or a resumed one.

**Stored conversations.** Without `--session-db PATH`, a conversation is kept in memory and nothing is written. With it, the conversation is stored in that SQLite file from the first question on. The file and its directory are created owner-only, it may not lie inside the input directory, and only one process may use a conversation at a time. It holds your questions as typed and the amounts, counts, codes and handles the tools returned, so treat it as private.

```sh
ai-cost-intelligence ask --session-db ./sessions/analyst.db --list-sessions
ai-cost-intelligence ask --session-db ./sessions/analyst.db --resume THREAD --model scripted:FILE
ai-cost-intelligence ask --session-db ./sessions/analyst.db --forget THREAD
```

`--list-sessions` reads the database without writing to it and shows each conversation's state (idle, awaiting a clarification, or stopped part way), its input, its question count and its last outcome. `--resume` continues a conversation on the input it began with, read again and checked; `--input` and `--published` are refused with it, and a changed or missing input refuses the resume. `--forget` deletes one conversation's rows; SQLite may keep the old bytes until they are overwritten, so this is not secure erasure. A stored one-shot question that needs a clarification prints the command that continues it; add `--question` with your reply, or run it without `--question` and type the reply. Without a session database such a question cannot be continued.

**Stopping.** Ctrl-C stops the command at once, with status 130, and nothing more is asked or sent. A stored conversation is closed and released however the command ends, including on an error.

**Closed output.** If the program reading standard output closes it, as `head` does, the command stops at the first write or final flush that fails, without a message or traceback, and exits with status 141, as `ask --help` does too. Nothing more is read, asked or sent, and a stored conversation is closed and released. A question whose answer was being printed has already been answered and stored, so it stays in the conversation and resuming continues after it; a conversation whose opening lines cannot be written reads no question, and for Bedrock no agreement is asked for and nothing is sent. A closure can only be noticed when something is written. A reader that leaves while the command waits at the prompt is therefore noticed when the next answer is printed, after that question's requests were made; a one-shot question is likewise answered before its answer fails to print. Only standard output's own closure (`EPIPE` from writing or flushing it) is treated so. A tool that raises `BrokenPipeError` is still a defect (4), and any other failure to write standard output is still reported as an internal error (4) with its traceback. A model request that was out when you stopped stays counted; when the conversation is resumed it is reported as `request_outcome_unknown` and never sent again, and a question that stopped part way continues before anything else.

**Exit status.**

| Exit status | Meaning |
| :---: | --- |
| 0 | `--question` was answered; or a conversation ended with `:quit` or end of input; or you did not agree to send requests to Bedrock, so nothing was sent; or the tool, preview, listing or forgetting finished. |
| 1 | The scenario or published run is missing, unreadable or invalid. |
| 2 | The command line is invalid, such as a conversation without `--model`, `--tool` with `--session-db`, a Bedrock model or Region outside the allowlist, `--question` to Bedrock without `--yes`, or a `--question` that is not text. Nothing was read. |
| 4 | Internal error, a defect in the program, such as a tool that raised an exception. A traceback follows, and nothing about it is sent to the model. |
| 5 | The model cannot be used (a provider this version lacks, missing agent or Bedrock dependencies with the command that installs them from a checkout of the same version, an invalid script, an input not declared synthetic for Bedrock, or no AWS credentials), or a model request failed or has an unknown outcome. |
| 6 | `--question` ended without a verified answer: the gathered facts are printed as unverified, the model refused, or a limit was reached. |
| 7 | `--question` needs a clarification. Nothing more was sent. |
| 8 | The session database or the stored conversation cannot be used: in use by another process, inside the input directory, unknown, from another format, or bound to an input that changed. |
| 130 | Stopped by the user. |
| 141 | Standard output was closed by the program reading it, as by `head`. Nothing more was read, asked or sent. |

**Files and code:** `src/ai_cost_intelligence/cli.py` (the `ask` parser, `_ask_problem`, `_ask`); `src/ai_cost_intelligence/analyst/preview.py` (`--tool`, `--preview-data`); `src/ai_cost_intelligence/analyst/agent/terminal.py` (conversations, `:sent`); `src/ai_cost_intelligence/analyst/agent/scripted.py` (`load_script`); `src/ai_cost_intelligence/analyst/providers/bedrock_config.py` (the allowlist and offline checks); `src/ai_cost_intelligence/analyst/providers/bedrock.py` (the adapter, its client settings and response checks); `examples/scripted-models/demo-variance.json` and `demo-conversation.json`; tests in `tests/integration/test_ask_command.py`, `tests/unit/test_bedrock_config.py`, `tests/agent/test_ask_conversation.py` (including input that is not text, under the C locale and strict UTF-8), `tests/agent/test_input_text.py`, `tests/agent/test_bedrock_adapter.py` (the adapter with botocore's Stubber and a stand-in HTTP session) and `tests/agent/test_ask_bedrock.py` (the installed command with stubbed Bedrock responses), with the offline guard in `tests/integration/ask_support.py`. The `bedrock` CI job runs them with dummy credentials, instance metadata disabled and every network and tracing attempt blocked.
