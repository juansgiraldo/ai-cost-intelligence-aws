"""The example scenarios, run through the installed command and checked against worksheets.

Each directory under `examples/scenarios/` is a self-contained scenario. Its expected
results were calculated by hand in `tests/expected/scenarios/<name>.md` and transcribed into
`<name>.json` before the command was run on it. Nothing here generates an expectation from
the program's output.

Every scenario runs twice through the installed `ai-cost-intelligence` console script, as a
separate process, from a working directory outside the repository, with network access
blocked. The scenario files are read in place and must be unchanged afterwards. The two runs
must publish byte-identical files, and the run manifest must describe the exact bytes of
every scenario file and of both reports.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
SCENARIOS = REPOSITORY / "examples" / "scenarios"
EXPECTED = REPOSITORY / "tests" / "expected" / "scenarios"
NAMES = sorted(path.stem for path in EXPECTED.glob("*.json"))
OUTPUTS = ("report.json", "report.md", "run-manifest.json")


def _console_script() -> Path:
    script = Path(sys.executable).with_name(
        "ai-cost-intelligence.exe" if os.name == "nt" else "ai-cost-intelligence"
    )
    assert script.is_file(), "reinstall the package so its console entry point is created"
    return script


def _run(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_console_script()), *args],
        check=False,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _files(directory: Path) -> dict[str, bytes]:
    """Every entry under a directory, hidden ones included, with file contents."""
    return {
        path.relative_to(directory).as_posix(): path.read_bytes() if path.is_file() else b"<dir>"
        for path in sorted(directory.rglob("*"))
    }


@dataclass(frozen=True)
class Published:
    completed: subprocess.CompletedProcess[str]
    repeated: subprocess.CompletedProcess[str]
    outputs: dict[str, bytes]
    repeated_outputs: dict[str, bytes]
    inputs_before: dict[str, bytes]
    inputs_after: dict[str, bytes]

    @property
    def report(self) -> dict:
        return json.loads(self.outputs["report.json"])

    @property
    def markdown(self) -> str:
        return self.outputs["report.md"].decode("utf-8")

    @property
    def manifest(self) -> dict:
        return json.loads(self.outputs["run-manifest.json"])


@pytest.fixture(scope="module")
def published(tmp_path_factory, offline_env):
    """Run each scenario once on first use, and keep what it published."""
    cache: dict[str, Published] = {}

    def publish(name: str) -> Published:
        if name not in cache:
            work = tmp_path_factory.mktemp("work dir")
            assert not work.resolve().is_relative_to(REPOSITORY)
            scenario = SCENARIOS / name
            before = _files(scenario)
            first = _run(
                "run", "--input", str(scenario), "--output", "first out", cwd=work, env=offline_env
            )
            second = _run(
                "run", "--input", str(scenario), "--output", "second out", cwd=work, env=offline_env
            )
            cache[name] = Published(
                completed=first,
                repeated=second,
                outputs=_files(work / "first out") if (work / "first out").is_dir() else {},
                repeated_outputs=(
                    _files(work / "second out") if (work / "second out").is_dir() else {}
                ),
                inputs_before=before,
                inputs_after=_files(scenario),
            )
        return cache[name]

    return publish


@pytest.fixture(params=NAMES)
def case(request, published) -> tuple[dict, Published]:
    expected = json.loads((EXPECTED / f"{request.param}.json").read_text(encoding="utf-8"))
    return expected, published(request.param)


# --- Comparison helpers --------------------------------------------------------------------


def _same(actual: object, expected: object) -> bool:
    """Equal, comparing decimal strings by value and never treating unknown as zero."""
    if expected is None or actual is None:
        return actual is None and expected is None
    if isinstance(expected, str) and isinstance(actual, str):
        try:
            return Decimal(actual) == Decimal(expected)
        except ArithmeticError:
            return actual == expected
    if isinstance(expected, dict) and isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _same(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list) and isinstance(actual, list):
        return len(actual) == len(expected) and all(map(_same, actual, expected))
    return type(actual) is type(expected) and actual == expected


def _check(actual: object, expected: object, where: str) -> None:
    assert _same(actual, expected), f"{where}: report has {actual!r}, expected {expected!r}"


def _place(source: dict) -> dict[str, str]:
    return {"file": source["file"], "locator": source["locator"]}


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _requests_by_id(report: dict) -> dict[str, dict]:
    return {row["provider_request_id"]: row for row in report["requests"]}


def _lines_by_place(rows: list[dict]) -> dict[tuple[str, str], dict]:
    return {(row["source"]["file"], row["source"]["locator"]): row for row in rows}


# --- The run itself ------------------------------------------------------------------------


def test_every_example_scenario_has_hand_calculated_expectations():
    examples = sorted(path.name for path in SCENARIOS.iterdir() if path.is_dir())
    assert examples == NAMES
    for name in NAMES:
        assert (EXPECTED / f"{name}.md").is_file(), name


def test_the_scenario_publishes_its_reports_with_the_expected_exit_status(case):
    expected, run = case

    assert run.completed.returncode == expected["exit_code"], run.completed.stderr
    assert run.completed.stderr == ""
    assert sorted(run.outputs) == sorted(OUTPUTS)
    for text in expected["summary_contains"]:
        assert text in run.completed.stdout, text
    # Success means the reports were published, not that the figures reconcile.
    review = "REQUIRED" if expected["review"]["requires_review"] else "not required"
    assert f"Financial review: {review}" in run.completed.stdout


def test_repeated_runs_publish_identical_files_and_leave_the_inputs_unchanged(case):
    _, run = case

    assert run.repeated.returncode == run.completed.returncode
    assert run.repeated_outputs == run.outputs
    assert run.inputs_after == run.inputs_before


def test_the_run_manifest_digests_every_input_and_both_reports(case):
    expected, run = case
    manifest = run.manifest
    scenario = {path: data for path, data in run.inputs_before.items() if data != b"<dir>"}

    # Every scenario file was consumed, and nothing else was.
    assert sorted(row["path"] for row in manifest["inputs"]) == sorted(scenario)
    for row in manifest["inputs"]:
        data = scenario[row["path"]]
        assert row["size"] == len(data), row["path"]
        assert row["sha256"] == hashlib.sha256(data).hexdigest(), row["path"]
        role = (
            "manifest"
            if row["path"] == "scenario.json"
            else "reference"
            if row["path"].startswith("reference/")
            else "evidence"
        )
        assert row["role"] == role, row["path"]

    assert sorted(row["path"] for row in manifest["outputs"]) == ["report.json", "report.md"]
    for row in manifest["outputs"]:
        data = run.outputs[row["path"]]
        assert row["size"] == len(data), row["path"]
        assert row["sha256"] == hashlib.sha256(data).hexdigest(), row["path"]

    assert manifest["scenario"]["scenario_id"] == expected["scenario_id"]
    assert manifest["scenario"]["synthetic"] is True


# --- Financial review, completeness and evidence -------------------------------------------


def test_review_and_flags_match_the_worksheet(case):
    expected, run = case
    report = run.report

    assert report["scenario"]["scenario_id"] == expected["scenario_id"]
    assert report["scenario"]["currency"] == expected["currency"]
    _check(
        {
            "requires_review": report["review"]["requires_review"],
            "reasons": report["review"]["reasons"],
        },
        expected["review"],
        "review",
    )
    assert report["review"]["scope"] == "financial_reconciliation"
    _check(report["flags"], expected["flags"], "flags")


def test_evidence_and_completeness_match_the_worksheet(case):
    expected, run = case
    evidence, claim = run.report["evidence"], expected["evidence"]

    _check(evidence["usage_complete"], claim["usage_complete"], "usage_complete")
    sources = {
        row["source_id"]: {
            "declared_complete": row["declared_complete"],
            "complete": row["complete"],
            "incomplete_reasons": row["incomplete_reasons"],
            "records": row["raw_records"],
            "accepted": row["accepted_observations"],
            "excluded": row["excluded_records"],
            "relevant_rejections": row["relevant_rejections"],
        }
        for row in evidence["usage_sources"]
    }
    _check(sources, claim["usage_sources"], "usage_sources")

    excluded = sorted(
        (row["source"]["file"], row["source"]["locator"], row["reason"])
        for row in evidence["excluded_records"]
    )
    assert excluded == sorted(
        (row["file"], row["locator"], row["reason"]) for row in claim["excluded"].values()
    )

    rejections = sorted(
        (
            row["source"]["file"],
            row["source"]["locator"],
            row["reason"],
            row["field"],
            row["completeness_effect"],
        )
        for row in evidence["relevant_rejections"]
    )
    assert rejections == sorted(
        (row["file"], row["locator"], row["reason"], row["field"], row["completeness_effect"])
        for row in claim["relevant_rejections"].values()
    )

    deduplication = evidence["deduplication"]
    _check(
        {key: deduplication[key] for key in claim["deduplication"]},
        claim["deduplication"],
        "deduplication",
    )
    replays = sorted(
        (tuple(_place(row["kept"]).values()), tuple(_place(row["replay"]).values()))
        for row in deduplication["replay_records"]
    )
    assert replays == sorted(
        (tuple(row["kept"].values()), tuple(row["replay"].values()))
        for row in claim["replays"].values()
    )

    consolidation = evidence["consolidation"]
    counts = consolidation["status_counts"]
    _check(
        {
            "requests": consolidation["requests"],
            **{status: counts[status] for status in counts},
            "has_unresolved": consolidation["has_unresolved"],
        },
        claim["consolidation"],
        "consolidation",
    )


# --- Requests, prices and owners -----------------------------------------------------------


def test_each_request_is_consolidated_priced_and_owned_as_the_worksheet_says(case):
    expected, run = case
    requests = _requests_by_id(run.report)
    assert len(requests) == len(expected["requests"])

    for name, claim in expected["requests"].items():
        row = requests[claim["provider_request_id"]]
        where = f"requests.{name}"
        observations = row["observations"]
        provider = [o for o in observations if o["observation_source"] == "cloud_invocation_log"]
        gateway = [o for o in observations if o["observation_source"] == "gateway"]

        assert [_place(o["source"]) for o in provider] == [claim["provider_record"]], where
        assert [_place(o["source"]) for o in gateway] == (
            [] if claim["gateway_record"] is None else [claim["gateway_record"]]
        ), where
        assert _time(row["event_time"]) == _time(claim["event_time"]), where
        assert row["canonical_model_id"] == claim["canonical_model_id"], where
        assert row["consolidation"]["status"] == claim["consolidation_status"], where
        assert row["consolidation"]["differing_fields"] == claim["differing_fields"], where
        if "differences" in claim:
            differences = [
                {key: d[key] for key in ("field", "primary", "other")}
                for d in row["consolidation"]["differences"]
            ]
            assert differences == claim["differences"], where
        assert row["quantities"]["input_tokens"] == claim["input_tokens"], where
        assert row["quantities"]["output_tokens"] == claim["output_tokens"], where

        estimate = row["estimate"]
        components = {
            c["metric"]: {
                "status": c["status"],
                "rate_card_id": c["rate_card_id"],
                "amount": c["amount"],
            }
            for c in estimate["components"]
        }
        _check(
            {
                "status": estimate["status"],
                "total": estimate["total_amount"],
                "components": components,
            },
            claim["estimate"],
            f"{where}.estimate",
        )

        ownership = row["ownership"]
        _check(
            {key: ownership[key] for key in claim["ownership"]},
            claim["ownership"],
            f"{where}.ownership",
        )
        assert ownership["explanation"], where


def test_estimate_and_ownership_totals_match_the_worksheet(case):
    expected, run = case
    report = run.report
    statuses = [row["estimate"]["status"] for row in report["requests"]]

    assert statuses.count("priced") == expected["estimates"]["priced_requests"]
    assert statuses.count("incomplete") == expected["estimates"]["incomplete_requests"]
    period = report["financial"]["period"]
    _check(
        period["estimated_usage_cost"],
        expected["estimates"]["estimated_usage_cost"],
        "estimated_usage_cost",
    )

    ownership = report["ownership"]
    _check(
        {key: ownership[key] for key in expected["ownership"]},
        expected["ownership"],
        "ownership",
    )


# --- Billing history and the financial result ----------------------------------------------


def test_billing_history_matches_the_worksheet(case):
    expected, run = case
    billing, claim = run.report["billing"], expected["billing"]

    _check(
        {
            "state": billing["state"],
            "complete": billing["complete"],
            "active_revision": billing["active_revision_id"],
            "is_final": billing["is_final"],
            "provisional": billing["provisional"],
            "adjusts_final_revision": billing["adjusts_final_revision"],
            "stale": billing["stale"],
        },
        {
            key: value
            for key, value in claim.items()
            if not isinstance(value, dict)
            and key not in ("actual_usage_cost", "actual_total_cost", "active_cost_basis")
        },
        "billing",
    )
    v2 = expected["format"] == "scenario-expectations/v2"
    if v2:
        assert billing["active_cost_basis"] == claim["active_cost_basis"]
    else:
        assert "active_cost_basis" not in billing

    revisions = {row["revision_id"]: row for row in billing["revisions"]}
    assert sorted(revisions) == sorted(claim["revisions"])
    # The report lists revisions in chain order, whatever order the manifest used.
    by_position = sorted(claim["revisions"], key=lambda r: claim["revisions"][r]["chain_position"])
    assert [row["revision_id"] for row in billing["revisions"]] == by_position
    if "revision_chain_order" in expected:
        assert by_position == expected["revision_chain_order"]

    for revision_id, want in claim["revisions"].items():
        row = revisions[revision_id]
        actual = {
            "chain_position": row["chain_position"],
            "records": row["raw_records"],
            "accepted_lines": row["accepted_lines"],
            "excluded": row["excluded_records"],
            "relevant_rejections": row["relevant_rejections"],
            "complete": row["complete"],
            "applied": row["applied"],
            "active": row["active"],
            "previous_revision": row["previous_revision_id"],
            "superseded_by": row["replaced_by_revision_id"],
            "line_statuses": row["line_statuses"],
        }
        if v2:
            actual.update(_delivered_revision(row))
        else:
            assert "delivery" not in row and "charge_comparison" not in row
            actual["removed_lines"] = [_place(line["source"]) for line in row["removed_lines"]]
        _check(actual, want, f"billing.revisions.{revision_id}")

    active = revisions[claim["active_revision"]]
    lines = _lines_by_place(active["lines"])
    assert len(lines) == len(claim["lines"])
    for key, want in claim["lines"].items():
        row = lines[(want["file"], want["locator"])]
        _check(
            {
                "file": row["source"]["file"],
                "locator": row["source"]["locator"],
                "line_item_type": row["line_item_type"],
                "charge_type": row["charge_type"],
                "billing_status": row["billing_status"],
                "usage_quantity": row["usage_quantity"],
                "net_amount": row["net_amount"],
            },
            want,
            f"billing.lines.{key}",
        )


def _delivered_revision(row: dict) -> dict:
    """The v2 fields of a revision, in the shape of scenario-expectations/v2."""
    delivery = row["delivery"]
    comparison = row["charge_comparison"]
    return {
        "replaced_source_rows": [
            {"file": line["file"], "locator": line["locator"]}
            for line in row["replaced_source_rows"]
        ],
        "delivery_rejections": row["delivery_rejections"],
        "line_identity": row["line_identity"],
        "cost_basis": row["cost_basis"],
        "delivery": None
        if delivery is None
        else {
            "execution_id": delivery["execution_id"],
            "declared_row_count": delivery["declared_row_count"],
            "counted_rows": delivery["counted_rows"],
            "checks": delivery["checks"],
        },
        "charge_comparison": None
        if comparison is None
        else [
            {
                "usage_type": charge["key"]["usage_type"],
                "status": charge["status"],
                "same_amounts": charge["same_amounts"],
                "previous_amounts": [line["net_amount"] for line in charge["previous_lines"]],
                "amounts": [line["net_amount"] for line in charge["lines"]],
            }
            for charge in comparison["charges"]
        ],
    }


def test_period_comparison_and_bridge_match_the_worksheet(case):
    expected, run = case
    financial, claim = run.report["financial"], expected["financial"]
    lines = expected["billing"]["lines"]

    _check(financial["comparison_available"], claim["comparison_available"], "available")
    _check(
        financial["comparison_unavailable_reason"],
        claim["comparison_unavailable_reason"],
        "unavailable_reason",
    )

    period = financial["period"]
    comparison = period["comparison"]
    _check(
        {
            "status": period["status"],
            "usage_complete": period["usage_complete"],
            "is_final": period["is_final"],
            "estimated_usage_cost": period["estimated_usage_cost"],
            "actual_usage_cost": period["actual_usage_cost"],
            "actual_total_cost": period["actual_total_cost"],
            "comparison": None
            if comparison is None
            else {
                "status": comparison["status"],
                "variance_amount": comparison["variance_amount"],
                "variance_percent": comparison["variance_percent"],
            },
        },
        claim["period"],
        "financial.period",
    )
    _check(period["actual_usage_cost"], expected["billing"]["actual_usage_cost"], "usage")
    _check(period["actual_total_cost"], expected["billing"]["actual_total_cost"], "total")

    bridge = financial["bridge"]

    def places(rows: list[dict]) -> list[dict[str, str]]:
        return sorted(
            ({"file": r["file"], "locator": r["locator"]} for r in rows), key=lambda p: p["locator"]
        )

    def claimed(keys: list[str]) -> list[dict[str, str]]:
        return sorted(
            ({"file": lines[k]["file"], "locator": lines[k]["locator"]} for k in keys),
            key=lambda p: p["locator"],
        )

    assert places(bridge["identified_charges"]) == claimed(claim["bridge"]["identified_lines"])
    assert places(bridge["unclassified_charges"]) == claimed(claim["bridge"]["unclassified_lines"])
    _check(
        {key: bridge[key] for key in claim["bridge"] if not key.endswith("_lines")},
        {key: value for key, value in claim["bridge"].items() if not key.endswith("_lines")},
        "financial.bridge",
    )


# --- Allocation ----------------------------------------------------------------------------


def test_allocation_matches_the_worksheet(case):
    expected, run = case
    allocation, claim = run.report["allocation"], expected["allocation"]

    _check(
        {
            "revision": allocation["revision_id"],
            "monetary_unit": allocation["monetary_unit"],
            "total_amount": allocation["total_amount"],
            "allocated_total": allocation["allocated_total"],
            "unallocated_total": allocation["unallocated_total"],
        },
        {
            key: claim[key]
            for key in (
                "revision",
                "monetary_unit",
                "total_amount",
                "allocated_total",
                "unallocated_total",
            )
        },
        "allocation",
    )

    (basis,) = allocation["bases"]
    _check(
        {
            "method": basis["method"],
            "usable": basis["usable"],
            "blocking_reasons": basis["blocking_reasons"],
            "owner_weights": {
                w["owner_id"]: w["weight"] for w in basis["weights"] if w["owner_id"] is not None
            },
            "unattributed_weight": basis["unattributed_weight"],
            "conflict_weight": basis["conflict_weight"],
            "total_weight": basis["total_weight"],
        },
        claim["basis"],
        "allocation.basis",
    )

    lines = _lines_by_place(allocation["lines"])
    billed = expected["billing"]["lines"]
    assert len(lines) == len(claim["lines"])
    for key, want in claim["lines"].items():
        row = lines[(billed[key]["file"], billed[key]["locator"])]
        _check(
            {
                "kind": row["kind"],
                "outcome": row["outcome"],
                "shares": {s["owner_id"]: s["amount"] for s in row["shares"]},
                "unallocated": row["unallocated_amount"],
                "unallocated_reasons": row["unallocated_reasons"],
            },
            want,
            f"allocation.lines.{key}",
        )
        assert row["explanation"], key

    owners = {
        row["owner_id"]: {key: row[key] for key in ("direct", "usage_weighted", "total")}
        for row in allocation["by_owner"]
    }
    _check(owners, claim["by_owner"], "allocation.by_owner")


# --- The Markdown report -------------------------------------------------------------------


def test_the_markdown_report_explains_the_scenario(case):
    expected, run = case
    # Phrases are quoted as a reader sees them, without the emphasis markers.
    text = run.markdown.replace("**", "")

    for phrase in expected["markdown_contains"]:
        assert phrase in text, phrase
    assert expected["scenario_id"] in text
    for reason in expected["review"]["reasons"]:
        assert reason in text, reason
    flags = expected["flags"]
    banners = {
        "> Provisional bill.": flags["provisional_billing"],
        "> Adjusted bill.": flags["adjusts_final_revision"],
        "> Stale bill.": flags["stale_active_revision"],
        "> No complete bill.": not flags["billing_complete"],
    }
    for banner, shown in banners.items():
        assert (banner in text) is shown, banner


# --- Invalid configuration is not a finding ------------------------------------------------


def test_an_invalid_declaration_stops_the_run_and_publishes_nothing(tmp_path, offline_env):
    expected = json.loads((EXPECTED / "provisional-only.json").read_text(encoding="utf-8"))
    variant = expected["invalid_variant"]
    scenario = tmp_path / "invalid scenario"
    shutil.copytree(SCENARIOS / "provisional-only", scenario)
    manifest_path = scenario / "scenario.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    change = dict(variant["change"])
    revision = next(
        r for r in manifest["billing_revisions"] if r["revision_id"] == change.pop("revision_id")
    )
    revision.update(change)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    work = tmp_path / "work dir"
    work.mkdir()

    completed = _run("run", "--input", str(scenario), "--output", "out", cwd=work, env=offline_env)

    assert completed.returncode == variant["exit_code"]
    assert completed.stdout == ""
    assert (
        f"{variant['error_file']} {variant['error_record']}: {variant['error_field']}:"
        in completed.stderr
    )
    assert "Nothing was written." in completed.stderr
    assert not (work / "out").exists()


# --- Exact amounts finer than the demo's unit ----------------------------------------------


def test_a_ten_place_amount_survives_every_stage_as_written(published):
    """delivered-cur-export, W13 and W21: 0.3000000003 is never rounded."""
    run = published("delivered-cur-export")
    report = run.report
    assert Decimal("0.3000000003") % Decimal("0.000001") != 0

    (line,) = (
        row
        for row in report["billing"]["revisions"][-1]["lines"]
        if row["source"]["file"].endswith("bedrock-cur-00002.csv.gz")
    )
    assert line["net_amount"] == "0.3000000003"
    assert line["unblended_cost"] == "0.3000000003"
    assert report["financial"]["period"]["actual_usage_cost"] == "0.6000000003"
    assert report["allocation"]["monetary_unit"] == "0.0000000001"
    (allocated,) = (
        row
        for row in report["allocation"]["lines"]
        if row["source"]["file"].endswith("bedrock-cur-00002.csv.gz")
    )
    assert {s["owner_id"]: s["amount"] for s in allocated["shares"]} == {
        "contract-analyzer": "0.2000000002",
        "support-assistant": "0.1000000001",
    }
    assert "| 75000 tokens | 0.3000000003 |" in run.markdown
    assert "`support-assistant` 0.1000000001" in run.markdown


# --- Gateway ownership evidence ------------------------------------------------------------


def test_a_caller_declaration_is_evidence_but_does_not_decide(published):
    """delivered-litellm-gateway, W9 and W10."""
    report = published("delivered-litellm-gateway").report
    requests = {r["provider_request_id"][-4:]: r["ownership"] for r in report["requests"]}
    first, second = requests["0001"], requests["0002"]

    classes = {e["evidence_class"]: e["evidence_key"] for e in first["evidence"]}
    assert classes["tag"] == "declared_application_id=contract-analyzer"
    assert classes["provider_project"].startswith("api_key:litellm-east/")
    assert (first["application_id"], first["evidence_class"]) == (
        "support-assistant",
        "application_identity",
    )
    assert first["conflicting_application_ids"] == []

    assert "application_identity" not in {e["evidence_class"] for e in second["evidence"]}
    assert (second["application_id"], second["evidence_class"]) == (
        "contract-analyzer",
        "provider_project",
    )
