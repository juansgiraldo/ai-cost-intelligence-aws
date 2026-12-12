"""Run scenarios whose Bedrock invocation logs are gzip-compressed, as delivered to S3.

The first scenario is the packaged demo with its two Bedrock log files compressed and
declared under the delivered-log profile. Compression changes the files and the profile,
but not one invocation record, so every financial result must equal the demo's. The
second scenario reads the committed AWS sample file. It is used for evidence and lineage
only: the sample carries no matching bill, and its figures are not hand-calculated.
"""

import gzip
import hashlib
import json
import shutil
import subprocess
import sys
from importlib.metadata import version
from importlib.resources import as_file
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import (
    IncompleteReason,
    ReviewReason,
    RunResult,
    run_scenario,
)
from ai_cost_intelligence.normalization.parsers import RejectionReason
from ai_cost_intelligence.reconciliation.period import PeriodStatus
from ai_cost_intelligence.reporting import (
    build_report,
    build_run_manifest,
    render_markdown,
    serialize_report,
    serialize_run_manifest,
)

MANIFEST = "scenario.json"
SYNTHETIC = "synthetic-bedrock-invocation-log/v1"
DELIVERED = "bedrock-model-invocation-log/1.0"
SOURCE_ID = "bedrock-invocation-logs"
PLAIN = (
    "sources/bedrock/invocations-2026-10-a.jsonl",
    "sources/bedrock/invocations-2026-10-b.jsonl",
)
COMPRESSED = tuple(f"{name}.gz" for name in PLAIN)
SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "source-samples"
    / "bedrock"
    / "aws-samples-log-lake-20250618T191959438Z.json.gz"
)
SAMPLE_FILE = "sources/bedrock/aws-samples-log-lake-20250618T191959438Z.json.gz"
SAMPLE_ARN = (
    "arn:aws:bedrock:us-east-1:111111111111:inference-profile/"
    "us.anthropic.claude-3-7-sonnet-20250219-v1:0"
)
OUTPUTS = ("report.json", "report.md", "run-manifest.json")
VERSION = version("ai-cost-intelligence-aws")


# --- Scenarios ---------------------------------------------------------------------------


def _copy_demo(target: Path) -> Path:
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    return target


def _edit_manifest(directory: Path, change) -> None:
    path = directory / MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _compress_demo_logs(directory: Path) -> Path:
    for plain, compressed in zip(PLAIN, COMPRESSED, strict=True):
        content = (directory / plain).read_bytes()
        (directory / compressed).write_bytes(gzip.compress(content, mtime=0))
        (directory / plain).unlink()

    def declare(manifest: dict) -> None:
        source = next(s for s in manifest["usage_sources"] if s["source_id"] == SOURCE_ID)
        source.update(profile=DELIVERED, files=list(COMPRESSED))

    _edit_manifest(directory, declare)
    return directory


@pytest.fixture(scope="module")
def demo() -> RunResult:
    return run_scenario(demo_scenario_directory())


@pytest.fixture
def compressed(tmp_path: Path) -> Path:
    """The demo with its Bedrock logs gzip-compressed and declared as delivered logs."""
    return _compress_demo_logs(_copy_demo(tmp_path / "compressed demo"))


def _sample_scenario(directory: Path) -> Path:
    """A scenario for the AWS sample's account and month, with an empty bill."""
    _copy_demo(directory)
    (directory / "sources" / "bedrock").mkdir(exist_ok=True)
    shutil.copyfile(SAMPLE, directory / SAMPLE_FILE)
    bill = directory / "sources" / "cur" / "empty-2025-06.csv"
    header = (directory / "sources/cur/cur2-2026-10-final.csv").read_bytes().splitlines()[0]
    bill.write_bytes(header + b"\n")

    catalog_path = directory / "reference" / "model-catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    catalog["models"][0]["provider_model_ids"].append(SAMPLE_ARN)
    catalog_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")

    def declare(manifest: dict) -> None:
        manifest["scenario_id"] = "aws-sample-bedrock-logs"
        manifest["as_of"] = "2025-07-03T00:00:00Z"
        manifest["scope"].update(
            payer_account_id="111111111111",
            source_account_id="111111111111",
            billing_period_start="2025-06-01T00:00:00Z",
            billing_period_end="2025-07-01T00:00:00Z",
        )
        manifest["usage_sources"] = [
            {
                "source_id": "aws-sample-logs",
                "profile": DELIVERED,
                "files": [SAMPLE_FILE],
                "declared_complete": True,
            }
        ]
        manifest["billing_revisions"] = [
            {
                "revision_id": "empty-bill",
                "profile": "synthetic-cur2-bedrock/v1",
                "source_version": "empty-2025-06",
                "file": "sources/cur/empty-2025-06.csv",
                "declared_complete": True,
                "declared_final": False,
                "supersedes": None,
            }
        ]

    _edit_manifest(directory, declare)
    return directory


