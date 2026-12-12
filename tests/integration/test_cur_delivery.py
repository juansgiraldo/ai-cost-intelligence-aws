"""Run scenarios whose bills are CUR 2.0 executions as AWS delivers them.

Each scenario is the packaged demo with its two bills re-expressed as two export
executions in a scenario-manifest/v2 manifest: gzip chunks mapped to their S3 URIs, and
the AWS manifest of each execution. Every row keeps its cells, so every billed amount, and
with it every financial figure, must equal the demo's. What changes is the delivery, the
line identity and the report format. The expected outcomes are derived by hand in
`tests/expected/cur-delivery.md`, whose lines the tests name. Every chunk and manifest is
synthetic and built here, never copied from a real export.
"""

import csv
import gzip
import io
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib.resources import as_file
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import InputError, demo_scenario_directory
from ai_cost_intelligence.application.runner import ReviewReason, RunResult, run_scenario
from ai_cost_intelligence.contracts.billing import BillingStatus
from ai_cost_intelligence.normalization.billing_identity import delivered_billing_line_id
from ai_cost_intelligence.reporting import (
    REPORT_FORMAT,
    REPORT_FORMAT_V2,
    build_report,
    render_markdown,
)

MANIFEST = "scenario.json"
PROFILE = "aws-cur2-bedrock/2026-11"
PROVISIONAL = "cur-2026-10-provisional"
FINAL = "cur-2026-10-final"
EXECUTIONS = {
    PROVISIONAL: "11111111-0000-4000-8000-000000000001",
    FINAL: "22222222-0000-4000-8000-000000000002",
}
SPLITS = {PROVISIONAL: (6,), FINAL: (4, 3)}
NET = "line_item_net_unblended_cost"
BUCKET = "s3://example-bucket/cur/bedrock-cur/data"


def _uri(execution: str, n: int, period: str = "2026-10") -> str:
    return (
        f"{BUCKET}/BILLING_PERIOD={period}/20261101T000000Z-{execution}/bedrock-cur-{n:05d}.csv.gz"
    )


def _write_execution(
    directory: Path,
    folder: str,
    execution: str,
    header: list[str],
    rows: list[list[str]],
    split: tuple[int, ...],
) -> tuple[list[dict[str, str]], str]:
    """Write one execution's chunks and manifest. Returns its file entries and manifest path."""
    (directory / folder).mkdir(parents=True, exist_ok=True)
    files, start = [], 0
    for n, size in enumerate(split, start=1):
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows[start : start + size])
        start += size
        path = f"{folder}/bedrock-cur-{n:05d}.csv.gz"
        (directory / path).write_bytes(gzip.compress(buffer.getvalue().encode(), mtime=0))
        files.append({"path": path, "uri": _uri(execution, n)})
    manifest = {
        "executionId": execution,
        "exportArn": "arn:aws:bcm-data-exports:us-east-1:210987654321:export/bedrock-cur",
        "columns": [{"name": name, "type": "string"} for name in header],
        "dataFiles": [entry["uri"] for entry in files],
        "additionalOutputFiles": [],
        "additionalInfo": {"rowCount": len(rows)},
    }
    manifest_path = f"{folder}/bedrock-cur-Manifest.json"
    (directory / manifest_path).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return files, manifest_path


def _read_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    return rows[0], rows[1:]


