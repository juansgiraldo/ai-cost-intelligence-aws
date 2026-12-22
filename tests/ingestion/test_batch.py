"""One SQS batch of notifications: each message registered on its own, and the answer naming
exactly the messages to retry.

Each message body is an EventBridge event derived from AWS's documented "Object Created"
example. The batch's records follow the documented shape of a Lambda SQS event.
"""

import json
from typing import Any

import pytest
from registration_support import (
    BEDROCK_KEY,
    GATEWAY_KEY,
    LIFECYCLE_FIELDS,
    OTHER_ACCOUNT,
    World,
    without,
)

from ai_cost_intelligence.ingestion.batch import (
    BatchRejected,
    BatchResult,
    MessageResult,
    decode_body,
    process_batch,
    read_batch,
)
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.protocols import ObjectLocation, RegistryUnavailable
from ai_cost_intelligence.ingestion.records import Item, Update

DATA = b"one hour of invocation logs"
OTHER_KEY = BEDROCK_KEY.replace("9f2c", "77aa")
START_MARGIN = 76.0


def _record(body: object, message_id: str, receive_count: str = "1") -> dict[str, Any]:
    """An SQS record as Lambda delivers it, carrying `body`, serialized when not text."""
    return {
        "messageId": message_id,
        "receiptHandle": f"receipt-{message_id}",
        "body": body if isinstance(body, str) or body is None else json.dumps(body),
        "attributes": {
            "ApproximateReceiveCount": receive_count,
            "SentTimestamp": "1793787300000",
            "SenderId": "AIDAEXAMPLE",
            "ApproximateFirstReceiveTimestamp": "1793787300001",
        },
        "messageAttributes": {},
        "md5OfBody": "not-checked",
        "eventSource": "aws:sqs",
        "eventSourceARN": "arn:aws:sqs:us-east-1:111122223333:registration",
        "awsRegion": "us-east-1",
    }


def _batch(*records: dict[str, Any]) -> dict[str, Any]:
    return {"Records": list(records)}


class Logged:
    def __init__(self) -> None:
        self.records: list[dict[str, object]] = []

    def __call__(self, record: object) -> None:
        assert isinstance(record, dict)
        json.dumps(record)  # every record can be written as one JSON line
        self.records.append(record)

    def messages(self) -> list[dict[str, object]]:
        return [r for r in self.records if r["event"] == "registration_message"]

    def text(self) -> str:
        return json.dumps(self.records)


def _process(world: World, event: object, log: Logged | None = None, **changes: Any):
    return process_batch(
        event,
        world.services(**changes),
        start_margin_seconds=START_MARGIN,
        log=log if log is not None else Logged(),
    )


def _outcomes(result: BatchResult) -> dict[str, tuple[bool, str, str | None]]:
    return {m.message_id: (m.acknowledged, m.outcome, m.reason) for m in result.messages}


# A mixed batch


def test_each_message_is_registered_on_its_own_and_only_failures_are_retried() -> None:
    world = World()
    registered = world.store(BEDROCK_KEY, DATA)
    unreadable = world.store(OTHER_KEY, DATA)
    world.reader.unavailable.add(unreadable)
    foreign = {**world.event(registered), "account": OTHER_ACCOUNT}
    log = Logged()

    result = _process(
        world,
        _batch(
            _record(world.event(registered), "m-1"),
            _record("{not json", "m-2"),
            _record(world.event(unreadable), "m-3"),
            _record(foreign, "m-4"),
        ),
        log,
    )

    assert result.response() == {
        "batchItemFailures": [{"itemIdentifier": "m-2"}, {"itemIdentifier": "m-3"}]
    }
    assert _outcomes(result) == {
        "m-1": (True, "registered", None),
        "m-2": (False, "failed", "malformed_message"),
        "m-3": (False, "failed", "read_unavailable"),
        "m-4": (True, "dropped", "account_not_bucket_owner"),
    }
    assert world.item(registered)["processing_state"] == "registered"
    assert world.memory.items().keys() == {world.item(registered)["object_id"]}
    assert [r["message_id"] for r in log.messages()] == ["m-1", "m-2", "m-3", "m-4"]
    assert log.records[-1] == {
        "event": "registration_batch",
        "records": 4,
        "acknowledged_records": 2,
        "retried_records": 2,
        "retried_message_ids": 2,
        "outcomes": {"dropped": 1, "failed": 2, "registered": 1},
    }


