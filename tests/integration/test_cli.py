"""The command line, exercised through real subprocesses.

Every command runs as a separate process, from a working directory outside the
repository, with network access blocked. The published files are compared byte for byte
with the existing renderers and the run-manifest builder applied to the same scenario, so
the command line is shown to add nothing to them. Failure paths that a subprocess cannot
provoke reliably, such as a rename failing halfway through publication, call `main` in
process instead.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from importlib.metadata import version
from importlib.resources import as_file
from pathlib import Path

import pytest

from ai_cost_intelligence import cli
from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reporting import (
    build_report,
    build_run_manifest,
    render_markdown,
    serialize_report,
    serialize_run_manifest,
)

MANIFEST = "scenario.json"
BEDROCK_B = "sources/bedrock/invocations-2026-10-b.jsonl"
FINAL_CSV = "sources/cur/cur2-2026-10-final.csv"
PROVISIONAL_CSV = "sources/cur/cur2-2026-10-provisional.csv"
RATE_CARD = "reference/rate-card.json"
OWNERSHIP = "reference/ownership.json"
GATEWAY = "sources/litellm/gateway-events-2026-10.jsonl"
PROVISIONAL = "cur-2026-10-provisional"
FINAL = "cur-2026-10-final"
REPORTS = ("report.json", "report.md")
OUTPUTS = ("report.json", "report.md", "run-manifest.json")
VERSION = version("ai-cost-intelligence-aws")


# --- Helpers -----------------------------------------------------------------------------


def _cli(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ai_cost_intelligence", *args],
        check=False,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


@pytest.fixture
def run(outside, offline_env):
    def invoke(*args: str) -> subprocess.CompletedProcess[str]:
        return _cli(*args, cwd=outside, env=offline_env)

    return invoke


@pytest.fixture
def scenario(outside: Path) -> Path:
    """A writable copy of the packaged demo, in a directory whose name has spaces."""
    target = outside / "my scenario"
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    return target


def _expected(directory) -> dict[str, bytes]:
    """The three output files the library itself produces for a scenario."""
    result = run_scenario(directory)
    document = build_report(result)
    reports = {
        "report.json": serialize_report(document).encode("utf-8"),
        "report.md": render_markdown(document).encode("utf-8"),
    }
    manifest = build_run_manifest(
        result, report_document=document, outputs=reports, implementation_version=VERSION
    )
    return {**reports, "run-manifest.json": serialize_run_manifest(manifest).encode("utf-8")}


@pytest.fixture(scope="module")
def demo_outputs() -> dict[str, bytes]:
    return _expected(demo_scenario_directory())


def _written(directory: Path) -> dict[str, bytes]:
    return {name: (directory / name).read_bytes() for name in OUTPUTS}


def _entries(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _digests(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _snapshot(directory: Path) -> dict[str, bytes]:
    """Every entry under a directory, hidden ones included, with file contents."""
    return {
        str(path.relative_to(directory)): path.read_bytes() if path.is_file() else b"<dir>"
        for path in sorted(directory.rglob("*"))
    }


def _edit(directory: Path, relative: str, change) -> None:
    path = directory / relative
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _declare(revision_id: str, **changes: object):
    def change(manifest: dict) -> None:
        row = next(r for r in manifest["billing_revisions"] if r["revision_id"] == revision_id)
        row.update(changes)

    return change


def _replace_text(directory: Path, relative: str, old: str, new: str) -> None:
    path = directory / relative
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _assert_consistent_set(directory: Path) -> None:
    """The manifest's output digests describe the reports beside it."""
    manifest = json.loads((directory / "run-manifest.json").read_text(encoding="utf-8"))
    assert manifest["outputs"] == [
        {
            "path": name,
            "size": (directory / name).stat().st_size,
            "sha256": hashlib.sha256((directory / name).read_bytes()).hexdigest(),
        }
        for name in REPORTS
    ]


