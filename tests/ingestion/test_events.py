"""The "Object Created" event contract: required fields, the schema version rule, optional
fields and the envelope checks. Variants are derived from AWS's documented examples."""

import json

import pytest
from registration_support import (
    MULTIPART_EVENT,
    OTHER_ACCOUNT,
    World,
    derived_event,
    documented_event,
)

from ai_cost_intelligence.ingestion.events import (
    MALFORMED_IN_EVENT,
    NOT_IN_EVENT,
    InvalidEvent,
    parse_event,
)
from ai_cost_intelligence.ingestion.registration import Outcome


def _reason(event: object) -> str:
    with pytest.raises(InvalidEvent) as raised:
        parse_event(event)
    return raised.value.reason


def test_the_documented_put_object_event_is_read_as_published() -> None:
    parsed = parse_event(documented_event())
    assert (parsed.bucket, parsed.key) == ("amzn-s3-demo-bucket1", "example-key")
    assert parsed.version_id == "IYV3p45BT0ac8hjHg1houSdS1a.Mro8e"
    assert parsed.event_version == "1.3"
    assert parsed.account == "111122223333"
    assert parsed.size.value == 5 and parsed.etag.value == "b1946ac92492d2347c6235b4d2611184"
    assert parsed.sequencer.value == "617f08299329d189"
    assert parsed.requester.value == "123456789012" and parsed.reason.value == "PutObject"
    assert parsed.time.value == "2021-11-12T00:00:00Z"


def test_the_documented_multipart_event_is_read_and_its_extra_block_ignored() -> None:
    parsed = parse_event(json.loads(MULTIPART_EVENT.read_text("utf-8")))
    assert parsed.reason.value == "CompleteMultipartUpload"
    assert isinstance(parsed.etag.value, str) and parsed.etag.value.endswith("-9")


@pytest.mark.parametrize("version", ["1.0", "1.1", "1.2", "1.3", "1.4", "1.10"])
def test_any_minor_version_of_major_one_is_accepted(version: str) -> None:
    event = derived_event()
    event["detail"]["event-version"] = version
    assert parse_event(event).event_version == version


@pytest.mark.parametrize("version", ["2.0", "0.9", "1", "1.x", "01.3", "1.3.0", "", 1.3, None])
def test_another_major_version_or_a_malformed_one_is_refused(version: object) -> None:
    event = derived_event()
    event["detail"]["event-version"] = version
    assert _reason(event) == "unsupported_event_version"


@pytest.mark.parametrize("version", ["1.3", "2.0"])
@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        (("bucket", "name"), None, "missing_bucket"),
        (("bucket", "name"), "", "missing_bucket"),
        (("object", "key"), None, "missing_key"),
        (("object", "key"), "", "missing_key"),
        (("object", "key"), "   ", "missing_key"),
        (("object", "version-id"), None, "missing_version_id"),
        (("object", "version-id"), "null", "missing_version_id"),
        (("object", "version-id"), "", "missing_version_id"),
    ],
)
def test_a_missing_required_field_fails_with_its_own_reason_whatever_the_version(
    version: str, path: tuple[str, str], value: object, reason: str
) -> None:
    event = derived_event()
    event["detail"]["event-version"] = version
    container = event["detail"][path[0]]
    if value is None:
        del container[path[1]]
    else:
        container[path[1]] = value
    assert _reason(event) == reason


def test_an_event_that_is_not_an_object_created_event_is_refused() -> None:
    assert _reason([]) == "malformed_event"
    for name, value in (("source", "aws.ec2"), ("detail-type", "Object Deleted")):
        event = derived_event()
        event[name] = value
        assert _reason(event) == "unexpected_event"
    event = derived_event()
    event["detail"] = "not an object"
    assert _reason(event) == "malformed_event"


def test_optional_fields_are_recorded_when_present_and_otherwise_given_a_reason() -> None:
    event = derived_event()
    target = event["detail"]["object"]
    del target["size"], target["sequencer"]
    target["etag"] = 42
    del event["detail"]["requester"]
    parsed = parse_event(event)
    assert parsed.size.value is None and parsed.size.reason == NOT_IN_EVENT
    assert parsed.sequencer.reason == NOT_IN_EVENT and parsed.requester.reason == NOT_IN_EVENT
    assert parsed.etag.value is None and parsed.etag.reason == MALFORMED_IN_EVENT


@pytest.mark.parametrize(
    "reason", ["PutObject", "POST Object", "CopyObject", "CompleteMultipartUpload"]
)
def test_every_documented_creation_reason_is_accepted(reason: str) -> None:
    event = derived_event()
    event["detail"]["reason"] = reason
    assert parse_event(event).reason.value == reason


def test_unknown_fields_are_ignored() -> None:
    event = derived_event()
    event["detail"]["object"]["new-field"] = {"anything": True}
    event["detail"]["another"] = [1, 2]
    assert parse_event(event).key == "example-key"


def test_the_key_is_used_exactly_as_delivered() -> None:
    for key in ("folder/red flower.jpg", "folder/red+flower.jpg", "café/naïve %20.json"):
        assert parse_event(derived_event(key=key)).key == key


def test_an_event_for_an_unlisted_bucket_is_dropped_without_reading_anything() -> None:
    world = World()
    result = world.register(derived_event(bucket="someone-elses-bucket"))
    assert (result.outcome, result.reason) == (Outcome.DROPPED, "bucket_not_configured")
    assert world.reader.heads == 0 and world.memory.items() == {}


def test_an_event_whose_account_is_not_the_bucket_owner_is_dropped() -> None:
    world = World()
    event = derived_event()
    event["account"] = OTHER_ACCOUNT
    result = world.register(event)
    assert (result.outcome, result.reason) == (Outcome.DROPPED, "account_not_bucket_owner")
    assert world.memory.items() == {}


def test_an_event_whose_resources_lack_the_bucket_is_dropped() -> None:
    world = World()
    event = derived_event()
    event["resources"] = ["arn:aws:s3:::another-bucket"]
    result = world.register(event)
    assert (result.outcome, result.reason) == (Outcome.DROPPED, "bucket_not_in_resources")
    assert world.memory.items() == {}
