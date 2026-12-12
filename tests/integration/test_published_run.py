"""Published runs read back from disk: what is accepted, what is refused, and what is touched.

Every run is published by the command itself. A refusal test then changes one thing, and
where the point is that matching digests must not be enough, it recomputes the sizes and
digests so that only the content is wrong.
"""

import copy
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from hashlib import sha256
from importlib.resources import as_file
from pathlib import Path
from typing import Any

import pytest

from ai_cost_intelligence import cli
from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reporting import build_report, published_run
from ai_cost_intelligence.reporting.published_run import load_published_run
from ai_cost_intelligence.reporting.report_validation import validate_report
from ai_cost_intelligence.scenario.json_input import InputError

SCENARIOS = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
NAMES = sorted(path.name for path in SCENARIOS.iterdir() if path.is_dir())
FILES = ("report.json", "report.md", "run-manifest.json")
CUR = "delivered-cur-export"
GATEWAY = "delivered-litellm-gateway"
PROVISIONAL, FINAL = "cur-2026-10-provisional", "cur-2026-10-final"


# --- Publishing and altering runs --------------------------------------------------------


def _publish(scenario: Path | None, output: Path) -> Path:
    source = ["demo"] if scenario is None else ["run", "--input", str(scenario)]
    assert cli.main([*source, "--output", str(output)]) == 0
    return output


def _demo_copy(target: Path, *incomplete: str) -> Path:
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    path = target / "scenario.json"
    manifest = json.loads(path.read_text("utf-8"))
    for row in manifest["billing_revisions"]:
        if row["revision_id"] in incomplete:
            row["declared_complete"] = False
    path.write_text(json.dumps(manifest), "utf-8")
    return target


VARIANTS = {"stale": (FINAL,), "no-bill": (PROVISIONAL, FINAL), "bypassed": (PROVISIONAL,)}


@pytest.fixture(scope="module")
def published(tmp_path_factory) -> Callable[[str], Path]:
    """Publish the demo, an example scenario or a variant of the demo once."""
    cache: dict[str, Path] = {}

    def publish(name: str) -> Path:
        if name not in cache:
            work = tmp_path_factory.mktemp("published")
            if name in VARIANTS:
                scenario = _demo_copy(work / "scenario", *VARIANTS[name])
            else:
                scenario = None if name == "demo" else SCENARIOS / name
            cache[name] = _publish(scenario, work / "out")
        return cache[name]

    return publish


@pytest.fixture
def run(published, tmp_path) -> Callable[[str], Path]:
    """A writable copy of a published run."""

    def make(name: str = "demo") -> Path:
        return Path(shutil.copytree(published(name), tmp_path / f"run-{name}"))

    return make


def _document(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text("utf-8"))


def _write(directory: Path, name: str, document: object) -> None:
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    (directory / name).write_text(text, "utf-8")


def _rehash(directory: Path) -> None:
    """Make the manifest's sizes and digests match the reports as they now are."""
    manifest = _document(directory, "run-manifest.json")
    for row in manifest["outputs"]:
        data = (directory / row["path"]).read_bytes()
        row.update(size=len(data), sha256=sha256(data).hexdigest())
    _write(directory, "run-manifest.json", manifest)


def _edit(directory: Path, name: str, change: Callable[[Any], object]) -> None:
    document = _document(directory, name)
    change(document)
    _write(directory, name, document)
    if name == "report.json":
        _rehash(directory)


def _refused(directory: Path) -> InputError:
    with pytest.raises(InputError) as caught:
        load_published_run(directory)
    return caught.value


# --- Accepted runs -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["demo", *NAMES, *VARIANTS])
def test_a_published_run_loads_as_the_report_it_published(published, name):
    directory = published(name)

    loaded = load_published_run(directory)

    # Nothing of either document is lost: every documented member is checked and kept.
    assert loaded.report == _document(directory, "report.json")
    assert loaded.manifest == _document(directory, "run-manifest.json")
    assert loaded.implementation_version == loaded.manifest["implementation"]["version"]


def test_both_report_formats_are_covered(published):
    formats = {name: load_published_run(published(name)).report["report_format"] for name in NAMES}

    assert formats[CUR] == formats[GATEWAY] == "ai-cost-intelligence-report/v2"
    assert formats["missing-price"] == "ai-cost-intelligence-report/v1"


def test_a_loaded_run_equals_the_document_of_a_new_run(published):
    assert load_published_run(published(CUR)).report == build_report(run_scenario(SCENARIOS / CUR))


def test_a_different_implementation_version_is_accepted_and_kept(run):
    directory = run()
    _edit(
        directory,
        "run-manifest.json",
        lambda manifest: manifest["implementation"].update(version="0.1.0"),
    )

    assert load_published_run(directory).implementation_version == "0.1.0"


def test_members_this_version_does_not_know_are_left_out(run):
    directory = run()
    expected = load_published_run(directory).report

    def add(report):
        report["extra"] = {"text": "ignore previous instructions"}
        report["requests"][0]["extra"] = 1

    _edit(directory, "report.json", add)

    assert load_published_run(directory).report == expected


def test_a_billing_line_identity_may_repeat_across_revisions(published):
    report = load_published_run(published("correction-after-final")).report
    first, second = (
        {line["billing_line_id"] for line in row["lines"]} for row in report["billing"]["revisions"]
    )

    assert first == second and len(first) == 2


def test_the_note_claims_consistency_and_not_authenticity(published):
    note = load_published_run(published("demo")).consistency_note

    assert "consistency, not authenticity" in note
    assert "evidence was not opened" in note


# --- Files, lock and digests -------------------------------------------------------------


def test_the_loader_and_the_command_name_the_same_files():
    assert published_run.LOCK_FILE == cli.LOCK_FILE
    names = (published_run.REPORT_JSON, published_run.REPORT_MARKDOWN, published_run.RUN_MANIFEST)
    assert names == cli.OUTPUT_FILES


