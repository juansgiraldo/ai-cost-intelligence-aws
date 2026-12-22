"""Registering the notifications in one batch of SQS messages, each on its own.

Each message body is one EventBridge event. Every message is registered independently: what
happens to one never decides what happens to another, and no exception raised while one is
handled escapes, because an exception would fail the whole batch and make every message in
it visible again. The batch's answer lists exactly the messages that must be retried, as an
SQS partial batch response.

A message is acknowledged when registration reached an outcome a retry would not change: the
version registered, already registered, a conflict recorded, or the event dropped as not
this deployment's evidence. It is reported as failed, so the queue delivers it again and
then dead-letters it, when its body is not one well-formed JSON object, when its event
cannot identify a version, when access is denied, when S3 or DynamoDB is unavailable or a
read ends early, and on any other error. A message that is not started because too little
time remains is reported as failed without being read, so it is retried in a later
invocation; every message after it is left unstarted the same way.

Only the batch itself can be refused as a whole: an invocation that is not an SQS batch, or
whose records cannot each be named by their message id, raises `BatchRejected` before any
message is handled, since a partial batch response can name only real message ids.

Every write registration makes is conditional and tolerates its own earlier application, so
a message delivered twice, retried after a lost response, or cut off by the function's
timeout is registered once. The log carries what happened to each message and never the
message body, the object key or bytes, or the text of an error.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from ai_cost_intelligence.ingestion import strict_json
from ai_cost_intelligence.ingestion.checksums import IncompleteRead
from ai_cost_intelligence.ingestion.events import InvalidEvent
from ai_cost_intelligence.ingestion.protocols import (
    ReadDenied,
    ReadUnavailable,
    RegistrationMissing,
    RegistryUnavailable,
)
from ai_cost_intelligence.ingestion.registration import Services, register
from ai_cost_intelligence.ingestion.strict_json import StrictJsonError

SQS_EVENT_SOURCE = "aws:sqs"
MAX_RECEIVE_COUNT_DIGITS = 9
"""A receive count with more digits is not plausible and is left out of the log."""

NOT_STARTED = "not_started"
FAILED = "failed"

MALFORMED_MESSAGE = "malformed_message"
READ_DENIED = "read_denied"
READ_UNAVAILABLE = "read_unavailable"
INCOMPLETE_READ = "incomplete_read"
REGISTRY_UNAVAILABLE = "registry_unavailable"
REGISTRATION_MISSING = "registration_missing"
UNEXPECTED_ERROR = "unexpected_error"
TIME_REMAINING_BELOW_START_MARGIN = "time_remaining_below_start_margin"

_RETRIED: tuple[tuple[type[Exception], str], ...] = (
    (ReadDenied, READ_DENIED),
    (ReadUnavailable, READ_UNAVAILABLE),
    (IncompleteRead, INCOMPLETE_READ),
    (RegistryUnavailable, REGISTRY_UNAVAILABLE),
    (RegistrationMissing, REGISTRATION_MISSING),
)
"""Each failure registration lets propagate, and the reason the message is retried with."""

Log = Callable[[Mapping[str, object]], None]


class BatchRejected(Exception):
    """The invocation is not an SQS batch whose messages can each be named; nothing in it was
    handled, and raising fails the whole batch."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MalformedMessage(Exception):
    """A message body that is not one well-formed JSON object."""


@dataclass(frozen=True)
class Message:
    """One SQS record: its message id, its body as delivered, and how many times SQS says it
    has been received, when it says so."""

    message_id: str
    body: object
    receive_count: int | None


@dataclass(frozen=True)
class MessageResult:
    """What became of one message. `outcome` is a registration outcome when acknowledged, and
    otherwise `failed` or `not_started`; `error` is the exception's type, never its text."""

    message_id: str
    acknowledged: bool
    outcome: str
    reason: str | None = None
    object_id: str | None = None
    conflicts: tuple[str, ...] = ()
    error: str | None = None
    receive_count: int | None = None

    def log_record(self) -> dict[str, object]:
        record: dict[str, object] = {
            "event": "registration_message",
            "message_id": self.message_id,
            "acknowledged": self.acknowledged,
            "outcome": self.outcome,
        }
        optional: dict[str, object | None] = {
            "reason": self.reason,
            "object_id": self.object_id,
            "conflicts": list(self.conflicts) or None,
            "error": self.error,
            "receive_count": self.receive_count,
        }
        record.update({name: value for name, value in optional.items() if value is not None})
        return record