def _deliver_demo(target: Path, *, net: bool = True) -> Path:
    """The demo, with each bill re-expressed as one delivered execution (section 1)."""
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    manifest = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    manifest["manifest_version"] = "scenario-manifest/v2"
    for revision in manifest["billing_revisions"]:
        header, rows = _read_csv(target / revision["file"])
        (target / revision["file"]).unlink()
        net_at, unblended_at = header.index(NET), header.index("line_item_unblended_cost")
        if net:
            for row in rows:
                row[net_at] = row[unblended_at]
        else:
            header = header[:net_at] + header[net_at + 1 :]
            rows = [row[:net_at] + row[net_at + 1 :] for row in rows]
        execution = EXECUTIONS[revision["revision_id"]]
        files, manifest_path = _write_execution(
            target,
            f"sources/cur/{revision['revision_id']}",
            execution,
            header,
            rows,
            SPLITS[revision["revision_id"]],
        )
        del revision["file"]
        revision.update(
            profile=PROFILE,
            source_version=execution,
            files=files,
            delivery_manifest=manifest_path,
        )
    (target / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return target


def _edit(directory: Path, relative: str, change: Callable[[dict], None]) -> None:
    path = directory / relative
    document = json.loads(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _break_row_count(directory: Path, revision_id: str) -> None:
    """Make a revision incomplete by overstating its manifest's row count (W14)."""

    def change(document: dict) -> None:
        document["additionalInfo"]["rowCount"] += 1

    _edit(directory, f"sources/cur/{revision_id}/bedrock-cur-Manifest.json", change)


def _add_execution(
    directory: Path,
    revision_id: str,
    execution: str,
    supersedes: str,
    change_rows: Callable[[list[list[str]], list[str]], None] = lambda rows, header: None,
) -> None:
    """Add a final execution that repeats the final bill's rows, optionally changed."""
    rows: list[list[str]] = []
    header: list[str] = []
    for n in (1, 2):
        content = gzip.decompress(
            (directory / f"sources/cur/{FINAL}/bedrock-cur-{n:05d}.csv.gz").read_bytes()
        )
        header, chunk = _read_csv_bytes(content)
        rows.extend(chunk)
    change_rows(rows, header)
    files, manifest_path = _write_execution(
        directory, f"sources/cur/{revision_id}", execution, header, rows, (len(rows),)
    )

    def declare(manifest: dict) -> None:
        manifest["billing_revisions"].append(
            {
                "revision_id": revision_id,
                "profile": PROFILE,
                "source_version": execution,
                "files": files,
                "delivery_manifest": manifest_path,
                "declared_complete": True,
                "declared_final": True,
                "supersedes": supersedes,
            }
        )

    _edit(directory, MANIFEST, declare)


def _read_csv_bytes(content: bytes) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(content.decode("utf-8"))))
    return rows[0], rows[1:]


