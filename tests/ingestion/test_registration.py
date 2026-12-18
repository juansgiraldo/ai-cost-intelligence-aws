"""Registering a version: its state and record, repeated and concurrent notifications, lost
responses and read failures."""

from pathlib import Path

import pytest
from registration_support import (
    BEDROCK_KEY,
    CUR_BUCKET,
    CUR_DATA_KEY,
    GATEWAY_KEY,
    OWNER,
    PAYER,
    ResponseLost,
    World,
    derived_event,
    documented_event,
    sha256_checksum,
    without,
)

from ai_cost_intelligence import ingestion
from ai_cost_intelligence.ingestion.checksums import IncompleteRead
from ai_cost_intelligence.ingestion.events import InvalidEvent
from ai_cost_intelligence.ingestion.memory import StoredObject
from ai_cost_intelligence.ingestion.protocols import ReadDenied, ReadUnavailable
from ai_cost_intelligence.ingestion.records import Item
from ai_cost_intelligence.ingestion.registration import Outcome

LIFECYCLE = ("duplicate_notifications", "last_notified_at")


def _all_values(item: Item) -> list[object]:
    values: list[object] = []
    for value in item.values():
        values += _all_values(value) if isinstance(value, dict) else [value]
    return values


def _assert_well_formed(item: Item) -> None:
    """No attribute is null or an empty string, and every absent field has a reason."""
    assert None not in _all_values(item) and "" not in _all_values(item)
    for name in ("size", "s3_etag", "s3_last_modified", "s3_checksum", "content_sha256"):
        assert (name in item) != (f"{name}_reason" in item), name
    for name in ("route_id", "object_role", "scope_value", "scope_basis", "batch_key"):
        assert (name in item) != (f"{name}_reason" in item), name


def test_the_documented_event_registers_exactly_once_as_unrouted() -> None:
    world = World()
    world.store("example-key", b"hello")
    first = world.register(documented_event())
    second = world.register(documented_event())
    assert first.outcome is Outcome.REGISTERED
    assert second.outcome is Outcome.ALREADY_REGISTERED
    (item,) = world.memory.items().values()
    assert (item["processing_state"], item["state_reason"]) == ("unrouted", "no_route")
    assert item["route_id_reason"] == item["batch_key_reason"] == "no_route"
    _assert_well_formed(item)


def test_a_bedrock_log_registers_with_its_facts_digest_scope_and_batch() -> None:
    world = World()
    data = b'{"schemaType":"ModelInvocationLog"}\n'
    location = world.store(BEDROCK_KEY, data, checksum=sha256_checksum(data))
    result = world.register(world.event(location))
    item = world.item(location)
    assert result.outcome is Outcome.REGISTERED and result.object_id == item["object_id"]
    assert item["schema"] == "raw-object-registration/v1"
    assert (item["bucket"], item["key"], item["version_id"]) == (
        location.bucket,
        location.key,
        location.version_id,
    )
    assert item["bucket_owner_account"] == OWNER
    assert (item["size"], item["facts_source"]) == (len(data), "head")
    assert item["s3_checksum"] == {**sha256_checksum(data).attribute()}
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "match"
    assert (item["processing_state"], item["state_reason"], item["state_version"]) == (
        "registered",
        "route_matched",
        0,
    )
    assert (item["scope_kind"], item["scope_value"], item["scope_basis"]) == (
        "usage_account",
        OWNER,
        "key_segment_allowed",
    )
    assert item["batch_key"] == "bedrock-invocation-logs/111122223333/us-east-1/2026-11-03"
    assert item["review_hold"] is False and item["conflicts"] == {} and item["conflict_count"] == 0
    assert item["conflicts_overflow"] is False and item["repairs"] == {}
    assert (
        item["duplicate_notifications"] == 0 and item["last_notified_at"] == item["discovered_at"]
    )
    assert (item["event_version"], item["create_reason"], item["requester"]) == (
        "1.3",
        "PutObject",
        "123456789012",
    )
    assert item["routes_digest"] == world.routes.digest and item["handler_version"] == "test"
    _assert_well_formed(item)


