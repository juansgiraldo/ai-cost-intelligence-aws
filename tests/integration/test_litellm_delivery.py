"""Run the demo with its gateway evidence delivered as LiteLLM 1.111.1 logging payloads.

The packaged demo's six synthetic gateway events are rewritten here as payloads in the
reference callback's wrapper, in a scenario-manifest/v2 copy of the demo with a trusted
gateway declaration. Every value the synthetic event carried is kept, in the payload's
own fields. Only identities, labels and the declaration may differ, so every financial
figure, consolidation status and ownership result must equal the demo's. The payloads
are synthetic and built here from the layout of the committed capture, never copied from
a real gateway. Expected outcomes are derived in `tests/expected/litellm-delivery.md`.
"""

import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from importlib.resources import as_file
from pathlib import Path
from urllib.parse import quote

import pytest

from ai_cost_intelligence.application.inputs import InputError, demo_scenario_directory
from ai_cost_intelligence.application.runner import RunResult, run_scenario
from ai_cost_intelligence.normalization.parsers.records import ExclusionReason
from ai_cost_intelligence.reporting import REPORT_FORMAT_V2, build_report, render_markdown

MANIFEST = "scenario.json"
PROFILE = "litellm-standard-logging-payload/1.111.1"
CAPTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures/source-samples/litellm/proxy-1.111.1-standard-logging-payloads.jsonl"
)
NAMESPACE = "litellm-demo-gateway"
PAYLOADS = "sources/litellm/gateway-payloads-2026-10.jsonl"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ROUTED = {
    "bedrock/synthetic.text-small-v1:0": ("text-small", hashlib.sha256(b"small").hexdigest()),
    "bedrock/synthetic.text-large-v1:0": ("text-large", hashlib.sha256(b"large").hexdigest()),
}


def epoch_text(moment: str) -> str:
    """Exact epoch seconds of an ISO time, as the digits a JSON number would carry."""
    delta = datetime.fromisoformat(moment) - EPOCH
    whole, micros = delta.days * 86400 + delta.seconds, delta.microseconds
    return f"{whole}.{micros:06d}".rstrip("0").rstrip(".")


def payload_line(event: dict) -> str:
    """One synthetic gateway event as a reference-callback line, in the captured layout."""
    template = json.loads(CAPTURE.read_text(encoding="utf-8").splitlines()[0])
    record = copy.deepcopy(template)
    slo = record["standard_logging_object"]
    usage = event["usage"]
    metadata = event["metadata"]
    group, model_id = ROUTED.get(event["model"], ("chat-other", hashlib.sha256(b"x").hexdigest()))
    bedrock_id = event["model"].split("/", 1)[1]

    slo.update(
        litellm_call_id=event["event_id"],
        custom_llm_provider=event["custom_llm_provider"],
        model=event["model"],
        model_group=group,
        model_id=model_id,
        api_base=(
            f"https://bedrock-runtime.{event['provider_region']}.amazonaws.com"
            f"/model/{quote(bedrock_id, safe='')}/converse"
            if event["custom_llm_provider"] == "bedrock"
            else "https://api.example.invalid/v1"
        ),
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        total_tokens=usage["prompt_tokens"] + usage["completion_tokens"],
        trace_id=metadata["trace_id"],
        end_user=None,
        startTime="__START__",
        endTime="__END__",
        completionStartTime="__END__",
    )
    slo["hidden_params"]["model_id"] = model_id
    slo["hidden_params"]["additional_headers"]["llm_provider-x-amzn-requestid"] = event[
        "provider_request_id"
    ]
    slo["hidden_params"]["additional_headers"]["x-litellm-model-group"] = group
    key_hash = hashlib.sha256(f"key-{metadata['application_id']}".encode()).hexdigest()
    meta = slo["metadata"]
    meta.update(
        user_api_key_hash=key_hash,
        user_api_key_alias=metadata["application_id"],
        user_api_key_auth_metadata={"application_id": metadata["application_id"]},
        user_api_key_team_id=None,
        user_api_key_team_alias=None,
        requester_metadata={"agent_run_id": metadata["agent_run_id"]},
    )
    meta["usage_object"].update(
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        total_tokens=usage["prompt_tokens"] + usage["completion_tokens"],
        cache_read_input_tokens=0,  # LiteLLM writes 0 for a cache count it did not receive
        cache_creation_input_tokens=0,
    )
    meta["usage_object"]["prompt_tokens_details"].update(
        text_tokens=usage["prompt_tokens"],
        cached_tokens=0,
        cache_creation_tokens=0,
        cache_write_tokens=0,
    )
    line = json.dumps(record, sort_keys=True)
    return line.replace('"__START__"', epoch_text(event["start_time"])).replace(
        '"__END__"', epoch_text(event["end_time"])
    )