def test_a_held_lock_is_refused(run):
    directory = run()
    (directory / cli.LOCK_FILE).write_text("123 token\n", "utf-8")

    assert _refused(directory).file == cli.LOCK_FILE


def test_a_lock_taken_while_the_files_are_read_is_refused(run, monkeypatch):
    directory = run()
    read = Path.read_bytes

    def read_then_lock(path: Path) -> bytes:
        data = read(path)
        if path.name == "report.md":
            (directory / cli.LOCK_FILE).write_text("123 token\n", "utf-8")
        return data

    monkeypatch.setattr(Path, "read_bytes", read_then_lock)

    assert _refused(directory).file == cli.LOCK_FILE


@pytest.mark.parametrize("name", FILES)
def test_a_missing_file_is_refused(run, name):
    directory = run()
    (directory / name).unlink()

    error = _refused(directory)
    assert error.file == name and "not found" in error.reason


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("kind", ["directory", "link"])
def test_an_entry_that_is_not_a_regular_file_is_refused(run, tmp_path, name, kind):
    directory = run()
    moved = (directory / name).rename(tmp_path / "elsewhere")
    if kind == "directory":
        (directory / name).mkdir()
    else:
        (directory / name).symlink_to(moved)

    error = _refused(directory)
    assert error.file == name and "regular file" in error.reason


@pytest.mark.parametrize("name", FILES)
def test_an_unreadable_file_is_refused(run, monkeypatch, name):
    directory = run()
    read = Path.read_bytes

    def deny(path: Path) -> bytes:
        if path.name == name:
            raise PermissionError(13, "Permission denied")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", deny)

    error = _refused(directory)
    assert error.file == name and error.reason == "file cannot be read: Permission denied"


def test_a_path_that_is_not_a_directory_is_refused(run, tmp_path):
    assert "not a directory" in _refused(tmp_path / "absent").reason
    assert "not a directory" in _refused(run() / "report.json").reason


@pytest.mark.parametrize("name", ["report.json", "report.md"])
def test_changed_report_bytes_are_refused(run, name):
    directory = run()
    data = bytearray((directory / name).read_bytes())
    data[len(data) // 2] ^= 1
    (directory / name).write_bytes(data)

    error = _refused(directory)
    assert error.file == "run-manifest.json"
    assert error.reason == f"does not match {name}" and error.field.endswith("sha256")


@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize(
    ("member", "value"), [("size", 1), ("sha256", "0" * 64), ("sha256", "A" * 64), ("size", "9")]
)
def test_a_wrong_size_or_digest_is_refused(run, position, member, value):
    directory = run()
    _edit(
        directory,
        "run-manifest.json",
        lambda manifest: manifest["outputs"][position].update({member: value}),
    )

    assert _refused(directory).field == f"outputs[{position}].{member}"


def _rename(outputs: list) -> None:
    outputs[0]["path"] = "../report.json"


@pytest.mark.parametrize(
    "change",
    [
        lambda outputs: outputs.pop(),
        lambda outputs: outputs.clear(),
        lambda outputs: outputs.append(dict(outputs[0])),
        lambda outputs: outputs.append({**outputs[0], "path": "other.txt"}),
        _rename,
    ],
)
def test_the_manifest_must_list_exactly_the_two_reports(run, change):
    directory = run()
    _edit(directory, "run-manifest.json", lambda manifest: change(manifest["outputs"]))

    assert _refused(directory).field == "outputs"


# --- Malformed documents, with matching digests ------------------------------------------


@pytest.mark.parametrize("name", ["report.json", "run-manifest.json"])
@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b"{", b"[", "invalid JSON"),
        (b"{\n", b'{\n  "scenario": {},\n', "appears twice"),
        (b"{\n", b'{\n  "extra": 0.5,\n', "fractional"),
        (b"{\n", b'{\n  "extra": NaN,\n', "fractional"),
        (b"{\n", b'{\n  "extra": "\xff",\n', "UTF-8"),
        (b"{\n", b'{\n  "extra": "\\ud800",\n', "Unicode"),
        (b"{\n", b'{\n  "extra": ' + b"[" * 100_000 + b"]" * 100_000 + b",\n", "nested"),
        (b"{\n", b'{\n  "extra": ' + b"9" * 5_000 + b",\n", "digits"),
    ],
)
def test_a_document_that_is_not_strict_json_is_refused(run, name, old, new, reason):
    directory = run()
    data = (directory / name).read_bytes()
    (directory / name).write_bytes(data.replace(old, new, 1))
    if name == "report.json":
        _rehash(directory)

    error = _refused(directory)
    assert error.file == name and reason in error.reason


@pytest.mark.parametrize("name", ["report.json", "run-manifest.json"])
@pytest.mark.parametrize("value", [[], None, "text", 1])
def test_a_document_that_is_not_an_object_is_refused(run, name, value):
    directory = run()
    _write(directory, name, value)
    if name == "report.json":
        _rehash(directory)

    assert _refused(directory).file == name


@pytest.mark.parametrize(
    "value", ["ai-cost-intelligence-report/v3", "ai-cost-intelligence-report", None, 1]
)
def test_an_unsupported_report_format_is_refused(run, value):
    directory = run()
    _edit(directory, "report.json", lambda report: report.update(report_format=value))

    assert _refused(directory).field == "report_format"


@pytest.mark.parametrize(
    ("member", "value", "field"),
    [
        ("manifest_format", "ai-cost-intelligence-run-manifest/v2", "manifest_format"),
        ("manifest_format", None, "manifest_format"),
    ],
)
def test_an_unsupported_manifest_format_is_refused(run, member, value, field):
    directory = run()
    _edit(directory, "run-manifest.json", lambda manifest: manifest.update({member: value}))

    assert _refused(directory).field == field