def _normalized_report(result: RunResult) -> str:
    """The JSON report with the compressed files' names and profile written as the demo's."""
    text = serialize_report(build_report(result))
    for plain, compressed in zip(PLAIN, COMPRESSED, strict=True):
        text = text.replace(compressed, plain)
    return text.replace(DELIVERED, SYNTHETIC)


def _library_outputs(directory: Path) -> dict[str, bytes]:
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


# --- The compressed demo -----------------------------------------------------------------


def test_compressing_the_logs_changes_no_financial_result(demo, compressed):
    result = run_scenario(compressed)

    assert result.review_reasons == demo.review_reasons
    assert result.usage_complete is demo.usage_complete is True
    assert result.billing == demo.billing
    assert result.request_estimates == demo.request_estimates
    assert result.allocation == demo.allocation
    for name in (
        "status",
        "comparison",
        "estimated_cost",
        "actual_usage_cost",
        "actual_total_cost",
    ):
        assert getattr(result.period, name) == getattr(demo.period, name)
    # Consolidation, ownership and the bridge hold the observations themselves, whose lineage
    # now names the compressed files, so they are compared through the report, which
    # carries every reported figure and record reference.
    assert _normalized_report(result) == serialize_report(build_report(demo))


def test_observations_keep_their_identity_and_point_to_the_compressed_files(demo, compressed):
    result = run_scenario(compressed)
    logs = next(s for s in result.usage_sources if s.source_id == SOURCE_ID)
    demo_logs = next(s for s in demo.usage_sources if s.source_id == SOURCE_ID)

    assert logs.profile == DELIVERED
    assert logs.complete is True
    assert [o.usage_observation_id for o in logs.observations] == [
        o.usage_observation_id for o in demo_logs.observations
    ]
    for observation, original in zip(logs.observations, demo_logs.observations, strict=True):
        lineage, before = observation.lineage, original.lineage
        assert lineage.raw_object_uri == f"{before.raw_object_uri}.gz"
        assert lineage.raw_record_locator == before.raw_record_locator
        assert lineage.raw_record_hash == before.raw_record_hash
        assert lineage.source_schema_version == DELIVERED


def test_input_digests_are_of_the_compressed_bytes(compressed):
    result = run_scenario(compressed)
    evidence = {row.path: row for row in result.input_files if row.role.value == "evidence"}

    for name in COMPRESSED:
        data = (compressed / name).read_bytes()
        assert evidence[name].sha256 == hashlib.sha256(data).hexdigest()
        assert evidence[name].size == len(data)
    assert not set(PLAIN) & set(evidence)


def test_a_truncated_log_file_costs_usage_completeness(compressed):
    damaged = compressed / COMPRESSED[1]
    damaged.write_bytes(damaged.read_bytes()[:-4])

    result = run_scenario(compressed)

    logs = next(s for s in result.usage_sources if s.source_id == SOURCE_ID)
    (rejection,) = logs.rejections
    assert (rejection.record.file, rejection.record.locator) == (COMPRESSED[1], "file")
    assert rejection.reason == RejectionReason.UNREADABLE_FILE
    assert rejection.record.record_hash == hashlib.sha256(damaged.read_bytes()).hexdigest()
    assert logs.complete is False
    assert logs.incomplete_reasons == (IncompleteReason.RELEVANT_REJECTIONS,)
    assert result.usage_complete is False
    assert result.period.status == PeriodStatus.INCOMPLETE_USAGE
    assert result.period.comparison is None
    assert ReviewReason.USAGE_INCOMPLETE in result.review_reasons
    # Nothing from the damaged file was accepted; the intact file was read in full.
    assert {o.lineage.raw_object_uri for o in logs.observations} == {COMPRESSED[0]}