def test_an_empty_batch_retries_nothing() -> None:
    assert _process(World(), _batch()).response() == {"batchItemFailures": []}


def test_a_batch_of_successes_retries_nothing_and_records_each_registration() -> None:
    world = World()
    first, second = world.store(BEDROCK_KEY, DATA), world.store(OTHER_KEY, DATA + b"!")
    result = _process(
        world, _batch(_record(world.event(first), "m-1"), _record(world.event(second), "m-2"))
    )
    assert result.response() == {"batchItemFailures": []}
    assert [m.object_id for m in result.messages] == [
        world.item(first)["object_id"],
        world.item(second)["object_id"],
    ]


# Malformed messages


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "{not json",
        "[]",
        '"text"',
        "17",
        '{"source": "aws.s3", "source": "aws.s3"}',
        '{"detail": {"object": {"size": NaN}}}',
        '{"detail": {"object": {"size": Infinity}}}',
        "[" * 100_000 + "]" * 100_000,
    ],
)
def test_a_body_that_is_not_one_json_object_is_retried_without_reading(body) -> None:
    world = World()
    record = _record(body, "m-1")
    if body is None:
        del record["body"]
    result = _process(world, _batch(record))
    assert _outcomes(result) == {"m-1": (False, "failed", "malformed_message")}
    assert world.reader.heads == 0 and world.memory.items() == {}


def test_a_body_that_is_not_text_is_malformed() -> None:
    world = World()
    record = _record("{}", "m-1")
    record["body"] = {"source": "aws.s3"}
    assert _outcomes(_process(world, _batch(record))) == {
        "m-1": (False, "failed", "malformed_message")
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"source": "aws.ec2"}, "unexpected_event"),
        ({"detail-type": "Object Deleted"}, "unexpected_event"),
        ({"detail": None}, "malformed_event"),
    ],
)
def test_an_event_that_is_not_an_object_creation_is_retried_with_its_reason(change, reason):
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    event = {**world.event(location), **change}
    result = _process(world, _batch(_record(event, "m-1")))
    assert _outcomes(result) == {"m-1": (False, "failed", reason)}
    assert world.reader.heads == 0


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("version-id", None, "missing_version_id"),
        ("version-id", "null", "missing_version_id"),
        ("key", "  ", "missing_key"),
    ],
)
def test_an_event_that_cannot_identify_a_version_is_retried(field, value, reason) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    event = world.event(location)
    event["detail"]["object"][field] = value
    result = _process(world, _batch(_record(event, "m-1")))
    assert _outcomes(result) == {"m-1": (False, "failed", reason)}


def test_decoding_keeps_a_body_s_values_as_written() -> None:
    assert decode_body('{"a": {"b": [1, 2.5, "c", null, true]}}') == {
        "a": {"b": [1, 2.5, "c", None, True]}
    }


# Batches refused whole


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (None, "not_an_sqs_batch"),
        ([], "not_an_sqs_batch"),
        ({}, "not_an_sqs_batch"),
        ({"Records": {}}, "not_an_sqs_batch"),
        ({"Records": ["m-1"]}, "not_an_sqs_record"),
        (
            {"Records": [{**_record("{}", "m-1"), "eventSource": "aws:kinesis"}]},
            "not_an_sqs_record",
        ),
        ({"Records": [{**_record("{}", "m-1"), "messageId": None}]}, "missing_message_id"),
        ({"Records": [{**_record("{}", "m-1"), "messageId": " "}]}, "missing_message_id"),
    ],
)
def test_an_invocation_that_is_not_an_sqs_batch_is_refused_whole(event, reason) -> None:
    world = World()
    log = Logged()
    with pytest.raises(BatchRejected) as refused:
        _process(world, event, log)
    assert refused.value.reason == reason
    assert log.records == []


def test_a_bad_record_anywhere_refuses_the_batch_before_any_message_is_read() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    unnamed = _record(world.event(location), "m-2")
    del unnamed["messageId"]
    with pytest.raises(BatchRejected):
        _process(world, _batch(_record(world.event(location), "m-1"), unnamed))
    assert world.reader.heads == 0 and world.memory.items() == {}


# Duplicates