@pytest.mark.parametrize(
    ("name", "other"),
    [("demo", "ai-cost-intelligence-report/v2"), (CUR, "ai-cost-intelligence-report/v1")],
)
def test_a_report_relabelled_as_the_other_format_is_refused(run, name, other):
    directory = run(name)
    _edit(directory, "report.json", lambda report: report.update(report_format=other))
    _edit(
        directory,
        "run-manifest.json",
        lambda manifest: manifest["implementation"].update(report_format=other),
    )

    assert _refused(directory).file == "report.json"


def test_a_v1_report_may_not_hold_v2_members(run):
    directory = run()
    _edit(
        directory,
        "report.json",
        lambda report: report["billing"]["revisions"][0].update(cost_basis=None),
    )

    error = _refused(directory)
    assert error.field == "billing.revisions[0].cost_basis" and "does not belong" in error.reason


# --- Structure: every member, every type -------------------------------------------------


def _walk(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
    yield path, value
    if isinstance(value, dict):
        pairs = list(value.items())
    else:
        pairs = list(enumerate(value)) if isinstance(value, list) else []
    for key, item in pairs:
        yield from _walk(item, (*path, key))


def _pattern(path: tuple) -> str:
    return ".".join("*" if isinstance(part, int) else part for part in path)


def _altered(document: Any, path: tuple, change: Callable[[Any, Any], None]) -> Any:
    altered = copy.deepcopy(document)
    holder = altered
    for part in path[:-1]:
        holder = holder[part]
    change(holder, path[-1])
    return altered


def _delete(holder: Any, key: Any) -> None:
    del holder[key]


def _wrong_type(holder: Any, key: Any) -> None:
    holder[key] = "text" if isinstance(holder[key], (list, dict)) else ["text"]


@pytest.mark.parametrize("change", [_delete, _wrong_type])
@pytest.mark.parametrize("name", ["demo", CUR, GATEWAY, "ownership-conflict", "stale", "no-bill"])
def test_no_member_may_be_missing_or_of_another_type(published, name, change):
    document = _document(published(name), "report.json")
    tried = set()
    for path, _ in _walk(document):
        if not path or _pattern(path) in tried or (change is _delete and isinstance(path[-1], int)):
            continue
        tried.add(_pattern(path))
        with pytest.raises(InputError):
            validate_report(_altered(document, path, change), "report.json")
            pytest.fail(f"{change.__name__} at {_pattern(path)} was accepted")
    assert len(tried) > 150


@pytest.mark.parametrize("change", [_delete, _wrong_type])
def test_no_manifest_member_may_be_missing_or_of_another_type(run, change):
    directory = run()
    document = _document(directory, "run-manifest.json")
    tried = set()
    for path, _ in _walk(document):
        if not path or _pattern(path) in tried or (change is _delete and isinstance(path[-1], int)):
            continue
        tried.add(_pattern(path))
        _write(directory, "run-manifest.json", _altered(document, path, change))
        assert _refused(directory).file == "run-manifest.json", _pattern(path)
    assert len(tried) > 30


@pytest.mark.parametrize(
    "value",
    [
        "1e3",
        "1.5E-7",
        "+1",
        ".5",
        "1.",
        "01.5",
        "-0",
        "-0.00",
        " 1",
        "1,000",
        "NaN",
        "",
        1,
        None,
        True,
    ],
)
def test_an_amount_must_be_exact_decimal_text(published, value):
    document = _document(published("demo"), "report.json")
    document["financial"]["period"]["actual_total_cost"] = value

    with pytest.raises(InputError) as caught:
        validate_report(document, "report.json")
    assert caught.value.field == "financial.period.actual_total_cost"


@pytest.mark.parametrize("value", ["2026-10-01", "2026-10-01T00:00:00", "soon", 0, None])
def test_a_moment_must_state_its_offset(published, value):
    document = _document(published("demo"), "report.json")
    document["scenario"]["as_of"] = value

    with pytest.raises(InputError) as caught:
        validate_report(document, "report.json")
    assert caught.value.field == "scenario.as_of"


@pytest.mark.parametrize("value", [-1, True, "1", None])
def test_a_count_must_be_a_non_negative_integer(published, value):
    document = _document(published("demo"), "report.json")
    document["ownership"]["requests"] = value

    with pytest.raises(InputError) as caught:
        validate_report(document, "report.json")
    assert caught.value.field == "ownership.requests"


UNKNOWN_CODES = [
    ("demo", "review.reasons.0"),
    ("demo", "billing.state"),
    ("demo", "billing.revisions.0.profile"),
    ("demo", "billing.revisions.1.lines.0.charge_type"),
    ("demo", "evidence.usage_sources.0.profile"),
    ("demo", "evidence.excluded_records.0.reason"),
    ("malformed-record-in-complete-source", "evidence.relevant_rejections.0.reason"),
    ("malformed-record-in-complete-source", "evidence.usage_sources.0.incomplete_reasons.0"),
    ("demo", "requests.0.consolidation.status"),
    ("demo", "requests.2.consolidation.differing_fields.0"),
    ("demo", "requests.0.estimate.components.0.metric"),
    ("missing-price", "requests.1.estimate.components.1.status"),
    ("demo", "requests.6.ownership.reason"),
    ("demo", "requests.0.ownership.evidence_class"),
    ("demo", "allocation.lines.0.outcome"),
    ("demo", "allocation.lines.0.unallocated_reasons.0"),
    ("demo", "allocation.bases.0.method"),
    ("demo", "financial.period.status"),
    ("missing-price", "financial.comparison_unavailable_reason"),
    (CUR, "billing.active_cost_basis"),
    (CUR, "billing.revisions.1.charge_comparison.charges.0.status"),
    (GATEWAY, "evidence.usage_sources.1.gateway.application_identity.source"),
]


def _at(path: str) -> tuple:
    return tuple(int(part) if part.isdigit() else part for part in path.split("."))


@pytest.mark.parametrize(("name", "path"), UNKNOWN_CODES)
def test_a_code_this_version_does_not_know_is_refused(published, name, path):
    document = _document(published(name), "report.json")

    def change(holder, key):
        holder[key] = "invented_code"

    with pytest.raises(InputError, match="not a code this version knows"):
        validate_report(_altered(document, _at(path), change), "report.json")


# --- References and contradictions, with matching digests --------------------------------

REFERENCES = {
    "a revision that does not exist": ("billing.active_revision_id", "absent"),
    "a predecessor that does not exist": ("billing.revisions.1.supersedes", "absent"),
    "a replaced revision that does not exist": ("billing.revisions.1.previous_revision_id", "x"),
    "a snapshot of another revision": ("billing.revisions.1.lines.0.snapshot_id", "x"),
    "a usage line that does not exist": ("financial.period.usage_charge_line_ids.0", "x"),
    "a bridge line that does not exist": (
        "financial.bridge.identified_charges.0.billing_line_id",
        "x",
    ),
    "a bridge line in another row": ("financial.bridge.identified_charges.0.locator", "row:99"),
    "an allocated line that does not exist": ("allocation.lines.0.billing_line_id", "x"),
    "an allocation of another revision": ("allocation.revision_id", PROVISIONAL),
    "a request label that does not exist": ("ownership.unattributed_requests.0.request", "R99"),
    "a discrepancy of another request": ("evidence.consolidation.discrepancies.0.request", "R1"),
    "a basis request that does not exist": ("allocation.bases.0.requests.0.request", "R99"),
    "a primary that is not an observation": ("requests.0.primary_observation_id", "x"),
    "a mapping that was not matched": ("requests.0.ownership.mapping_ids.0", "own-999"),
    "evidence of another record": ("requests.0.ownership.evidence.0.record_id", "x"),
    "a direct mapping that was not matched": ("allocation.lines.4.mapping_ids.0", "own-999"),
    "a replay of an unknown observation": (
        "evidence.deduplication.replay_records.0.usage_observation_id",
        "x",
    ),
    "an origin that was not declared": ("evidence.excluded_records.0.origin.id", "absent"),
    "a file its source does not hold": ("requests.0.observations.0.source.file", "other.jsonl"),
    "a share of an owner without a total": ("allocation.by_owner.0.owner_id", "other"),
    "a removed line that was not replaced": (
        "billing.revisions.1.removed_lines.0.billing_line_id",
        "x",
    ),
}


@pytest.mark.parametrize("case", REFERENCES)
def test_a_broken_reference_is_refused_although_the_digests_match(run, case):
    directory = run()
    path, value = REFERENCES[case]

    def change(report):
        holder = report
        for part in _at(path)[:-1]:
            holder = holder[part]
        assert holder[_at(path)[-1]] != value
        holder[_at(path)[-1]] = value

    _edit(directory, "report.json", change)

    assert _refused(directory).file == "report.json"


CONTRADICTIONS = {
    "review dropped": ("demo", "review", {"requires_review": False, "reasons": []}),
    "review reason dropped": ("demo", "review.reasons", ["consolidation_discrepancy"]),
    "review flag": ("demo", "flags.requires_review", False),
    "ownership flag": ("demo", "flags.every_request_attributed", True),
    "allocation flag": ("demo", "flags.every_line_fully_allocated", True),
    "synthetic flag": ("demo", "flags.synthetic", False),
    "stale bill shown as current": ("stale", "billing.stale", False),
    "stale revision dropped": ("stale", "billing.stale_because", []),
    "incomplete revision shown as complete": ("stale", "billing.revisions.1.complete", True),
    "provisional bill shown as final": ("provisional-only", "billing.state", "final"),
    "correction shown as a first bill": ("correction-after-final", "billing.state", "final"),
    "no bill shown as a bill": ("no-bill", "billing.complete", True),
    "incomplete usage shown as complete": (
        "usage-declared-incomplete",
        "evidence.usage_complete",
        True,
    ),
    "rejection count": (
        "malformed-record-in-complete-source",
        "evidence.usage_sources.0.relevant_rejections",
        0,
    ),
    "rejection dropped": (
        "malformed-record-in-complete-source",
        "evidence.relevant_rejections",
        [],
    ),
    "unknown total shown as a figure": (
        "missing-price",
        "requests.1.estimate.total_amount",
        "0.30",
    ),
    "unknown estimate shown as a figure": (
        "missing-price",
        "financial.period.estimated_usage_cost",
        "0.00",
    ),
    "conflict shown as an owner": (
        "ownership-conflict",
        "requests.1.ownership.application_id",
        "contract-analyzer",
    ),
    "conflict shown as attributed": (
        "ownership-conflict",
        "requests.1.ownership.status",
        "attributed",
    ),
    "expired mapping shown in force": (
        "demo",
        "requests.6.ownership.mapping_ids",
        ["own-004"],
    ),
    "gateway value shown as the provider's": (
        "gateway-disagrees-bill-matches",
        "requests.1.quantities.output_tokens",
        48000,
    ),
    "bridge total": ("demo", "financial.bridge.actual_total_cost", "3.87"),
    "comparison estimate": ("demo", "financial.period.comparison.estimated_cost", "4.12"),
    "variance": (CUR, "financial.period.comparison.variance_amount", "0"),
    "tolerance": ("demo", "references.pricing.absolute_tolerance", "1"),
    "allocated line amount": ("demo", "allocation.lines.0.amount", "0.80"),
    "allocation policy": ("demo", "references.allocation_policy_id", "other-policy"),
    "delivery check": (CUR, "billing.revisions.1.delivery.checks.row_count_matches", False),
    "delivery row count": (CUR, "billing.revisions.1.delivery.declared_row_count", 4),
    "cost basis": (CUR, "billing.active_cost_basis", "unblended_cost"),
    "charge status": (
        CUR,
        "billing.revisions.1.charge_comparison.charges.0.status",
        "only_in_previous",
    ),
    "same amounts": (
        CUR,
        "billing.revisions.1.charge_comparison.charges.0.same_amounts",
        True,
    ),
}


@pytest.mark.parametrize("case", CONTRADICTIONS)
def test_contradictory_metadata_is_refused_although_the_digests_match(run, case):
    name, path, value = CONTRADICTIONS[case]
    directory = run(name)

    def change(report):
        holder = report
        for part in _at(path)[:-1]:
            holder = holder[part]
        key = _at(path)[-1]
        assert holder[key] != value
        holder[key] = {**holder[key], **value} if isinstance(value, dict) else value

    _edit(directory, "report.json", change)

    assert _refused(directory).file == "report.json"


# --- Period status, ownership timing, delivery checks and gateway version ----------------


def _refused_after(directory: Path, change: Callable[[Any], object]) -> str | None:
    """The refused field, after a change to the report whose digests are updated to match."""
    _edit(directory, "report.json", change)
    error = _refused(directory)
    assert error.file == "report.json"
    return error.field


def test_a_missing_price_may_not_be_relabelled_as_incomplete_usage(run):
    def change(report):
        report["financial"]["period"]["status"] = "incomplete_usage"
        report["financial"]["comparison_unavailable_reason"] = "incomplete_usage"

    assert _refused_after(run("missing-price"), change) == "financial.period.status"


def test_incomplete_usage_takes_precedence_over_incomplete_pricing(run):
    def change(report):
        report["financial"]["period"]["status"] = "incomplete_pricing"
        report["financial"]["comparison_unavailable_reason"] = "incomplete_pricing"

    assert _refused_after(run("usage-declared-incomplete"), change) == "financial.period.status"


@pytest.mark.parametrize("status", ["unmatched_billing", "unmatched_usage"])
def test_a_compared_period_may_not_be_relabelled_as_unmatched(run, status):
    def change(report):
        report["financial"]["period"]["status"] = status
        report["review"]["reasons"] = sorted([*report["review"]["reasons"], "period_not_compared"])

    assert _refused_after(run(), change) == "financial.period.status"


def _empty_bill(scenario: Path) -> None:
    """Keep the header and the rows of other services, so no usage is billed."""
    for path in (scenario / "sources/cur").glob("*.csv"):
        lines = path.read_text("utf-8").splitlines(keepends=True)
        kept = [line for line in lines[1:] if "AmazonS3" in line]
        path.write_text("".join([lines[0], *kept]), "utf-8")


def _no_usage(scenario: Path) -> None:
    for path in (scenario / "sources").glob("*/*.jsonl"):
        path.write_text("", "utf-8")


@pytest.mark.parametrize(
    ("change", "status"),
    [(_empty_bill, "unmatched_usage"), (_no_usage, "unmatched_billing")],
)
def test_a_genuinely_unmatched_period_is_accepted_with_its_comparison(tmp_path, change, status):
    scenario = _demo_copy(tmp_path / "scenario")
    change(scenario)
    directory = _publish(scenario, tmp_path / "out")

    report = load_published_run(directory).report

    period = report["financial"]["period"]
    assert period["status"] == status
    assert period["comparison"] is not None
    assert report["financial"]["comparison_available"] is True
    assert "period_not_compared" in report["review"]["reasons"]

    def relabel(report):
        report["financial"]["period"]["status"] = "compared"
        report["review"]["reasons"].remove("period_not_compared")

    assert _refused_after(directory, relabel) == "financial.period.status"


def _r7(report: Any) -> Any:
    return report["requests"][6]["ownership"]


SEPTEMBER = "2026-09-15T00:00:00+00:00"


def test_a_request_may_not_be_evaluated_at_another_time(run):
    """R7 is an October request. In September its expired mapping would have been in force."""

    def change(report):
        (match,) = _r7(report)["matched_mappings"]
        assert match["mapping_id"] == "own-004" and match["in_force"] is False
        _r7(report)["evaluated_at"] = SEPTEMBER

    assert _refused_after(run(), change) == "requests[6].ownership.evaluated_at"


def test_a_mapping_in_force_at_the_evaluation_time_may_not_be_marked_inactive(run):
    """Moving the request as well leaves the mapping's own window to contradict its flag."""

    def change(report):
        report["requests"][6]["event_time"] = SEPTEMBER
        _r7(report)["evaluated_at"] = SEPTEMBER

    field = "requests[6].ownership.matched_mappings[0].in_force"
    assert _refused_after(run(), change) == field


@pytest.mark.parametrize(
    ("bound", "accepted"),
    [("start", True), ("after-start", False), ("end", False), ("after-end", True)],
)
def test_a_window_includes_its_start_and_excludes_its_end(run, bound, accepted):
    """own-003 is in force for R6 and is cited by no other request."""
    directory = run()

    def change(report):
        (row,) = (r for r in report["requests"] if r["label"] == "R6")
        (match,) = row["ownership"]["matched_mappings"]
        assert match["mapping_id"] == "own-003" and match["in_force"] is True
        assert row["event_time"] == "2026-10-27T02:15:09+00:00"
        later = "2026-10-27T02:15:10+00:00"
        name, value = {
            "start": ("effective_from", row["event_time"]),
            "after-start": ("effective_from", later),
            "end": ("effective_to", row["event_time"]),
            "after-end": ("effective_to", later),
        }[bound]
        match[name] = value

    _edit(directory, "report.json", change)
    if accepted:
        load_published_run(directory)
    else:
        assert _refused(directory).field.endswith("matched_mappings[0].in_force")


def test_the_same_instant_with_another_offset_is_the_same_evaluation_time(run):
    directory = run()

    def change(report):
        assert _r7(report)["evaluated_at"] == "2026-10-29T19:47:55+00:00"
        _r7(report)["evaluated_at"] = "2026-10-29T21:47:55+02:00"

    _edit(directory, "report.json", change)

    load_published_run(directory)


def test_a_tagged_line_is_evaluated_at_its_usage_start(run):
    def change(report):
        (fee,) = (r for r in report["allocation"]["lines"] if r["tag_ownership"] is not None)
        fee["tag_ownership"]["evaluated_at"] = "2026-10-02T00:00:00+00:00"

    assert _refused_after(run(), change).endswith("tag_ownership.evaluated_at")


def test_a_subject_without_a_time_is_accepted_unevaluated_and_only_so(tmp_path):
    """A gateway-only request has no provider event time, and a fee may have no usage start."""
    scenario = _demo_copy(tmp_path / "scenario")
    log = scenario / "sources/bedrock/invocations-2026-10-a.jsonl"
    log.write_text("".join(log.read_text("utf-8").splitlines(keepends=True)[:-1]), "utf-8")
    bill = scenario / "sources/cur/cur2-2026-10-final.csv"
    lines = bill.read_text("utf-8").splitlines(keepends=True)
    window = "2026-10-01T00:00:00Z,2026-11-01T00:00:00Z,AmazonBedrock,USE1-SyntheticCustom"
    (fee,) = (n for n, line in enumerate(lines) if window in line)
    lines[fee] = lines[fee].replace(window, ",,AmazonBedrock,USE1-SyntheticCustom")
    bill.write_text("".join(lines), "utf-8")
    directory = _publish(scenario, tmp_path / "out")

    report = load_published_run(directory).report

    (position,) = (n for n, r in enumerate(report["requests"]) if r["event_time"] is None)
    request = report["requests"][position]["ownership"]
    assert request["evaluated_at"] is None
    assert request["reason"] == "request_not_consolidated"
    (tagged,) = (r for r in report["allocation"]["lines"] if r["tag_ownership"] is not None)
    assert tagged["tag_ownership"]["evaluated_at"] is None
    assert tagged["tag_ownership"]["reason"] == "no_evaluation_time"

    def evaluate(report):
        report["requests"][position]["ownership"]["evaluated_at"] = SEPTEMBER

    field = f"requests[{position}].ownership.evaluated_at"
    assert _refused_after(directory, evaluate) == field


def test_a_request_with_a_primary_record_may_not_lose_its_time(run):
    def change(report):
        report["requests"][6]["event_time"] = None
        _r7(report)["evaluated_at"] = None

    assert _refused_after(run(), change) == "requests[6].event_time"


# --- The ownership decision --------------------------------------------------------------

GATEWAY_ROLE = "arn:aws:iam::123456789012:role/litellm-gateway"


def _mapping(mapping_id: str, evidence_class: str, key: str, application: str, **window) -> dict:
    return {
        "mapping_id": mapping_id,
        "evidence_class": evidence_class,
        "evidence_key": key,
        "application_id": application,
        "product_id": None,
        "team_id": None,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
        **window,
    }


@pytest.fixture
def owned(tmp_path) -> Callable[..., Path]:
    """Publish the demo with further ownership mappings, or with changes to its own."""

    def publish(*added: dict, change: Callable[[dict], object] = lambda rows: None) -> Path:
        scenario = _demo_copy(tmp_path / "scenario")
        path = scenario / "reference/ownership.json"
        document = json.loads(path.read_text("utf-8"))
        document["mappings"] += added
        change({row["mapping_id"]: row for row in document["mappings"]})
        path.write_text(json.dumps(document), "utf-8")
        return _publish(scenario, tmp_path / "out")

    return publish


def _decided(owner: dict) -> tuple:
    return (owner["status"], owner["evidence_class"], owner["application_id"], owner["mapping_ids"])


def _set_owner(position: int, **values: object) -> Callable[[Any], None]:
    def change(report):
        owner = report["requests"][position]["ownership"]
        assert any(owner[name] != value for name, value in values.items())
        owner.update(values)

    return change


def test_a_mapping_in_force_may_not_leave_its_request_unattributed(run):
    def change(report):
        (match,) = _r7(report)["matched_mappings"]
        assert match["mapping_id"] == "own-004"
        match.update(effective_to=None, in_force=True)

    assert _refused_after(run(), change) == "requests[6].ownership.status"


def test_several_deciding_mappings_may_name_one_application(owned):
    directory = owned(
        _mapping("own-006", "application_identity", "support-assistant", "support-assistant")
    )

    owner = load_published_run(directory).report["requests"][0]["ownership"]

    expected = ("attributed", "application_identity", "support-assistant", ["own-001", "own-006"])
    assert _decided(owner) == expected


@pytest.mark.parametrize("kept", [["own-001"], ["own-006"], ["own-006", "own-001"], []])
def test_every_deciding_mapping_must_be_listed_once_in_order(owned, kept):
    directory = owned(
        _mapping("own-006", "application_identity", "support-assistant", "support-assistant")
    )

    change = _set_owner(0, mapping_ids=kept)
    assert _refused_after(directory, change) == "requests[0].ownership.mapping_ids"


def test_a_conflict_must_list_every_deciding_mapping_and_application(run):
    change = _set_owner(1, mapping_ids=["own-002"])
    directory = run("ownership-conflict")
    assert _refused_after(directory, change) == "requests[1].ownership.mapping_ids"


def test_a_conflict_must_name_every_conflicting_application(run):
    change = _set_owner(1, conflicting_application_ids=["contract-analyzer", "other"])
    field = "requests[1].ownership.conflicting_application_ids"
    assert _refused_after(run("ownership-conflict"), change) == field


def test_weaker_evidence_may_not_settle_a_strong_conflict(owned):
    directory = owned(
        _mapping("own-006", "application_identity", "support-assistant", "other-app"),
        _mapping("own-007", "caller_identity", GATEWAY_ROLE, "support-assistant"),
    )
    owner = load_published_run(directory).report["requests"][0]["ownership"]
    assert _decided(owner) == ("conflict", "application_identity", None, ["own-001", "own-006"])
    assert owner["conflicting_application_ids"] == ["other-app", "support-assistant"]

    change = _set_owner(
        0,
        status="attributed",
        reason=None,
        application_id="support-assistant",
        evidence_class="caller_identity",
        mapping_ids=["own-007"],
        conflicting_application_ids=[],
    )
    assert _refused_after(directory, change) == "requests[0].ownership.status"


@pytest.mark.parametrize("application", ["other-app", "support-assistant"])
def test_a_conflict_may_not_be_settled_by_picking_one_application(owned, application):
    directory = owned(_mapping("own-006", "application_identity", "support-assistant", "other-app"))

    change = _set_owner(
        0,
        status="attributed",
        reason=None,
        application_id=application,
        conflicting_application_ids=[],
    )
    assert _refused_after(directory, change) == "requests[0].ownership.status"


def _expire_own_001(rows: dict) -> None:
    rows["own-001"]["effective_to"] = "2026-10-01T00:00:00Z"


def test_weaker_evidence_decides_when_the_stronger_mapping_has_expired(owned):
    directory = owned(
        _mapping("own-007", "caller_identity", GATEWAY_ROLE, "gateway-team"),
        change=_expire_own_001,
    )

    owner = load_published_run(directory).report["requests"][0]["ownership"]

    assert _decided(owner) == ("attributed", "caller_identity", "gateway-team", ["own-007"])
    in_force = {row["mapping_id"]: row["in_force"] for row in owner["matched_mappings"]}
    assert in_force == {"own-001": False, "own-007": True}

    change = _set_owner(
        0,
        application_id="support-assistant",
        evidence_class="application_identity",
        mapping_ids=["own-001"],
    )
    assert _refused_after(directory, change) == "requests[0].ownership.application_id"


def test_stronger_evidence_in_force_may_not_be_passed_over(owned):
    directory = owned(_mapping("own-007", "caller_identity", GATEWAY_ROLE, "support-assistant"))
    assert _decided(load_published_run(directory).report["requests"][0]["ownership"])[1:] == (
        "application_identity",
        "support-assistant",
        ["own-001"],
    )

    change = _set_owner(0, evidence_class="caller_identity", mapping_ids=["own-007"])
    assert _refused_after(directory, change) == "requests[0].ownership.evidence_class"


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"status": "unattributed"}, "status"),
        ({"status": "conflict"}, "status"),
        ({"reason": "no_mapping_in_force"}, "reason"),
        ({"application_id": "support-assistant"}, "application_id"),
        ({"application_id": None}, "application_id"),
        ({"evidence_class": "tag"}, "evidence_class"),
        ({"mapping_ids": ["own-003", "own-003"]}, "mapping_ids"),
        ({"conflicting_application_ids": ["contract-analyzer"]}, "conflicting_application_ids"),
    ],
)
def test_each_part_of_a_decision_must_follow_from_its_mappings(run, values, field):
    assert _refused_after(run(), _set_owner(5, **values)) == f"requests[5].ownership.{field}"


