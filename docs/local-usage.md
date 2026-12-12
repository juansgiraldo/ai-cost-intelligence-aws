# Local Usage

This guide covers the everyday tasks: running scenarios, reading what a run produces, changing a scenario's configuration and dealing with errors. It assumes the package is installed as the README describes. Every command option, exit status and error message, and the procedure for recovering an interrupted run, are documented once, in `docs/command-line.md`, and this guide links there rather than repeating them.

---

## 1. Running Scenarios

Two commands run scenarios. `demo` runs the demonstration scenario that ships inside the package, and `run` runs any scenario directory. A third, `ask`, answers questions about a scenario or a published run and is described in `docs/analyst.md`.

```sh
ai-cost-intelligence demo --output ./output/demo
ai-cost-intelligence run --input examples/scenarios/unclassified-charge --output ./output/unclassified-charge
```

`python -m ai_cost_intelligence` can replace `ai-cost-intelligence` in either command. Each run writes `report.json`, `report.md` and `run-manifest.json` into the output directory, which must be new or empty unless you pass `--force`. With `--force`, only those three files are replaced and everything else in the directory is kept. The output directory may not be the scenario directory or lie inside it. Scenario files are only read, never changed.

To run all twelve example scenarios from a checkout, each into its own directory:

```sh
for s in examples/scenarios/*/; do
  ai-cost-intelligence run --input "$s" --output "./output/$(basename "$s")" --force
done
```

A run needs no network, credentials or AWS account. Running the same scenario again with the same installed version, from any directory, gives byte-identical files.

**Files and code:** `docs/command-line.md`, sections 2 to 4; `examples/scenarios/README.md`.

---

## 2. Reading the Outputs

**Start with the summary.** The command prints a summary after publishing. Each line answers one separate question. *Financial review* says whether the reconciliation of usage with the bill needs a person's attention, and why. *Usage evidence* and *Billing evidence* say whether the evidence was complete. *Billing* says which bill revision is in force and whether it is final, provisional, adjusted or stale. *Ownership* and *Allocation* say how much was attributed and divided. A run that needs no financial review can still have unresolved ownership or unallocated money, and the summary says so on those lines.

**Exit status 0 means the output was published, not that the figures agree.** Incomplete evidence, a missing or stale bill and a large variance are findings. The run reports them and still exits 0. Only an invalid scenario, an invalid command line or a failure to publish produce another status.

**Then read `report.md`.** It opens with a summary table and continues in six sections:

| Section | What it answers |
| --- | --- |
| 1. Scope and Provenance | Which account, period and currency; which reference files and policy identifiers were used; any configuration warnings. |
| 2. Financial Summary | The estimate, the billed usage, the variance and whether it is within tolerance; each request's estimate; the cost bridge from estimate to total bill; the review reasons. |
| 3. Evidence Quality | Every source's record counts and completeness; every excluded record and relevant rejection, with its file and line or row; replays, conflicts and consolidation. |
| 4. Billing History | Every bill revision in chain order, what each replaced, which is active, and its lines. |
| 5. Ownership | Each request's owner, or why it has none, with the evidence and mappings behind the decision. |
| 6. Allocation | How each line of the active bill was divided, the totals per owner, what stayed unallocated and why, and the pooled basis. |

**Points that are easy to misread.**

- *Unknown* is not zero. A request without a price has an unknown estimate, and then so does the period. The report never fills in a zero.
- The estimate is not a charge. Only the bill is. Allocation divides billed amounts, never estimates.
- *Not compared* means the estimate and the bill were deliberately not set against each other, because usage was incomplete, an estimate was unknown or no complete bill exists. It is not a variance of zero.
- The residual in the cost bridge is the part of the difference between bill and estimate that identified charges do not explain. The bridge adding up shows the arithmetic is consistent, not that the residual has been explained.
- A provisional bill is flagged, but it is not a financial review reason on its own. A stale bill is one that later, incomplete revisions could not replace.
- A usage-weighted share is an accounting division of the bill across the whole period, not a measurement of what an owner consumed of a particular model.
- The unallocated total can be negative, for example when an unallocated credit is larger than the other unallocated amounts.

**`report.json`** holds the same content for programs, with amounts as exact decimal strings and `null` for unknown values. `report.md` is rendered from it and adds no figures of its own. `docs/report-format.md` describes every field.

**`run-manifest.json`** records the scenario, the installed package version, the reference versions and policy identifiers, and the size and SHA-256 digest of every scenario file the run consumed and of both reports. Use it to confirm exactly which evidence a pair of reports rests on, and that the three files in a directory belong together: they do when the `outputs` digests match `report.json` and `report.md`. `docs/command-line.md` section 4 has a short script that checks this.

