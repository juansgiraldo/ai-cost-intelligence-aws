"""The reasons a unit of work is reported as not done and worth trying again.

Registration and the controlled operations let a few failures propagate: access denied,
S3 or DynamoDB unavailable, a read that ended early, and a registration that vanished
between two calls. Whoever runs them, the SQS batch or an operator's request, reports each
by one of these reasons and by the error's type, never by its text, and reports anything
else as `unexpected_error`.
"""

from ai_cost_intelligence.ingestion.checksums import IncompleteRead
from ai_cost_intelligence.ingestion.protocols import (
    ReadDenied,
    ReadUnavailable,
    RegistrationMissing,
    RegistryUnavailable,
)

FAILED = "failed"
NOT_STARTED = "not_started"

READ_DENIED = "read_denied"
READ_UNAVAILABLE = "read_unavailable"
INCOMPLETE_READ = "incomplete_read"
REGISTRY_UNAVAILABLE = "registry_unavailable"
REGISTRATION_MISSING = "registration_missing"
UNEXPECTED_ERROR = "unexpected_error"
TIME_REMAINING_BELOW_START_MARGIN = "time_remaining_below_start_margin"

_REASONS: tuple[tuple[type[Exception], str], ...] = (
    (ReadDenied, READ_DENIED),
    (ReadUnavailable, READ_UNAVAILABLE),
    (IncompleteRead, INCOMPLETE_READ),
    (RegistryUnavailable, REGISTRY_UNAVAILABLE),
    (RegistrationMissing, REGISTRATION_MISSING),
)


def failure_reason(error: Exception) -> str:
    """The reason an error is reported with."""
    for kind, reason in _REASONS:
        if isinstance(error, kind):
            return reason
    return UNEXPECTED_ERROR
