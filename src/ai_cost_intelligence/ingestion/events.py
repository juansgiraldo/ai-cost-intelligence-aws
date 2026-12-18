"""The S3 "Object Created" event as EventBridge delivers it.

Registration requires major event version 1 and accepts any minor version: S3 publishes no
version history tying a field to a minor version, so the fields registration needs are
checked directly instead. A missing required field fails with its own reason whatever the
version. EventValue fields are recorded when present. Unknown fields are ignored. The key is
used exactly as delivered and is never decoded.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

SOURCE = "aws.s3"
DETAIL_TYPE = "Object Created"
SUPPORTED_MAJOR_VERSION = "1"

NOT_IN_EVENT = "not_in_event"
MALFORMED_IN_EVENT = "malformed_in_event"

_EVENT_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


class InvalidEvent(Exception):
    """The event cannot identify an object version and is not registered.

    The notification fails with `reason` and reaches a dead-letter queue after its retries.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EventValue:
    """An optional event value, or the reason it is absent."""

    value: str | int | None
    reason: str | None = None


@dataclass(frozen=True)
class ObjectCreated:
    """The fields of one "Object Created" event that registration uses."""

    account: str | None
    resources: tuple[str, ...]
    event_version: str
    bucket: str
    key: str
    version_id: str
    time: EventValue
    size: EventValue
    etag: EventValue
    sequencer: EventValue
    requester: EventValue
    reason: EventValue


def parse_event(event: object) -> ObjectCreated:
    """Read an EventBridge event body, refusing what cannot identify an object version."""
    if not isinstance(event, Mapping):
        raise InvalidEvent("malformed_event")
    if event.get("source") != SOURCE or event.get("detail-type") != DETAIL_TYPE:
        raise InvalidEvent("unexpected_event")
    detail = event.get("detail")
    if not isinstance(detail, Mapping):
        raise InvalidEvent("malformed_event")
    bucket = detail.get("bucket")
    target = detail.get("object")
    bucket_name = bucket.get("name") if isinstance(bucket, Mapping) else None
    if not isinstance(bucket_name, str) or not bucket_name:
        raise InvalidEvent("missing_bucket")
    target = target if isinstance(target, Mapping) else {}
    key = target.get("key")
    # An identity component must not be blank, so a key of only whitespace cannot be
    # identified and is refused with the missing-key reason.
    if not isinstance(key, str) or not key.strip():
        raise InvalidEvent("missing_key")
    version_id = target.get("version-id")
    if not isinstance(version_id, str) or not version_id.strip() or version_id == "null":
        raise InvalidEvent("missing_version_id")
    event_version = detail.get("event-version")
    if not isinstance(event_version, str) or not _supported(event_version):
        raise InvalidEvent("unsupported_event_version")

    account = event.get("account")
    resources = event.get("resources")
    return ObjectCreated(
        account=account if isinstance(account, str) else None,
        resources=tuple(r for r in resources if isinstance(r, str))
        if isinstance(resources, list)
        else (),
        event_version=event_version,
        bucket=bucket_name,
        key=key,
        version_id=version_id,
        time=_text(event, "time"),
        size=_size(target),
        etag=_text(target, "etag"),
        sequencer=_text(target, "sequencer"),
        requester=_text(detail, "requester"),
        reason=_text(detail, "reason"),
    )


def _supported(version: str) -> bool:
    match = _EVENT_VERSION.fullmatch(version)
    return match is not None and match.group(1) == SUPPORTED_MAJOR_VERSION


def _text(container: Mapping[str, object], name: str) -> EventValue:
    value = container.get(name)
    if value is None:
        return EventValue(None, NOT_IN_EVENT)
    if not isinstance(value, str) or not value:
        return EventValue(None, MALFORMED_IN_EVENT)
    return EventValue(value)


def _size(target: Mapping[str, object]) -> EventValue:
    value = target.get("size")
    if value is None:
        return EventValue(None, NOT_IN_EVENT)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return EventValue(None, MALFORMED_IN_EVENT)
    return EventValue(value)


def bucket_arn(bucket: str) -> str:
    return f"arn:aws:s3:::{bucket}"
