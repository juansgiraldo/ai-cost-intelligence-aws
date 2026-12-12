"""Parse LiteLLM 1.111.1 standard logging payloads as the reference callback writes them.

The committed captures in `tests/fixtures/source-samples/litellm/` are read unchanged, and
every payload has an explicit expected outcome. The remaining rules are pinned on copies
of a captured payload altered in code. The outcomes are derived by hand in
`tests/expected/litellm-delivery.md`, whose lines the tests name.
"""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.normalization.deduplication import deduplicate_usage
from ai_cost_intelligence.normalization.identity import litellm_usage_id
from ai_cost_intelligence.normalization.parsers import parse_litellm_standard_logging_payloads
from ai_cost_intelligence.normalization.parsers.records import ExclusionReason, RejectionReason
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    LITELLM_PAYLOAD_PROFILE,
    ApplicationIdentitySource,
    GatewayDeclaration,
    RoutedModel,
    UsageSourceDeclaration,
)

SAMPLES = Path(__file__).resolve().parents[1] / "fixtures/source-samples/litellm"
FIRST = SAMPLES / "proxy-1.111.1-standard-logging-payloads.jsonl"
SCENARIOS = SAMPLES / "scenarios/proxy-1.111.1-scenario-standard-logging-payloads.jsonl"
SDK = SAMPLES / "sdk-1.111.1-standard-logging-payloads.json"

ACCOUNT = "123456789012"
NAMESPACE = "capture-proxy"
HAIKU = "77c237f3bce74be09799fb97fa0e756ced7f1cf9720f24e474e27d2183843eb5"
US_PROFILE = "dd58746d4474060ca0f15486531842ff3029a70048622a15d61956733aceec9d"
PRIMARY = "438248c5f339b76a9b3c8343a50b86193a94507ae9637c1f7dbfe77290bbad9e"
BACKUP = "ef9a8980d0b97528e76cb4d39995971bc9bedd2661aaffe3606482cbf3f14902"
ROUTED = {
    HAIKU: RoutedModel(model_group="claude-haiku", account_id=ACCOUNT, region="us-east-1"),
    US_PROFILE: RoutedModel(
        model_group="claude-haiku-us-profile", account_id=ACCOUNT, region="us-east-1"
    ),
    PRIMARY: RoutedModel(model_group="claude-primary", account_id=ACCOUNT, region="us-east-1"),
    BACKUP: RoutedModel(model_group="claude-backup", account_id=ACCOUNT, region="us-west-2"),
}
NOVEMBER = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
DECEMBER = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
CATALOG = ModelCatalog(profile="test", catalog_version="test", synthetic=True, models=())


def _gateway(
    source: ApplicationIdentitySource = ApplicationIdentitySource.ADMIN_METADATA,
    routed: dict[str, RoutedModel] | None = None,
    namespace: str = NAMESPACE,
) -> GatewayDeclaration:
    return GatewayDeclaration(
        namespace=namespace,
        litellm_version="1.111.1",
        routed_models=tuple(sorted((routed or ROUTED).items())),
        application_identity=source,
        application_field=(
            "application_id" if source == ApplicationIdentitySource.ADMIN_METADATA else None
        ),
    )


def _parse(data: bytes, *, period=NOVEMBER, gateway=None, files=("gw.jsonl",), file="gw.jsonl"):
    source = UsageSourceDeclaration(
        source_id="gateway",
        profile=LITELLM_PAYLOAD_PROFILE,
        files=files,
        declared_complete=True,
        gateway=gateway or _gateway(),
    )
    scope = BillingScope(
        provider="aws",
        channel="bedrock",
        payer_account_id="210987654321",
        source_account_id=ACCOUNT,
        billing_period_start=period[0],
        billing_period_end=period[1],
    )
    return parse_litellm_standard_logging_payloads(
        data, source=source, file=file, scope=scope, as_of=period[1], catalog=CATALOG
    )


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _encode(*records: dict) -> bytes:
    return b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in records)


def _one(record: dict, **options):
    """Parse one wrapper record and return its single outcome."""
    result = _parse(_encode(record), **options)
    outcomes = [*result.observations, *result.excluded, *result.rejections]
    assert len(outcomes) == 1
    return outcomes[0]