def _summary_line(stdout: str, prefix: str) -> str:
    (line,) = [line for line in stdout.splitlines() if line.startswith(prefix)]
    return line


# --- Help and version --------------------------------------------------------------------


def test_top_level_help_lists_the_commands_outputs_and_exit_codes(run):
    completed = run("--help")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("usage: ai-cost-intelligence")
    for text in ("demo", "run", "--version", "exit status:", "financial review", "--force"):
        assert text in completed.stdout
    for name in OUTPUTS:
        assert name in completed.stdout
    assert "no AWS" in completed.stdout
    assert completed.stderr == ""


@pytest.mark.parametrize(
    ("command", "options"),
    [("demo", ("--output", "--force")), ("run", ("--input", "--output", "--force"))],
)
def test_command_help_describes_its_options(run, command, options):
    completed = run(command, "--help")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith(f"usage: ai-cost-intelligence {command}")
    for option in options:
        assert option in completed.stdout
    assert "run-manifest.json" in completed.stdout
    assert "exit status:" in completed.stdout


def test_version_is_the_installed_package_version(run):
    completed = run("--version")
    assert completed.returncode == 0
    assert completed.stdout.strip() == f"ai-cost-intelligence {VERSION}"


# --- Successful runs ---------------------------------------------------------------------


def test_installed_console_entry_point_runs_the_demo(outside, offline_env, demo_outputs):
    script = Path(sys.executable).with_name(
        "ai-cost-intelligence.exe" if os.name == "nt" else "ai-cost-intelligence"
    )
    assert script.is_file(), "reinstall the package so its console entry point is created"
    completed = subprocess.run(
        [str(script), "demo", "--output", "demo out"],
        check=False,
        cwd=outside,
        env=offline_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "demo out") == demo_outputs


def test_demo_publishes_the_three_files_the_library_produces(run, outside, demo_outputs):
    packaged = demo_scenario_directory()
    with as_file(packaged) as source:
        before = _digests(source)

    completed = run("demo", "--output", "output/demo")

    # The demo requires financial review, and the run still succeeds.
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    assert completed.stderr == ""
    output = outside / "output" / "demo"
    assert _entries(output) == sorted(OUTPUTS)
    assert _written(output) == demo_outputs
    _assert_consistent_set(output)
    assert json.loads(demo_outputs["report.json"])["review"]["requires_review"] is True

    lines = completed.stdout.splitlines()
    assert lines[0] == "Run complete for scenario demo-bedrock-2026-10 (synthetic data)."
    assert lines[1:5] == ["Output:", *(f"  {(output / name).resolve()}" for name in OUTPUTS)]
    assert (
        "Financial review: REQUIRED (consolidation_discrepancy, usage_variance_outside_tolerance)"
    ) in lines
    assert any("financial reconciliation only" in line for line in lines)
    assert "Usage evidence: complete; 0 relevant rejected usage record(s)" in lines
    assert "Billing: final bill cur-2026-10-final" in lines
    assert "Billing evidence: 0 relevant rejected billing row(s) across 2 revision(s)" in lines
    assert (
        "Ownership: 6 of 7 request(s) attributed, 1 unattributed, 0 in conflict "
        "(NOT fully resolved)"
    ) in lines
    assert (
        "Allocation: 4.664014 USD allocated, -0.793999 USD unallocated, of 3.870015 USD "
        "(NOT every line fully allocated)"
    ) in lines

    with as_file(packaged) as source:
        assert _digests(source) == before


def test_a_custom_scenario_with_spaces_in_its_paths(run, outside, scenario, demo_outputs):
    before = _digests(scenario)

    completed = run("run", "--input", str(scenario), "--output", "custom reports/run one")

    assert completed.returncode == 0, completed.stderr
    output = outside / "custom reports" / "run one"
    assert _written(output) == _expected(scenario)
    # Only scenario-relative paths and content digests are recorded, so a copy of the demo
    # elsewhere publishes exactly the demo's files.
    assert _written(output) == demo_outputs
    for data in _written(output).values():
        assert str(outside).encode() not in data
    assert _digests(scenario) == before