@dataclass(frozen=True)
class BatchResult:
    messages: tuple[MessageResult, ...] = field(default_factory=tuple)

    @property
    def failed(self) -> tuple[str, ...]:
        """The message ids to retry, each once, in the order the batch listed them."""
        return tuple(
            dict.fromkeys(m.message_id for m in self.messages if not m.acknowledged).keys()
        )

    def response(self) -> dict[str, list[dict[str, str]]]:
        """The SQS partial batch response: every message not listed is deleted from the queue."""
        return {"batchItemFailures": [{"itemIdentifier": m} for m in self.failed]}

    def log_record(self) -> dict[str, object]:
        """The batch's totals. Every count but `retried_message_ids` counts records, so a
        message the batch carries twice counts twice; `retried_message_ids` counts the
        distinct ids the response names."""
        counts: dict[str, int] = {}
        for message in self.messages:
            counts[message.outcome] = counts.get(message.outcome, 0) + 1
        return {
            "event": "registration_batch",
            "records": len(self.messages),
            "acknowledged_records": sum(1 for m in self.messages if m.acknowledged),
            "retried_records": sum(1 for m in self.messages if not m.acknowledged),
            "retried_message_ids": len(self.failed),
            "outcomes": dict(sorted(counts.items())),
        }


def read_batch(event: object) -> tuple[Message, ...]:
    """The messages of an SQS batch, refusing an invocation that is not one."""
    if not isinstance(event, Mapping):
        raise BatchRejected("not_an_sqs_batch")
    records = event.get("Records")
    if not isinstance(records, list):
        raise BatchRejected("not_an_sqs_batch")
    messages = []
    for record in records:
        if not isinstance(record, Mapping) or record.get("eventSource") != SQS_EVENT_SOURCE:
            raise BatchRejected("not_an_sqs_record")
        message_id = record.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            raise BatchRejected("missing_message_id")
        messages.append(Message(message_id, record.get("body"), _receive_count(record)))
    return tuple(messages)


def _receive_count(record: Mapping[object, object]) -> int | None:
    """SQS's approximate receive count, or None when it is absent or not a plausible count.
    It is telemetry only, so nothing about it may refuse the batch: the text is checked
    before it is converted."""
    attributes = record.get("attributes")
    if not isinstance(attributes, Mapping):
        return None
    count = attributes.get("ApproximateReceiveCount")
    if (
        isinstance(count, str)
        and 0 < len(count) <= MAX_RECEIVE_COUNT_DIGITS
        and count.isascii()
        and count.isdigit()
    ):
        return int(count)
    return None


def decode_body(body: object) -> Mapping[str, object]:
    """The JSON object a message body holds, read by `strict_json`. A body that is not text,
    not one JSON object, or that repeats a key or has a number that is not finite anywhere,
    even in a field registration ignores, is refused, since which value is meant cannot be
    known."""
    if not isinstance(body, str):
        raise MalformedMessage("the body is not text")
    problem: str | None = None
    try:
        decoded = strict_json.loads(body)
    except StrictJsonError as error:
        problem = error.problem
    if problem is not None:
        raise MalformedMessage(f"the body {problem}")
    if not isinstance(decoded, dict):
        raise MalformedMessage("the body is not a JSON object")
    return decoded


def process_batch(
    event: object, services: Services, *, start_margin_seconds: float, log: Log
) -> BatchResult:
    """Register every message in an SQS batch on its own and say which to retry.

    A message is started only while more than `start_margin_seconds` remain; the first that
    is not, and every one after it, is reported as failed without being read. Raises
    `BatchRejected`, before handling any message, for an invocation that is not an SQS batch.
    """
    if start_margin_seconds < services.settings.time_margin_seconds:
        raise ValueError("the start margin must be at least registration's time margin")
    messages = read_batch(event)
    results = []
    stopped = False
    for message in messages:
        if not stopped and services.budget.remaining_seconds() <= start_margin_seconds:
            stopped = True
        if stopped:
            result = MessageResult(
                message.message_id,
                acknowledged=False,
                outcome=NOT_STARTED,
                reason=TIME_REMAINING_BELOW_START_MARGIN,
                receive_count=message.receive_count,
            )
        else:
            result = process_message(message, services)
        log(result.log_record())
        results.append(result)
    batch = BatchResult(tuple(results))
    log(batch.log_record())
    return batch


def process_message(message: Message, services: Services) -> MessageResult:
    """Register one message, containing every exception to it."""
    try:
        registered = register(decode_body(message.body), services)
    except MalformedMessage:
        return _failed(message, MALFORMED_MESSAGE)
    except InvalidEvent as error:
        return _failed(message, error.reason)
    except Exception as error:  # noqa: BLE001 - one message's failure must never fail the batch
        return _failed(message, _reason(error), type(error).__name__)
    return MessageResult(
        message.message_id,
        acknowledged=True,
        outcome=registered.outcome.value,
        reason=registered.reason,
        object_id=registered.object_id,
        conflicts=tuple(outcome.value for outcome in registered.conflicts),
        receive_count=message.receive_count,
    )


def _reason(error: Exception) -> str:
    for kind, reason in _RETRIED:
        if isinstance(error, kind):
            return reason
    return UNEXPECTED_ERROR


def _failed(message: Message, reason: str, error: str | None = None) -> MessageResult:
    return MessageResult(
        message.message_id,
        acknowledged=False,
        outcome=FAILED,
        reason=reason,
        error=error,
        receive_count=message.receive_count,
    )