def test_two_notifications_of_one_version_in_a_batch_register_it_once() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    event = world.event(location)
    result = _process(world, _batch(_record(event, "m-1"), _record(event, "m-2")))
    assert _outcomes(result) == {
        "m-1": (True, "registered", None),
        "m-2": (True, "already_registered", None),
    }
    assert world.item(location)["duplicate_notifications"] == 1


def test_a_message_delivered_twice_in_one_batch_is_named_once_when_it_fails() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    world.reader.unavailable.add(location)
    record = _record(world.event(location), "m-1")
    result = _process(world, _batch(record, record))
    assert len(result.messages) == 2
    assert result.response() == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}


def test_a_message_redelivered_after_it_registered_is_acknowledged_again() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    batch = _batch(_record(world.event(location), "m-1"))
    _process(world, batch)
    before = world.item(location)
    again = _process(world, _batch(_record(world.event(location), "m-1", receive_count="2")))
    assert _outcomes(again) == {"m-1": (True, "already_registered", None)}
    assert without(world.item(location), *LIFECYCLE_FIELDS) == without(before, *LIFECYCLE_FIELDS)


# Conflicts


def test_a_contradicting_notification_is_acknowledged_with_its_conflict_recorded() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    _process(world, _batch(_record(world.event(location), "m-1")))
    world.reader.objects[location].etag = "0123456789abcdef0123456789abcdef"
    result = _process(world, _batch(_record(world.event(location), "m-2")))
    (message,) = result.messages
    assert (message.acknowledged, message.outcome, message.conflicts) == (
        True,
        "conflict_recorded",
        ("recorded",),
    )
    assert result.response() == {"batchItemFailures": []}
    assert world.item(location)["review_hold"] is True


# Storage failures


@pytest.mark.parametrize(
    ("failure", "reason"), [("unavailable", "read_unavailable"), ("denied", "read_denied")]
)
def test_a_failed_read_retries_only_its_message(failure: str, reason: str) -> None:
    world = World()
    failing, healthy = world.store(BEDROCK_KEY, DATA), world.store(OTHER_KEY, DATA)
    getattr(world.reader, failure).add(failing)
    batch = _batch(_record(world.event(failing), "m-1"), _record(world.event(healthy), "m-2"))
    result = _process(world, batch)
    assert _outcomes(result) == {
        "m-1": (False, "failed", reason),
        "m-2": (True, "registered", None),
    }
    getattr(world.reader, failure).discard(failing)
    retried = _process(world, _batch(_record(world.event(failing), "m-1", receive_count="2")))
    assert _outcomes(retried) == {"m-1": (True, "registered", None)}


class UnavailableOnce:
    """A registry whose next write fails as unavailable, after applying it when `applied`."""

    def __init__(self, inner: Any, *, applied: bool) -> None:
        self.inner = inner
        self.applied = applied
        self.armed = True

    def _maybe_fail(self, write) -> Any:
        if not self.armed:
            return write()
        self.armed = False
        if self.applied:
            write()
        raise RegistryUnavailable("ProvisionedThroughputExceededException")

    def put_new(self, item: Item) -> Item | None:
        return self._maybe_fail(lambda: self.inner.put_new(item))

    def get(self, object_id: str) -> Item | None:
        return self.inner.get(object_id)

    def update(self, object_id: str, change: Update) -> Item | None:
        return self._maybe_fail(lambda: self.inner.update(object_id, change))


@pytest.mark.parametrize("applied", [False, True])
def test_an_unavailable_registry_retries_the_message_and_its_retry_registers_once(applied):
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    registry = UnavailableOnce(world.memory, applied=applied)
    batch = _batch(_record(world.event(location), "m-1"))
    result = _process(world, batch, registry=registry)
    assert _outcomes(result) == {"m-1": (False, "failed", "registry_unavailable")}
    assert result.messages[0].error == "RegistryUnavailable"
    assert (len(world.memory.items()) == 1) is applied

    retried = _process(world, batch, registry=registry)
    outcome = "already_registered" if applied else "registered"
    assert _outcomes(retried) == {"m-1": (True, outcome, None)}
    item = world.item(location)
    assert item["processing_state"] == "registered" and item["conflicts"] == {}