def test_relative_scenario_paths_resolve_from_the_working_directory(run, outside, scenario):
    completed = run("run", "--input", "my scenario", "--output", "out")
    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "out") == _expected(scenario)


def test_repeated_runs_publish_identical_artifacts(run, outside, scenario):
    first = run("run", "--input", str(scenario), "--output", "first")
    second = run("run", "--input", str(scenario), "--output", "second")
    published = _snapshot(outside / "first")
    again = run("run", "--input", str(scenario), "--output", "first", "--force")

    assert first.returncode == second.returncode == again.returncode == 0
    assert _snapshot(outside / "first") == _snapshot(outside / "second") == published
    assert list(published) == sorted(OUTPUTS)


def test_incomplete_usage_still_produces_the_output(run, outside, scenario):
    with (scenario / BEDROCK_B).open("a", encoding="utf-8") as log:
        log.write("this line is not JSON\n")

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "out") == _expected(scenario)
    document = json.loads(_written(outside / "out")["report.json"])
    assert document["flags"]["usage_complete"] is False
    assert document["financial"]["comparison_unavailable_reason"] == "incomplete_usage"
    assert _summary_line(completed.stdout, "Usage evidence:") == (
        "Usage evidence: INCOMPLETE; 1 relevant rejected usage record(s)"
    )
    assert _summary_line(completed.stdout, "Billing evidence:") == (
        "Billing evidence: 0 relevant rejected billing row(s) across 2 revision(s)"
    )
    assert "usage_incomplete" in completed.stdout


def test_a_billing_only_rejection_is_not_counted_as_a_usage_rejection(run, outside, scenario):
    _replace_text(
        scenario, PROVISIONAL_CSV, ",0.0000008000,0.7920000000,", ",0.0000008000,not-a-number,"
    )

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == 0, completed.stderr
    document = json.loads(_written(outside / "out")["report.json"])
    (rejection,) = document["evidence"]["relevant_rejections"]
    assert rejection["origin"] == {"kind": "billing_revision", "id": PROVISIONAL}
    assert document["evidence"]["usage_records"]["relevant_rejections"] == 0
    assert _summary_line(completed.stdout, "Usage evidence:") == (
        "Usage evidence: complete; 0 relevant rejected usage record(s)"
    )
    assert _summary_line(completed.stdout, "Billing evidence:") == (
        "Billing evidence: 1 relevant rejected billing row(s) across 2 revision(s)"
    )


def test_no_complete_bill_still_produces_the_output(run, outside, scenario):
    _edit(scenario, MANIFEST, _declare(PROVISIONAL, declared_complete=False))
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "out") == _expected(scenario)
    document = json.loads(_written(outside / "out")["report.json"])
    assert document["billing"]["complete"] is False
    assert document["allocation"] is None
    assert "Billing: NO COMPLETE BILL; nothing was compared or allocated" in completed.stdout
    assert "Allocation: not available, because there is no complete bill" in completed.stdout
    assert "billing_incomplete" in completed.stdout


def test_a_stale_bill_is_named_in_the_summary(run, outside, scenario):
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "out") == _expected(scenario)
    assert (
        f"Billing: STALE: reporting PROVISIONAL bill {PROVISIONAL}; later revision(s) not "
        f"applied: {FINAL}"
    ) in completed.stdout
    assert "Allocation of the STALE active bill:" in completed.stdout