def gateway_declaration() -> dict:
    return {
        "namespace": NAMESPACE,
        "litellm_version": "1.111.1",
        "routed_models": {
            model_id: {"model_group": group, "account_id": "123456789012", "region": "us-east-1"}
            for group, model_id in ROUTED.values()
        },
        "application_identity": {"source": "admin_metadata", "field": "application_id"},
    }


def deliver_demo(target: Path) -> Path:
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    manifest = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    manifest["manifest_version"] = "scenario-manifest/v2"
    for revision in manifest["billing_revisions"]:
        revision["files"] = [{"path": revision.pop("file"), "uri": None}]
        revision["delivery_manifest"] = None
    gateway = next(s for s in manifest["usage_sources"] if s["source_id"] == "litellm-gateway")
    synthetic = target / gateway["files"][0]
    events = [json.loads(line) for line in synthetic.read_text(encoding="utf-8").splitlines()]
    synthetic.unlink()
    (target / PAYLOADS).write_text(
        "".join(payload_line(event) + "\n" for event in events), encoding="utf-8"
    )
    gateway.update(profile=PROFILE, files=[PAYLOADS], gateway=gateway_declaration())
    (target / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return target


def _edit(directory: Path, change) -> None:
    path = directory / MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def demo() -> RunResult:
    return run_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def delivered_directory(tmp_path_factory) -> Path:
    return deliver_demo(tmp_path_factory.mktemp("litellm") / "delivered demo")


@pytest.fixture(scope="module")
def delivered(delivered_directory) -> RunResult:
    return run_scenario(delivered_directory)


def _requests(document: dict) -> dict[str, dict]:
    return {
        r["provider_request_id"]: {
            "status": r["consolidation"]["status"],
            "differing": r["consolidation"]["differing_fields"],
            "estimate": r["estimate"]["total_amount"],
            "owner": r["ownership"]["application_id"],
            "ownership": r["ownership"]["status"],
            "class": r["ownership"]["evidence_class"],
        }
        for r in document["requests"]
    }


def test_every_figure_and_decision_equals_the_demo(demo, delivered) -> None:
    """W42."""
    expected, actual = build_report(demo), build_report(delivered)
    assert actual["financial"] == expected["financial"]
    assert actual["review"] == expected["review"]
    assert actual["ownership"] == expected["ownership"]
    assert _requests(actual) == _requests(expected)
    for name in ("total_amount", "allocated_total", "unallocated_total", "by_owner"):
        assert actual["allocation"][name] == expected["allocation"][name]
    consolidation = actual["evidence"]["consolidation"]
    assert consolidation == expected["evidence"]["consolidation"]


def test_the_gateway_source_counts_equal_the_demo(demo, delivered) -> None:
    """W43: five attempts accepted, the OpenAI call excluded."""
    (source,) = [s for s in delivered.usage_sources if s.source_id == "litellm-gateway"]
    assert source.profile == PROFILE
    assert (len(source.observations), len(source.rejections)) == (5, 0)
    assert [row.reason for row in source.excluded] == [ExclusionReason.OTHER_PROVIDER]
    assert all(o.cache_read_tokens is None for o in source.observations)
    assert all(o.application_id_raw for o in source.observations)


def test_the_report_states_the_gateway_declaration(delivered) -> None:
    """W44."""
    document = build_report(delivered)
    assert document["report_format"] == REPORT_FORMAT_V2
    source = next(
        s for s in document["evidence"]["usage_sources"] if s["source_id"] == "litellm-gateway"
    )
    assert source["gateway"]["namespace"] == NAMESPACE
    assert source["gateway"]["application_identity"] == {
        "source": "admin_metadata",
        "field": "application_id",
    }
    assert {
        (r["model_group"], r["account_id"], r["region"]) for r in source["gateway"]["routed_models"]
    } == {
        ("text-small", "123456789012", "us-east-1"),
        ("text-large", "123456789012", "us-east-1"),
    }
    bedrock = next(
        s for s in document["evidence"]["usage_sources"] if s["source_id"] != "litellm-gateway"
    )
    assert "gateway" not in bedrock
    text = render_markdown(document)
    assert f"from the gateway namespace `{NAMESPACE}`" in text
    assert "These are declarations the evidence cannot verify." in text


def test_payload_order_and_file_splitting_change_nothing(delivered, tmp_path) -> None:
    """W45."""
    directory = deliver_demo(tmp_path / "split")
    lines = (directory / PAYLOADS).read_text(encoding="utf-8").splitlines(keepends=True)
    (directory / PAYLOADS).unlink()
    first, second = "sources/litellm/part-b.jsonl", "sources/litellm/part-a.jsonl"
    (directory / first).write_text("".join(reversed(lines[:3])), encoding="utf-8")
    (directory / second).write_text("".join(reversed(lines[3:])), encoding="utf-8")

    def split(manifest: dict) -> None:
        source = next(s for s in manifest["usage_sources"] if s["source_id"] == "litellm-gateway")
        source["files"] = [first, second]

    _edit(directory, split)
    result = run_scenario(directory)
    expected, actual = build_report(delivered), build_report(result)
    assert actual["financial"] == expected["financial"]
    assert _requests(actual) == _requests(expected)

    def identities(run: RunResult) -> set[str]:
        return {o.usage_observation_id for s in run.usage_sources for o in s.observations}

    assert identities(result) == identities(delivered)


def test_a_payload_delivered_twice_is_a_replay(delivered, tmp_path) -> None:
    """W46."""
    directory = deliver_demo(tmp_path / "replayed")
    first = (directory / PAYLOADS).read_text(encoding="utf-8").splitlines(keepends=True)[0]
    (directory / "sources/litellm/redelivered.jsonl").write_text(first, encoding="utf-8")

    def add(manifest: dict) -> None:
        source = next(s for s in manifest["usage_sources"] if s["source_id"] == "litellm-gateway")
        source["files"].append("sources/litellm/redelivered.jsonl")

    _edit(directory, add)
    result = run_scenario(directory)
    # The demo already holds one Bedrock replay; the redelivered payload adds one more.
    assert len(result.deduplication.replays) == len(delivered.deduplication.replays) + 1
    assert result.deduplication.conflicts == ()
    assert build_report(result)["financial"] == build_report(delivered)["financial"]


# --- Declaration errors (W47) ------------------------------------------------------------


def _gateway(manifest: dict) -> dict:
    return next(s for s in manifest["usage_sources"] if s["source_id"] == "litellm-gateway")


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda m: _gateway(m).pop("gateway"), "usage_sources[1].gateway"),
        (
            lambda m: m["usage_sources"][0].update(gateway=gateway_declaration()),
            "usage_sources[0].gateway",
        ),
        (
            lambda m: _gateway(m)["gateway"].update(litellm_version="1.111.2"),
            "usage_sources[1].gateway.litellm_version",
        ),
        (
            lambda m: _gateway(m)["gateway"].update(namespace=ROUTED[next(iter(ROUTED))][1]),
            f"usage_sources[1].gateway.routed_models.{ROUTED[next(iter(ROUTED))][1]}",
        ),
        (
            lambda m: _gateway(m)["gateway"].update(routed_models={}),
            "usage_sources[1].gateway.routed_models",
        ),
        (
            lambda m: next(iter(_gateway(m)["gateway"]["routed_models"].values())).update(
                region="us_east_1"
            ),
            None,
        ),
        (
            lambda m: _gateway(m)["gateway"].update(
                application_identity={"source": "admin_metadata"}
            ),
            "usage_sources[1].gateway.application_identity.field",
        ),
        (
            lambda m: _gateway(m)["gateway"].update(
                application_identity={"source": "key_mapping", "field": "application_id"}
            ),
            "usage_sources[1].gateway.application_identity.field",
        ),
        (
            lambda m: _gateway(m)["gateway"].update(application_identity={"source": "key_alias"}),
            "usage_sources[1].gateway.application_identity.source",
        ),
    ],
    ids=[
        "missing",
        "on-another-profile",
        "version",
        "namespace-is-a-routed-id",
        "no-routed-models",
        "region",
        "metadata-without-field",
        "mapping-with-field",
        "unknown-source",
    ],
)
def test_a_wrong_gateway_declaration_is_a_manifest_error(tmp_path, change, field) -> None:
    directory = deliver_demo(tmp_path / "wrong")
    _edit(directory, change)
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    if field is not None:
        assert caught.value.field == field
    else:
        assert caught.value.field is not None and "region" in caught.value.field


