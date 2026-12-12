"""Parse synthetic Bedrock invocation logs into provider-side usage observations."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    ScenarioInputs,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.pricing import EstimateStatus, RequestEstimateStatus
from ai_cost_intelligence.contracts.usage import ObservationGrain, ObservationSource
from ai_cost_intelligence.normalization.identity import bedrock_usage_id
from ai_cost_intelligence.normalization.parsers import (
    ExclusionReason,
    RejectionReason,
    UsageParseResult,
    parse_bedrock_invocation_log,
    usage_source_complete,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
SOURCE_ID = "bedrock-invocation-logs"
PROFILE = "synthetic-bedrock-invocation-log/v1"
FILE_A = "sources/bedrock/invocations-2026-10-a.jsonl"
FILE_B = "sources/bedrock/invocations-2026-10-b.jsonl"
AS_OF = datetime(2026, 11, 5, tzinfo=UTC)

# R1 as the provider logged it, the base for records altered by the tests below.
R1 = {
    "schemaType": "ModelInvocationLog",
    "schemaVersion": "1.0",
    "timestamp": "2026-10-03T14:05:11Z",
    "accountId": "123456789012",
    "identity": {
        "arn": "arn:aws:sts::123456789012:assumed-role/litellm-gateway/litellm-demo-gateway"
    },
    "region": "us-east-1",
    "requestId": "3f9a1c52-6b1e-4d0a-9c11-000000000001",
    "operation": "Converse",
    "modelId": "synthetic.text-small-v1:0",
    "input": {"inputContentType": "application/json", "inputTokenCount": 150000},
    "output": {"outputContentType": "application/json", "outputTokenCount": 32000},
    "requestMetadata": {"gateway_event_id": "gw-evt-0001"},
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


def _parse(demo: ScenarioInputs, data: bytes, file: str = FILE_A) -> UsageParseResult:
    manifest = demo.manifest
    return parse_bedrock_invocation_log(
        data,
        source=_source(demo),
        file=file,
        scope=manifest.scope,
        as_of=manifest.as_of,
        catalog=demo.model_catalog,
    )


def _demo_results(demo: ScenarioInputs) -> list[UsageParseResult]:
    return [_parse(demo, demo.evidence_bytes(file), file) for file in _source(demo).files]


def _record(**changes: object) -> dict:
    """R1 with top-level or dotted fields replaced, or removed with DELETE."""
    record = json.loads(json.dumps(R1))
    for path, value in changes.items():
        *parents, name = path.split("__")
        node = record
        for parent in parents:
            node = node[parent]
        if value is DELETE:
            del node[name]
        else:
            node[name] = value
    return record


def _bytes(*records: dict | bytes) -> bytes:
    return b"".join(
        (r if isinstance(r, bytes) else json.dumps(r).encode("utf-8")) + b"\n" for r in records
    )


def _only_rejection(result: UsageParseResult):
    assert result.observations == () and result.excluded == ()
    assert len(result.rejections) == 1
    return result.rejections[0]


def _only_exclusion(result: UsageParseResult):
    assert result.observations == () and result.rejections == ()
    assert len(result.excluded) == 1
    return result.excluded[0]


# --- The demo against its hand-calculated expectations -----------------------------------------


def test_demo_source_counts_match_the_worksheet(demo, expected):
    results = _demo_results(demo)
    figures = expected["evidence"]["usage_sources"][SOURCE_ID]

    assert sum(r.records for r in results) == figures["records"]
    assert sum(len(r.observations) for r in results) == figures["accepted"]
    assert sum(len(r.excluded) for r in results) == figures["excluded"]
    assert sum(len(r.rejections) for r in results) == figures["relevant_rejections"]
    assert usage_source_complete(_source(demo), results) is figures["complete"]


def test_demo_previous_month_record_is_excluded(demo, expected):
    excluded = [row for r in _demo_results(demo) for row in r.excluded]
    claim = expected["evidence"]["excluded"]["bedrock-previous-month"]

    assert [(row.record.file, row.record.locator, row.reason.value) for row in excluded] == [
        (claim["file"], claim["locator"], claim["reason"])
    ]


def test_demo_observations_carry_the_worksheet_requests(demo, expected):
    observations = {
        (o.lineage.raw_object_uri, o.lineage.raw_record_locator): o
        for r in _demo_results(demo)
        for o in r.observations
    }

    for name, request in expected["requests"].items():
        ref = request["provider_record"]
        observation = observations[(ref["file"], ref["locator"])]

        assert observation.provider_request_id == request["provider_request_id"], name
        assert observation.window_start == datetime.fromisoformat(request["event_time"]), name
        assert observation.window_end == observation.window_start, name
        assert observation.canonical_model_id == request["canonical_model_id"], name
        assert observation.input_tokens == request["input_tokens"], name
        assert observation.output_tokens == request["output_tokens"], name


def test_observation_fields_follow_the_profile(demo):
    observation = _parse(demo, _bytes(R1)).observations[0]

    assert observation.usage_observation_id == bedrock_usage_id(
        account_id="123456789012",
        region="us-east-1",
        request_id="3f9a1c52-6b1e-4d0a-9c11-000000000001",
    )
    assert observation.observation_source == ObservationSource.CLOUD_INVOCATION_LOG
    assert observation.observation_grain == ObservationGrain.REQUEST
    assert (observation.provider, observation.channel) == ("aws", "bedrock")
    assert observation.source_account_id == "123456789012"
    assert observation.source_region == "us-east-1"
    assert observation.operation == "Converse"
    assert observation.source_record_id == observation.provider_request_id
    assert observation.caller_identity_arn == R1["identity"]["arn"]
    assert observation.request_metadata_json == '{"gateway_event_id":"gw-evt-0001"}'
    assert observation.provider_model_id == "synthetic.text-small-v1:0"
    assert observation.canonical_model_id == "synthetic-text-small"
    assert observation.model_channel_id == "aws-bedrock/synthetic-text-small"
    assert observation.request_count == 1
    assert observation.error_count is None
    assert observation.cache_read_tokens is None and observation.cache_write_tokens is None
    assert observation.application_id_raw is None


def test_lineage_names_the_file_line_bytes_profile_and_as_of(demo):
    for result in _demo_results(demo):
        lines = demo.evidence_bytes(result.file).split(b"\n")
        for observation in result.observations:
            lineage = observation.lineage
            number = int(lineage.raw_record_locator.removeprefix("line:"))

            assert lineage.raw_batch_id == SOURCE_ID
            assert lineage.raw_object_uri == result.file
            assert lineage.raw_record_hash == sha256(lines[number - 1]).hexdigest()
            assert lineage.source_schema_version == PROFILE
            assert lineage.raw_object_version is None
            assert lineage.ingested_at == observation.normalized_at == AS_OF


def test_replay_keeps_its_identity_with_different_lineage(demo):
    by_place = {
        (o.lineage.raw_object_uri, o.lineage.raw_record_locator): o
        for r in _demo_results(demo)
        for o in r.observations
    }
    kept, replay = by_place[(FILE_A, "line:3")], by_place[(FILE_B, "line:1")]

    assert kept.usage_observation_id == replay.usage_observation_id
    assert kept.lineage != replay.lineage
    assert kept.lineage.raw_record_hash == replay.lineage.raw_record_hash


def test_parsing_is_deterministic(demo):
    assert _demo_results(demo) == _demo_results(demo)


def test_line_terminators_and_blank_lines_do_not_change_records(demo):
    plain = _parse(demo, _bytes(R1, _record(requestId="r-2")))
    windows = (
        json.dumps(R1).encode() + b"\r\n\r\n   \n" + json.dumps(_record(requestId="r-2")).encode()
    )
    crlf = _parse(demo, windows)

    assert [o.lineage.raw_record_locator for o in crlf.observations] == ["line:1", "line:4"]
    assert [o.lineage.raw_record_hash for o in crlf.observations] == [
        o.lineage.raw_record_hash for o in plain.observations
    ]
    assert crlf.records == 2


# --- Quantities and models -------------------------------------------------------------------


def test_absent_and_null_token_counts_stay_unknown(demo):
    record = _record(input__inputTokenCount=DELETE, output__outputTokenCount=None)
    observation = _parse(demo, _bytes(record, _record(input=DELETE, output=DELETE))).observations

    assert [(o.input_tokens, o.output_tokens) for o in observation] == [(None, None)] * 2


def test_cache_token_counts_are_read_when_present(demo):
    record = _record(input__cacheReadInputTokenCount=0, input__cacheWriteInputTokenCount=512)
    observation = _parse(demo, _bytes(record)).observations[0]

    assert (observation.cache_read_tokens, observation.cache_write_tokens) == (0, 512)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("input__inputTokenCount", -1),
        ("input__inputTokenCount", "150000"),
        ("output__outputTokenCount", True),
        ("input__cacheReadInputTokenCount", 12.5),
    ],
    ids=["negative", "string", "boolean", "fraction"],
)
def test_invalid_token_count_is_a_relevant_rejection(demo, path, value):
    rejection = _only_rejection(_parse(demo, _bytes(_record(**{path: value}))))

    assert rejection.reason == RejectionReason.INVALID_QUANTITY
    assert rejection.field == path.replace("__", ".")
    assert (rejection.record.file, rejection.record.locator) == (FILE_A, "line:1")


def test_token_count_written_as_a_float_is_rejected_without_becoming_a_float(demo):
    data = json.dumps(R1).replace("150000", "1.5e5").encode()
    rejection = _only_rejection(_parse(demo, data))

    assert rejection.reason == RejectionReason.INVALID_QUANTITY
    assert "1.5e5" in rejection.detail


def test_unknown_model_is_accepted_and_left_unpriced(demo):
    observation = _parse(demo, _bytes(_record(modelId="synthetic.unlisted-v9:0"))).observations[0]

    assert observation.provider_model_id == "synthetic.unlisted-v9:0"
    assert observation.canonical_model_id is None and observation.model_channel_id is None

    estimate = estimate_request(
        observation,
        pricing_policy_id=demo.manifest.pricing.pricing_policy_id,
        required_metrics=demo.manifest.pricing.required_metrics,
        rates=demo.rate_card.rates,
        currency=demo.manifest.currency,
    )
    assert estimate.status == RequestEstimateStatus.INCOMPLETE
    assert {c.status for c in estimate.components} == {EstimateStatus.MISSING_RATE}


def test_absent_model_is_unknown(demo):
    observation = _parse(demo, _bytes(_record(modelId=DELETE))).observations[0]

    assert observation.provider_model_id is None and observation.canonical_model_id is None


# --- Relevant rejections ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "reason", "field"),
    [
        (b'{"schemaType": "ModelInvocationLog", ', RejectionReason.UNREADABLE_RECORD, None),
        (b"[1, 2]", RejectionReason.UNREADABLE_RECORD, None),
        (b'{"a": 1, "a": 2}', RejectionReason.UNREADABLE_RECORD, None),
        (b'{"schemaType": "Model\xffInvocationLog"}', RejectionReason.UNREADABLE_RECORD, None),
        (
            _record(schemaType="ModelInvocationTrace"),
            RejectionReason.WRONG_RECORD_TYPE,
            "schemaType",
        ),
        (_record(schemaType=DELETE), RejectionReason.WRONG_RECORD_TYPE, "schemaType"),
        (
            _record(schemaVersion="2.0"),
            RejectionReason.UNSUPPORTED_FORMAT_VERSION,
            "schemaVersion",
        ),
        (
            _record(schemaVersion=DELETE),
            RejectionReason.UNSUPPORTED_FORMAT_VERSION,
            "schemaVersion",
        ),
        (
            _record(schemaVersion=1.0),
            RejectionReason.UNSUPPORTED_FORMAT_VERSION,
            "schemaVersion",
        ),
        (_record(requestId=DELETE), RejectionReason.MISSING_FIELD, "requestId"),
        (_record(region=None), RejectionReason.MISSING_FIELD, "region"),
        (_record(region=""), RejectionReason.INVALID_FIELD, "region"),
        (_record(accountId=DELETE), RejectionReason.MISSING_FIELD, "accountId"),
        (_record(accountId="12345"), RejectionReason.INVALID_FIELD, "accountId"),
        (_record(accountId=123456789012), RejectionReason.INVALID_FIELD, "accountId"),
        (_record(timestamp="2026-10-03T14:05:11"), RejectionReason.INVALID_FIELD, "timestamp"),
        (_record(timestamp=DELETE), RejectionReason.MISSING_FIELD, "timestamp"),
        (_record(identity="sandbox-developer"), RejectionReason.INVALID_FIELD, "identity"),
        (_record(requestMetadata={"n": 1}), RejectionReason.INVALID_FIELD, "requestMetadata"),
    ],
    ids=[
        "truncated-json",
        "not-an-object",
        "duplicate-key",
        "not-utf8",
        "wrong-schema-type",
        "missing-schema-type",
        "other-schema-version",
        "missing-schema-version",
        "numeric-schema-version",
        "missing-request-id",
        "null-region",
        "empty-region",
        "missing-account",
        "short-account",
        "numeric-account",
        "timestamp-without-offset",
        "missing-timestamp",
        "identity-not-object",
        "metadata-not-strings",
    ],
)
def test_malformed_in_scope_record_is_a_relevant_rejection(demo, data, reason, field):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    result = _parse(demo, raw + b"\n" + json.dumps(_record(requestId="r-2")).encode())

    assert [o.provider_request_id for o in result.observations] == ["r-2"]
    rejection = result.rejections[0]
    assert (rejection.reason, rejection.field) == (reason, field)
    assert rejection.record.locator == "line:1"
    assert rejection.record.record_hash == sha256(raw).hexdigest()
    assert rejection.record.batch_id == SOURCE_ID
    assert rejection.detail


def test_unsupported_format_version_is_rejected_before_it_can_be_excluded(demo):
    # Under another version, even the account and timestamp cannot be trusted to exclude.
    record = _record(schemaVersion="2.0", timestamp="2026-09-30T23:59:59Z")
    rejection = _only_rejection(_parse(demo, _bytes(record)))

    assert rejection.reason == RejectionReason.UNSUPPORTED_FORMAT_VERSION
    assert not usage_source_complete(
        _source(demo), [_parse(demo, _bytes(record)), _parse(demo, b"", FILE_B)]
    )


def test_one_malformed_record_makes_a_declared_complete_source_incomplete(demo):
    source = _source(demo)
    clean = _parse(demo, demo.evidence_bytes(FILE_A), FILE_A)
    broken = _parse(demo, demo.evidence_bytes(FILE_B) + b"{not json}\n", FILE_B)

    assert source.declared_complete
    assert usage_source_complete(source, [clean, _parse(demo, demo.evidence_bytes(FILE_B), FILE_B)])
    assert not usage_source_complete(source, [clean, broken])
    assert broken.rejections[0].record.locator == "line:5"


def test_source_completeness_requires_every_declared_file(demo):
    clean = _parse(demo, demo.evidence_bytes(FILE_A), FILE_A)

    with pytest.raises(ValueError, match="exactly once"):
        usage_source_complete(_source(demo), [clean])
    with pytest.raises(ValueError, match="exactly once"):
        usage_source_complete(_source(demo), [clean, clean])


# --- Exclusions --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (_record(accountId="999999999999"), ExclusionReason.OTHER_ACCOUNT),
        (_record(timestamp="2026-09-30T23:59:59Z"), ExclusionReason.OUTSIDE_BILLING_PERIOD),
        (_record(timestamp="2026-11-01T00:00:00Z"), ExclusionReason.OUTSIDE_BILLING_PERIOD),
        (_record(timestamp="2026-11-01T01:00:00+01:00"), ExclusionReason.OUTSIDE_BILLING_PERIOD),
    ],
    ids=["other-account", "previous-month", "period-end-is-excluded", "period-end-with-offset"],
)
def test_record_proved_out_of_scope_is_excluded(demo, record, reason):
    exclusion = _only_exclusion(_parse(demo, _bytes(record)))

    assert exclusion.reason == reason
    assert exclusion.record.locator == "line:1"


def test_last_instant_of_the_period_is_in_scope(demo):
    observation = _parse(demo, _bytes(_record(timestamp="2026-10-31T23:59:59.999Z")))

    assert len(observation.observations) == 1


@pytest.mark.parametrize(
    "record",
    [
        _record(accountId="999999999999", input__inputTokenCount=-5),
        _record(accountId="999999999999", timestamp="yesterday"),
        _record(timestamp="2026-09-01T00:00:00Z", accountId=None, requestId=DELETE),
    ],
    ids=["other-account-bad-tokens", "other-account-bad-time", "previous-month-no-account"],
)
def test_valid_out_of_scope_evidence_excludes_despite_other_defects(demo, record):
    _only_exclusion(_parse(demo, _bytes(record)))


def test_record_whose_scope_cannot_be_decided_is_relevant(demo):
    rejection = _only_rejection(_parse(demo, _bytes(_record(accountId=None))))

    assert (rejection.reason, rejection.field) == (RejectionReason.MISSING_FIELD, "accountId")


# --- Arguments ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda demo, source: parse_bedrock_invocation_log(
            b"",
            source=source,
            file="sources/litellm/gateway-events-2026-10.jsonl",
            scope=demo.manifest.scope,
            as_of=AS_OF,
            catalog=demo.model_catalog,
        ),
        lambda demo, source: parse_bedrock_invocation_log(
            b"",
            source=next(s for s in demo.manifest.usage_sources if s.source_id != SOURCE_ID),
            file="sources/litellm/gateway-events-2026-10.jsonl",
            scope=demo.manifest.scope,
            as_of=AS_OF,
            catalog=demo.model_catalog,
        ),
    ],
    ids=["undeclared-file", "other-profile"],
)
def test_file_must_belong_to_a_source_of_this_profile(demo, call: Callable):
    with pytest.raises(ValueError):
        call(demo, _source(demo))


def test_empty_file_has_no_records(demo):
    result = _parse(demo, b"")

    assert result.records == 0
    assert usage_source_complete(
        _source(demo), [result, _parse(demo, demo.evidence_bytes(FILE_B), FILE_B)]
    )