def test_ownership_issues_stay_visible_when_no_review_is_required(run, outside, scenario):
    # The same changes as the report test: the estimate then matches the bill within
    # tolerance with no discrepancy, and one mapping conflicts with another.
    def remove_reduced_rate(card: dict) -> None:
        card["rates"] = [
            r for r in card["rates"] if r["rate_card_id"] != "demo-small-input-2026-10-20"
        ]
        for rate in card["rates"]:
            if rate["rate_card_id"] == "demo-small-input-2026-01":
                rate["effective_to"] = None

    conflicting = {
        "mapping_id": "own-conflict",
        "evidence_class": "application_identity",
        "evidence_key": "support-assistant",
        "application_id": "another-application",
        "product_id": None,
        "team_id": None,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
    }
    _edit(scenario, RATE_CARD, remove_reduced_rate)
    _replace_text(scenario, GATEWAY, '"completion_tokens":15200', '"completion_tokens":16000')
    _edit(scenario, OWNERSHIP, lambda refs: refs["mappings"].append(conflicting))

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == 0, completed.stderr
    assert (
        json.loads(_written(outside / "out")["report.json"])["review"]["requires_review"] is False
    )
    lines = completed.stdout.splitlines()
    assert "Financial review: not required" in lines
    assert (
        "Ownership: 3 of 7 request(s) attributed, 1 unattributed, 3 in conflict "
        "(NOT fully resolved)"
    ) in lines
    assert any(
        line.startswith("Allocation:") and line.endswith("(NOT every line fully allocated)")
        for line in lines
    )


# --- The run manifest --------------------------------------------------------------------


def test_the_manifest_records_every_consumed_input_by_exact_digest(run, outside, scenario):
    completed = run("run", "--input", str(scenario), "--output", "out")
    assert completed.returncode == 0, completed.stderr

    manifest = json.loads((outside / "out" / "run-manifest.json").read_text(encoding="utf-8"))
    declared = json.loads((scenario / MANIFEST).read_text(encoding="utf-8"))
    roles = {MANIFEST: "manifest"}
    roles.update({path: "reference" for path in declared["reference"].values()})
    for source in declared["usage_sources"]:
        roles.update({path: "evidence" for path in source["files"]})
    roles.update({row["file"]: "evidence" for row in declared["billing_revisions"]})

    assert manifest["inputs"] == [
        {
            "path": path,
            "role": roles[path],
            "size": (scenario / path).stat().st_size,
            "sha256": hashlib.sha256((scenario / path).read_bytes()).hexdigest(),
        }
        for path in sorted(roles)
    ]
    assert manifest["manifest_format"] == "ai-cost-intelligence-run-manifest/v1"
    assert manifest["implementation"] == {
        "distribution": "ai-cost-intelligence-aws",
        "version": VERSION,
        "report_format": "ai-cost-intelligence-report/v1",
    }
    report = json.loads((outside / "out" / "report.json").read_text(encoding="utf-8"))
    assert manifest["references"] == report["references"]
    assert manifest["scenario"] == {
        key: report["scenario"][key] for key in ("scenario_id", "synthetic", "as_of", "currency")
    }
    _assert_consistent_set(outside / "out")


def test_changed_inputs_produce_changed_digests(run, outside, scenario):
    assert run("run", "--input", str(scenario), "--output", "before").returncode == 0
    _replace_text(scenario, GATEWAY, '"completion_tokens":15200', '"completion_tokens":16000')
    assert run("run", "--input", str(scenario), "--output", "after").returncode == 0

    def inputs(name: str) -> dict[str, str]:
        manifest = json.loads((outside / name / "run-manifest.json").read_text("utf-8"))
        return {row["path"]: row["sha256"] for row in manifest["inputs"]}

    before, after = inputs("before"), inputs("after")
    assert before.keys() == after.keys()
    assert {path for path in before if before[path] != after[path]} == {GATEWAY}
    assert after[GATEWAY] == hashlib.sha256((scenario / GATEWAY).read_bytes()).hexdigest()