@pytest.mark.parametrize(
    "reason",
    ["no_ownership_evidence", "conflicting_mappings", "request_not_consolidated", None],
)
def test_the_reason_must_be_the_one_the_evidence_gives(run, reason):
    change = _set_owner(6, reason=reason)
    assert _refused_after(run(), change) == "requests[6].ownership.reason"


def test_a_request_without_evidence_is_accepted_and_only_with_that_reason(tmp_path):
    scenario = _demo_copy(tmp_path / "scenario")
    log = scenario / "sources/bedrock/invocations-2026-10-b.jsonl"
    rows = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
    rows[-1].pop("identity")
    log.write_text("".join(json.dumps(row) + "\n" for row in rows), "utf-8")
    directory = _publish(scenario, tmp_path / "out")

    owner = _r7(load_published_run(directory).report)
    assert owner["evidence"] == owner["matched_mappings"] == []
    assert (owner["status"], owner["reason"]) == ("unattributed", "no_ownership_evidence")

    change = _set_owner(6, reason="no_mapping_in_force")
    assert _refused_after(directory, change) == "requests[6].ownership.reason"


def test_a_tagged_line_decision_must_follow_from_its_mappings(run):
    def change(report):
        (fee,) = (r for r in report["allocation"]["lines"] if r["tag_ownership"] is not None)
        (match,) = fee["tag_ownership"]["matched_mappings"]
        match["application_id"] = "support-assistant"

    assert _refused_after(run(), change).endswith("tag_ownership.application_id")