def _success() -> dict:
    """The first capture's ordinary success, as written by the reference callback."""
    return copy.deepcopy(_lines(FIRST)[0])


def _slo(record: dict) -> dict:
    return record["standard_logging_object"]


def _rejected(record: dict, reason: RejectionReason, field: str | None = None, **options):
    outcome = _one(record, **options)
    assert getattr(outcome, "reason", None) == reason, outcome
    if field is not None:
        assert outcome.field == field
    return outcome


# --- The committed captures, every payload with its expected outcome (W1-W12) ---------------


def test_the_first_capture_has_its_expected_outcomes() -> None:
    """W1-W5."""
    result = _parse(FIRST.read_bytes(), file="gw.jsonl")
    by_line = {o.lineage.raw_record_locator: o for o in result.observations}
    assert sorted(by_line) == ["line:1", "line:2", "line:3", "line:5"]
    assert [(e.record.locator, e.reason) for e in result.excluded] == [
        ("line:4", ExclusionReason.STOPPED_BEFORE_DISPATCH)
    ]
    assert result.rejections == ()

    success, cached, throttled, master = (by_line[f"line:{n}"] for n in (1, 2, 3, 5))
    assert (success.input_tokens, success.output_tokens) == (150, 32)
    assert (success.cache_read_tokens, success.cache_write_tokens) == (None, None)
    assert success.provider_request_id == "62eb5956-9cd4-4cd0-9b2b-83a3d9554566"
    assert success.application_id_raw == "support-assistant"
    assert success.api_key_id == (
        f"{NAMESPACE}/69e2dc3ce200d748b135e145610bd522a2fdb1782d1da880b9b0690c03d48369"
    )
    assert json.loads(success.request_metadata_json)["declared_application_id"] == (
        "declared-by-caller"
    )
    assert success.window_start == datetime(2026, 11, 30, 19, 27, 27, 529946, tzinfo=UTC)
    assert (success.source_account_id, success.source_region) == (ACCOUNT, "us-east-1")

    assert (cached.input_tokens, cached.output_tokens) == (40, 32)
    assert (cached.cache_read_tokens, cached.cache_write_tokens) == (1000, 200)

    assert throttled.error_count == 1
    assert throttled.provider_request_id == "5fe3ec02-af12-4381-90b3-b1a3a5c3d7a7"
    assert (throttled.input_tokens, throttled.output_tokens) == (None, None)

    assert (master.api_key_id, master.application_id_raw, master.team_id_raw) == (None, None, None)
    assert master.input_tokens == 150


def test_the_scenario_capture_has_its_expected_outcomes() -> None:
    """W6-W11: each attempt payload on its own evidence."""
    result = _parse(SCENARIOS.read_bytes(), period=DECEMBER)
    rows = {o.lineage.raw_record_locator: o for o in result.observations}
    assert [(e.record.locator, e.reason) for e in result.excluded] == [
        ("line:10", ExclusionReason.STOPPED_BEFORE_DISPATCH)
    ]
    assert result.rejections == ()
    assert len(rows) == 11

    # Retry that succeeds: a failure naming attempt 1 and a success naming attempt 3.
    assert (rows["line:1"].error_count, rows["line:1"].source_region) == (1, "us-east-1")
    assert (rows["line:2"].error_count, rows["line:2"].source_region) == (0, "us-east-1")
    assert rows["line:1"].source_record_id == rows["line:2"].source_record_id
    assert rows["line:1"].usage_observation_id != rows["line:2"].usage_observation_id
    assert json.loads(rows["line:2"].request_metadata_json)["litellm_attempted_retries"] == "2"
    # Retries exhausted: one failure.
    assert rows["line:3"].error_count == 1
    # Fallback: each attempt placed by its own deployment.
    assert (rows["line:4"].error_count, rows["line:4"].source_region) == (1, "us-east-1")
    assert (rows["line:5"].error_count, rows["line:5"].source_region) == (0, "us-west-2")
    # Reused call id: two successes, one call id, two identities.
    assert rows["line:6"].source_record_id == rows["line:7"].source_record_id
    assert rows["line:6"].usage_observation_id != rows["line:7"].usage_observation_id
    # Team metadata wins over the key's; caller fields change nothing authenticated.
    for line in (8, 9, 11, 12):
        assert rows[f"line:{line}"].application_id_raw == "team-set-app"
    assert json.loads(rows["line:11"].request_metadata_json)["declared_application_id"] == (
        "caller-declared-app"
    )
    assert "declared_application_id" not in json.loads(rows["line:12"].request_metadata_json)
    for o in rows.values():
        assert "caller-supplied" not in json.dumps(o.request_metadata_json)
        assert o.api_key_id is None or "caller" not in o.api_key_id