def test_an_incomplete_read_is_retried_and_writes_nothing() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    world.reader.objects[location].served = DATA[:-1]
    result = _process(world, _batch(_record(world.event(location), "m-1")))
    assert _outcomes(result) == {"m-1": (False, "failed", "incomplete_read")}
    assert world.memory.items() == {}


def test_an_unexpected_error_is_contained_to_its_message() -> None:
    world = World()
    broken, healthy = world.store(BEDROCK_KEY, DATA), world.store(OTHER_KEY, DATA)

    class Exploding:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def head(self, location: ObjectLocation, owner: str):
            if location == broken:
                raise KeyError("the key and bytes of the object")
            return self.inner.head(location, owner)

        def stream(self, location: ObjectLocation, owner: str, chunk_size: int):
            return self.inner.stream(location, owner, chunk_size)

    log = Logged()
    batch = _batch(_record(world.event(broken), "m-1"), _record(world.event(healthy), "m-2"))
    result = _process(world, batch, log, reader=Exploding(world.reader))
    assert _outcomes(result) == {
        "m-1": (False, "failed", "unexpected_error"),
        "m-2": (True, "registered", None),
    }
    assert result.messages[0].error == "KeyError"
    assert "the key and bytes" not in log.text()


# Running out of time


def test_messages_not_started_before_the_start_margin_are_retried_unread() -> None:
    world = World()
    locations = [world.store(BEDROCK_KEY.replace("9f2c", f"{n:04x}"), DATA) for n in range(4)]
    batch = _batch(*(_record(world.event(loc), f"m-{n}") for n, loc in enumerate(locations)))
    # 100 seconds left, and each question about the time costs 10 seconds: the first
    # message starts with 100 left, and its hashing asks twice, so the second finds 70.
    budget = FixedBudget(remaining=100.0, cost=10.0)
    log = Logged()

    result = _process(world, batch, log, budget=budget)

    started = [m.message_id for m in result.messages if m.outcome == "registered"]
    assert started == ["m-0"]
    unstarted = [m for m in result.messages if m.outcome == "not_started"]
    assert unstarted and all(
        m.reason == "time_remaining_below_start_margin" and not m.acknowledged for m in unstarted
    )
    # Once one message is not started, none after it is.
    outcomes = [m.outcome for m in result.messages]
    assert outcomes == sorted(outcomes, key=lambda o: o == "not_started")
    assert result.failed == tuple(m.message_id for m in unstarted)
    assert len(world.memory.items()) == len(started)
    assert world.reader.heads == len(started)

    retried = _process(
        world, _batch(*(_record(world.event(l), f"m-{n}") for n, l in enumerate(locations)))
    )
    assert [m.outcome for m in retried.messages] == [
        "already_registered" if m.message_id in started else "registered" for m in retried.messages
    ]


def test_no_message_starts_when_the_invocation_starts_inside_the_start_margin() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    result = _process(
        world,
        _batch(_record(world.event(location), "m-1")),
        budget=FixedBudget(remaining=START_MARGIN),
    )
    assert _outcomes(result) == {"m-1": (False, "not_started", "time_remaining_below_start_margin")}
    assert world.reader.heads == 0


def test_a_message_started_with_little_time_left_registers_with_its_digest_deferred() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    # The message starts with 80 seconds left; by the hashing check, 60 remain.
    budget = FixedBudget(remaining=80.0, cost=20.0)
    result = _process(world, _batch(_record(world.event(location), "m-1")), budget=budget)
    assert _outcomes(result) == {"m-1": (True, "registered", None)}
    assert world.item(location)["digest_state"] == "deferred"


def test_the_start_margin_may_not_be_below_registration_s_own_margin() -> None:
    world = World()
    with pytest.raises(ValueError, match="start margin"):
        process_batch(_batch(), world.services(), start_margin_seconds=59.0, log=Logged())


# What is logged


def test_the_log_names_each_message_and_its_outcome_and_never_its_content() -> None:
    world = World()
    location = world.store(GATEWAY_KEY, DATA)
    world.reader.unavailable.add(location)
    log = Logged()
    body = json.dumps(world.event(location))
    _process(world, _batch(_record(body, "m-1", receive_count="3")), log)
    (message,) = log.messages()
    assert message == {
        "event": "registration_message",
        "message_id": "m-1",
        "acknowledged": False,
        "outcome": "failed",
        "reason": "read_unavailable",
        "error": "ReadUnavailable",
        "receive_count": 3,
    }
    text = log.text()
    for secret in (GATEWAY_KEY, "payload-0001", DATA.decode(), body):
        assert secret not in text