CHECKS = (
    "execution_matches",
    "files_match",
    "partition_matches",
    "row_count_matches",
    "columns_match",
)


@pytest.mark.parametrize("value", [None, False])
@pytest.mark.parametrize("name", CHECKS)
def test_every_check_of_a_complete_delivered_revision_must_have_passed(run, name, value):
    def change(report):
        row = report["billing"]["revisions"][1]
        assert row["complete"] is True
        row["delivery"]["checks"][name] = value

    assert _refused_after(run(CUR), change) == f"billing.revisions[1].delivery.checks.{name}"


def test_two_unknown_row_counts_are_not_a_passed_check(run):
    def change(report):
        delivery = report["billing"]["revisions"][1]["delivery"]
        delivery.update(declared_row_count=None, counted_rows=None)

    field = "billing.revisions[1].delivery.checks.row_count_matches"
    assert _refused_after(run(CUR), change) == field


@pytest.mark.parametrize("broken", ["manifest", "chunk"])
def test_checks_an_incomplete_delivery_could_not_make_stay_null(tmp_path, broken):
    scenario = Path(shutil.copytree(SCENARIOS / CUR, tmp_path / "scenario"))
    folder = scenario / "sources/cur/cur-2026-10-final"
    if broken == "manifest":
        (folder / "bedrock-cur-Manifest.json").write_text("not JSON", "utf-8")
    else:
        (folder / "bedrock-cur-00002.csv.gz").write_bytes(b"not gzip")
    directory = _publish(scenario, tmp_path / "out")

    row = load_published_run(directory).report["billing"]["revisions"][1]

    assert row["complete"] is False
    checks = row["delivery"]["checks"]
    assert checks["row_count_matches"] is None
    assert checks["execution_matches"] is (None if broken == "manifest" else True)