def test_a_cur_object_records_the_payer_account_and_never_a_usage_account() -> None:
    world = World()
    location = world.store(CUR_DATA_KEY, b"line_item_usage_account_id\n", bucket=CUR_BUCKET)
    world.register(world.event(location))
    item = world.item(location)
    assert (item["scope_kind"], item["scope_value"]) == ("payer_account", PAYER)
    assert OWNER not in [item.get("scope_value")] and "usage_account" not in _all_values(item)


def test_a_gateway_payload_registers_without_a_batch() -> None:
    world = World()
    location = world.store(GATEWAY_KEY, b"{}")
    world.register(world.event(location))
    item = world.item(location)
    assert item["processing_state"] == "registered" and "batch_key" not in item
    assert item["batch_key_reason"] == "no_batch_rule"


def test_an_unrecognized_object_is_registered_without_a_batch() -> None:
    world = World()
    key = "bedrock/AWSLogs/111122223333/BedrockModelInvocationLogs/data/large-body.json"
    location = world.store(key, b"{}")
    world.register(world.event(location))
    item = world.item(location)
    assert (item["processing_state"], item["object_role"]) == ("registered", "unrecognized_object")
    assert item["batch_key_reason"] == "layout_not_recognized"


def test_an_unknown_scope_leaves_the_object_unrouted_with_its_reason() -> None:
    world = World()
    key = (
        "bedrock/AWSLogs/999988887777/BedrockModelInvocationLogs/us-east-1/2026/11/03/10/f.json.gz"
    )
    location = world.store(key, b"{}")
    world.register(world.event(location))
    item = world.item(location)
    assert (item["processing_state"], item["state_reason"]) == ("unrouted", "account_not_allowed")
    assert item["scope_value_reason"] == "account_not_allowed"
    _assert_well_formed(item)


def test_a_version_missing_before_it_is_read_registers_as_unreadable_from_the_event() -> None:
    world = World()
    event = derived_event(key=BEDROCK_KEY, size=31, etag="0123456789abcdef0123456789abcdef")
    result = world.register(event)
    item = world.item(result.object_id or "")
    assert (item["processing_state"], item["state_reason"]) == ("unreadable", "version_not_found")
    assert (item["size"], item["s3_etag"], item["facts_source"]) == (
        31,
        "0123456789abcdef0123456789abcdef",
        "event",
    )
    for name in ("s3_last_modified", "s3_checksum", "content_sha256", "digest_state"):
        assert item[f"{name}_reason"] == "version_not_read"
    assert item["route_id"] == "bedrock-invocation-logs"
    _assert_well_formed(item)


def test_a_key_not_found_registers_as_unreadable_with_that_reason() -> None:
    world = World()
    location = world.store("folder/red flower.json", b"x")
    world.reader.missing_keys.add(location)
    world.register(world.event(location))
    item = world.item(location)
    assert (item["processing_state"], item["state_reason"]) == ("unreadable", "key_not_found")
    assert item["key"] == "folder/red flower.json"


@pytest.mark.parametrize("error", [ReadDenied, ReadUnavailable])
def test_denied_and_transient_reads_fail_the_notification_and_register_nothing(
    error: type[Exception],
) -> None:
    world = World()
    location = world.store(BEDROCK_KEY)
    (world.reader.denied if error is ReadDenied else world.reader.unavailable).add(location)
    with pytest.raises(error):
        world.register(world.event(location))
    assert world.memory.items() == {}


@pytest.mark.parametrize("served", [b"hell", b"hello!"])
def test_an_incomplete_read_fails_the_notification_and_records_nothing(served: bytes) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, b"hello")
    world.reader.objects[location] = StoredObject(b"hello", served=served)
    with pytest.raises(IncompleteRead):
        world.register(world.event(location))
    assert world.memory.items() == {}


