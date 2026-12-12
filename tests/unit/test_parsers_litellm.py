"""Parse synthetic LiteLLM gateway events into gateway-side usage observations."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    ScenarioInputs,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.usage import ObservationGrain, ObservationSource
from ai_cost_intelligence.normalization.identity import litellm_usage_id
from ai_cost_intelligence.normalization.parsers import (
    ExclusionReason,
    RejectionReason,
    UsageParseResult,
    parse_litellm_gateway_events,
    usage_source_complete,
)

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
SOURCE_ID = "litellm-gateway"
PROFILE = "synthetic-litellm-gateway-event/v1"
FILE = "sources/litellm/gateway-events-2026-10.jsonl"
AS_OF = datetime(2026, 11, 5, tzinfo=UTC)

# gw-evt-0001 as the gateway logged it, the base for events altered by the tests below.
EVENT = {
    "schema": "synthetic-litellm-gateway-event/v1",
    "deployment_id": "litellm-demo-gateway",
    "event_id": "gw-evt-0001",
    "start_time": "2026-10-03T14:05:10.912Z",
    "end_time": "2026-10-03T14:05:19.334Z",
    "status": "success",
    "custom_llm_provider": "bedrock",
    "model": "bedrock/synthetic.text-small-v1:0",
    "provider_account_id": "123456789012",
    "provider_region": "us-east-1",
    "provider_request_id": "3f9a1c52-6b1e-4d0a-9c11-000000000001",
    "usage": {
        "prompt_tokens": 150000,
        "completion_tokens": 32000,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
    },
    "metadata": {
        "application_id": "support-assistant",
        "application_id_source": "virtual_key",
        "agent_run_id": "run-sa-1003-01",
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4701",
        "span_id": "00f067aa0ba90201",
        "environment": "production",
    },
}

DELETE = object()


@pytest.fixture(scope="module")
def demo() -> ScenarioInputs:
    return load_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def _source(demo: ScenarioInputs):
    return next(s for s in demo.manifest.usage_sources if s.source_id == SOURCE_ID)


def _parse(demo: ScenarioInputs, data: bytes) -> UsageParseResult:
    return parse_litellm_gateway_events(
        data,
        source=_source(demo),
        file=FILE,
        scope=demo.manifest.scope,
        as_of=demo.manifest.as_of,
        catalog=demo.model_catalog,
    )


def _event(**changes: object) -> bytes:
    """The base event with top-level or `parent__child` fields replaced, or removed with DELETE."""
    event = json.loads(json.dumps(EVENT))
    for path, value in changes.items():
        *parents, name = path.split("__")
        node = event
        for parent in parents:
            node = node[parent]
        if value is DELETE:
            del node[name]
        else:
            node[name] = value
    return json.dumps(event).encode("utf-8")


def _one(demo: ScenarioInputs, **changes: object) -> UsageParseResult:
    result = _parse(demo, _event(**changes))
    assert result.records == 1
    return result


# --- The demo against its hand-calculated expectations -----------------------------------------


def test_demo_source_counts_match_the_worksheet(demo, expected):
    result = _parse(demo, demo.evidence_bytes(FILE))
    figures = expected["evidence"]["usage_sources"][SOURCE_ID]

    assert result.records == figures["records"]
    assert len(result.observations) == figures["accepted"]
    assert len(result.excluded) == figures["excluded"]
    assert len(result.rejections) == figures["relevant_rejections"]
    assert usage_source_complete(_source(demo), [result]) is figures["complete"]


def test_demo_other_provider_call_is_excluded(demo, expected):
    result = _parse(demo, demo.evidence_bytes(FILE))
    claim = expected["evidence"]["excluded"]["gateway-other-provider"]

    assert [(r.record.file, r.record.locator, r.reason.value) for r in result.excluded] == [
        (claim["file"], claim["locator"], claim["reason"])
    ]


def test_demo_observations_carry_the_worksheet_requests(demo, expected):
    result = _parse(demo, demo.evidence_bytes(FILE))
    by_locator = {o.lineage.raw_record_locator: o for o in result.observations}

    gateway_requests = {
        name: request
        for name, request in expected["requests"].items()
        if request["gateway_record"] is not None
    }
    assert len(gateway_requests) == len(result.observations)

    for name, request in gateway_requests.items():
        assert request["gateway_record"]["file"] == FILE
        observation = by_locator[request["gateway_record"]["locator"]]

        assert observation.provider_request_id == request["provider_request_id"], name
        assert observation.canonical_model_id == request["canonical_model_id"], name
        assert observation.input_tokens == request["input_tokens"], name
        assert observation.output_tokens == request.get(
            "gateway_output_tokens", request["output_tokens"]
        ), name
        # Every demo gateway identity is an authenticated virtual key naming the owner.
        assert observation.application_id_raw == request["owner"], name


def test_observation_fields_follow_the_profile(demo):
    observation = _one(demo).observations[0]

    assert observation.usage_observation_id == litellm_usage_id(
        gateway_deployment_id="litellm-demo-gateway", gateway_event_id="gw-evt-0001"
    )
    assert observation.observation_source == ObservationSource.GATEWAY
    assert observation.observation_grain == ObservationGrain.REQUEST
    assert (
        observation.window_start
        == observation.window_end
        == datetime(2026, 10, 3, 14, 5, 10, 912000, tzinfo=UTC)
    )
    assert (observation.provider, observation.channel) == ("aws", "bedrock")
    assert observation.source_account_id == "123456789012"
    assert observation.source_region == "us-east-1"
    assert observation.provider_request_id == "3f9a1c52-6b1e-4d0a-9c11-000000000001"
    assert observation.provider_model_id == "bedrock/synthetic.text-small-v1:0"
    assert observation.canonical_model_id == "synthetic-text-small"
    assert observation.model_channel_id == "aws-bedrock/synthetic-text-small"
    assert observation.application_id_raw == "support-assistant"
    assert observation.agent_run_id == "run-sa-1003-01"
    assert observation.trace_id == "4bf92f3577b34da6a3ce929d0e0e4701"
    assert observation.span_id == "00f067aa0ba90201"
    assert observation.environment_raw == "production"
    assert observation.request_metadata_json is None
    assert observation.request_count == 1
    assert observation.error_count == 0
    assert observation.source_record_id == "gw-evt-0001"
    assert observation.caller_identity_arn is None


def test_lineage_names_the_file_line_bytes_profile_and_as_of(demo):
    data = demo.evidence_bytes(FILE)
    lines = data.split(b"\n")

    for observation in _parse(demo, data).observations:
        lineage = observation.lineage
        number = int(lineage.raw_record_locator.removeprefix("line:"))

        assert lineage.raw_batch_id == SOURCE_ID
        assert lineage.raw_object_uri == FILE
        assert lineage.raw_record_hash == sha256(lines[number - 1]).hexdigest()
        assert lineage.source_schema_version == PROFILE
        assert lineage.ingested_at == observation.normalized_at == AS_OF


def test_parsing_is_deterministic(demo):
    data = demo.evidence_bytes(FILE)
    assert _parse(demo, data) == _parse(demo, data)


def test_redelivered_event_keeps_its_identity_with_different_lineage(demo):
    result = _parse(demo, _event() + b"\n" + _event())
    first, second = result.observations

    assert first.usage_observation_id == second.usage_observation_id
    assert first.lineage.raw_record_locator == "line:1"
    assert second.lineage.raw_record_locator == "line:2"


# --- Application identity ------------------------------------------------------------------------


def test_declared_application_is_kept_only_as_weak_metadata(demo):
    observation = _one(demo, metadata__application_id_source="header").observations[0]

    assert observation.application_id_raw is None
    assert observation.request_metadata_json == '{"declared_application_id":"support-assistant"}'


def test_application_without_a_stated_source_is_not_authenticated(demo):
    observation = _one(demo, metadata__application_id_source=DELETE).observations[0]

    assert observation.application_id_raw is None
    assert json.loads(observation.request_metadata_json) == {
        "declared_application_id": "support-assistant"
    }


def test_absent_metadata_leaves_identity_unknown(demo):
    observation = _one(demo, metadata=DELETE).observations[0]

    assert observation.application_id_raw is None and observation.request_metadata_json is None
    assert observation.trace_id is None and observation.agent_run_id is None


# --- Quantities and models -------------------------------------------------------------------


def test_null_and_absent_token_counts_stay_unknown(demo):
    nulls = _one(demo, usage__prompt_tokens=None, usage__completion_tokens=DELETE)
    absent = _one(demo, usage=DELETE)

    for result in (nulls, absent):
        observation = result.observations[0]
        assert (observation.input_tokens, observation.output_tokens) == (None, None)
        assert observation.cache_read_tokens is None and observation.cache_write_tokens is None


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("usage__prompt_tokens", -3),
        ("usage__completion_tokens", "32000"),
        ("usage__cache_read_input_tokens", False),
    ],
    ids=["negative", "string", "boolean"],
)
def test_invalid_token_count_is_a_relevant_rejection(demo, path, value):
    rejection = _one(demo, **{path: value}).rejections[0]

    assert (rejection.reason, rejection.field) == (
        RejectionReason.INVALID_QUANTITY,
        path.replace("__", "."),
    )


def test_fractional_token_count_is_rejected(demo):
    data = _event().replace(b'"prompt_tokens": 150000', b'"prompt_tokens": 150000.0')
    rejection = _parse(demo, data).rejections[0]

    assert (rejection.reason, rejection.field) == (
        RejectionReason.INVALID_QUANTITY,
        "usage.prompt_tokens",
    )


def test_unknown_gateway_model_is_accepted_with_an_unknown_canonical_model(demo):
    observation = _one(demo, model="bedrock/synthetic.unlisted-v9:0").observations[0]

    assert observation.provider_model_id == "bedrock/synthetic.unlisted-v9:0"
    assert observation.canonical_model_id is None and observation.model_channel_id is None


def test_provider_model_id_is_not_a_gateway_model_name(demo):
    observation = _one(demo, model="synthetic.text-small-v1:0").observations[0]

    assert observation.canonical_model_id is None


# --- Failed calls -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "failure", "provider_request_id": None},
        {"status": "failure", "failure_stage": "unknown", "provider_request_id": DELETE},
        {"status": "failure", "failure_stage": "provider", "provider_request_id": None},
        {
            "status": "failure",
            "provider_request_id": None,
            "provider_account_id": None,
            "provider_region": None,
        },
    ],
    ids=["no-stage", "unknown-stage", "provider-stage", "no-provider-evidence-at-all"],
)
def test_failure_without_provider_request_id_stays_relevant(demo, changes):
    rejection = _one(demo, **changes).rejections[0]

    assert rejection.reason == RejectionReason.FAILURE_WITHOUT_PROVIDER_REQUEST
    assert rejection.field == "provider_request_id"
    assert "may still have processed and billed" in rejection.detail
    assert not usage_source_complete(_source(demo), [_one(demo, **changes)])


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "failure", "failure_stage": "before_dispatch", "provider_request_id": None},
        {
            "status": "failure",
            "failure_stage": "before_dispatch",
            "provider_request_id": DELETE,
            "provider_account_id": None,
            "provider_region": None,
            "usage": None,
        },
    ],
    ids=["refused", "refused-without-provider-fields"],
)
def test_failure_stopped_before_dispatch_is_excluded(demo, changes):
    result = _one(demo, **changes)

    assert result.rejections == () and result.observations == ()
    assert result.excluded[0].reason == ExclusionReason.STOPPED_BEFORE_DISPATCH
    assert usage_source_complete(_source(demo), [result])


def test_before_dispatch_with_a_provider_request_id_is_contradictory(demo):
    rejection = _one(demo, status="failure", failure_stage="before_dispatch").rejections[0]

    assert (rejection.reason, rejection.field) == (
        RejectionReason.CONTRADICTORY_DISPATCH,
        "provider_request_id",
    )


def test_failure_with_a_provider_request_id_is_accepted_as_an_error(demo):
    observation = _one(demo, status="failure", failure_stage="provider", usage=None).observations[0]

    assert observation.error_count == 1
    assert observation.provider_request_id == EVENT["provider_request_id"]
    assert observation.input_tokens is None and observation.output_tokens is None


def test_unknown_status_leaves_the_error_count_unknown(demo):
    assert _one(demo, status=DELETE).observations[0].error_count is None


def test_success_without_a_provider_request_id_is_relevant(demo):
    rejection = _one(demo, provider_request_id=None).rejections[0]

    assert (rejection.reason, rejection.field) == (
        RejectionReason.MISSING_FIELD,
        "provider_request_id",
    )


@pytest.mark.parametrize(
    ("changes", "reason", "field"),
    [
        ({"status": "timeout"}, RejectionReason.INVALID_FIELD, "status"),
        (
            {"status": "failure", "failure_stage": "gateway"},
            RejectionReason.INVALID_FIELD,
            "failure_stage",
        ),
        ({"provider_account_id": None}, RejectionReason.MISSING_FIELD, "provider_account_id"),
        ({"provider_account_id": "1234"}, RejectionReason.INVALID_FIELD, "provider_account_id"),
        ({"provider_region": DELETE}, RejectionReason.MISSING_FIELD, "provider_region"),
        ({"custom_llm_provider": DELETE}, RejectionReason.MISSING_FIELD, "custom_llm_provider"),
        ({"custom_llm_provider": 7}, RejectionReason.INVALID_FIELD, "custom_llm_provider"),
        ({"start_time": "2026-10-03 14:05"}, RejectionReason.INVALID_FIELD, "start_time"),
        ({"deployment_id": DELETE}, RejectionReason.MISSING_FIELD, "deployment_id"),
        ({"event_id": " gw-evt-0001"}, RejectionReason.INVALID_FIELD, "event_id"),
        ({"metadata": "support-assistant"}, RejectionReason.INVALID_FIELD, "metadata"),
        ({"usage": [150000]}, RejectionReason.INVALID_FIELD, "usage"),
        ({"metadata__trace_id": 17}, RejectionReason.INVALID_FIELD, "metadata.trace_id"),
    ],
    ids=[
        "unknown-status",
        "unknown-failure-stage",
        "missing-account",
        "invalid-account",
        "missing-region",
        "missing-provider",
        "invalid-provider",
        "timestamp-without-offset",
        "missing-deployment",
        "event-id-with-whitespace",
        "metadata-not-object",
        "usage-not-object",
        "trace-id-not-text",
    ],
)
def test_malformed_bedrock_event_is_a_relevant_rejection(demo, changes, reason, field):
    result = _one(demo, **changes)

    assert result.observations == () and result.excluded == ()
    rejection = result.rejections[0]
    assert (rejection.reason, rejection.field) == (reason, field)
    assert (rejection.record.file, rejection.record.locator) == (FILE, "line:1")
    assert not usage_source_complete(_source(demo), [result])


@pytest.mark.parametrize(
    "schema",
    ["synthetic-litellm-gateway-event/v2", "litellm-standard-logging-payload", 1, ""],
    ids=["next-version", "other-format", "not-text", "empty"],
)
def test_event_announcing_another_format_is_a_relevant_rejection(demo, schema):
    result = _one(demo, schema=schema)

    assert result.observations == () and result.excluded == ()
    (rejection,) = result.rejections
    assert (rejection.reason, rejection.field) == (
        RejectionReason.UNSUPPORTED_FORMAT_VERSION,
        "schema",
    )
    assert not usage_source_complete(_source(demo), [result])


def test_format_marker_is_checked_before_the_event_can_be_excluded(demo):
    result = _one(demo, schema="synthetic-litellm-gateway-event/v2", custom_llm_provider="openai")

    assert result.excluded == ()
    assert result.rejections[0].reason == RejectionReason.UNSUPPORTED_FORMAT_VERSION


def test_event_without_a_format_marker_is_read_as_this_profile(demo):
    result = _one(demo, schema=DELETE)

    assert len(result.observations) == 1 and result.rejections == ()


def test_unreadable_line_is_a_relevant_rejection(demo):
    result = _parse(demo, _event() + b"\n" + b'{"event_id": "gw-evt-9"' + b"\n")

    assert len(result.observations) == 1
    assert result.rejections[0].reason == RejectionReason.UNREADABLE_RECORD
    assert result.rejections[0].record.locator == "line:2"


# --- Exclusions --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"custom_llm_provider": "openai"}, ExclusionReason.OTHER_PROVIDER),
        (
            {"custom_llm_provider": "openai", "event_id": DELETE, "usage__prompt_tokens": -1},
            ExclusionReason.OTHER_PROVIDER,
        ),
        ({"provider_account_id": "999999999999"}, ExclusionReason.OTHER_ACCOUNT),
        ({"start_time": "2026-09-30T23:59:59.999Z"}, ExclusionReason.OUTSIDE_BILLING_PERIOD),
        (
            {"start_time": "2026-11-01T00:00:00Z", "provider_request_id": None},
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
        ),
    ],
    ids=[
        "other-provider",
        "other-provider-malformed",
        "other-account",
        "previous-month",
        "next-month-failure-like",
    ],
)
def test_event_proved_out_of_scope_is_excluded(demo, changes, reason):
    result = _one(demo, **changes)

    assert result.observations == () and result.rejections == ()
    assert result.excluded[0].reason == reason
