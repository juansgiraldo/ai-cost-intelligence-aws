"""The Lambda functions an operator invokes to repair a registration or complete its digest.

`repair` re-checks an `unreadable` registration and `complete_digest` hashes a registered
version whose digest was deferred, each through the controlled operation in
`ingestion.repair`, against the S3 reader and the DynamoDB registry in `storage`. Nothing
but an operator invokes them: no queue or rule is their event source, so a notification can
never run either.

An invocation's payload is one request, a JSON object naming exactly `object_id` and
`operation_id`, and, for `repair`, the operator's `reason`, as `ingestion.operations`
describes. The function answers with what became of it, and the same record is logged. The
answer is the result even when the operation did not apply: an invalid request, an operation
refused for the registration's state, or a failure is answered, not raised, so it is meant
to be read from a synchronous invocation. A request that failed or was not started is sent
again exactly as it was, under the same operation id, which keeps it from applying twice; the
same id with another reason, or for the other operation, is refused.

The functions are configured, wired and log as `runtime` describes. A configuration that
cannot be read fails the invocation, before any request is read. Each invocation's time
budget is the time Lambda reports left; an operation starts only while more than
`storage.timing.message_start_allowance()` remains. A repair hashes under registration's
bounds. Digest completion hashes without them, so only the function's timeout bounds it. An
invocation that times out returns no answer: one ended while hashing has written no digest,
but one ended after its update was sent may or may not have applied it. Either way the
operator sends the exact request again under the same operation id, which completes the
digest or is answered `already_applied` without reading the version.

**Logging.** Every line's `event` is `registration_operation` or
`registration_configuration_refused`. An operation line adds `operation`, `outcome` and,
when they apply, `object_id`, `operation_id`, `reason` (a reason code, never the
operator's text), `conflicts` and `error` (the error's type).
"""

from ai_cost_intelligence.entrypoints.aws_lambda.runtime import (
    ConfigurationError,
    LambdaContext,
    Log,
    Wiring,
    build_from_environment,
    invocation_logger,
    logger,
)
from ai_cost_intelligence.ingestion.operations import COMPLETE_DIGEST, REPAIR, handle_request

__all__ = ["ConfigurationError", "complete_digest", "repair", "wiring"]

_wiring: Wiring | None = None


def wiring(log: Log | None = None) -> Wiring:
    """The execution environment's shared wiring, built on first use."""
    global _wiring
    if _wiring is None:
        _wiring = build_from_environment(log or logger(None))
    return _wiring


def _operate(operation: str, event: object, context: LambdaContext) -> dict[str, object]:
    log = invocation_logger(context)
    shared = wiring(log)
    result = handle_request(
        event,
        operation,
        shared.services(context),
        start_margin_seconds=shared.start_margin_seconds,
        log=log,
    )
    return result.record()


def repair(event: object, context: LambdaContext) -> dict[str, object]:
    """Repair the `unreadable` registration the request names, for the reason it gives."""
    return _operate(REPAIR, event, context)


def complete_digest(event: object, context: LambdaContext) -> dict[str, object]:
    """Complete the deferred digest of the registration the request names."""
    return _operate(COMPLETE_DIGEST, event, context)