def test_sdk_payloads_are_not_proxy_traffic() -> None:
    """W12: an SDK payload's `model_id` is empty, so it names no deployment to place it by."""
    cases = json.loads(SDK.read_text(encoding="utf-8"))
    records = [payload for case in cases for payload in case["payloads"]]
    result = _parse(_encode(*records))
    assert result.observations == ()
    assert {(r.reason, r.field) for r in result.rejections} == {
        (RejectionReason.INVALID_FIELD, "standard_logging_object.model_id")
    }
    assert len(result.rejections) == 6


def test_key_mapping_leaves_the_metadata_application_unset() -> None:
    """W13."""
    gateway = _gateway(ApplicationIdentitySource.KEY_MAPPING)
    result = _parse(SCENARIOS.read_bytes(), period=DECEMBER, gateway=gateway)
    assert {o.application_id_raw for o in result.observations} == {None}
    assert all(o.api_key_id.startswith(f"{NAMESPACE}/") for o in result.observations)


# --- Exact epoch timestamps (W14-W16) --------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1796066847.529946", datetime(2026, 11, 30, 19, 27, 27, 529946, tzinfo=UTC)),
        ("1796066847", datetime(2026, 11, 30, 19, 27, 27, tzinfo=UTC)),
        ("1796066847.5", datetime(2026, 11, 30, 19, 27, 27, 500000, tzinfo=UTC)),
    ],
)
def test_epoch_seconds_are_converted_exactly(text, expected) -> None:
    """W14."""
    line = (FIRST.read_text(encoding="utf-8").splitlines()[0]).replace(
        '"startTime": 1796066847.529946', f'"startTime": {text}'
    )
    (observation,) = _parse(line.encode() + b"\n").observations
    assert observation.window_start == expected == observation.window_end


@pytest.mark.parametrize(
    "text",
    ["1796066847.5299461", "1.796066847e9", "-1796066847.5", '"1796066847.5"', "true", "NaN"],
)
def test_epoch_seconds_that_cannot_be_exact_are_rejected(text) -> None:
    """W15: no rounding, no exponent, no sign, no string, no boolean."""
    line = (FIRST.read_text(encoding="utf-8").splitlines()[0]).replace(
        '"startTime": 1796066847.529946', f'"startTime": {text}'
    )
    result = _parse(line.encode() + b"\n")
    ((reason, field),) = [(r.reason, r.field) for r in result.rejections]
    assert (reason, field) == (RejectionReason.INVALID_FIELD, "standard_logging_object.startTime")


def test_a_start_outside_the_period_is_excluded() -> None:
    """W16."""
    outcome = _one(_success(), period=DECEMBER)
    assert outcome.reason == ExclusionReason.OUTSIDE_BILLING_PERIOD


# --- The wrapper and the record type (W17) --------------------------------------------------


def test_the_wrapper_must_be_exact() -> None:
    """W17."""
    extra = _success() | {"note": "x"}
    _rejected(extra, RejectionReason.WRONG_RECORD_TYPE)
    bare = _slo(_success())
    _rejected(bare, RejectionReason.WRONG_RECORD_TYPE)
    mismatched = _success() | {"callback": "failure"}
    _rejected(mismatched, RejectionReason.WRONG_RECORD_TYPE, "callback")
    bad_status = _success()
    _slo(bad_status)["status"] = "partial"
    _rejected(bad_status, RejectionReason.INVALID_FIELD, "standard_logging_object.status")


