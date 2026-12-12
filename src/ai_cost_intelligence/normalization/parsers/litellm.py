"""Parse synthetic LiteLLM gateway events into gateway-side usage observations.

Each line is one completed gateway call. An accepted Bedrock call becomes one request-grain
observation from the gateway. It corroborates the provider's invocation log for the same
request and never replaces it: the two stay separate observations, and consolidation pairs
them.

A failed call is excluded only when the gateway states that it stopped the call before
dispatching it. The absence of a provider request id does not prove that, because the
provider may still have processed and billed a call whose response the gateway lost.
"""

from datetime import datetime

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import litellm_usage_id
from ai_cost_intelligence.normalization.parsers.records import (
    ExclusionReason,
    RecordExcluded,
    RecordRejected,
    RejectionReason,
    UsageParseResult,
    attempt,
    compact_json,
    exclude_outside_scope,
    known,
    member,
    optional_account,
    optional_text,
    parse_usage_lines,
    required_text,
    required_timestamp,
    token_count,
)
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    LITELLM_GATEWAY_EVENT_PROFILE,
    UsageSourceDeclaration,
)
from ai_cost_intelligence.scenario.json_input import describe

PROFILE = LITELLM_GATEWAY_EVENT_PROFILE
BEDROCK = "bedrock"

SUCCESS = "success"
FAILURE = "failure"
STATUSES = (SUCCESS, FAILURE)

BEFORE_DISPATCH = "before_dispatch"
FAILURE_STAGES = (BEFORE_DISPATCH, "provider", "unknown")

AUTHENTICATED_APPLICATION_SOURCE = "virtual_key"


def parse_litellm_gateway_events(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageParseResult:
    """Parse one gateway event file of a usage source.

    `file` is the scenario-relative path the source declares, and `as_of` becomes every
    record's ingestion and normalization time. Gateway model names resolve through the
    catalog, and an unlisted one leaves the canonical model unknown.
    """

    def read(record: dict[str, object], record_lineage: RawLineage) -> UsageObservation:
        return _observation(record, record_lineage, scope=scope, as_of=as_of, catalog=catalog)

    return parse_usage_lines(
        data, source=source, file=file, profile=PROFILE, scope=scope, as_of=as_of, read=read
    )


def _one_of(record: dict[str, object], path: str, allowed: tuple[str, ...]) -> str | None:
    value = member(record, path)
    if value is None:
        return None
    if value not in allowed:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            path,
            f"must be one of {', '.join(allowed)}, not {describe(value)}",
        )
    return value


def _observation(
    record: dict[str, object],
    record_lineage: RawLineage,
    *,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageObservation:
    # The marker is optional, but an event announcing another format cannot be read as this one.
    schema = member(record, "schema")
    if schema is not None and schema != PROFILE:
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_FORMAT_VERSION,
            "schema",
            f"must be {PROFILE!r} when present, not {describe(schema)}",
        )

    # Valid scope fields can prove the event out of scope even when others are unreadable.
    provider = attempt(lambda: required_text(record, "custom_llm_provider"))
    start_time = attempt(lambda: required_timestamp(record, "start_time"))
    account = attempt(lambda: optional_account(record, "provider_account_id"))
    status = attempt(lambda: _one_of(record, "status", STATUSES))

    if isinstance(provider, str) and provider != BEDROCK:
        raise RecordExcluded(
            ExclusionReason.OTHER_PROVIDER, f"the call went to {provider!r}, not {BEDROCK!r}"
        )
    exclude_outside_scope(scope, account=account, event_time=start_time)

    failed = status == FAILURE
    if failed:
        stage = _one_of(record, "failure_stage", FAILURE_STAGES)
        if stage == BEFORE_DISPATCH:
            if member(record, "provider_request_id") is not None:
                raise RecordRejected(
                    RejectionReason.CONTRADICTORY_DISPATCH,
                    "provider_request_id",
                    "the gateway says it stopped the call before dispatch, yet it records a "
                    "provider request id, which only a dispatched call can have",
                )
            raise RecordExcluded(
                ExclusionReason.STOPPED_BEFORE_DISPATCH,
                "the gateway stopped the call before dispatching it, so no provider charge "
                "can arise",
            )

    known(provider)
    time = known(start_time)
    error_count = {SUCCESS: 0, FAILURE: 1, None: None}[known(status)]
    deployment_id = required_text(record, "deployment_id")
    event_id = required_text(record, "event_id")

    account_id = known(account)
    request_id = optional_text(record, "provider_request_id")
    if failed and request_id is None:
        raise RecordRejected(
            RejectionReason.FAILURE_WITHOUT_PROVIDER_REQUEST,
            "provider_request_id",
            "the call failed without a provider request id, and the gateway does not record "
            "that it stopped the call before dispatch; the provider may still have processed "
            "and billed it",
        )
    if account_id is None:
        raise RecordRejected(
            RejectionReason.MISSING_FIELD,
            "provider_account_id",
            "is required to place the call and pair it with the provider log",
        )
    region = required_text(record, "provider_region")
    if request_id is None:
        raise RecordRejected(
            RejectionReason.MISSING_FIELD,
            "provider_request_id",
            "is required to pair the call with the provider log",
        )

    model_name = optional_text(record, "model")
    model = None if model_name is None else catalog.for_gateway_model_name(model_name)

    application_id = optional_text(record, "metadata.application_id")
    application_source = optional_text(record, "metadata.application_id_source")
    authenticated = application_source == AUTHENTICATED_APPLICATION_SOURCE
    declared = None if authenticated or application_id is None else application_id

    return UsageObservation(
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id=deployment_id, gateway_event_id=event_id
        ),
        observation_source=ObservationSource.GATEWAY,
        observation_grain=ObservationGrain.REQUEST,
        window_start=time,
        window_end=time,
        provider="aws",
        channel="bedrock",
        lineage=record_lineage,
        normalized_at=as_of,
        source_account_id=account_id,
        source_region=region,
        provider_request_id=request_id,
        request_metadata_json=(
            None if declared is None else compact_json({"declared_application_id": declared})
        ),
        provider_model_id=model_name,
        canonical_model_id=None if model is None else model.canonical_model_id,
        model_channel_id=None if model is None else model.model_channel_id,
        application_id_raw=application_id if authenticated else None,
        environment_raw=optional_text(record, "metadata.environment"),
        agent_run_id=optional_text(record, "metadata.agent_run_id"),
        trace_id=optional_text(record, "metadata.trace_id"),
        span_id=optional_text(record, "metadata.span_id"),
        request_count=1,
        input_tokens=token_count(record, "usage.prompt_tokens"),
        output_tokens=token_count(record, "usage.completion_tokens"),
        cache_read_tokens=token_count(record, "usage.cache_read_input_tokens"),
        cache_write_tokens=token_count(record, "usage.cache_creation_input_tokens"),
        error_count=error_count,
        source_record_id=event_id,
    )