# --- Invalid arguments and input ---------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("report",),
        ("demo",),
        ("run", "--output", "out"),
        ("run", "--input", "x"),
        ("demo", "--output", "out", "--unknown"),
    ],
)
def test_invalid_arguments_exit_2_with_usage_on_stderr(run, outside, args):
    completed = run(*args)
    assert completed.returncode == cli.EXIT_USAGE_ERROR
    assert completed.stdout == ""
    assert "usage: ai-cost-intelligence" in completed.stderr
    assert not (outside / "out").exists()


def test_a_missing_scenario_directory_is_an_input_error(run, outside):
    completed = run("run", "--input", "no such scenario", "--output", "out")
    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert completed.stdout == ""
    assert completed.stderr == (
        "ai-cost-intelligence: error: scenario directory not found: no such scenario\n"
    )
    assert not (outside / "out").exists()


def test_a_scenario_path_that_is_a_file_is_an_input_error(run, outside):
    (outside / "scenario.json").write_text("{}", encoding="utf-8")
    completed = run("run", "--input", "scenario.json", "--output", "out")
    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert "scenario path is not a directory: scenario.json" in completed.stderr
    assert not (outside / "out").exists()


def test_an_invalid_manifest_names_the_file_and_field(run, outside, scenario):
    _edit(scenario, MANIFEST, lambda m: m.update(currency="dollars"))

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert completed.stdout == ""
    assert f"invalid input in scenario {scenario}:" in completed.stderr
    assert "scenario.json: currency:" in completed.stderr
    assert "Nothing was written." in completed.stderr
    assert "Traceback" not in completed.stderr
    assert not (outside / "out").exists()


def test_a_missing_evidence_file_names_the_file(run, outside, scenario):
    (scenario / BEDROCK_B).unlink()

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert BEDROCK_B in completed.stderr
    assert not (outside / "out").exists()


def test_an_invalid_billing_record_names_the_file_record_and_field(run, outside, scenario):
    # An amount finer than the allocation unit contradicts the declared policy.
    _replace_text(scenario, FINAL_CSV, ",0.7920000000,", ",0.7920000001,")

    completed = run("run", "--input", str(scenario), "--output", "out")

    assert completed.returncode == cli.EXIT_INPUT_ERROR
    assert f"  {FINAL_CSV} row:1: net_amount: 0.7920000001 " in completed.stderr
    assert "Traceback" not in completed.stderr
    assert not (outside / "out").exists()


# --- Occupied output directories ---------------------------------------------------------


@pytest.mark.parametrize(
    "existing", [("report.json",), ("run-manifest.json",), ("notes.txt",), (".hidden",)]
)
def test_an_occupied_directory_is_refused_without_force(run, outside, existing):
    output = outside / "out"
    output.mkdir()
    for name in existing:
        (output / name).write_bytes(b"earlier content\n")
    before = _snapshot(output)

    completed = run("demo", "--output", "out")

    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert completed.stdout == ""
    assert "is not empty" in completed.stderr and "--force" in completed.stderr
    assert "Nothing was changed." in completed.stderr
    assert _snapshot(output) == before


def test_an_existing_empty_directory_is_accepted(run, outside, demo_outputs):
    (outside / "out").mkdir()
    completed = run("demo", "--output", "out")
    assert completed.returncode == 0, completed.stderr
    assert _written(outside / "out") == demo_outputs


def test_force_replaces_the_outputs_and_keeps_unrelated_files(run, outside, demo_outputs):
    output = outside / "out"
    (output / "notes").mkdir(parents=True)
    (output / "notes" / "review.txt").write_bytes(b"kept\n")
    (output / "summary.csv").write_bytes(b"kept too\n")
    (output / "report.json").write_bytes(b"earlier report\n")
    (output / "run-manifest.json").write_bytes(b"earlier manifest\n")

    completed = run("demo", "--output", "out", "--force")

    assert completed.returncode == 0, completed.stderr
    assert _written(output) == demo_outputs
    assert (output / "notes" / "review.txt").read_bytes() == b"kept\n"
    assert (output / "summary.csv").read_bytes() == b"kept too\n"
    assert _entries(output) == sorted([*OUTPUTS, "notes", "summary.csv"])


