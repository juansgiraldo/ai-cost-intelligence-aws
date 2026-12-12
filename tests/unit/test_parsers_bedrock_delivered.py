"""Parse Bedrock invocation logs in the gzip-compressed form Bedrock delivers to Amazon S3.

The committed AWS sample file is the evidence for this packaging. Records built in code
reuse its scope and field layout, and every compressed file is built with a fixed
modification time, so the tests are deterministic.
"""

import gzip
import json
import zlib
from dataclasses import fields, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import bedrock_usage_id
from ai_cost_intelligence.normalization.parsers import (
    ExclusionReason,
    RejectionReason,
    UsageParseResult,
    parse_bedrock_invocation_log,
    parse_bedrock_model_invocation_log,
    usage_source_complete,
)
from ai_cost_intelligence.scenario.catalog import CatalogModel, ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    UsageSourceDeclaration,
)

SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "source-samples"
    / "bedrock"
    / "aws-samples-log-lake-20250618T191959438Z.json.gz"
)
SAMPLE_SHA256 = "6c52561ffb324d500f56323fd5795141f070c9f661f19080c2380a8d78353a89"
PROFILE = BEDROCK_MODEL_INVOCATION_LOG_PROFILE
FILE = "logs/AWSLogs/111111111111/BedrockModelInvocationLogs/us-east-1/2025/06/18/19/sample.json.gz"
PLAIN_FILE = "logs/decompressed/sample.jsonl"
ACCOUNT = "111111111111"
PROFILE_ARN = (
    "arn:aws:bedrock:us-east-1:111111111111:inference-profile/"
    "us.anthropic.claude-3-7-sonnet-20250219-v1:0"
)
AS_OF = datetime(2025, 7, 3, tzinfo=UTC)
SCOPE = BillingScope(
    provider="aws",
    channel="bedrock",
    payer_account_id=ACCOUNT,
    source_account_id=ACCOUNT,
    billing_period_start=datetime(2025, 6, 1, tzinfo=UTC),
    billing_period_end=datetime(2025, 7, 1, tzinfo=UTC),
)
EMPTY_CATALOG = ModelCatalog(profile="test-catalog", catalog_version="1", synthetic=True, models=())


def _catalog(*provider_model_ids: str) -> ModelCatalog:
    model = CatalogModel(
        canonical_model_id="claude-3-7-sonnet",
        provider="aws",
        channel="bedrock",
        model_channel_id="aws-bedrock-claude-3-7-sonnet",
        provider_model_ids=provider_model_ids,
        gateway_model_names=(),
        billing_usage_types=(),
    )
    return ModelCatalog(
        profile="test-catalog", catalog_version="1", synthetic=True, models=(model,)
    )


def _source(*files: str, profile: str = PROFILE) -> UsageSourceDeclaration:
    return UsageSourceDeclaration(
        source_id="bedrock-delivered-logs",
        profile=profile,
        files=files or (FILE,),
        declared_complete=True,
    )


def _parse(
    data: bytes, *, file: str = FILE, catalog: ModelCatalog = EMPTY_CATALOG
) -> UsageParseResult:
    return parse_bedrock_model_invocation_log(
        data, source=_source(file), file=file, scope=SCOPE, as_of=AS_OF, catalog=catalog
    )


def _gzip(content: bytes, *, level: int = 9) -> bytes:
    return gzip.compress(content, compresslevel=level, mtime=0)


def _sample_records() -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(SAMPLE.read_bytes()).splitlines()]


def _record(**changes: object) -> dict:
    """The sample's first record with dotted fields (written with `__`) replaced or removed."""
    record = _sample_records()[0]
    for path, value in changes.items():
        *parents, name = path.split("__")
        node = record
        for part in parents:
            node = node[part]
        if value is DELETE:
            node.pop(name, None)
        else:
            node[name] = value
    return record


DELETE = object()


def _lines(*records: dict | bytes) -> bytes:
    return b"".join(
        (row if isinstance(row, bytes) else json.dumps(row).encode()) + b"\n" for row in records
    )


