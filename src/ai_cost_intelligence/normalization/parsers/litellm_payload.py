"""Parse LiteLLM 1.111.1 standard logging payloads, as the reference callback writes them.

Each line is one object with exactly two members: `callback`, `success` or `failure`, and
`standard_logging_object`, the payload LiteLLM handed to its logging callbacks, unchanged.
A payload records one provider attempt, or one refusal, never a whole request: a retried
request can log a failure for one attempt and a success for another under the same call
id, and other attempts in no payload at all. So every line is judged on its own evidence,
and nothing links lines into a retry chain, requires a companion record, or counts the
attempts no payload records.

What a payload cannot state comes from the source's trusted gateway declaration: the
namespace that scopes identities, and the account and region of each routed deployment,
named by the payload's `model_id`. Caller-supplied metadata never decides scope or
authenticated ownership. LiteLLM's cost estimate is ignored.

An accepted line becomes one request-grain gateway observation of the attempt it names.
It corroborates the provider's record of that attempt, paired by the provider request id,
and never replaces it.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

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
    known,
    member,
    optional_text,
    parse_usage_lines,
    required,
    required_text,
    token_count,
)
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    LITELLM_PAYLOAD_PROFILE,
    ApplicationIdentitySource,
    GatewayDeclaration,
    RoutedModel,
    UsageSourceDeclaration,
)
from ai_cost_intelligence.scenario.json_input import describe, json_number_text

PROFILE = LITELLM_PAYLOAD_PROFILE
BEDROCK = "bedrock"
SUCCESS = "success"
FAILURE = "failure"
STATUSES = (SUCCESS, FAILURE)
WRAPPER_MEMBERS = {"callback", "standard_logging_object"}
CALL_TYPES = ("completion", "acompletion")
CONVERSE = "converse"
MASTER_KEY_HASH = "litellm_proxy_master_key"

P = "standard_logging_object."
HEADERS = f"{P}hidden_params.additional_headers."
SUCCESS_REQUEST_ID = f"{HEADERS}llm_provider-x-amzn-requestid"
FAILURE_REQUEST_ID = f"{P}error_information.error_provider_request_id"
FAILURE_REQUEST_ID_HEADER = f"{HEADERS}x-amzn-requestid"
USAGE = f"{P}metadata.usage_object."
RETRY_COUNTERS = {
    "x-litellm-attempted-retries": "litellm_attempted_retries",
    "x-litellm-attempted-fallbacks": "litellm_attempted_fallbacks",
}

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LATEST = datetime.max.replace(tzinfo=UTC)
_LATEST_EPOCH_SECOND = (_LATEST - EPOCH) // timedelta(seconds=1)
# Whole seconds, then at most six fractional digits: a datetime holds microseconds, so a
# seventh digit could only be rounded. No sign, no exponent.
_EPOCH_TEXT = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,6})?", re.ASCII)
_BEDROCK_HOST = re.compile(r"bedrock-runtime(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com", re.ASCII)


@dataclass(frozen=True)
class RefusalSignature:
    """A LiteLLM 1.111.1 failure observed to stop a call before any provider attempt."""

    error_class: str
    error_code: str
    message_prefix: str | None = None


# Each was captured with no attempt at the provider stand-in. `ValueError` alone proves
# nothing, so its message is part of the signature.
REFUSAL_SIGNATURES = (
    RefusalSignature("ModelAccessDeniedProxyException", "403"),
    RefusalSignature(
        "ValueError",
        "",
        "Rejected Request: user_api_key_auth_metadata is not allowed in request body",
    ),
)


def parse_litellm_standard_logging_payloads(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageParseResult:
    """Parse one reference-callback file of a LiteLLM payload source.

    `file` is the scenario-relative path the source declares, and `as_of` becomes every
    record's ingestion and normalization time. Model names resolve through the catalog's
    gateway model names, and an unlisted one leaves the canonical model unknown.
    """
    gateway = source.gateway
    if gateway is None:
        raise ValueError(f"usage source {source.source_id!r} declares no gateway")

    def read(record: dict[str, object], record_lineage: RawLineage) -> UsageObservation:
        return _observation(
            record, record_lineage, gateway=gateway, scope=scope, as_of=as_of, catalog=catalog
        )

    return parse_usage_lines(
        data, source=source, file=file, profile=PROFILE, scope=scope, as_of=as_of, read=read
    )


# --- Field readers -----------------------------------------------------------------------------


def epoch_timestamp(record: dict[str, object], path: str) -> datetime:
    """A Unix time in seconds, converted exactly from the JSON number's own digits."""
    value = required(record, path)
    if type(value) is int:
        digits = str(value)
    else:
        digits = json_number_text(value)
        if digits is None:
            raise RecordRejected(
                RejectionReason.INVALID_FIELD,
                path,
                f"must be a JSON number of epoch seconds, not {describe(value)}",
            )
    if not _EPOCH_TEXT.fullmatch(digits):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            path,
            f"{digits} is not non-negative epoch seconds with at most six decimal places",
        )
    # Integer arithmetic on the validated digits: no Decimal context can round them.
    whole_text, _, fraction = digits.partition(".")
    if len(whole_text) > len(str(_LATEST_EPOCH_SECOND)) or int(whole_text) > _LATEST_EPOCH_SECOND:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            path,
            f"{digits} lies after {_LATEST.isoformat()}, the latest moment a timestamp can hold",
        )
    micros = int(fraction.ljust(6, "0")) if fraction else 0
    return EPOCH + timedelta(seconds=int(whole_text), microseconds=micros)


