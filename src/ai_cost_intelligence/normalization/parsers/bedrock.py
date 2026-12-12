"""Parse Bedrock model invocation logs into provider-side usage observations.

Two profiles share one set of field rules. The synthetic profile reads uncompressed
JSON Lines. The delivered-log profile reads the gzip-compressed, newline-delimited files
that Bedrock writes to Amazon S3, and additionally refuses the records whose meaning has
not been verified: those that report a failed invocation, and those that report cached
input tokens. In both, each line is one invocation, and an accepted line becomes one
request-grain observation from the cloud invocation log, the primary evidence when it is
later consolidated with gateway events for the same request.
"""

from datetime import datetime

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import bedrock_usage_id
from ai_cost_intelligence.normalization.parsers.records import (
    FileUnreadable,
    RecordRejected,
    RejectionReason,
    UsageParseResult,
    attempt,
    compact_json,
    exclude_outside_scope,
    gzip_content,
    known,
    member,
    optional_text,
    parse_usage_lines,
    required_account,
    required_text,
    required_timestamp,
    string_map,
    token_count,
    unreadable_usage_file,
)
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    UsageSourceDeclaration,
)
from ai_cost_intelligence.scenario.json_input import describe

PROFILE = BEDROCK_INVOCATION_LOG_PROFILE
DELIVERED_PROFILE = BEDROCK_MODEL_INVOCATION_LOG_PROFILE
SCHEMA_TYPE = "ModelInvocationLog"
SCHEMA_VERSION = "1.0"


def parse_bedrock_invocation_log(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageParseResult:
    """Parse one invocation log file of a usage source.

    `file` is the scenario-relative path the source declares, and `as_of` becomes every
    record's ingestion and normalization time. Model identifiers resolve through the
    catalog, and an unlisted one leaves the canonical model unknown.
    """

    def read(record: dict[str, object], record_lineage: RawLineage) -> UsageObservation:
        return _observation(
            record,
            record_lineage,
            scope=scope,
            as_of=as_of,
            catalog=catalog,
            unverified_records_allowed=True,
        )

    return parse_usage_lines(
        data, source=source, file=file, profile=PROFILE, scope=scope, as_of=as_of, read=read
    )


def parse_bedrock_model_invocation_log(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageParseResult:
    """Parse one invocation log file as Bedrock delivers it to Amazon S3.

    `data` is the file's exact bytes, which must be a complete gzip file, and lineage names
    that compressed file as the source declares it. Its decompressed content is read as
    JSON Lines under the synthetic profile's field rules: each locator numbers a line of
    the decompressed content, and each record hash is taken over that line's decompressed
    bytes. A file that cannot be decompressed whole becomes a single relevant rejection, so
    no record is accepted from a truncated or corrupt file.

    Two kinds of record are relevant rejections, because no example of either has been
    verified and their token counts cannot be interpreted: a record whose `errorCode` is
    present and not null, and a record with a positive cache-read or cache-write count.
    For a cached request it is unknown whether the logged input count includes the cached
    tokens, so pricing it could count them twice. Explicit zero cache counts, and absent
    or null ones, are read as for the synthetic profile.
    """
    try:
        content = gzip_content(data)
    except FileUnreadable as unreadable:
        return unreadable_usage_file(
            data,
            source=source,
            file=file,
            profile=DELIVERED_PROFILE,
            scope=scope,
            detail=unreadable.detail,
        )

    def read(record: dict[str, object], record_lineage: RawLineage) -> UsageObservation:
        return _observation(
            record,
            record_lineage,
            scope=scope,
            as_of=as_of,
            catalog=catalog,
            unverified_records_allowed=False,
        )

    return parse_usage_lines(
        content,
        source=source,
        file=file,
        profile=DELIVERED_PROFILE,
        scope=scope,
        as_of=as_of,
        read=read,
    )


def _observation(
    record: dict[str, object],
    record_lineage: RawLineage,
    *,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
    unverified_records_allowed: bool,
) -> UsageObservation:
    schema_type = member(record, "schemaType")
    if schema_type != SCHEMA_TYPE:
        found = "it is missing" if schema_type is None else f"not {describe(schema_type)}"
        raise RecordRejected(
            RejectionReason.WRONG_RECORD_TYPE, "schemaType", f"must be {SCHEMA_TYPE!r}, {found}"
        )
    # A record in another format version cannot be read with this version's field rules.
    schema_version = member(record, "schemaVersion")
    if schema_version != SCHEMA_VERSION:
        found = "it is missing" if schema_version is None else f"not {describe(schema_version)}"
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_FORMAT_VERSION,
            "schemaVersion",
            f"must be {SCHEMA_VERSION!r}, {found}",
        )

    # Valid scope fields can prove the record out of scope even when others are unreadable.
    account = attempt(lambda: required_account(record, "accountId"))
    event_time = attempt(lambda: required_timestamp(record, "timestamp"))
    exclude_outside_scope(scope, account=account, event_time=event_time)

    if not unverified_records_allowed:
        _refuse_unverified(record)

    account_id = known(account)
    time = known(event_time)
    region = required_text(record, "region")
    request_id = required_text(record, "requestId")

    model_id = optional_text(record, "modelId")
    model = None if model_id is None else catalog.for_provider_model_id(model_id)

    metadata = member(record, "requestMetadata")
    metadata_json = (
        None if metadata is None else compact_json(string_map(metadata, "requestMetadata"))
    )

    return UsageObservation(
        usage_observation_id=bedrock_usage_id(
            account_id=account_id, region=region, request_id=request_id
        ),
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=time,
        window_end=time,
        provider="aws",
        channel="bedrock",
        lineage=record_lineage,
        normalized_at=as_of,
        source_account_id=account_id,
        source_region=region,
        operation=optional_text(record, "operation"),
        provider_request_id=request_id,
        caller_identity_arn=optional_text(record, "identity.arn"),
        request_metadata_json=metadata_json,
        provider_model_id=model_id,
        canonical_model_id=None if model is None else model.canonical_model_id,
        model_channel_id=None if model is None else model.model_channel_id,
        request_count=1,
        input_tokens=token_count(record, "input.inputTokenCount"),
        output_tokens=token_count(record, "output.outputTokenCount"),
        cache_read_tokens=token_count(record, "input.cacheReadInputTokenCount"),
        cache_write_tokens=token_count(record, "input.cacheWriteInputTokenCount"),
        source_record_id=request_id,
    )


CACHE_COUNT_FIELDS = ("input.cacheReadInputTokenCount", "input.cacheWriteInputTokenCount")


def _refuse_unverified(record: dict[str, object]) -> None:
    """Reject a record of a kind whose logged meaning has not been verified.

    Called only once exclusion has been judged, so a record proved out of scope is still
    excluded. A cache count that is absent, null or zero passes, keeping its own meaning;
    an invalid one is left to the ordinary token-count rule.
    """
    error_code = member(record, "errorCode")
    if error_code is not None:
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_FAILURE_RECORD,
            "errorCode",
            f"the record reports a failed invocation ({describe(error_code)}); failed-call "
            "records are not supported, because how Bedrock logs them has not been verified",
        )
    for field in CACHE_COUNT_FIELDS:
        count = token_count(record, field)
        if count is not None and count > 0:
            raise RecordRejected(
                RejectionReason.UNSUPPORTED_CACHED_INVOCATION,
                field,
                f"the record reports {count} cached input tokens; cached invocations are not "
                "supported, because it has not been verified whether the logged input token "
                "count includes cached tokens, so the request could not be priced reliably",
            )
