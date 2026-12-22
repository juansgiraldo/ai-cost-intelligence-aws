"""Running a controlled operation on an operator's explicit request.

Repair and digest completion (`ingestion.repair`) never run on a notification. An operator
asks for one with a request that names the registration's `object_id`, an `operation_id` of
the operator's choosing, and, for a repair, the `reason` it is needed, which the repair
records unchanged in the item's `repairs` entry. A request names exactly these fields and
nothing else; one that does not is refused before anything is read, so an operation never
runs on a guessed or defaulted identity, and a field the operation would not record, such as
a reason given to digest completion, is refused rather than dropped.

The operation id makes a request safe to send again. An id names one operation on one
registration: the first to apply under it records its kind and, for a repair, its reason,
and an operation applies at most once per id. A request identical to one that already
applied, because an earlier answer was lost or the operator sent it twice, returns
`already_applied` without reading the version or writing. A request that reuses the id for
the other operation, or for a repair with any other reason, is refused with
`operation_id_conflict`; the operation recorded under the id is left as it is. A request
that fails, or that is not started because too little time remains, is therefore sent again
exactly as it was, under the same id; a new operation id would be a new operation.

The answer, which is also what is logged, carries the operation, the object and operation
ids, the outcome and, when they apply, a reason code, what became of each conflict recorded
and the type of an unexpected error. It never carries the operator's reason, the bucket, key
or version, any byte of the object, or the text of an error.
"""

import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ai_cost_intelligence.ingestion.failures import (
    FAILED,
    NOT_STARTED,
    TIME_REMAINING_BELOW_START_MARGIN,
    failure_reason,
)
from ai_cost_intelligence.ingestion.registration import Services
from ai_cost_intelligence.ingestion.repair import (
    RepairRefused,
    RepairResult,
    complete_digest,
    repair_registration,
)

REPAIR = "repair_registration"
COMPLETE_DIGEST = "complete_digest"
OPERATIONS = (REPAIR, COMPLETE_DIGEST)

INVALID_REQUEST = "invalid_request"
REFUSED = "refused"

OBJECT_ID = re.compile(r"[0-9a-f]{64}")
"""A registration's `object_id`: the SHA-256 of its identity, in lowercase hexadecimal."""
OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
"""An operation id: up to 128 letters, digits, `.`, `_`, `:` and `-`, starting with a letter
or digit, so that it can be logged and returned as it was given."""
MAX_REASON_LENGTH = 1000

_FIELDS = {
    REPAIR: frozenset({"object_id", "operation_id", "reason"}),
    COMPLETE_DIGEST: frozenset({"object_id", "operation_id"}),
}

Log = Callable[[Mapping[str, object]], None]


class InvalidRequest(Exception):
    """A request that does not name exactly what its operation needs; `problem` says which
    rule it breaks and never quotes what it holds."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


@dataclass(frozen=True)
class OperationRequest:
    operation: str
    object_id: str
    operation_id: str
    reason: str | None = None


@dataclass(frozen=True)
class OperationResult:
    """What became of one request. `outcome` is the operation's own outcome when it ran,
    `invalid_request` or `refused` when it did not apply to what was asked, and `failed` or
    `not_started` when the same request should be sent again."""

    operation: str
    outcome: str
    object_id: str | None = None
    operation_id: str | None = None
    reason: str | None = None
    conflicts: tuple[str, ...] = ()
    error: str | None = None

    def record(self) -> dict[str, object]:
        """The answer and the log record, without any value the operator did not choose to
        identify the operation with."""
        record: dict[str, object] = {
            "event": "registration_operation",
            "operation": self.operation,
            "outcome": self.outcome,
        }
        optional: dict[str, object | None] = {
            "object_id": self.object_id,
            "operation_id": self.operation_id,
            "reason": self.reason,
            "conflicts": list(self.conflicts) or None,
            "error": self.error,
        }
        record.update({name: value for name, value in optional.items() if value is not None})
        return record


def read_request(event: object, operation: str) -> OperationRequest:
    """The request an invocation carries, refusing one that is not exactly the operation's
    fields, each well formed. The operator's reason is kept exactly as given."""
    if operation not in _FIELDS:
        raise ValueError("not a controlled operation")
    if not isinstance(event, Mapping):
        raise InvalidRequest("request_not_an_object")
    expected = _FIELDS[operation]
    if any(name not in expected for name in event):
        raise InvalidRequest("unexpected_field")
    object_id = _required(event, "object_id")
    if not OBJECT_ID.fullmatch(object_id):
        raise InvalidRequest("invalid_object_id")
    operation_id = _required(event, "operation_id")
    if not OPERATION_ID.fullmatch(operation_id):
        raise InvalidRequest("invalid_operation_id")
    reason = None
    if "reason" in expected:
        reason = _required(event, "reason")
        if not _readable(reason):
            raise InvalidRequest("invalid_reason")
    return OperationRequest(operation, object_id, operation_id, reason)