def _string(record: dict[str, object], path: str) -> str | None:
    """A string member that may be empty, as LiteLLM writes several; absent or null is None."""
    value = member(record, path)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD, path, f"must be a string, not {describe(value)}"
        )
    return value


def _label(record: dict[str, object], path: str) -> str | None:
    """A non-empty string a caller or label supplied, or None. Never a reason to reject."""
    try:
        value = member(record, path)
    except RecordRejected:
        return None
    if isinstance(value, str) and value.strip() and value == value.strip():
        return value
    return None


def _flag(record: dict[str, object], path: str) -> bool:
    value = member(record, path)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD, path, f"must be true or false, not {describe(value)}"
        )
    return value


def _counter(record: dict[str, object], path: str) -> int | None:
    value = member(record, path)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            path,
            f"must be a non-negative integer, not {describe(value)}",
        )
    return value


# --- Attempt evidence --------------------------------------------------------------------------


def _signature(record: dict[str, object]) -> RefusalSignature | None:
    error_class = _string(record, f"{P}error_information.error_class")
    error_code = _string(record, f"{P}error_information.error_code")
    message = _string(record, f"{P}error_information.error_message") or ""
    for signature in REFUSAL_SIGNATURES:
        if (
            error_class == signature.error_class
            and error_code == signature.error_code
            and (signature.message_prefix is None or message.startswith(signature.message_prefix))
        ):
            return signature
    return None


def _provider_request_ids(record: dict[str, object]) -> list[tuple[str, str]]:
    """Every provider request id the payload names anywhere, with where it was found."""
    found = []
    for path in (SUCCESS_REQUEST_ID, FAILURE_REQUEST_ID, FAILURE_REQUEST_ID_HEADER):
        value = _string(record, path)
        if value:
            found.append((path, value))
    return found


def _provider_request_id(record: dict[str, object], status: str) -> str | None:
    """The provider request id of the attempt the payload names, by its outcome."""
    if status == SUCCESS:
        return optional_text(record, SUCCESS_REQUEST_ID)
    named = optional_text(record, FAILURE_REQUEST_ID)
    header = optional_text(record, FAILURE_REQUEST_ID_HEADER)
    if named is not None and header is not None and named != header:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            FAILURE_REQUEST_ID_HEADER,
            f"names provider request {header!r}, but the error names {named!r}",
        )
    return named if named is not None else header


def _routed(record: dict[str, object], gateway: GatewayDeclaration) -> RoutedModel:
    model_id = required_text(record, f"{P}model_id")
    routed = gateway.routed_model(model_id)
    if routed is None:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            f"{P}model_id",
            f"{model_id!r} is not a routed model the gateway {gateway.namespace!r} declares, "
            "so the attempt cannot be placed in an account and region",
        )
    return routed


# --- Tokens ------------------------------------------------------------------------------------


def _agree(record: dict[str, object], pairs: tuple[tuple[str, str], ...]) -> None:
    for first, second in pairs:
        a, b = token_count(record, first), token_count(record, second)
        if a is not None and b is not None and a != b:
            raise RecordRejected(
                RejectionReason.INCONSISTENT_TOKEN_COUNTS,
                second,
                f"is {b}, but {first} is {a}",
            )


def _measured(count: int | None) -> int | None:
    """A logged count as a measurement: LiteLLM writes 0 for a count it did not receive."""
    return count if count else None