def test_an_output_directory_inside_the_scenario_is_refused(run, scenario):
    before = _digests(scenario)

    for target in (scenario, scenario / "reports"):
        completed = run("run", "--input", str(scenario), "--output", str(target), "--force")
        assert completed.returncode == cli.EXIT_OUTPUT_ERROR
        assert "inside the scenario directory" in completed.stderr

    assert _digests(scenario) == before
    assert not (scenario / "reports").exists()


def test_an_output_path_that_is_a_file_is_refused(run, outside):
    (outside / "out").write_bytes(b"a file\n")
    completed = run("demo", "--output", "out")
    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert "exists and is not a directory" in completed.stderr
    assert (outside / "out").read_bytes() == b"a file\n"


def test_an_output_directory_that_cannot_be_created_is_reported(run, outside):
    (outside / "blocker").write_bytes(b"a file\n")
    completed = run("demo", "--output", "blocker/out")
    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert completed.stdout == ""
    assert "cannot create the output directory blocker/out" in completed.stderr
    assert "Nothing was written." in completed.stderr


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions as a non-root user"
)
def test_an_unwritable_output_directory_leaves_nothing_behind(run, outside):
    output = outside / "read only"
    output.mkdir()
    output.chmod(0o555)
    try:
        completed = run("demo", "--output", "read only")
    finally:
        output.chmod(0o755)
    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert completed.stdout == ""
    assert "cannot write in the output directory" in completed.stderr
    assert "Permission denied" in completed.stderr
    assert "Nothing was changed." in completed.stderr
    assert _entries(output) == []


def test_an_output_name_taken_by_a_directory_is_refused_even_with_force(run, outside):
    output = outside / "out"
    (output / "report.md").mkdir(parents=True)

    completed = run("demo", "--output", "out", "--force")

    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert "report.md is a directory and will not be replaced" in completed.stderr
    assert _entries(output) == ["report.md"]


# --- Failed publication ------------------------------------------------------------------


def _fail_when(monkeypatch, failing) -> None:
    """Make `os.replace` in the command line fail for the move `failing` selects."""
    real_replace = os.replace

    def replace(source, target):
        source, target = Path(source), Path(target)
        if failing(source, target):
            raise OSError(28, "No space left on device")
        real_replace(source, target)

    monkeypatch.setattr(cli.os, "replace", replace)


def _from_staging(name: str):
    return lambda source, target: (
        source.parent.name.startswith(".ai-cost-intelligence-staging-") and target.name == name
    )


def _into_backup(name: str):
    return lambda source, target: (
        target.parent.name.startswith(".ai-cost-intelligence-previous-") and target.name == name
    )


@pytest.mark.parametrize("failing", OUTPUTS)
def test_a_failed_first_publication_leaves_no_output(tmp_path, monkeypatch, capsys, failing):
    output = tmp_path / "out"
    _fail_when(monkeypatch, _from_staging(failing))

    status = cli.main(["demo", "--output", str(output)])

    captured = capsys.readouterr()
    assert status == cli.EXIT_OUTPUT_ERROR
    assert captured.out == ""
    assert f"cannot publish {output / failing}: No space left on device" in captured.err
    assert "Nothing from this run remains" in captured.err
    assert _entries(output) == []