def _business(observation: UsageObservation) -> dict[str, object]:
    """Every field of an observation except its lineage."""
    return {
        field.name: getattr(observation, field.name)
        for field in fields(observation)
        if field.name != "lineage"
    }


def _only_rejection(result: UsageParseResult):
    assert not result.observations
    assert not result.excluded
    assert len(result.rejections) == 1
    return result.rejections[0]


# --- The committed AWS sample ------------------------------------------------------------


def test_the_sample_file_is_the_committed_evidence():
    assert sha256(SAMPLE.read_bytes()).hexdigest() == SAMPLE_SHA256


def test_the_compressed_sample_is_read_record_by_record():
    result = _parse(SAMPLE.read_bytes())

    assert result.profile == PROFILE
    assert not result.rejections
    assert not result.excluded
    assert [o.provider_request_id for o in result.observations] == [
        "f1b169e0-f596-4749-b13d-05c4b2569f1f",
        "e2568f19-826a-44fc-9e7f-41749565269b",
    ]
    assert usage_source_complete(_source(), [result])

    first = result.observations[0]
    assert first.observation_source == ObservationSource.CLOUD_INVOCATION_LOG
    assert first.observation_grain == ObservationGrain.REQUEST
    assert first.window_start == first.window_end == datetime(2025, 6, 18, 19, 18, 59, tzinfo=UTC)
    assert (first.source_account_id, first.source_region) == (ACCOUNT, "us-east-1")
    assert first.operation == "InvokeModel"
    assert first.provider_model_id == PROFILE_ARN
    assert first.caller_identity_arn.startswith("arn:aws:sts::111111111111:assumed-role/")
    assert (first.input_tokens, first.output_tokens) == (434, 107)
    assert first.request_count == 1
    assert first.request_metadata_json is None


def test_the_compressed_sample_has_the_business_records_of_its_decompressed_lines():
    """Reading the gzip file equals reading its decompressed content under the same rules."""
    compressed = _parse(SAMPLE.read_bytes())
    plain = parse_bedrock_invocation_log(
        gzip.decompress(SAMPLE.read_bytes()),
        source=_source(PLAIN_FILE, profile=BEDROCK_INVOCATION_LOG_PROFILE),
        file=PLAIN_FILE,
        scope=SCOPE,
        as_of=AS_OF,
        catalog=EMPTY_CATALOG,
    )

    assert not plain.rejections
    assert [_business(o) for o in compressed.observations] == [
        _business(o) for o in plain.observations
    ]
    # The records are the same lines: only the file and the profile in the lineage differ.
    for gz, text in zip(compressed.observations, plain.observations, strict=True):
        assert gz.lineage == replace(
            text.lineage, raw_object_uri=FILE, source_schema_version=PROFILE
        )


def test_lineage_names_the_compressed_file_and_the_decompressed_line():
    data = SAMPLE.read_bytes()
    lines = gzip.decompress(data).split(b"\n")
    result = _parse(data)

    for number, observation in enumerate(result.observations, start=1):
        lineage = observation.lineage
        assert lineage.raw_batch_id == "bedrock-delivered-logs"
        assert lineage.raw_object_uri == FILE
        assert lineage.raw_record_locator == f"line:{number}"
        assert lineage.raw_record_hash == sha256(lines[number - 1]).hexdigest()
        assert lineage.source_schema_version == PROFILE
        assert lineage.ingested_at == AS_OF
        assert observation.normalized_at == AS_OF


def test_inference_region_is_not_read_as_a_routing_type():
    records = _sample_records()
    assert {record["inferenceRegion"] for record in records} == {"us-west-2"}

    for observation in _parse(SAMPLE.read_bytes()).observations:
        assert observation.routing_type is None
        assert observation.source_region == "us-east-1"


def test_cache_counts_the_sample_does_not_carry_stay_unknown():
    for observation in _parse(SAMPLE.read_bytes()).observations:
        assert observation.cache_read_tokens is None
        assert observation.cache_write_tokens is None


# --- Identity ----------------------------------------------------------------------------