# --- Placement (W18-W21) ---------------------------------------------------------------------


def test_an_undeclared_deployment_cannot_be_placed() -> None:
    """W18."""
    _rejected(
        _success(),
        RejectionReason.INVALID_FIELD,
        "standard_logging_object.model_id",
        gateway=_gateway(routed={BACKUP: ROUTED[BACKUP]}),
    )


def test_a_group_that_disagrees_with_its_deployment_is_rejected() -> None:
    """W19."""
    record = _success()
    _slo(record)["model_group"] = "claude-backup"
    _rejected(record, RejectionReason.INVALID_FIELD, "standard_logging_object.model_group")


def test_a_deployment_declared_in_another_account_is_excluded() -> None:
    """W20."""
    routed = {
        HAIKU: RoutedModel(
            model_group="claude-haiku", account_id="999999999999", region="us-east-1"
        )
    }
    outcome = _one(_success(), gateway=_gateway(routed=routed))
    assert outcome.reason == ExclusionReason.OTHER_ACCOUNT


def test_a_public_endpoint_must_name_the_declared_region() -> None:
    """W21."""
    record = _success()
    path = "/model/anthropic.claude-3-haiku-20240307-v1%3A0/converse"
    _slo(record)["api_base"] = f"https://bedrock-runtime.us-west-2.amazonaws.com{path}"
    _rejected(record, RejectionReason.INVALID_FIELD, "standard_logging_object.api_base")
    _slo(record)["api_base"] = f"https://bedrock-runtime.us-east-1.amazonaws.com{path}"
    assert _one(record).source_region == "us-east-1"
    _slo(record)["api_base"] = (
        f"https://vpce-0abc.bedrock-runtime.us-west-2.vpce.amazonaws.com{path}"
    )
    assert _one(record).source_region == "us-east-1"


# --- Support gates (W22) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "reason", "field"),
    [
        (
            lambda slo: slo.update(api_base=slo["api_base"].replace("/converse", "/invoke")),
            RejectionReason.UNSUPPORTED_ROUTE,
            "standard_logging_object.api_base",
        ),
        (
            lambda slo: slo.update(call_type="aembedding"),
            RejectionReason.UNSUPPORTED_CALL_TYPE,
            "standard_logging_object.call_type",
        ),
        (
            lambda slo: slo.update(stream=True),
            RejectionReason.UNSUPPORTED_STREAMING,
            "standard_logging_object.stream",
        ),
        (
            lambda slo: slo["model_parameters"].update(stream=True),
            RejectionReason.UNSUPPORTED_STREAMING,
            "standard_logging_object.model_parameters.stream",
        ),
        (
            lambda slo: slo.update(cache_hit=True),
            RejectionReason.UNSUPPORTED_RESPONSE_CACHE_HIT,
            "standard_logging_object.cache_hit",
        ),
    ],
    ids=["invoke-route", "embedding", "stream", "stream-parameter", "response-cache"],
)
def test_unsupported_calls_are_relevant_rejections(change, reason, field) -> None:
    """W22."""
    record = _success()
    change(_slo(record))
    _rejected(record, reason, field)


# --- Failures and refusals (W23-W27) ---------------------------------------------------------


def _throttled() -> dict:
    return copy.deepcopy(_lines(FIRST)[2])


def _refusal() -> dict:
    return copy.deepcopy(_lines(FIRST)[3])


def test_a_provider_failure_is_an_attempt_with_unknown_tokens() -> None:
    """W23."""
    record = _throttled()
    _slo(record)["prompt_tokens"] = 12  # a logged count on a failure is still not a measurement
    outcome = _one(record)
    assert (outcome.error_count, outcome.input_tokens, outcome.output_tokens) == (1, None, None)


def test_two_provider_request_ids_that_disagree_are_rejected() -> None:
    """W24."""
    record = _throttled()
    _slo(record)["hidden_params"]["additional_headers"]["x-amzn-requestid"] = "other"
    _rejected(record, RejectionReason.INVALID_FIELD)