def test_a_registered_message_logs_its_object_id_and_conflict_outcomes() -> None:
    result = MessageResult(
        "m-1", True, "conflict_recorded", object_id="abc", conflicts=("recorded", "overflowed")
    )
    assert result.log_record() == {
        "event": "registration_message",
        "message_id": "m-1",
        "acknowledged": True,
        "outcome": "conflict_recorded",
        "object_id": "abc",
        "conflicts": ["recorded", "overflowed"],
    }


@pytest.mark.parametrize("count", ["x", "", "-1", "١", None])
def test_a_receive_count_that_is_not_a_count_is_left_out(count) -> None:
    record = _record("{}", "m-1")
    record["attributes"]["ApproximateReceiveCount"] = count
    (message,) = read_batch(_batch(record))
    assert message.receive_count is None


# Numbers that are not finite, wherever they are written


def _with_number(event: dict, number: str, where: str) -> str:
    """The event as a body, with `number` written as JSON text at `where`."""
    marker = 987654.321
    if where == "size":
        event["detail"]["object"]["size"] = marker
    elif where == "ignored":
        event["detail"]["unused"] = {"deep": [1, marker]}
    else:
        event["unused"] = marker
    body = json.dumps(event)
    assert str(marker) in body
    return body.replace(str(marker), number)


@pytest.mark.parametrize("number", ["1e999", "-1e999", "1E400", "-0.1e1000"])
@pytest.mark.parametrize("where", ["size", "ignored", "top"])
def test_a_number_that_overflows_is_malformed_and_its_neighbours_register(number, where) -> None:
    world = World()
    before, overflowing, after = (
        world.store(BEDROCK_KEY.replace("9f2c", name), DATA) for name in ("0001", "0002", "0003")
    )
    batch = _batch(
        _record(world.event(before), "m-1"),
        _record(_with_number(world.event(overflowing), number, where), "m-2"),
        _record(world.event(after), "m-3"),
    )
    result = _process(world, batch)
    assert _outcomes(result) == {
        "m-1": (True, "registered", None),
        "m-2": (False, "failed", "malformed_message"),
        "m-3": (True, "registered", None),
    }
    assert world.reader.heads == 2
    assert len(world.memory.items()) == 2


@pytest.mark.parametrize("number", ["0", "-0.0", "1.5e3", "12345678901234567890", "2.5E-3"])
def test_finite_numbers_are_kept_where_they_are_ignored(number: str) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    body = _with_number(world.event(location), number, "ignored")
    assert _outcomes(_process(world, _batch(_record(body, "m-1")))) == {
        "m-1": (True, "registered", None)
    }


# Optional telemetry


@pytest.mark.parametrize("count", ["9" * 5000, "1" + "0" * 40, "12345678901"])
def test_a_receive_count_that_is_too_large_is_left_out_and_the_batch_still_registers(count):
    world = World()
    first, second = world.store(BEDROCK_KEY, DATA), world.store(OTHER_KEY, DATA)
    log = Logged()
    batch = _batch(
        _record(world.event(first), "m-1"),
        _record(world.event(second), "m-2", receive_count=count),
    )
    result = _process(world, batch, log)
    assert _outcomes(result) == {
        "m-1": (True, "registered", None),
        "m-2": (True, "registered", None),
    }
    assert [m.receive_count for m in result.messages] == [1, None]
    assert "receive_count" not in log.messages()[1]


# Counting a batch


def test_the_batch_counts_records_and_retried_message_ids_apart() -> None:
    world = World()
    failing, healthy = world.store(BEDROCK_KEY, DATA), world.store(OTHER_KEY, DATA)
    world.reader.unavailable.add(failing)
    record = _record(world.event(failing), "m-1")
    log = Logged()
    result = _process(world, _batch(record, record, _record(world.event(healthy), "m-2")), log)
    assert result.response() == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert log.records[-1] == {
        "event": "registration_batch",
        "records": 3,
        "acknowledged_records": 1,
        "retried_records": 2,
        "retried_message_ids": 1,
        "outcomes": {"failed": 2, "registered": 1},
    }
