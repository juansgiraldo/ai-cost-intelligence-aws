"""The Lambda function that registers raw object versions from an SQS queue.

Lambda calls `handler` with a batch of SQS messages, each holding one EventBridge "Object
Created" event, and the function answers with an SQS partial batch response naming the
messages to retry; the event source mapping must report batch item failures for that
answer to be read. Each message is registered on its own by `ingestion.batch`, against the
S3 reader and the DynamoDB registry in `storage`.

The function is configured, wired and logs as `runtime` describes. A configuration that
cannot be read fails the invocation, so its whole batch is retried and, if the fault
persists, dead-lettered.

Each invocation's time budget is the time Lambda reports left. A message starts only while
more than `storage.timing.message_start_allowance()` remains, and never with less than
registration's own margin.

**Logging.** Every line's `event` is `registration_message`, `registration_batch`,
`registration_batch_refused` or `registration_configuration_refused`. A message line adds
`message_id`, `acknowledged`, `outcome` and, when they apply, `reason`, `object_id`,
`conflicts`, `error` and `receive_count`; a batch line adds its counts; a refusal adds
`reason` or `problem`. No line carries a message body, an object key or its bytes, a value
from the configuration, or the text of an error.
"""

import logging

from ai_cost_intelligence.entrypoints.aws_lambda.runtime import (
    ConfigurationError,
    LambdaContext,
    Log,
    Wiring,
    build_from_environment,
    invocation_logger,
    logger,
)
from ai_cost_intelligence.ingestion.batch import BatchRejected, process_batch

__all__ = ["ConfigurationError", "handler", "wiring"]

_wiring: Wiring | None = None


def wiring(log: Log | None = None) -> Wiring:
    """The execution environment's shared wiring, built on first use."""
    global _wiring
    if _wiring is None:
        _wiring = build_from_environment(log or logger(None))
    return _wiring


def handler(event: object, context: LambdaContext) -> dict[str, list[dict[str, str]]]:
    """Register every message in the batch and name the messages to retry."""
    log = invocation_logger(context)
    shared = wiring(log)
    try:
        result = process_batch(
            event,
            shared.services(context),
            start_margin_seconds=shared.start_margin_seconds,
            log=log,
        )
    except BatchRejected as error:
        log({"event": "registration_batch_refused", "reason": error.reason}, level=logging.ERROR)
        raise
    return result.response()