def test_a_verified_refusal_naming_a_provider_request_contradicts_itself() -> None:
    """W25."""
    record = _refusal()
    _slo(record)["error_information"]["error_provider_request_id"] = "5fe3ec02"
    _rejected(record, RejectionReason.CONTRADICTORY_DISPATCH)


@pytest.mark.parametrize(
    "change",
    [
        lambda slo: slo.update(api_base="http://127.0.0.1:18431/model/x/converse"),
        lambda slo: slo["error_information"].update(error_class="ProxyException"),
        lambda slo: slo["error_information"].update(error_code="429"),
        lambda slo: slo["error_information"].update(
            error_class="ValueError", error_code="", error_message="something else"
        ),
    ],
    ids=["dispatched", "unlisted-class", "other-code", "other-value-error"],
)
def test_an_unverified_refusal_without_a_provider_request_is_relevant(change) -> None:
    """W26: only the two captured signatures are exclusions."""
    record = _refusal()
    change(_slo(record))
    _rejected(record, RejectionReason.FAILURE_WITHOUT_PROVIDER_REQUEST)


def test_the_authenticated_metadata_refusal_is_excluded() -> None:
    """W27."""
    refusal = _lines(SCENARIOS)[9]
    assert _one(refusal, period=DECEMBER).reason == ExclusionReason.STOPPED_BEFORE_DISPATCH


def test_a_success_without_a_provider_request_is_rejected() -> None:
    """W28."""
    record = _success()
    del _slo(record)["hidden_params"]["additional_headers"]["llm_provider-x-amzn-requestid"]
    _rejected(
        record,
        RejectionReason.MISSING_FIELD,
        "standard_logging_object.hidden_params.additional_headers.llm_provider-x-amzn-requestid",
    )


# --- Tokens (W29-W33) -------------------------------------------------------------------------


def _counts(prompt, read, write, text, completion=32) -> dict:
    record = _success()
    slo = _slo(record)
    usage = slo["metadata"]["usage_object"]
    details = usage["prompt_tokens_details"]
    slo["prompt_tokens"] = usage["prompt_tokens"] = prompt
    slo["completion_tokens"] = usage["completion_tokens"] = completion
    for name, value in (
        ("cache_read_input_tokens", read),
        ("cache_creation_input_tokens", write),
    ):
        if value is None:
            usage.pop(name, None)
        else:
            usage[name] = value
    for name, value in (
        ("cached_tokens", read),
        ("cache_creation_tokens", write),
        ("cache_write_tokens", write),
        ("text_tokens", text),
    ):
        if value is None:
            details.pop(name, None)
        else:
            details[name] = value
    return record


@pytest.mark.parametrize(
    ("logged", "expected"),
    [
        ((1240, 1000, 200, 40), (40, 1000, 200)),
        ((150, 0, 0, 150), (150, None, None)),
        ((1240, 1000, 0, 240), (240, 1000, None)),
        ((150, None, 0, 150), (None, None, None)),
        ((150, 0, 0, None), (None, None, None)),
        ((0, 0, 0, 0), (None, None, None)),
    ],
    ids=["cached", "uncached", "read-only", "read-absent", "text-absent", "all-zero"],
)
def test_input_excludes_cache_and_zero_is_unknown(logged, expected) -> None:
    """W29-W30: input is never the prompt total, and a logged 0 is never a measurement."""
    outcome = _one(_counts(*logged))
    assert (outcome.input_tokens, outcome.cache_read_tokens, outcome.cache_write_tokens) == expected


def test_counts_that_do_not_add_up_are_rejected() -> None:
    """W31."""
    _rejected(_counts(1240, 1000, 200, 50), RejectionReason.INCONSISTENT_TOKEN_COUNTS)


def test_copies_of_one_count_must_agree() -> None:
    """W32."""
    record = _success()
    _slo(record)["metadata"]["usage_object"]["completion_tokens"] = 31
    _rejected(
        record,
        RejectionReason.INCONSISTENT_TOKEN_COUNTS,
        "standard_logging_object.metadata.usage_object.completion_tokens",
    )