**Comparing runs.** With the same inputs and the same installed version, two runs give byte-identical reports and run manifests. Across versions there is no such guarantee. The run manifest records the version in `implementation.version`, so it always differs, and the reports may differ too, because a later version can change a rule or the report format. When comparing output from two versions, treat every difference in the reports as something to explain from the release notes, not as noise.

**Files and code:** `docs/report-format.md`; `docs/command-line.md`, sections 4 and 5.

---

## 3. Changing a Scenario

A scenario is a directory with a manifest, `scenario.json`, at its root. The manifest names four reference files and the evidence files, by paths relative to the directory. The usual layout is:

```text
my-scenario/
  scenario.json
  reference/rate-card.json
  reference/model-catalog.json
  reference/ownership.json
  reference/allocation-policy.json
  sources/bedrock/*.jsonl          # provider invocation logs
  sources/litellm/*.jsonl          # gateway events (optional)
  sources/cur/*.csv                # one file per bill revision
```

The easiest way to start is to copy an example scenario from `examples/scenarios/`, or the demo from `src/ai_cost_intelligence/demo_data/`, and change it. `docs/input-profiles.md` defines every field. The common changes:

| To change | Edit | Rules to keep |
| --- | --- | --- |
| The account, period, currency or tolerances | `scope`, `currency` and `pricing` in `scenario.json` | Only `aws` and `bedrock` are accepted. Tolerances are decimal strings; the relative one is a fraction, so `"0.01"` means 1 percent. |
| Which evidence files are read | `usage_sources[].files` and `billing_revisions[].file` | Only declared files are read, and each declared file must exist. Any other file in the directory is ignored and does not appear in the run manifest. |
| Whether a source is complete | `declared_complete` | A relevant rejected record makes a source incomplete even when it is declared complete. |
| The bill's revision history | `billing_revisions[]`: `supersedes`, `declared_final` | The `supersedes` fields must form one linear chain, and the first revision states `"supersedes": null`. A revision declared final may hold no line without an invoice id. Listing order does not matter. |
| Prices | `reference/rate-card.json` | Each rate has an `effective_from` and `effective_to`. A request is priced at the rate in force at its event time. Overlapping rates make the estimate ambiguous. |
| Which model a source name means | `reference/model-catalog.json` | A model missing from the catalog is accepted and left unpriced. |
| Who owns what | `reference/ownership.json` | Mappings have an evidence class, a key and an effective window. Never map a shared principal, such as the gateway's own role. |
| How the bill is divided | `reference/allocation-policy.json` | At most one rule per charge type. Keep `default_method` as `unallocated` so that fees, credits and taxes move only under an explicit rule. Every billed amount must be a whole multiple of `monetary_unit`. |

Two rules apply to every file. JSON files must never contain a floating-point number: amounts, rates and tolerances are decimal strings such as `"0.80"`, and token counts are integers. And a scenario built from invented data should keep `"synthetic": true`, which the reports repeat.

A risky but valid configuration, such as overlapping rates or a default method other than `unallocated`, is accepted, and the report lists it under *Configuration Warnings*. A contradiction stops the run, as described in the next section.

**Files and code:** `docs/input-profiles.md`, sections 1 to 10; `examples/scenarios/`; `src/ai_cost_intelligence/demo_data/`.

---

## 4. Handling Errors

The distinction to keep in mind is between findings and errors. Problems in valid evidence, such as a malformed log line, a missing price, an ownership conflict or a bill that does not match, are findings: the run completes, exits 0 and explains them in the report. Problems in the scenario's configuration or files stop the run before anything is written.

| Exit status | What happened | What to do |
| :---: | --- | --- |
| 0 | The reports were published. | Read the summary and the report. Financial review may still be required. |
| 1 | The scenario is missing or a file is unreadable or invalid. The message names the file, the line or row, and the field. | Correct that field and run again. Nothing was written. |
| 2 | The command line is invalid. | Check the command and options with `ai-cost-intelligence --help`. |
| 3 | The output could not be published, or publishing was refused. | Usually the output directory is not empty (choose another or pass `--force`), is in use by another run, or is not writable. The message says which. |
| 4 | Internal error, which is a defect in the program. A traceback follows. | Report it with the traceback and the command. |
| 141 | Standard output was closed before the whole summary was written, as when piped to `head`. The reports were published. | Nothing: this is how the command stops when its reader goes away. |

If a run is refused because the output directory is *in use by another ai-cost-intelligence run* and no run is active, a previous run was probably killed while publishing. Do not delete anything yet: a backup directory may hold the only copy of the previous output. Follow *Recovering an interrupted run* in `docs/command-line.md` section 4.

**Files and code:** `docs/command-line.md`, sections 4 and 6.