def _tokens(record: dict[str, object]) -> tuple[int | None, int | None, int | None, int | None]:
    """Uncached input, output, cache-read and cache-write tokens of a Converse success.

    `prompt_tokens` includes both cache counts on this route, so it is never input. Input is
    known only when the prompt count, both cache counts and the uncached text count are all
    logged and add up. A logged 0 is unknown, never a measured zero.
    """
    prompt, completion = f"{P}prompt_tokens", f"{P}completion_tokens"
    read, write = f"{USAGE}cache_read_input_tokens", f"{USAGE}cache_creation_input_tokens"
    details = f"{USAGE}prompt_tokens_details."
    _agree(
        record,
        (
            (prompt, f"{USAGE}prompt_tokens"),
            (completion, f"{USAGE}completion_tokens"),
            (read, f"{details}cached_tokens"),
            (write, f"{details}cache_creation_tokens"),
            (write, f"{details}cache_write_tokens"),
        ),
    )
    total = token_count(record, prompt)
    if total is None:
        total = token_count(record, f"{USAGE}prompt_tokens")
    output = token_count(record, completion)
    if output is None:
        output = token_count(record, f"{USAGE}completion_tokens")
    cache_read, cache_write = token_count(record, read), token_count(record, write)
    text_tokens = token_count(record, f"{details}text_tokens")

    uncached = None
    if None not in (total, cache_read, cache_write, text_tokens):
        if total != text_tokens + cache_read + cache_write:
            raise RecordRejected(
                RejectionReason.INCONSISTENT_TOKEN_COUNTS,
                prompt,
                f"is {total}, not the uncached {text_tokens} plus cache-read {cache_read} "
                f"plus cache-write {cache_write}",
            )
        uncached = _measured(text_tokens)
    return uncached, _measured(output), _measured(cache_read), _measured(cache_write)


# --- The observation -----------------------------------------------------------------------------