def test_a_zero_output_is_unknown_and_a_fraction_is_invalid() -> None:
    """W33."""
    assert _one(_counts(150, 0, 0, 150, completion=0)).output_tokens is None
    record = _success()
    line = json.dumps(record, sort_keys=True).replace(
        '"completion_tokens": 32,', '"completion_tokens": 32.0,', 1
    )
    result = _parse(line.encode() + b"\n")
    assert [r.reason for r in result.rejections] == [RejectionReason.INVALID_QUANTITY]


def test_litellm_cost_estimates_are_ignored() -> None:
    """W34."""
    record = _success()
    altered = copy.deepcopy(record)
    _slo(altered)["response_cost"] = 123
    _slo(altered)["hidden_params"]["response_cost"] = 123
    first, second = _one(record), _one(altered)
    assert first.usage_observation_id == second.usage_observation_id
    assert deduplicate_usage([first, second]).conflicts == ()


# --- Ownership (W35-W37) ----------------------------------------------------------------------


def test_a_missing_or_malformed_governed_field_gives_no_identity() -> None:
    """W35."""
    for value in (None, "", 7, " padded "):
        record = _success()
        metadata = _slo(record)["metadata"]["user_api_key_auth_metadata"]
        if value is None:
            del metadata["application_id"]
        else:
            metadata["application_id"] = value
        assert _one(record).application_id_raw is None


def test_caller_declarations_never_reject_or_authenticate() -> None:
    """W36."""
    record = _success()
    _slo(record)["metadata"]["requester_metadata"]["application_id"] = {"nested": "value"}
    outcome = _one(record)
    assert outcome.application_id_raw == "support-assistant"
    assert "declared_application_id" not in json.loads(outcome.request_metadata_json)


def test_retry_counters_are_kept_and_must_be_counts() -> None:
    """W37: kept as reported, deciding nothing; a malformed one is invalid."""
    record = _success()
    headers = _slo(record)["hidden_params"]["additional_headers"]
    headers["x-litellm-attempted-retries"] = 5
    assert json.loads(_one(record).request_metadata_json)["litellm_attempted_retries"] == "5"
    headers["x-litellm-attempted-retries"] = "two"
    _rejected(record, RejectionReason.INVALID_FIELD)


# --- Attempt identity, replays, splits and order (W38-W41) -----------------------------------


def test_the_identity_is_namespace_call_id_and_provider_request() -> None:
    """W38."""
    outcome = _one(_success())
    assert outcome.usage_observation_id == litellm_usage_id(
        gateway_deployment_id=NAMESPACE,
        gateway_event_id='["b3086b51-3616-483f-aed7-bdfe380eab5f","62eb5956-9cd4-4cd0-9b2b-83a3d9554566"]',
    )
    other = _one(_success(), gateway=_gateway(namespace="other-proxy"))
    assert other.usage_observation_id != outcome.usage_observation_id


def _payload(observation):
    return {k: v for k, v in vars(observation).items() if k not in ("lineage",)}


def test_splitting_and_reordering_files_changes_only_lineage() -> None:
    """W39."""
    lines = SCENARIOS.read_bytes().splitlines(keepends=True)
    whole = _parse(b"".join(lines), period=DECEMBER)
    files = ("a.jsonl", "b.jsonl")
    first = _parse(b"".join(reversed(lines[:5])), period=DECEMBER, files=files, file="a.jsonl")
    second = _parse(b"".join(reversed(lines[5:])), period=DECEMBER, files=files, file="b.jsonl")
    split = [*first.observations, *second.observations]

    def key(o):
        return o.usage_observation_id

    assert sorted(map(key, split)) == sorted(map(key, whole.observations))
    by_id = {o.usage_observation_id: _payload(o) for o in whole.observations}
    assert all(_payload(o) == by_id[o.usage_observation_id] for o in split)
    assert len(first.excluded) + len(second.excluded) == 1


def test_a_line_delivered_twice_is_a_replay() -> None:
    """W40."""
    line = FIRST.read_bytes().splitlines(keepends=True)[0]
    files = ("a.jsonl", "b.jsonl")
    a = _parse(line, files=files, file="a.jsonl").observations
    b = _parse(line, files=files, file="b.jsonl").observations
    result = deduplicate_usage([*a, *b])
    assert (len(result.accepted), len(result.replays), result.conflicts) == (1, 1, ())