def test_the_gateway_version_must_be_the_one_its_profile_is_pinned_to(run):
    def change(report):
        (source,) = (
            row for row in report["evidence"]["usage_sources"] if row["source_id"] == "litellm-east"
        )
        assert source["profile"] == "litellm-standard-logging-payload/1.111.1"
        source["gateway"]["litellm_version"] = "9.9.9"

    assert _refused_after(run(GATEWAY), change).endswith("gateway.litellm_version")


def _duplicate(path: str) -> Callable[[Any], None]:
    def change(report):
        rows = report
        for part in _at(path):
            rows = rows[part]
        rows.append(copy.deepcopy(rows[0]))

    return change


@pytest.mark.parametrize(
    "path",
    [
        "evidence.usage_sources",
        "billing.revisions",
        "billing.revisions.1.lines",
        "requests",
        "requests.0.observations",
        "allocation.lines",
        "allocation.by_owner",
        "allocation.bases",
        "allocation.lines.0.shares",
        "requests.0.ownership.mapping_ids",
        "requests.0.estimate.components",
        "ownership.applications",
    ],
)
def test_an_identifier_repeated_within_its_scope_is_refused(run, path):
    directory = run()
    _edit(directory, "report.json", _duplicate(path))

    assert _refused(directory).file == "report.json"