def test_an_event_that_cannot_identify_a_version_is_not_registered() -> None:
    world = World()
    event = derived_event(key=BEDROCK_KEY)
    del event["detail"]["object"]["version-id"]
    with pytest.raises(InvalidEvent):
        world.register(event)
    assert world.memory.items() == {} and world.reader.heads == 0


def test_repeated_notifications_register_once_and_count_as_telemetry() -> None:
    world = World()
    location = world.store(BEDROCK_KEY)
    results = [world.register(world.event(location, event_id=f"id-{n}")) for n in range(3)]
    assert [r.outcome for r in results] == [
        Outcome.REGISTERED,
        Outcome.ALREADY_REGISTERED,
        Outcome.ALREADY_REGISTERED,
    ]
    item = world.item(location)
    assert item["duplicate_notifications"] == 2
    assert item["last_notified_at"] != item["discovered_at"]
    assert len(world.memory.items()) == 1


def test_a_duplicate_changes_nothing_but_the_duplicate_telemetry() -> None:
    world = World()
    location = world.store(BEDROCK_KEY)
    world.register(world.event(location))
    before = world.item(location)
    world.register(world.event(location))
    after = world.item(location)
    assert without(after, *LIFECYCLE) == without(before, *LIFECYCLE)


@pytest.mark.parametrize("first_wins", [True, False])
def test_concurrent_registrations_leave_one_item_with_the_winners_discovery_time(
    first_wins: bool,
) -> None:
    world = World()
    location = world.store(BEDROCK_KEY)
    first = world.prepare(world.event(location))
    second = world.prepare(world.event(location))
    assert first.item["discovered_at"] != second.item["discovered_at"]
    winner, loser = (first, second) if first_wins else (second, first)
    assert world.commit(winner).outcome is Outcome.REGISTERED
    assert world.commit(loser).outcome is Outcome.ALREADY_REGISTERED
    (item,) = world.memory.items().values()
    assert item["discovered_at"] == winner.item["discovered_at"]
    assert item["duplicate_notifications"] == 1


def test_a_lost_response_is_retried_as_already_registered() -> None:
    world = World()
    location = world.store(BEDROCK_KEY)
    world.registry.lose.append("put_new")
    with pytest.raises(ResponseLost):
        world.register(world.event(location))
    written = world.item(location)
    result = world.register(world.event(location))
    assert result.outcome is Outcome.ALREADY_REGISTERED
    assert without(world.item(location), *LIFECYCLE) == without(written, *LIFECYCLE)


def test_no_registration_records_readiness_completeness_or_finality() -> None:
    world = World()
    for key in (BEDROCK_KEY, GATEWAY_KEY):
        world.register(world.event(world.store(key)))
    manifest = (
        "cur/ai-cost-export/metadata/BILLING_PERIOD=2026-11/20261103T101500Z-4f1c2a/Manifest.json"
    )
    for key in (CUR_DATA_KEY, manifest):
        world.register(world.event(world.store(key, bucket=CUR_BUCKET)))
    for item in world.memory.items().values():
        words = " ".join([*item, *(str(v) for v in _all_values(item))]).lower()
        for word in ("ready", "readiness", "complete", "final"):
            assert word not in words, (word, item["key"])


def test_the_duplicate_counter_is_written_and_never_read() -> None:
    """The counter is telemetry: it is set at registration and incremented by a duplicate,
    and no decision or condition reads it."""
    package = Path(ingestion.__file__).parent
    found = {
        path.name: path.read_text("utf-8").count('"duplicate_notifications"')
        for path in sorted(package.glob("*.py"))
    }
    assert {name: count for name, count in found.items() if count} == {"registration.py": 2}
    source = (package / "registration.py").read_text("utf-8")
    assert '"duplicate_notifications": 0,' in source
    assert '("duplicate_notifications", 1)' in source