def _observation(
    record: dict[str, object],
    record_lineage: RawLineage,
    *,
    gateway: GatewayDeclaration,
    scope: BillingScope,
    as_of: datetime,
    catalog: ModelCatalog,
) -> UsageObservation:
    # The reference callback's wrapper, exactly: nothing else can be read as this record.
    if set(record) != WRAPPER_MEMBERS or not isinstance(record["standard_logging_object"], dict):
        raise RecordRejected(
            RejectionReason.WRONG_RECORD_TYPE,
            None,
            "must be the reference callback's object with exactly `callback` and a "
            "`standard_logging_object` object",
        )
    status = required_text(record, f"{P}status")
    if status not in STATUSES:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            f"{P}status",
            f"must be success or failure, not {status!r}",
        )
    if record["callback"] != status:
        raise RecordRejected(
            RejectionReason.WRONG_RECORD_TYPE,
            "callback",
            f"the {describe(record['callback'])} callback wrote a payload whose status is {status}",
        )
    failed = status == FAILURE

    # Valid scope fields can prove the attempt out of scope even when others are unreadable.
    provider = attempt(lambda: required_text(record, f"{P}custom_llm_provider"))
    start = attempt(lambda: epoch_timestamp(record, f"{P}startTime"))
    if isinstance(provider, str) and provider != BEDROCK:
        raise RecordExcluded(
            ExclusionReason.OTHER_PROVIDER, f"the call went to {provider!r}, not {BEDROCK!r}"
        )
    if isinstance(start, datetime) and not (
        scope.billing_period_start <= start < scope.billing_period_end
    ):
        raise RecordExcluded(
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
            f"{start.isoformat()} lies outside the billing period",
        )

    # A verified refusal never reached the provider, whatever deployment it named.
    if failed and _signature(record) is not None:
        named = _provider_request_ids(record)
        if named:
            raise RecordRejected(
                RejectionReason.CONTRADICTORY_DISPATCH,
                named[0][0],
                "the failure matches a refusal LiteLLM makes before dispatch, yet it names a "
                "provider request id, which only a dispatched attempt can have",
            )
        if (
            _string(record, f"{P}api_base") == ""
            and _string(record, f"{P}error_information.llm_provider") == ""
            and _string(record, f"{P}status_fields.llm_api_status") == FAILURE
        ):
            raise RecordExcluded(
                ExclusionReason.STOPPED_BEFORE_DISPATCH,
                "the gateway refused the call before dispatching it, so no provider charge "
                "can arise",
            )

    routed = attempt(lambda: _routed(record, gateway))
    if isinstance(routed, RoutedModel) and routed.account_id != scope.source_account_id:
        raise RecordExcluded(
            ExclusionReason.OTHER_ACCOUNT,
            f"the declared deployment is in account {routed.account_id}, not the scope's "
            f"source account {scope.source_account_id}",
        )
    known(provider)
    time = known(start)
    deployment = known(routed)
    group = required_text(record, f"{P}model_group")
    if group != deployment.model_group:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            f"{P}model_group",
            f"is {group!r}, but the declared deployment belongs to {deployment.model_group!r}",
        )

    # Each attempt stands on its own provider evidence.
    request_id = _provider_request_id(record, status)
    if request_id is None:
        if failed:
            raise RecordRejected(
                RejectionReason.FAILURE_WITHOUT_PROVIDER_REQUEST,
                FAILURE_REQUEST_ID,
                "the call failed without a provider request id and matches no verified "
                "refusal before dispatch; the provider may still have processed it",
            )
        raise RecordRejected(
            RejectionReason.MISSING_FIELD,
            SUCCESS_REQUEST_ID,
            "a success must name its provider request id, to pair it with the provider log",
        )

    # What the profile has evidence for: non-streaming Converse chat completions.
    call_type = required_text(record, f"{P}call_type")
    if call_type not in CALL_TYPES:
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_CALL_TYPE,
            f"{P}call_type",
            f"{call_type!r} is not a chat completion",
        )
    for path in (f"{P}stream", f"{P}model_parameters.stream"):
        if _flag(record, path):
            raise RecordRejected(
                RejectionReason.UNSUPPORTED_STREAMING, path, "streamed calls were not captured"
            )
    if _flag(record, f"{P}cache_hit"):
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_RESPONSE_CACHE_HIT,
            f"{P}cache_hit",
            "LiteLLM answered from its own response cache, which was not captured",
        )
    try:
        api_base = urlparse(_string(record, f"{P}api_base") or "")
    except ValueError as error:  # urlparse's only failure: a malformed network location
        raise RecordRejected(
            RejectionReason.INVALID_FIELD, f"{P}api_base", f"is not a valid URL: {error}"
        ) from None
    route = api_base.path.rsplit("/", 1)[-1]
    if route != CONVERSE:
        raise RecordRejected(
            RejectionReason.UNSUPPORTED_ROUTE,
            f"{P}api_base",
            f"the Bedrock route is {route or 'not named'}; only {CONVERSE} has evidence",
        )
    host = _BEDROCK_HOST.fullmatch(api_base.hostname or "")
    if host is not None and host[1] != deployment.region:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            f"{P}api_base",
            f"the endpoint is in {host[1]}, but the declared deployment is in {deployment.region}",
        )

    if failed:
        input_tokens = output_tokens = cache_read = cache_write = None
    else:
        input_tokens, output_tokens, cache_read, cache_write = _tokens(record)

    # Ownership: authenticated key evidence, then whatever the caller declared.
    key_hash = optional_text(record, f"{P}metadata.user_api_key_hash")
    shared_key = key_hash is None or key_hash == MASTER_KEY_HASH
    application = None
    if gateway.application_identity == ApplicationIdentitySource.ADMIN_METADATA and not shared_key:
        application = _label(
            record, f"{P}metadata.user_api_key_auth_metadata.{gateway.application_field}"
        )
    declared = {
        "declared_application_id": _label(record, f"{P}metadata.requester_metadata.application_id"),
        "declared_agent_run_id": _label(record, f"{P}metadata.requester_metadata.agent_run_id"),
        "declared_end_user": _label(record, f"{P}end_user"),
        "litellm_model_group": group,
        "litellm_model_id": required_text(record, f"{P}model_id"),
    }
    for header, name in RETRY_COUNTERS.items():
        count = _counter(record, f"{HEADERS}{header}")
        declared[name] = None if count is None else str(count)

    model_name = optional_text(record, f"{P}model")
    model = None if model_name is None else catalog.for_gateway_model_name(model_name)
    call_id = required_text(record, f"{P}litellm_call_id")

    return UsageObservation(
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id=gateway.namespace,
            gateway_event_id=json.dumps([call_id, request_id], separators=(",", ":")),
        ),
        observation_source=ObservationSource.GATEWAY,
        observation_grain=ObservationGrain.REQUEST,
        window_start=time,
        window_end=time,
        provider="aws",
        channel="bedrock",
        lineage=record_lineage,
        normalized_at=as_of,
        source_account_id=deployment.account_id,
        source_region=deployment.region,
        api_key_id=None if shared_key else f"{gateway.namespace}/{key_hash}",
        provider_request_id=request_id,
        request_metadata_json=compact_json(
            {key: value for key, value in declared.items() if value is not None}
        ),
        provider_model_id=model_name,
        canonical_model_id=None if model is None else model.canonical_model_id,
        model_channel_id=None if model is None else model.model_channel_id,
        application_id_raw=application,
        team_id_raw=None if shared_key else _label(record, f"{P}metadata.user_api_key_team_id"),
        trace_id=_label(record, f"{P}trace_id"),
        request_count=1,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        error_count=1 if failed else 0,
        source_record_id=call_id,
    )