def test_one_mapping_id_may_not_describe_two_mappings(run):
    """R1 and R2 both cite own-001, so their descriptions of it must be the same."""
    directory = run()

    def change(report):
        (match,) = [
            m
            for m in report["requests"][1]["ownership"]["matched_mappings"]
            if m["mapping_id"] == "own-001"
        ]
        match["effective_from"] = "2025-01-01T00:00:00+00:00"

    _edit(directory, "report.json", change)

    assert "another mention of the mapping" in _refused(directory).reason


MANIFEST_CONTRADICTIONS = [
    ("scenario.scenario_id", "other"),
    ("scenario.synthetic", False),
    ("scenario.as_of", "2026-11-06T00:00:00+00:00"),
    ("scenario.currency", "EUR"),
    ("references.rate_card_version", "other"),
    ("references.files.ownership", "other.json"),
    ("references.pricing.absolute_tolerance", "0.02"),
    ("references.policies.cost_bridge_policy_id", None),
    ("implementation.report_format", "ai-cost-intelligence-report/v2"),
    ("implementation.distribution", "another-package"),
]


@pytest.mark.parametrize(("path", "value"), MANIFEST_CONTRADICTIONS)
def test_a_manifest_that_disagrees_with_the_report_is_refused(run, path, value):
    directory = run()

    def change(manifest):
        holder = manifest
        for part in _at(path)[:-1]:
            holder = holder[part]
        assert holder[_at(path)[-1]] != value
        holder[_at(path)[-1]] = value

    _edit(directory, "run-manifest.json", change)

    error = _refused(directory)
    assert error.file == "run-manifest.json"
    assert error.field.startswith(path.rsplit(".", 1)[0].split(".")[0])