@pytest.mark.parametrize(
    "failing",
    [
        *(_from_staging(name) for name in OUTPUTS),
        *(_into_backup(name) for name in OUTPUTS),
    ],
)
def test_a_failed_forced_replacement_restores_the_previous_output(
    tmp_path, monkeypatch, capsys, failing
):
    # The previous output comes from a different scenario, so a restore is distinguishable
    # from a new publication.
    scenario = tmp_path / "scenario"
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, scenario)
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))
    output = tmp_path / "out"
    assert cli.main(["run", "--input", str(scenario), "--output", str(output)]) == 0
    (output / "notes.txt").write_bytes(b"kept\n")
    before = _snapshot(output)
    capsys.readouterr()

    _fail_when(monkeypatch, failing)
    status = cli.main(["demo", "--output", str(output), "--force"])

    captured = capsys.readouterr()
    assert status == cli.EXIT_OUTPUT_ERROR
    assert captured.out == ""
    assert "No space left on device" in captured.err
    # Moving the first previous file aside can fail before anything moved; then nothing
    # needed restoring.
    assert "was restored unchanged" in captured.err or "it is as it was" in captured.err
    assert "nothing from this run remains" in captured.err.lower()
    assert _snapshot(output) == before
    _assert_consistent_set(output)


def test_an_unrestorable_file_is_kept_and_named(tmp_path, monkeypatch, capsys):
    output = tmp_path / "out"
    assert cli.main(["demo", "--output", str(output)]) == 0
    capsys.readouterr()

    def failing(source: Path, target: Path) -> bool:
        placing = _from_staging("run-manifest.json")(source, target)
        restoring = source.parent.name.startswith(".ai-cost-intelligence-previous-")
        return placing or (restoring and target.name == "report.md")

    _fail_when(monkeypatch, failing)
    status = cli.main(["demo", "--output", str(output), "--force"])

    captured = capsys.readouterr()
    assert status == cli.EXIT_OUTPUT_ERROR
    assert "could not be fully restored" in captured.err
    (backup,) = [p for p in output.iterdir() if p.name.startswith(".ai-cost-intelligence-prev")]
    assert "the previous report.md could not be put back" in captured.err
    assert str(backup / "report.md") in captured.err
    assert "this run's incomplete report.md is still in" in captured.err
    assert (backup / "report.md").is_file()


def test_an_unexpected_error_is_reported_as_internal(tmp_path, monkeypatch, capsys):
    def broken(directory):
        raise RuntimeError("simulated defect")

    monkeypatch.setattr(cli, "run_scenario", broken)

    status = cli.main(["demo", "--output", str(tmp_path / "out")])

    captured = capsys.readouterr()
    assert status == cli.EXIT_INTERNAL_ERROR
    assert captured.out == ""
    assert "internal error" in captured.err and "not a problem with the scenario" in captured.err
    assert "Traceback" in captured.err and "RuntimeError: simulated defect" in captured.err
    assert not (tmp_path / "out").exists()


# --- Competing writers -------------------------------------------------------------------


def test_a_writer_holding_the_lock_is_never_overwritten_or_deleted(run, outside):
    output = outside / "out"
    output.mkdir()
    (output / cli.LOCK_FILE).write_bytes(b"another run\n")
    (output / "report.json").write_bytes(b"the other run's report\n")
    before = _snapshot(output)

    completed = run("demo", "--output", "out", "--force")

    assert completed.returncode == cli.EXIT_OUTPUT_ERROR
    assert "is in use by another ai-cost-intelligence run" in completed.stderr
    assert "Nothing was changed." in completed.stderr
    assert _snapshot(output) == before