def test_two_sources_cannot_share_a_namespace(tmp_path) -> None:
    directory = deliver_demo(tmp_path / "shared")
    shutil.copy(directory / PAYLOADS, directory / "sources/litellm/second.jsonl")

    def duplicate(manifest: dict) -> None:
        second = copy.deepcopy(_gateway(manifest))
        second.update(source_id="litellm-second", files=["sources/litellm/second.jsonl"])
        manifest["usage_sources"].append(second)

    _edit(directory, duplicate)
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert caught.value.field == "usage_sources[2].gateway.namespace"


def test_the_profile_requires_manifest_v2(tmp_path) -> None:
    directory = deliver_demo(tmp_path / "v1")

    def downgrade(manifest: dict) -> None:
        manifest["manifest_version"] = "scenario-manifest/v1"
        for revision in manifest["billing_revisions"]:
            revision["file"] = revision.pop("files")[0]["path"]
            del revision["delivery_manifest"]

    _edit(directory, downgrade)
    with pytest.raises(InputError) as caught:
        run_scenario(directory)
    assert caught.value.field == "usage_sources[1].profile"


# --- The command line (W48) --------------------------------------------------------------


def test_the_command_runs_the_delivered_demo_reproducibly(
    delivered_directory, outside, offline_env
) -> None:
    script = Path(sys.executable).with_name("ai-cost-intelligence")
    for name in ("first", "second"):
        completed = subprocess.run(
            [
                str(script),
                "run",
                "--input",
                str(delivered_directory),
                "--output",
                str(outside / name),
            ],
            check=False,
            cwd=outside,
            env=offline_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, completed.stderr
    for name in ("report.json", "report.md", "run-manifest.json"):
        assert (outside / "first" / name).read_bytes() == (outside / "second" / name).read_bytes()
    manifest = json.loads((outside / "first" / "run-manifest.json").read_text("utf-8"))
    assert PAYLOADS in {row["path"] for row in manifest["inputs"] if row["role"] == "evidence"}


# --- Review fixes: invalid values and Markdown escaping (W53-W54) ---------------------------


def test_invalid_values_publish_an_incomplete_evidence_report(tmp_path, outside, offline_env):
    """W53: a payload past the last timestamp and one with a malformed URL are findings."""
    directory = deliver_demo(tmp_path / "invalid values")
    path = directory / PAYLOADS
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    malformed = json.loads(lines[2])
    malformed["standard_logging_object"]["api_base"] = "http://[invalid/converse"
    extra = _with_start(lines[0], "253402300800") + json.dumps(malformed) + "\n"
    path.write_text("".join(lines) + extra, encoding="utf-8")

    script = Path(sys.executable).with_name("ai-cost-intelligence")
    completed = subprocess.run(
        [str(script), "run", "--input", str(directory), "--output", str(outside / "out")],
        check=False,
        cwd=outside,
        env=offline_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads((outside / "out" / "report.json").read_text("utf-8"))
    source = next(
        s for s in report["evidence"]["usage_sources"] if s["source_id"] == "litellm-gateway"
    )
    assert (source["complete"], source["accepted_observations"]) == (False, 5)
    assert source["relevant_rejections"] == 2
    fields = sorted(
        row["field"]
        for row in report["evidence"]["relevant_rejections"]
        if row["origin"]["id"] == "litellm-gateway"
    )
    assert fields == [
        "standard_logging_object.api_base",
        "standard_logging_object.startTime",
    ]
    assert "usage_incomplete" in report["review"]["reasons"]
    assert report["evidence"]["usage_complete"] is False


def _with_start(line: str, digits: str) -> str:
    """A payload line with its startTime number replaced by other digits."""
    record = json.loads(line)
    record["standard_logging_object"]["startTime"] = "__START__"
    return json.dumps(record, sort_keys=True).replace('"__START__"', digits) + "\n"


@pytest.mark.parametrize(
    "field",
    [
        "app`id",
        "application_id\n# Injected heading",
        "<b>bold</b> ## not a heading | cell",
    ],
    ids=["backtick", "newline-heading", "html-like"],
)
def test_the_governed_field_name_is_escaped_in_the_markdown(tmp_path, field) -> None:
    """W54: readable, but never Markdown or HTML structure."""
    directory = deliver_demo(tmp_path / "escaped")
    _edit(
        directory,
        lambda m: _gateway(m)["gateway"].update(
            application_identity={"source": "admin_metadata", "field": field}
        ),
    )
    text = render_markdown(build_report(run_scenario(directory)))
    (sentence,) = [line for line in text.splitlines() if "from the gateway namespace" in line]
    assert "These are declarations the evidence cannot verify." in sentence
    assert not any(line.startswith("# Injected") for line in text.splitlines())
    assert "<b>" not in text and "`app`id`" not in text
    # The field's own rendering carries no unescaped Markdown or HTML character.
    rendered = sentence.split("the governed field ", 1)[1].split(" of the key's", 1)[0]
    assert re.search(r"(?<!\\)[|`<>#*_\[\]]", rendered) is None, rendered
    readable = sentence.replace("\\", "")
    assert field.replace("\n", " ") in readable