def test_one_identity_with_different_content_is_a_conflict() -> None:
    """W41: the same call id and provider request id, different counts."""
    changed = _counts(160, 0, 0, 160)
    result = deduplicate_usage([_one(_success()), _one(changed)])
    assert len(result.conflicts) == 1 and result.accepted == ()


# --- Review fixes: exact arithmetic and field-specific rejections (W49-W52) ------------------


def _line_with(field: str, text: str) -> bytes:
    """Line 1 of the first capture with one payload member's JSON text replaced."""
    record = _success()
    _slo(record)[field] = "__VALUE__"
    return json.dumps(record, sort_keys=True).replace('"__VALUE__"', text).encode() + b"\n"


def test_epoch_conversion_ignores_the_decimal_context() -> None:
    """W49: the same instant under low precision with rounding trapped; context untouched."""
    from decimal import Inexact, Rounded, getcontext, localcontext

    expected = datetime(2026, 11, 30, 19, 27, 27, 529946, tzinfo=UTC)
    with localcontext() as context:
        context.prec = 3
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        before = (context.prec, dict(context.traps), dict(context.flags), context.rounding)
        (observation,) = _parse(_line_with("startTime", "1796066847.529946")).observations
        assert observation.window_start == expected
        after = (getcontext().prec, dict(getcontext().traps), dict(getcontext().flags))
        assert after == before[:3] and getcontext().rounding == before[3]
    (observation,) = _parse(_line_with("startTime", "1796066847.529946")).observations
    assert observation.window_start == expected


@pytest.mark.parametrize("text", ["253402300800", "253402300800.000001", "9" * 5000 + ".5"])
def test_an_epoch_beyond_the_last_timestamp_is_an_invalid_field(text) -> None:
    """W50: rejected on the field, never raised."""
    result = _parse(_line_with("startTime", text))
    assert [(r.reason, r.field) for r in result.rejections] == [
        (RejectionReason.INVALID_FIELD, "standard_logging_object.startTime")
    ]


def test_an_integer_too_long_for_json_is_an_unreadable_record() -> None:
    """W50: Python's JSON reader refuses an integer literal of 5,000 digits outright."""
    result = _parse(_line_with("startTime", "9" * 5000))
    assert [r.reason for r in result.rejections] == [RejectionReason.UNREADABLE_RECORD]


def test_the_last_representable_epoch_is_a_valid_timestamp() -> None:
    """W50: 253402300799.999999 is 9999-12-31T23:59:59.999999Z, outside the period."""
    result = _parse(_line_with("startTime", "253402300799.999999"))
    assert [r.reason for r in result.excluded] == [ExclusionReason.OUTSIDE_BILLING_PERIOD]


@pytest.mark.parametrize("value", ["http://[invalid/converse", "https://[::1/model/x/converse"])
def test_a_malformed_api_base_is_an_invalid_field(value) -> None:
    """W51."""
    record = _success()
    _slo(record)["api_base"] = value
    _rejected(record, RejectionReason.INVALID_FIELD, "standard_logging_object.api_base")


def test_invalid_values_cost_completeness_and_spare_their_neighbours() -> None:
    """W52."""
    from ai_cost_intelligence.normalization.parsers.records import usage_source_complete

    good = FIRST.read_bytes().splitlines(keepends=True)[0]
    late = _line_with("startTime", "253402300800")
    malformed = _line_with("api_base", '"http://[invalid/converse"')
    result = _parse(late + good + malformed)
    assert [o.lineage.raw_record_locator for o in result.observations] == ["line:2"]
    assert [(r.record.locator, r.field) for r in result.rejections] == [
        ("line:1", "standard_logging_object.startTime"),
        ("line:3", "standard_logging_object.api_base"),
    ]
    source = UsageSourceDeclaration(
        source_id="gateway",
        profile=LITELLM_PAYLOAD_PROFILE,
        files=("gw.jsonl",),
        declared_complete=True,
        gateway=_gateway(),
    )
    assert usage_source_complete(source, (result,)) is False