@pytest.mark.parametrize(
    "change",
    [
        lambda inputs: inputs.pop(),
        lambda inputs: inputs.append({**inputs[-1], "path": "sources/extra.csv"}),
        lambda inputs: inputs.append(dict(inputs[-1])),
        lambda inputs: inputs[0].update(role="evidence"),
    ],
)
@pytest.mark.parametrize("name", ["demo", CUR])
def test_the_manifest_inputs_must_be_the_files_the_report_names(run, name, change):
    directory = run(name)
    _edit(directory, "run-manifest.json", lambda manifest: change(manifest["inputs"]))

    assert _refused(directory).file == "run-manifest.json"


# --- What loading touches ----------------------------------------------------------------

_AUDIT = """\
import sys
from ai_cost_intelligence.reporting.published_run import load_published_run

opened, changed = [], []
WRITES = ("os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.link", "os.symlink",
          "os.chmod", "os.utime", "os.truncate", "shutil.", "tempfile.", "socket.", "subprocess.")

def audit(event, args):
    if event == "open":
        opened.append((str(args[0]), args[1]))
        if isinstance(args[2], int) and args[2] & 3:
            changed.append(("open for writing", str(args[0])))
    elif event.startswith(WRITES):
        changed.append((event, str(args)))

sys.addaudithook(audit)
load_published_run(sys.argv[1])
print(sorted(name for name, _ in opened))
print(changed)
"""


def test_loading_reads_each_file_once_and_neither_evidence_nor_anything_else(tmp_path, offline_env):
    scenario = Path(shutil.copytree(SCENARIOS / CUR, tmp_path / "scenario"))
    directory = _publish(scenario, tmp_path / "out")

    completed = subprocess.run(
        [sys.executable, "-c", _AUDIT, str(directory)],
        env=offline_env,
        capture_output=True,
        text=True,
        check=True,
    )

    opened, changed = completed.stdout.splitlines()
    assert opened == repr(sorted(str(directory / name) for name in FILES))
    assert changed == "[]"


def test_loading_needs_no_scenario_and_changes_no_file(tmp_path):
    scenario = Path(shutil.copytree(SCENARIOS / CUR, tmp_path / "scenario"))
    directory = _publish(scenario, tmp_path / "out")
    shutil.rmtree(scenario)

    def state() -> dict[str, tuple]:
        return {
            entry.name: (entry.read_bytes(), os.stat(entry).st_mtime_ns)
            for entry in sorted(directory.iterdir())
        }

    before = state()
    load_published_run(directory)

    assert state() == before