@pytest.fixture(scope="module")
def demo() -> RunResult:
    return run_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def delivered_directory(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _deliver_demo(tmp_path_factory.mktemp("delivered") / "delivered demo")


@pytest.fixture(scope="module")
def delivered(delivered_directory: Path) -> RunResult:
    return run_scenario(delivered_directory)


@pytest.fixture(scope="module")
def unblended(tmp_path_factory: pytest.TempPathFactory) -> RunResult:
    return run_scenario(
        _deliver_demo(tmp_path_factory.mktemp("unblended") / "unblended demo", net=False)
    )


def _revision(result: RunResult, revision_id: str):
    return next(row for row in result.billing.revisions if row.revision_id == revision_id)


def _amounts(result: RunResult) -> list[tuple[str, Decimal]]:
    """Each active line's source cells that do not depend on file layout, and its amount."""
    snapshot = result.billing.active_snapshot
    assert snapshot is not None
    return sorted(
        (f"{line.line_item_type}|{line.usage_type}|{line.usage_end}", line.net_amount)
        for line in snapshot.lines
    )


# --- Section 1: the demo as delivered executions ---------------------------------------------


@pytest.mark.parametrize("variant", ["delivered", "unblended"])
def test_the_delivered_demo_reproduces_every_financial_figure(variant, demo, request) -> None:
    """W2, W3, W4."""
    result: RunResult = request.getfixturevalue(variant)
    assert result.billing.active_revision_id == FINAL
    assert not result.billing.stale and result.billing.is_final
    assert _amounts(result) == _amounts(demo)
    assert sum(amount for _, amount in _amounts(result)) == Decimal("3.870015")

    assert result.period is not None and demo.period is not None
    assert result.period.status == demo.period.status
    assert result.period.estimated_cost == demo.period.estimated_cost
    assert result.period.actual_usage_cost == demo.period.actual_usage_cost
    assert result.period.actual_total_cost == demo.period.actual_total_cost
    assert result.bridge is not None and demo.bridge is not None
    for name in ("identified_amount", "unclassified_amount", "usage_difference", "residual_amount"):
        assert getattr(result.bridge, name) == getattr(demo.bridge, name)

    assert result.allocation is not None and demo.allocation is not None
    assert result.allocation.allocated_total == demo.allocation.allocated_total
    assert result.allocation.unallocated_total == demo.allocation.unallocated_total
    assert result.allocation.total_amount == demo.allocation.total_amount
    assert sorted((row.owner_id, row.total) for row in result.allocation.by_owner) == sorted(
        (row.owner_id, row.total) for row in demo.allocation.by_owner
    )


def test_each_revision_passes_every_delivery_check(delivered) -> None:
    """W1, W2."""
    for revision_id, rows in ((PROVISIONAL, 6), (FINAL, 7)):
        revision = _revision(delivered, revision_id)
        check = revision.parse.delivery
        assert check is not None and revision.complete
        assert (check.declared_row_count, check.counted_rows) == (rows, rows)
        assert {
            check.execution_matches,
            check.files_match,
            check.partition_matches,
            check.row_count_matches,
            check.columns_match,
        } == {True}
        assert [row.record.locator for row in revision.parse.excluded] == [
            "row:5" if revision_id == PROVISIONAL else "row:3"
        ]


def test_review_reasons_add_the_unblended_basis_only_without_net_cost(
    demo, delivered, unblended
) -> None:
    """W5."""
    assert delivered.review_reasons == demo.review_reasons
    assert set(unblended.review_reasons) == {
        *demo.review_reasons,
        ReviewReason.UNBLENDED_COST_BASIS,
    }


def test_lines_carry_the_delivered_identity(delivered) -> None:
    """W6."""
    snapshot = delivered.billing.active_snapshot
    assert snapshot is not None
    assert sorted(line.provider_line_item_id or "" for line in snapshot.lines) == [
        "syn-f-0001",
        "syn-f-0002",
        "syn-f-0004",
        "syn-f-0005",
        "syn-f-0006",
        "syn-f-0007",
    ]
    for line in snapshot.lines:
        assert line.billing_line_id == delivered_billing_line_id(
            delivered.scenario.scope,
            execution_id=EXECUTIONS[FINAL],
            partition="BILLING_PERIOD=2026-10",
            source_line_item_id=line.provider_line_item_id or "",
        )


def test_the_report_separates_replaced_rows_from_charge_differences(delivered, demo) -> None:
    """W7, W8."""
    document = build_report(delivered)
    assert document["report_format"] == REPORT_FORMAT_V2
    assert document["scenario"]["manifest_version"] == "scenario-manifest/v2"
    final = next(r for r in document["billing"]["revisions"] if r["revision_id"] == FINAL)
    assert "file" not in final and "removed_lines" not in final
    assert final["line_identity"] == "source_row"
    assert final["cost_basis"] == "net_unblended_cost"
    assert len(final["replaced_source_rows"]) == 5
    assert len(_revision(demo, FINAL).removed_lines) == 4

    comparison = final["charge_comparison"]
    assert comparison["previous_revision_id"] == PROVISIONAL
    statuses = [(c["key"]["line_item_type"], c["status"]) for c in comparison["charges"]]
    assert sorted(statuses) == sorted(
        [("Credit", "only_in_this"), ("Fee", "in_both")]
        + [("Usage", "only_in_previous")] * 4
        + [("Usage", "only_in_this")] * 4
    )
    fee = next(c for c in comparison["charges"] if c["key"]["line_item_type"] == "Fee")
    assert fee["same_amounts"] is True

    assert [f["path"] for f in final["files"]] == [
        f"sources/cur/{FINAL}/bedrock-cur-00001.csv.gz",
        f"sources/cur/{FINAL}/bedrock-cur-00002.csv.gz",
    ]
    assert final["files"][1]["uri"] == _uri(EXECUTIONS[FINAL], 2)
    assert final["delivery"]["checks"] == {
        "execution_matches": True,
        "files_match": True,
        "partition_matches": True,
        "row_count_matches": True,
        "columns_match": True,
    }
    assert final["raw_records"] == 7 and final["delivery_rejections"] == 0

    markdown = render_markdown(document)
    assert "### Delivery Checks" in markdown
    assert "### Replaced Source Rows" in markdown
    assert "is not evidence that its charge was cancelled" in markdown
    assert "### Charge Comparison" in markdown
    assert "### Removed Lines" not in markdown


def test_the_unblended_report_states_its_basis_and_uncertainty(unblended) -> None:
    """W5, W27."""
    document = build_report(unblended)
    assert document["billing"]["active_cost_basis"] == "unblended_cost"
    assert "unblended_cost_basis" in document["review"]["reasons"]
    markdown = render_markdown(document)
    assert "**Unblended cost basis.**" in markdown
    assert "cannot be ruled out" in markdown


def test_a_v1_scenario_still_reports_in_v1(demo) -> None:
    document = build_report(demo)
    assert document["report_format"] == REPORT_FORMAT
    assert "manifest_version" not in document["scenario"]
    assert "active_cost_basis" not in document["billing"]
    revision = document["billing"]["revisions"][0]
    assert "file" in revision and "removed_lines" in revision and "files" not in revision


def test_a_synthetic_revision_written_in_v2_means_the_same(demo, tmp_path) -> None:
    """A v1 revision rewritten in v2 form: one file, no URI, no delivery manifest."""
    with as_file(demo_scenario_directory()) as source:
        directory = Path(shutil.copytree(source, tmp_path / "synthetic v2"))

    def rewrite(manifest: dict) -> None:
        manifest["manifest_version"] = "scenario-manifest/v2"
        for revision in manifest["billing_revisions"]:
            revision["files"] = [{"path": revision.pop("file"), "uri": None}]
            revision["delivery_manifest"] = None

    _edit(directory, MANIFEST, rewrite)
    result = run_scenario(directory)
    assert _amounts(result) == _amounts(demo)
    assert result.review_reasons == demo.review_reasons
    assert _revision(result, FINAL).removed_lines == _revision(demo, FINAL).removed_lines

    document = build_report(result)
    final = next(r for r in document["billing"]["revisions"] if r["revision_id"] == FINAL)
    assert document["report_format"] == REPORT_FORMAT_V2
    assert final["line_identity"] == "charge_grain"
    assert final["delivery"] is None and final["cost_basis"] is None
    assert len(final["replaced_source_rows"]) == 4


def test_reordering_declared_files_changes_nothing(
    delivered_directory, delivered, tmp_path
) -> None:
    """W9."""
    copy = tmp_path / "reordered"
    shutil.copytree(delivered_directory, copy)

    def reverse(manifest: dict) -> None:
        for revision in manifest["billing_revisions"]:
            revision["files"].reverse()

    def reverse_listed(document: dict) -> None:
        document["dataFiles"].reverse()

    _edit(copy, MANIFEST, reverse)
    _edit(copy, f"sources/cur/{FINAL}/bedrock-cur-Manifest.json", reverse_listed)
    result = run_scenario(copy)
    assert _amounts(result) == _amounts(delivered)
    assert result.review_reasons == delivered.review_reasons
    assert _revision(result, FINAL).complete


# --- Section 3: staleness --------------------------------------------------------------------


def test_complete_then_incomplete_leaves_the_first_active_and_stale(tmp_path) -> None:
    """W24."""
    directory = _deliver_demo(tmp_path / "stale")
    _break_row_count(directory, FINAL)
    result = run_scenario(directory)
    assert result.billing.active_revision_id == PROVISIONAL
    assert result.billing.stale_because == (FINAL,)
    assert ReviewReason.STALE_ACTIVE_REVISION in result.review_reasons
    final = _revision(result, FINAL)
    assert not final.applied
    assert [r.reason.value for r in final.parse.rejections] == ["delivery_row_count_mismatch"]


def test_complete_incomplete_complete_makes_the_third_active(tmp_path) -> None:
    """W25."""
    directory = _deliver_demo(tmp_path / "recovered")
    _break_row_count(directory, FINAL)
    _add_execution(directory, "cur-2026-10-rerun", "33333333-0000-4000-8000-000000000003", FINAL)
    result = run_scenario(directory)
    assert result.billing.active_revision_id == "cur-2026-10-rerun"
    assert not result.billing.stale
    rerun = _revision(result, "cur-2026-10-rerun")
    assert rerun.declaration.supersedes == FINAL
    assert rerun.previous_revision_id == PROVISIONAL
    assert ReviewReason.STALE_ACTIVE_REVISION not in result.review_reasons


def test_an_incomplete_execution_alone_leaves_no_bill(tmp_path) -> None:
    """W26."""
    directory = _deliver_demo(tmp_path / "no bill")

    def only_final(manifest: dict) -> None:
        manifest["billing_revisions"] = [
            {**r, "supersedes": None}
            for r in manifest["billing_revisions"]
            if r["revision_id"] == FINAL
        ]

    _edit(directory, MANIFEST, only_final)
    _break_row_count(directory, FINAL)
    result = run_scenario(directory)
    assert result.billing.active_revision_id is None
    assert result.period is None and result.allocation is None
    assert ReviewReason.BILLING_INCOMPLETE in result.review_reasons


# --- Section 8: a correction of the final bill -----------------------------------------------


def test_a_correcting_execution_is_adjusted_and_explained_by_charge(tmp_path) -> None:
    """W42."""
    directory = _deliver_demo(tmp_path / "corrected")

    def lower_large_output(rows: list[list[str]], header: list[str]) -> None:
        usage_type = header.index("line_item_usage_type")
        for name in ("line_item_unblended_cost", NET):
            column = header.index(name)
            for row in rows:
                if row[usage_type] == "USE1-SyntheticTextLarge-output-tokens":
                    row[column] = "0.80"

    _add_execution(
        directory,
        "cur-2026-10-correction",
        "44444444-0000-4000-8000-000000000004",
        FINAL,
        lower_large_output,
    )
    result = run_scenario(directory)
    assert result.billing.active_revision_id == "cur-2026-10-correction"
    snapshot = result.billing.active_snapshot
    assert snapshot is not None
    assert {line.billing_status for line in snapshot.lines} == {BillingStatus.ADJUSTED}
    assert sum(line.net_amount for line in snapshot.lines) == Decimal("3.83")

    document = build_report(result)
    correction = next(
        r for r in document["billing"]["revisions"] if r["revision_id"] == "cur-2026-10-correction"
    )
    charges = correction["charge_comparison"]["charges"]
    assert {c["status"] for c in charges} == {"in_both"}
    changed = [c for c in charges if not c["same_amounts"]]
    assert [c["key"]["usage_type"] for c in changed] == ["USE1-SyntheticTextLarge-output-tokens"]
    assert [x["net_amount"] for x in changed[0]["previous_lines"]] == ["0.8400150000"]
    assert [x["net_amount"] for x in changed[0]["lines"]] == ["0.80"]


def test_offset_spelling_alone_does_not_separate_charges(tmp_path) -> None:
    """W43."""
    directory = _deliver_demo(tmp_path / "offsets")

    def eastern(rows: list[list[str]], header: list[str]) -> None:
        for name in ("line_item_usage_start_date", "line_item_usage_end_date"):
            column = header.index(name)
            for row in rows:
                moment = datetime.fromisoformat(row[column])
                row[column] = moment.astimezone(timezone(timedelta(hours=-5))).isoformat()

    _add_execution(
        directory, "cur-2026-10-restated", "55555555-0000-4000-8000-000000000005", FINAL, eastern
    )
    result = run_scenario(directory)
    assert result.billing.active_revision_id == "cur-2026-10-restated"
    snapshot = result.billing.active_snapshot
    assert snapshot is not None
    assert sum(line.net_amount for line in snapshot.lines) == Decimal("3.870015")

    document = build_report(result)
    restated = next(
        r for r in document["billing"]["revisions"] if r["revision_id"] == "cur-2026-10-restated"
    )
    charges = restated["charge_comparison"]["charges"]
    assert len(charges) == 6
    assert {c["status"] for c in charges} == {"in_both"}
    assert all(c["same_amounts"] for c in charges)
    assert {c["key"]["usage_start"] for c in charges} == {"2026-10-01T00:00:00+00:00"}
    assert {c["key"]["usage_end"] for c in charges} == {"2026-11-01T00:00:00+00:00"}
    # The lines themselves keep the offset the export wrote.
    assert {line.usage_start.isoformat() for line in snapshot.lines} == {
        "2026-09-30T19:00:00-05:00"
    }


# --- Manifest errors (W23) -------------------------------------------------------------------


def _first_final_file(manifest: dict) -> dict:
    final = next(r for r in manifest["billing_revisions"] if r["revision_id"] == FINAL)
    return final["files"][0]


@pytest.mark.parametrize(
    ("change", "field", "reason"),
    [
        (
            lambda m: m["billing_revisions"][1]["files"].append(
                {**m["billing_revisions"][1]["files"][0], "uri": _uri("other", 9)}
            ),
            "billing_revisions[1].files[2].path",
            "already used",
        ),
        (
            lambda m: m["billing_revisions"][1]["files"][1].update(
                uri=m["billing_revisions"][1]["files"][0]["uri"]
            ),
            "billing_revisions[1].files[1].uri",
            "already used",
        ),
        (
            lambda m: m["billing_revisions"][1]["files"][0].update(
                uri=m["billing_revisions"][0]["files"][0]["uri"]
            ),
            "billing_revisions[1].files[0].uri",
            "already used",
        ),
        (
            lambda m: m["billing_revisions"][1]["files"][0].update(uri="https://example.com/x"),
            "billing_revisions[1].files[0].uri",
            "s3://",
        ),
        (
            lambda m: m["billing_revisions"][1]["files"][0].update(uri=None),
            "billing_revisions[1].files[0].uri",
            "is required",
        ),
        (
            lambda m: m["billing_revisions"][1].update(delivery_manifest=None),
            "billing_revisions[1].delivery_manifest",
            "is required",
        ),
        (
            lambda m: m["billing_revisions"][1].update(profile="synthetic-cur2-bedrock/v1"),
            "billing_revisions[1].files[0].uri",
            "must be null",
        ),
        (
            lambda m: m["billing_revisions"][1].update(file="sources/x.csv"),
            "billing_revisions[1].file",
            "not a field",
        ),
    ],
)
def test_a_wrong_v2_declaration_is_a_manifest_error(tmp_path, change, field, reason) -> None:
    directory = _deliver_demo(tmp_path / "manifest error")
    _edit(directory, MANIFEST, change)
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert (caught.value.file, caught.value.field) == (MANIFEST, field)
    assert reason in caught.value.reason


def test_one_chain_cannot_mix_the_two_billing_profiles(tmp_path) -> None:
    directory = _deliver_demo(tmp_path / "mixed")
    with as_file(demo_scenario_directory()) as source:
        shutil.copyfile(
            source / "sources/cur/cur2-2026-10-provisional.csv",
            directory / "sources/cur/provisional.csv",
        )

    def mix(manifest: dict) -> None:
        manifest["billing_revisions"][0].update(
            profile="synthetic-cur2-bedrock/v1",
            files=[{"path": "sources/cur/provisional.csv", "uri": None}],
            delivery_manifest=None,
        )

    _edit(directory, MANIFEST, mix)
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert caught.value.field == "billing_revisions[1].profile"
    assert "one revision chain must use one billing profile" in caught.value.reason


def test_a_delivered_profile_requires_manifest_v2(tmp_path) -> None:
    directory = _deliver_demo(tmp_path / "v1")
    _edit(directory, MANIFEST, lambda m: m.update(manifest_version="scenario-manifest/v1"))
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert caught.value.field == "billing_revisions[0].file"


def test_a_declared_chunk_missing_from_disk_stops_the_run(tmp_path) -> None:
    directory = _deliver_demo(tmp_path / "missing chunk")
    (directory / f"sources/cur/{FINAL}/bedrock-cur-00002.csv.gz").unlink()
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert caught.value.field == "billing_revisions[1].files[1].path"
    assert "not found" in caught.value.reason


# --- The command line ------------------------------------------------------------------------


def _console(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = Path(sys.executable).with_name("ai-cost-intelligence")
    return subprocess.run(
        [str(script), *args],
        check=False,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def test_the_command_publishes_a_v2_run_reproducibly(
    delivered_directory, outside, offline_env
) -> None:
    runs = []
    for name in ("first", "second"):
        completed = _console(
            "run",
            "--input",
            str(delivered_directory),
            "--output",
            str(outside / name),
            cwd=outside,
            env=offline_env,
        )
        assert completed.returncode == 0, completed.stderr
        runs.append(completed)
    for name in ("report.json", "report.md", "run-manifest.json"):
        assert (outside / "first" / name).read_bytes() == (outside / "second" / name).read_bytes()

    assert "Cost basis: net unblended cost, after discounts" in runs[0].stdout
    run_manifest = json.loads((outside / "first" / "run-manifest.json").read_text("utf-8"))
    assert run_manifest["implementation"]["report_format"] == REPORT_FORMAT_V2
    evidence = {row["path"] for row in run_manifest["inputs"] if row["role"] == "evidence"}
    assert {
        f"sources/cur/{FINAL}/bedrock-cur-00001.csv.gz",
        f"sources/cur/{FINAL}/bedrock-cur-00002.csv.gz",
        f"sources/cur/{FINAL}/bedrock-cur-Manifest.json",
        f"sources/cur/{PROVISIONAL}/bedrock-cur-00001.csv.gz",
        f"sources/cur/{PROVISIONAL}/bedrock-cur-Manifest.json",
    } <= evidence


def test_the_command_refuses_a_missing_chunk(tmp_path, outside, offline_env) -> None:
    directory = _deliver_demo(tmp_path / "missing")
    (directory / f"sources/cur/{FINAL}/bedrock-cur-00001.csv.gz").unlink()
    completed = _console(
        "run",
        "--input",
        str(directory),
        "--output",
        str(outside / "out"),
        cwd=outside,
        env=offline_env,
    )
    assert completed.returncode == 1
    assert "not found" in completed.stderr
    assert not (outside / "out").exists() or not any((outside / "out").iterdir())