def test_a_cached_invocation_costs_usage_completeness(compressed):
    """A logged cached request is refused, so the period is not compared with the bill."""
    target = compressed / COMPRESSED[0]
    content = gzip.decompress(target.read_bytes())
    records = [json.loads(line) for line in content.splitlines() if line.strip()]
    record = next(r for r in records if r["timestamp"].startswith("2026-10"))
    record["requestId"] = "3f9a1c52-6b1e-4d0a-9c11-0000000000c1"
    record["input"]["cacheReadInputTokenCount"] = 1000
    content += json.dumps(record).encode() + b"\n"
    target.write_bytes(gzip.compress(content, mtime=0))
    line = f"line:{len(content.splitlines())}"

    result = run_scenario(compressed)

    logs = next(s for s in result.usage_sources if s.source_id == SOURCE_ID)
    (rejection,) = logs.rejections
    assert (rejection.record.file, rejection.record.locator) == (COMPRESSED[0], line)
    assert rejection.reason == RejectionReason.UNSUPPORTED_CACHED_INVOCATION
    assert rejection.field == "input.cacheReadInputTokenCount"
    assert logs.complete is False
    assert logs.incomplete_reasons == (IncompleteReason.RELEVANT_REJECTIONS,)
    assert result.usage_complete is False
    assert result.period.status == PeriodStatus.INCOMPLETE_USAGE
    assert result.period.comparison is None
    assert result.period.estimated_cost is None
    assert ReviewReason.USAGE_INCOMPLETE in result.review_reasons
    assert record["requestId"] not in {o.provider_request_id for o in logs.observations}


def test_the_command_line_publishes_the_library_outputs(compressed, outside, offline_env):
    output = outside / "out"

    completed = _cli(
        "run", "--input", str(compressed), "--output", str(output), cwd=outside, env=offline_env
    )

    assert completed.returncode == 0, completed.stderr
    written = {name: (output / name).read_bytes() for name in OUTPUTS}
    assert written == _library_outputs(compressed)
    inputs = {row["path"]: row for row in json.loads(written["run-manifest.json"])["inputs"]}
    for name in COMPRESSED:
        assert (
            inputs[name]["sha256"] == hashlib.sha256((compressed / name).read_bytes()).hexdigest()
        )
    report = json.loads(written["report.json"])
    assert DELIVERED in json.dumps(report["evidence"])


# --- The AWS sample --------------------------------------------------------------------------


def test_the_aws_sample_runs_through_the_runner(tmp_path):
    directory = _sample_scenario(tmp_path / "aws sample")

    result = run_scenario(directory)

    (logs,) = result.usage_sources
    assert logs.profile == DELIVERED
    assert logs.complete is True
    assert not logs.rejections and not logs.excluded
    assert [(o.input_tokens, o.output_tokens) for o in logs.observations] == [
        (434, 107),
        (3946, 270),
    ]
    catalog_model = json.loads((directory / "reference/model-catalog.json").read_text())["models"][
        0
    ]
    for observation in logs.observations:
        assert observation.provider_model_id == SAMPLE_ARN
        assert observation.canonical_model_id == catalog_model["canonical_model_id"]
        assert observation.routing_type is None
        assert observation.lineage.raw_object_uri == SAMPLE_FILE
    (sample_input,) = (row for row in result.input_files if row.path == SAMPLE_FILE)
    assert sample_input.sha256 == "6c52561ffb324d500f56323fd5795141f070c9f661f19080c2380a8d78353a89"


def test_the_aws_sample_runs_through_the_command_line(tmp_path, outside, offline_env):
    directory = _sample_scenario(tmp_path / "aws sample")
    output = outside / "sample out"

    completed = _cli(
        "run", "--input", str(directory), "--output", str(output), cwd=outside, env=offline_env
    )

    assert completed.returncode == 0, completed.stderr
    assert {name: (output / name).read_bytes() for name in OUTPUTS} == _library_outputs(directory)
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["scenario"]["scenario_id"] == "aws-sample-bedrock-logs"