def _required(event: Mapping[object, object], name: str) -> str:
    value = event.get(name)
    if value is None:
        raise InvalidRequest(f"missing_{name}")
    if not isinstance(value, str):
        raise InvalidRequest(f"invalid_{name}")
    if not value.strip():
        raise InvalidRequest(f"missing_{name}")
    return value


_UNREADABLE_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})
"""Control characters, unpaired surrogates, and the line and paragraph separators U+2028 and
U+2029, which would break the reason over lines as a newline does."""


def _readable(reason: str) -> bool:
    """One line of text, without control characters, line or paragraph separators or
    unpaired surrogates, of a length a reviewer reads."""
    return len(reason) <= MAX_REASON_LENGTH and not any(
        unicodedata.category(character) in _UNREADABLE_CATEGORIES for character in reason
    )


def run_operation(
    request: OperationRequest, services: Services, *, start_margin_seconds: float
) -> OperationResult:
    """Run one controlled operation, containing every exception to it.

    The operation starts only while more than `start_margin_seconds` remain. An operation
    that does not apply to the registration, `RepairRefused`, is reported as `refused`; it
    read the item and wrote nothing. That includes `operation_id_conflict`, an id already
    taken by another operation; one that read the version before the id was taken records
    what it found and is reported by its outcome, with that reason. Any other exception is
    reported as `failed`, by its reason and type."""
    if start_margin_seconds < services.settings.time_margin_seconds:
        raise ValueError("the start margin must be at least registration's time margin")
    if services.budget.remaining_seconds() <= start_margin_seconds:
        return _result(request, NOT_STARTED, TIME_REMAINING_BELOW_START_MARGIN)
    try:
        done = _run(request, services)
    except RepairRefused as error:
        return _result(request, REFUSED, error.reason)
    except Exception as error:  # noqa: BLE001 - an operator is answered, never left a trace
        return _result(request, FAILED, failure_reason(error), type(error).__name__)
    return OperationResult(
        request.operation,
        done.outcome.value,
        request.object_id,
        request.operation_id,
        done.reason,
        tuple(outcome.value for outcome in done.conflicts),
    )


def _run(request: OperationRequest, services: Services) -> RepairResult:
    if request.operation == REPAIR:
        assert request.reason is not None
        return repair_registration(
            request.object_id, request.reason, request.operation_id, services
        )
    return complete_digest(request.object_id, request.operation_id, services)


def _result(
    request: OperationRequest, outcome: str, reason: str, error: str | None = None
) -> OperationResult:
    return OperationResult(
        request.operation, outcome, request.object_id, request.operation_id, reason, error=error
    )


def handle_request(
    event: object,
    operation: str,
    services: Services,
    *,
    start_margin_seconds: float,
    log: Log,
) -> OperationResult:
    """Read the request, run the operation it names and log what became of it."""
    try:
        request = read_request(event, operation)
    except InvalidRequest as error:
        result = OperationResult(operation, INVALID_REQUEST, reason=error.problem)
    else:
        result = run_operation(request, services, start_margin_seconds=start_margin_seconds)
    log(result.record())
    return result