def test_a_lock_taken_after_the_early_check_still_refuses_publication(tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    (output / cli.LOCK_FILE).write_bytes(b"another run\n")

    with pytest.raises(cli.OutputError, match="in use by another"):
        cli.publish_outputs(output, {"report.json": b"{}\n"}, force=True)

    assert _snapshot(output) == {cli.LOCK_FILE: b"another run\n"}


def test_an_interrupted_replacement_is_preserved_with_safe_recovery_guidance(
    run, outside, scenario, demo_outputs
):
    # The previous output, from a different scenario, was published here earlier.
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))
    assert run("run", "--input", str(scenario), "--output", "previous").returncode == 0
    previous = _written(outside / "previous")
    assert previous != demo_outputs

    # A forced replacement was killed after moving every previous file into its backup and
    # placing only the new report.json: the previous output exists only in the backup.
    output = outside / "out"
    backup = output / ".ai-cost-intelligence-previous-k3j2x9"
    staging = output / ".ai-cost-intelligence-staging-p7q1w4"
    backup.mkdir(parents=True)
    staging.mkdir()
    for name, data in previous.items():
        (backup / name).write_bytes(data)
    (output / "report.json").write_bytes(demo_outputs["report.json"])
    for name in ("report.md", "run-manifest.json"):
        (staging / name).write_bytes(demo_outputs[name])
    (output / cli.LOCK_FILE).write_text("4242 0123456789abcdef\n", encoding="utf-8")
    before = _snapshot(output)

    for args in (("demo", "--output", "out"), ("demo", "--output", "out", "--force")):
        completed = run(*args)

        assert completed.returncode == cli.EXIT_OUTPUT_ERROR
        assert completed.stdout == ""
        assert _snapshot(output) == before
        message = completed.stderr
        assert "is in use by another ai-cost-intelligence run, or an earlier run was" in message
        assert "Before touching the lock, confirm that no ai-cost-intelligence run" in message
        assert f"Backup directories here: {backup.name}." in message
        assert "Keep every .ai-cost-intelligence-previous-* directory" in message
        assert "may hold the only copy of the previous output" in message
        assert 'run-manifest.json is present and its "outputs" digests match' in message
        assert "assemble a complete matching set" in message
        assert "Remove a backup directory only after its output has been restored" in message
        assert "Nothing was changed." in message
        # Every mention of removal is conditional, and none advises removing the backup.
        for line in message.splitlines():
            if "remove" in line.lower() or "delete" in line.lower():
                assert line.lstrip().startswith("5. Only then"), line

    # Following the guidance recovers the previous output: the backup holds a complete
    # matching set, which is put back before the recovery artifacts are removed.
    _assert_consistent_set(backup)
    for name in OUTPUTS:
        os.replace(backup / name, output / name)
    _assert_consistent_set(output)
    for name in ("report.md", "run-manifest.json"):
        (staging / name).unlink()
    staging.rmdir()
    backup.rmdir()
    (output / cli.LOCK_FILE).unlink()
    assert _written(output) == previous


def _concurrently(count: int, args: list[str], cwd: Path, env: dict[str, str]) -> list[int]:
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "ai_cost_intelligence", *args],
            cwd=cwd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for _ in range(count)
    ]
    statuses = []
    for process in processes:
        _, stderr = process.communicate(timeout=120)
        assert process.returncode in (cli.EXIT_OK, cli.EXIT_OUTPUT_ERROR), stderr
        if process.returncode:
            assert "in use by another" in stderr or "is not empty" in stderr, stderr
        statuses.append(process.returncode)
    return statuses


def test_competing_writers_without_force_publish_exactly_once(outside, offline_env, demo_outputs):
    statuses = _concurrently(6, ["demo", "--output", "shared"], outside, offline_env)

    assert statuses.count(cli.EXIT_OK) == 1
    assert _snapshot(outside / "shared") == demo_outputs


def test_competing_forced_writers_leave_one_complete_set(outside, offline_env, demo_outputs):
    output = outside / "shared"
    output.mkdir()
    (output / "notes.txt").write_bytes(b"kept\n")

    statuses = _concurrently(6, ["demo", "--output", "shared", "--force"], outside, offline_env)

    assert cli.EXIT_OK in statuses
    assert _snapshot(output) == {**demo_outputs, "notes.txt": b"kept\n"}
    _assert_consistent_set(output)


# --- The offline guard -------------------------------------------------------------------


def test_command_line_subprocesses_cannot_open_sockets(outside, offline_env):
    completed = subprocess.run(
        [sys.executable, "-c", "import socket; socket.socket()"],
        check=False,
        cwd=outside,
        env=offline_env,
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0
    assert "network access is blocked" in completed.stderr