def test_observation_identity_is_the_invocation_not_the_packaging():
    data = SAMPLE.read_bytes()
    content = gzip.decompress(data)
    recompressed = _gzip(content, level=1)
    assert recompressed != data

    first = _parse(data)
    again = _parse(data)
    redelivered = _parse(recompressed)

    expected = [
        bedrock_usage_id(account_id=ACCOUNT, region="us-east-1", request_id=o.provider_request_id)
        for o in first.observations
    ]
    assert [o.usage_observation_id for o in first.observations] == expected
    assert again == first
    assert [o.usage_observation_id for o in redelivered.observations] == expected
    # The record hashes are of the decompressed lines, so they survive recompression.
    assert [o.lineage.raw_record_hash for o in redelivered.observations] == [
        o.lineage.raw_record_hash for o in first.observations
    ]


# --- Packaging ---------------------------------------------------------------------------


def _many_records(count: int) -> bytes:
    records = []
    for index in range(count):
        record = _record(requestId=f"00000000-0000-4000-8000-{index:012d}")
        record["input"]["inputBodyJson"] = {"padding": "x" * 200}
        records.append(record)
    return _lines(*records)


def _truncated_after_complete_lines() -> bytes:
    """A truncated gzip file whose readable part already holds complete records."""
    data = _gzip(_many_records(200))
    cut = len(data) // 2
    prefix = zlib.decompressobj(wbits=31).decompress(data[:cut])
    assert prefix.count(b"\n") >= 10
    return data[:cut]


def _flip(data: bytes, position: int) -> bytes:
    changed = bytearray(data)
    changed[position] ^= 0xFF
    return bytes(changed)


DAMAGED = {
    "empty file": b"",
    "uncompressed JSON Lines": _lines(_record()),
    "truncated in the middle": SAMPLE.read_bytes()[: len(SAMPLE.read_bytes()) // 2],
    "truncated trailer": SAMPLE.read_bytes()[:-4],
    "header only": SAMPLE.read_bytes()[:10],
    "corrupt compressed data": _flip(SAMPLE.read_bytes(), len(SAMPLE.read_bytes()) // 2),
    "wrong CRC": _flip(SAMPLE.read_bytes(), len(SAMPLE.read_bytes()) - 8),
    "wrong length": _flip(SAMPLE.read_bytes(), len(SAMPLE.read_bytes()) - 1),
    "bytes after the last member": SAMPLE.read_bytes() + b"garbage",
}


@pytest.mark.parametrize("data", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_file_that_is_not_a_complete_gzip_file_is_one_relevant_rejection(data):
    result = _parse(data)

    rejection = _only_rejection(result)
    assert rejection.reason == RejectionReason.UNREADABLE_FILE
    assert rejection.field is None
    assert rejection.record.locator == "file"
    assert rejection.record.file == FILE
    assert rejection.record.record_hash == sha256(data).hexdigest()
    assert rejection.detail.endswith("no record of the file can be read")
    assert not usage_source_complete(_source(), [result])


def test_a_truncated_file_never_yields_the_records_that_happen_to_decompress():
    result = _parse(_truncated_after_complete_lines())

    assert _only_rejection(result).reason == RejectionReason.UNREADABLE_FILE
    assert "truncated" in result.rejections[0].detail


def test_the_rejection_names_the_kind_of_damage():
    data = SAMPLE.read_bytes()
    assert "not gzip-compressed" in _only_rejection(_parse(_lines(_record()))).detail
    assert "truncated" in _only_rejection(_parse(data[:-4])).detail
    assert "corrupt" in _only_rejection(_parse(_flip(data, len(data) - 8))).detail


def test_concatenated_gzip_members_are_one_file():
    """RFC 1952 allows a file of several members; lines are numbered across them."""
    first, second = _record(), _record(requestId="00000000-0000-4000-8000-000000000002")
    data = _gzip(_lines(first)) + _gzip(_lines(second))

    result = _parse(data)

    assert not result.rejections
    assert [o.lineage.raw_record_locator for o in result.observations] == ["line:1", "line:2"]


def test_zero_padding_after_the_last_member_is_ignored():
    result = _parse(SAMPLE.read_bytes() + b"\0" * 16)

    assert not result.rejections
    assert len(result.observations) == 2


def test_an_empty_compressed_file_has_no_records():
    result = _parse(_gzip(b""))

    assert result.records == 0
    assert usage_source_complete(_source(), [result])


def test_the_last_line_needs_no_terminator_and_blank_lines_are_counted():
    content = _lines(_record()) + b"\r\n" + json.dumps(_record(requestId="r-2")).encode()

    result = _parse(_gzip(content))

    assert not result.rejections
    assert [o.lineage.raw_record_locator for o in result.observations] == ["line:1", "line:3"]


# --- Records inside an intact file -------------------------------------------------------


def test_a_malformed_record_rejects_only_its_line_and_costs_completeness():
    content = _lines(_record(), b"{not json", b"\xff\xfe", _record(requestId="r-4"))

    result = _parse(_gzip(content))

    assert [o.provider_request_id for o in result.observations] == [
        "f1b169e0-f596-4749-b13d-05c4b2569f1f",
        "r-4",
    ]
    assert [(r.record.locator, r.reason) for r in result.rejections] == [
        ("line:2", RejectionReason.UNREADABLE_RECORD),
        ("line:3", RejectionReason.UNREADABLE_RECORD),
    ]
    assert result.rejections[0].record.record_hash == sha256(b"{not json").hexdigest()
    assert not usage_source_complete(_source(), [result])


@pytest.mark.parametrize(
    ("record", "reason", "field"),
    [
        (_record(accountId=DELETE), RejectionReason.MISSING_FIELD, "accountId"),
        (_record(timestamp="18 June 2025"), RejectionReason.INVALID_FIELD, "timestamp"),
        (_record(requestId=DELETE), RejectionReason.MISSING_FIELD, "requestId"),
        (
            _record(input__inputTokenCount=-1),
            RejectionReason.INVALID_QUANTITY,
            "input.inputTokenCount",
        ),
        (
            _record(input__inputTokenCount=4.0),
            RejectionReason.INVALID_QUANTITY,
            "input.inputTokenCount",
        ),
        (_record(schemaType="Other"), RejectionReason.WRONG_RECORD_TYPE, "schemaType"),
    ],
)
def test_the_synthetic_profile_field_rules_apply(record, reason, field):
    rejection = _only_rejection(_parse(_gzip(_lines(record))))

    assert (rejection.reason, rejection.field) == (reason, field)


@pytest.mark.parametrize("version", ["2.0", "1", 1.0, None])
def test_an_unsupported_record_version_is_a_relevant_rejection(version):
    record = _record(schemaVersion=DELETE) if version is None else _record(schemaVersion=version)

    rejection = _only_rejection(_parse(_gzip(_lines(record))))

    assert rejection.reason == RejectionReason.UNSUPPORTED_FORMAT_VERSION
    assert rejection.field == "schemaVersion"


def test_a_record_proved_out_of_scope_is_excluded():
    other_account = _record(accountId="222222222222")
    earlier = _record(timestamp="2025-05-31T23:59:59Z")

    result = _parse(_gzip(_lines(other_account, earlier)))

    assert [row.reason for row in result.excluded] == [
        ExclusionReason.OTHER_ACCOUNT,
        ExclusionReason.OUTSIDE_BILLING_PERIOD,
    ]
    assert usage_source_complete(_source(), [result])


# --- Measurements --------------------------------------------------------------------------


def test_absent_and_null_measurements_stay_unknown():
    """Absent cache counts are not a cached invocation, and stay unknown rather than zero."""
    absent = _record(input__inputTokenCount=DELETE, output__outputTokenCount=DELETE)
    null = _record(
        requestId="r-2",
        input__inputTokenCount=None,
        output__outputTokenCount=None,
        input__cacheReadInputTokenCount=None,
        input__cacheWriteInputTokenCount=None,
    )

    result = _parse(_gzip(_lines(absent, null)))

    assert not result.rejections
    for observation in result.observations:
        assert observation.input_tokens is None
        assert observation.output_tokens is None
        assert observation.cache_read_tokens is None
        assert observation.cache_write_tokens is None


def test_explicit_zero_measurements_stay_zero():
    """Zero cache counts are not a cached invocation, so the record is accepted."""
    record = _record(
        input__inputTokenCount=0,
        output__outputTokenCount=0,
        input__cacheReadInputTokenCount=0,
        input__cacheWriteInputTokenCount=0,
    )

    (observation,) = _parse(_gzip(_lines(record))).observations

    assert observation.input_tokens == 0
    assert observation.output_tokens == 0
    assert observation.cache_read_tokens == 0
    assert observation.cache_write_tokens == 0


CACHED = {
    "cache read": {"input__cacheReadInputTokenCount": 1000},
    "cache write": {"input__cacheWriteInputTokenCount": 200},
    "cache read and write": {
        "input__cacheReadInputTokenCount": 1000,
        "input__cacheWriteInputTokenCount": 200,
    },
    "cache write with a zero read": {
        "input__cacheReadInputTokenCount": 0,
        "input__cacheWriteInputTokenCount": 1,
    },
}


@pytest.mark.parametrize("counts", CACHED.values(), ids=CACHED.keys())
def test_a_cached_invocation_is_a_relevant_rejection(counts):
    """Whether the logged input count includes cached tokens is unverified, so no price."""
    result = _parse(_gzip(_lines(_record(input__inputTokenCount=40, **counts))))

    rejection = _only_rejection(result)
    assert rejection.reason == RejectionReason.UNSUPPORTED_CACHED_INVOCATION
    positive = next(path for path, value in counts.items() if value > 0)
    assert rejection.field == positive.replace("__", ".")
    assert "cached input tokens" in rejection.detail
    assert "not been verified" in rejection.detail
    assert not usage_source_complete(_source(), [result])


def test_a_cached_invocation_rejects_only_its_own_line():
    cached = _record(requestId="r-2", input__cacheReadInputTokenCount=1000)

    result = _parse(_gzip(_lines(_record(), cached)))

    assert [o.provider_request_id for o in result.observations] == [
        "f1b169e0-f596-4749-b13d-05c4b2569f1f"
    ]
    assert [(r.record.locator, r.reason) for r in result.rejections] == [
        ("line:2", RejectionReason.UNSUPPORTED_CACHED_INVOCATION)
    ]


def test_a_cached_invocation_proved_out_of_scope_is_excluded_first():
    other_account = _record(accountId="222222222222", input__cacheReadInputTokenCount=1000)
    earlier = _record(timestamp="2025-05-31T23:59:59Z", input__cacheWriteInputTokenCount=200)

    result = _parse(_gzip(_lines(other_account, earlier)))

    assert [row.reason for row in result.excluded] == [
        ExclusionReason.OTHER_ACCOUNT,
        ExclusionReason.OUTSIDE_BILLING_PERIOD,
    ]
    assert not result.rejections
    assert usage_source_complete(_source(), [result])


def test_an_invalid_cache_count_is_still_an_invalid_quantity():
    rejection = _only_rejection(_parse(_gzip(_lines(_record(input__cacheReadInputTokenCount=-5)))))

    assert rejection.reason == RejectionReason.INVALID_QUANTITY
    assert rejection.field == "input.cacheReadInputTokenCount"


def test_the_synthetic_profile_still_accepts_cache_counts():
    data = _lines(_record(input__cacheReadInputTokenCount=1000))

    (observation,) = parse_bedrock_invocation_log(
        data,
        source=_source(PLAIN_FILE, profile=BEDROCK_INVOCATION_LOG_PROFILE),
        file=PLAIN_FILE,
        scope=SCOPE,
        as_of=AS_OF,
        catalog=EMPTY_CATALOG,
    ).observations

    assert observation.cache_read_tokens == 1000


# --- Models -------------------------------------------------------------------------------


def test_a_full_inference_profile_arn_resolves_only_when_the_catalog_lists_it():
    listed = _parse(SAMPLE.read_bytes(), catalog=_catalog(PROFILE_ARN))
    only_profile_id = _parse(
        SAMPLE.read_bytes(), catalog=_catalog("us.anthropic.claude-3-7-sonnet-20250219-v1:0")
    )

    for observation in listed.observations:
        assert observation.canonical_model_id == "claude-3-7-sonnet"
        assert observation.model_channel_id == "aws-bedrock-claude-3-7-sonnet"
    # The ARN is never taken apart to find a listed id inside it.
    for observation in only_profile_id.observations:
        assert observation.provider_model_id == PROFILE_ARN
        assert observation.canonical_model_id is None
        assert observation.model_channel_id is None
    assert not only_profile_id.rejections


@pytest.mark.parametrize(
    "model_id",
    [
        "us.anthropic.claude-3-7-sonnet-20250219-v1:0",
        "anthropic.claude-3-7-sonnet-20250219-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-7-sonnet-20250219-v1:0",
        "arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/a1b2c3d4e5f6",
    ],
)
def test_each_model_id_form_resolves_through_its_own_catalog_entry(model_id):
    record = _record(modelId=model_id)

    (listed,) = _parse(_gzip(_lines(record)), catalog=_catalog(model_id)).observations
    (unlisted,) = _parse(_gzip(_lines(record))).observations

    assert listed.canonical_model_id == "claude-3-7-sonnet"
    assert unlisted.canonical_model_id is None
    assert unlisted.provider_model_id == model_id


# --- Failed invocations ------------------------------------------------------------------


def test_a_record_reporting_a_failure_is_a_relevant_rejection():
    rejection = _only_rejection(_parse(_gzip(_lines(_record(errorCode="ThrottlingException")))))

    assert rejection.reason == RejectionReason.UNSUPPORTED_FAILURE_RECORD
    assert rejection.field == "errorCode"
    assert '"ThrottlingException"' in rejection.detail


def test_a_null_error_code_is_not_a_failure():
    (observation,) = _parse(_gzip(_lines(_record(errorCode=None)))).observations

    assert observation.input_tokens == 434


def test_a_failure_proved_out_of_scope_is_excluded_first():
    record = _record(errorCode="ThrottlingException", accountId="222222222222")

    result = _parse(_gzip(_lines(record)))

    assert [row.reason for row in result.excluded] == [ExclusionReason.OTHER_ACCOUNT]
    assert not result.rejections


def test_the_synthetic_profile_still_ignores_error_codes():
    data = _lines(_record(errorCode="ThrottlingException"))

    result = parse_bedrock_invocation_log(
        data,
        source=_source(PLAIN_FILE, profile=BEDROCK_INVOCATION_LOG_PROFILE),
        file=PLAIN_FILE,
        scope=SCOPE,
        as_of=AS_OF,
        catalog=EMPTY_CATALOG,
    )

    assert not result.rejections
    assert len(result.observations) == 1


def test_the_synthetic_profile_still_reads_a_gzip_file_as_unreadable_lines():
    result = parse_bedrock_invocation_log(
        SAMPLE.read_bytes(),
        source=_source(PLAIN_FILE, profile=BEDROCK_INVOCATION_LOG_PROFILE),
        file=PLAIN_FILE,
        scope=SCOPE,
        as_of=AS_OF,
        catalog=EMPTY_CATALOG,
    )

    assert not result.observations
    assert {row.reason for row in result.rejections} == {RejectionReason.UNREADABLE_RECORD}


# --- Declarations --------------------------------------------------------------------------


def test_the_file_must_belong_to_a_source_of_this_profile():
    data = SAMPLE.read_bytes()
    with pytest.raises(ValueError, match="has profile"):
        parse_bedrock_model_invocation_log(
            data,
            source=_source(profile=BEDROCK_INVOCATION_LOG_PROFILE),
            file=FILE,
            scope=SCOPE,
            as_of=AS_OF,
            catalog=EMPTY_CATALOG,
        )
    with pytest.raises(ValueError, match="is not a file"):
        parse_bedrock_model_invocation_log(
            data,
            source=_source(),
            file="other.json.gz",
            scope=SCOPE,
            as_of=AS_OF,
            catalog=EMPTY_CATALOG,
        )
    # The same checks apply when the file cannot be decompressed.
    with pytest.raises(ValueError, match="has profile"):
        parse_bedrock_model_invocation_log(
            b"",
            source=_source(profile=BEDROCK_INVOCATION_LOG_PROFILE),
            file=FILE,
            scope=SCOPE,
            as_of=AS_OF,
            catalog=EMPTY_CATALOG,
        )
