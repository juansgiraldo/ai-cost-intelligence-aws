"""Controlled repair of an unreadable registration, and completion of a deferred digest."""

import hashlib

import pytest
from registration_support import (
    BEDROCK_KEY,
    ResponseLost,
    World,
    sha256_checksum,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.checksums import IncompleteRead
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.protocols import HeadFacts, ObjectLocation
from ai_cost_intelligence.ingestion.records import WRITE_ONCE_FIELDS, Item, Update
from ai_cost_intelligence.ingestion.registration import Outcome
from ai_cost_intelligence.ingestion.repair import (
    RepairOutcome,
    RepairRefused,
    complete_digest,
    repair_registration,
)

DATA = b"one version's bytes"


def _unreadable(world: World, **event: object) -> tuple[ObjectLocation, str]:
    """Register a version that S3 reports missing, keeping its bytes aside so a later test
    step can make it readable again."""
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    notification = world.event(location, **event)
    hidden = world.reader.objects.pop(location)
    world.register(notification)
    world.hidden = hidden  # type: ignore[attr-defined]
    item = world.item(location)
    assert item["processing_state"] == "unreadable"
    assert item["state_reason"] == "version_not_found"
    return location, str(item["object_id"])


def _restore(world: World, location: ObjectLocation) -> None:
    world.reader.objects[location] = world.hidden  # type: ignore[attr-defined]


def _deferred(world: World, data: bytes = DATA, **stored: object) -> tuple[ObjectLocation, str]:
    location = world.store(BEDROCK_KEY, data, **stored)  # type: ignore[arg-type]
    world.register(world.event(location), budget=FixedBudget(remaining=0.0))
    item = world.item(location)
    assert item["processing_state"] == "registered" and item["digest_state"] == "deferred"
    return location, str(item["object_id"])


def _write_once(item: Item) -> dict[str, object]:
    return {name: item.get(name) for name in WRITE_ONCE_FIELDS}


# Repair


def test_a_readable_version_is_registered_by_repair_in_one_update() -> None:
    world = World()
    location, object_id = _unreadable(world)
    before = world.item(location)
    _restore(world, location)
    writes = world.memory.writes

    result = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert result.outcome is RepairOutcome.REPAIRED and world.memory.writes == writes + 1
    item = world.item(location)
    assert _write_once(item) == _write_once(before)
    assert item["processing_state"] == "registered" and item["state_reason"] == "route_matched"
    assert item["state_version"] == 1 and item["facts_source"] == "head"
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "match"
    assert item["review_hold"] is False
    assert not [
        name for name in item if name.endswith("_reason") and item[name] == "version_not_read"
    ]
    (record,) = item["repairs"].values()  # type: ignore[union-attr]
    assert record["kind"] == "repair" and record["previous_state_reason"] == "version_not_found"  # type: ignore[index]


def test_a_repair_whose_read_fails_again_changes_nothing() -> None:
    world = World()
    location, object_id = _unreadable(world)
    before = world.item(location)
    result = repair_registration(object_id, "retry", "repair-1", world.services())
    assert (result.outcome, result.reason) == (RepairOutcome.READ_FAILED_AGAIN, "version_not_found")
    assert world.item(location) == before


def test_a_repair_that_contradicts_the_stored_facts_records_a_conflict_and_the_hold() -> None:
    world = World()
    location, object_id = _unreadable(world, etag="0" * 32)
    _restore(world, location)
    result = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert result.outcome is RepairOutcome.CONTRADICTION
    item = world.item(location)
    assert item["processing_state"] == "unreadable" and item["state_version"] == 0
    assert item["review_hold"] is True and item["conflict_count"] == 1
    (entry,) = item["conflicts"].values()  # type: ignore[union-attr]
    assert entry["fields"] == "s3_etag" and entry["source"] == "repair"  # type: ignore[index]
    assert item["repairs"] == {}
    with pytest.raises(RepairRefused, match="held"):
        repair_registration(object_id, "again", "repair-2", world.services())


def test_a_repair_that_finds_a_checksum_mismatch_holds_the_item_in_the_same_update() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=wrong_checksum())
    notification = world.event(location)
    stored = world.reader.objects.pop(location)
    world.register(notification)
    object_id = str(world.item(location)["object_id"])
    world.reader.objects[location] = stored
    writes = world.memory.writes

    result = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert result.outcome is RepairOutcome.REPAIRED and world.memory.writes == writes + 1
    item = world.item(location)
    assert item["processing_state"] == "registered" and item["s3_checksum_agreement"] == "mismatch"
    assert item["review_hold"] is True and item["conflict_count"] == 1


def test_a_repair_loses_to_a_change_of_state_version_and_reports_why() -> None:
    world = World()
    location, object_id = _unreadable(world)
    _restore(world, location)
    world.registry.before.append(
        ("update", lambda: world.memory.update(object_id, Update(add=(("state_version", 1),))))
    )
    result = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert (result.outcome, result.reason) == (RepairOutcome.NOT_APPLIED, "stale_state_version")
    item = world.item(location)
    assert item["processing_state"] == "unreadable" and item["repairs"] == {}


def test_a_repeated_repair_operation_is_applied_once() -> None:
    world = World()
    location, object_id = _unreadable(world)
    _restore(world, location)
    world.registry.lose.append("update")
    with pytest.raises(ResponseLost):
        repair_registration(object_id, "version restored", "repair-1", world.services())
    repaired = world.item(location)
    again = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert again.outcome is RepairOutcome.ALREADY_APPLIED
    assert world.item(location) == repaired and repaired["state_version"] == 1


@pytest.mark.parametrize(
    ("reason", "operation_id", "refusal"),
    [("", "repair-1", "missing_reason"), ("why", "", "missing_operation_id")],
)
def test_a_repair_needs_a_reason_and_an_operation_id(
    reason: str, operation_id: str, refusal: str
) -> None:
    world = World()
    _, object_id = _unreadable(world)
    with pytest.raises(RepairRefused, match=refusal):
        repair_registration(object_id, reason, operation_id, world.services())


def test_a_repair_is_refused_for_a_registration_that_is_not_unreadable() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    world.register(world.event(location))
    object_id = str(world.item(location)["object_id"])
    with pytest.raises(RepairRefused, match="not_unreadable"):
        repair_registration(object_id, "why", "repair-1", world.services())
    with pytest.raises(RepairRefused, match="not_registered"):
        repair_registration("0" * 64, "why", "repair-1", world.services())


def test_a_repair_is_refused_when_the_stored_identity_does_not_hold() -> None:
    world = World()
    location, _ = _unreadable(world)
    forged = {**world.item(location), "object_id": "f" * 64}
    assert world.memory.put_new(forged) is None
    with pytest.raises(RepairRefused, match="identity_mismatch"):
        repair_registration("f" * 64, "why", "repair-1", world.services())


def test_a_repair_reads_exactly_the_stored_bucket_key_and_version() -> None:
    world = World()
    location, object_id = _unreadable(world)
    _restore(world, location)
    heads: list[ObjectLocation] = []
    original = world.reader.head

    def head(where: ObjectLocation, owner: str) -> HeadFacts:
        heads.append(where)
        return original(where, owner)

    world.reader.head = head  # type: ignore[method-assign]
    repair_registration(object_id, "version restored", "repair-1", world.services())
    assert heads == [location]


def test_a_later_notification_of_a_repaired_version_is_already_registered() -> None:
    world = World()
    location, object_id = _unreadable(world)
    _restore(world, location)
    repair_registration(object_id, "version restored", "repair-1", world.services())
    repaired = world.item(location)
    result = world.register(world.event(location))
    assert result.outcome is Outcome.ALREADY_REGISTERED
    item = world.item(location)
    assert (
        item["duplicate_notifications"] == 1 and item["state_version"] == repaired["state_version"]
    )


# Digest completion


def test_completion_verifies_a_deferred_digest_without_changing_state() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=sha256_checksum(DATA))
    before = world.item(location)
    result = complete_digest(object_id, "complete-1", world.services())
    assert result.outcome is RepairOutcome.COMPLETED
    item = world.item(location)
    assert _write_once(item) == _write_once(before)
    assert item["processing_state"] == "registered" and item["state_version"] == 0
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "match"
    for name in ("content_sha256_reason", "digest_reason", "s3_checksum_agreement_reason"):
        assert name not in item
    assert item["review_hold"] is False


def test_completion_records_a_mismatch_and_the_hold_with_the_digest() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=wrong_checksum())
    writes = world.memory.writes
    assert (
        complete_digest(object_id, "complete-1", world.services()).outcome
        is RepairOutcome.COMPLETED
    )
    assert world.memory.writes == writes + 1
    item = world.item(location)
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "mismatch"
    assert item["review_hold"] is True and item["conflict_count"] == 1
    (entry,) = item["conflicts"].values()  # type: ignore[union-attr]
    assert entry["source"] == "digest_completion"  # type: ignore[index]


def test_completion_of_an_uncomparable_checksum_records_no_conflict() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=sha256_checksum(b"x", kind="COMPOSITE"))
    complete_digest(object_id, "complete-1", world.services())
    item = world.item(location)
    assert item["s3_checksum_agreement"] == "not_comparable" and item["review_hold"] is False


def test_completion_against_a_full_conflict_map_sets_overflow_and_the_hold() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=wrong_checksum())
    for n in range(10):
        world.memory.update(
            object_id,
            Update(
                entries=(("conflicts", f"{n:064x}", {"fields": "other"}),),
                add=(("conflict_count", 1),),
            ),
        )
    full = world.item(location)["conflicts"]
    assert (
        complete_digest(object_id, "complete-1", world.services()).outcome
        is RepairOutcome.COMPLETED
    )
    item = world.item(location)
    assert item["conflicts"] == full and item["conflict_count"] == 10
    assert item["conflicts_overflow"] is True and item["review_hold"] is True
    assert item["s3_checksum_agreement"] == "mismatch"


def test_an_incomplete_read_during_completion_writes_nothing() -> None:
    world = World()
    location, object_id = _deferred(world)
    before = world.item(location)
    world.reader.objects[location].served = DATA[:-1]
    with pytest.raises(IncompleteRead):
        complete_digest(object_id, "complete-1", world.services())
    assert world.item(location) == before


def test_a_repeated_completion_operation_is_applied_once() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=wrong_checksum())
    world.registry.lose.append("update")
    with pytest.raises(ResponseLost):
        complete_digest(object_id, "complete-1", world.services())
    completed = world.item(location)
    again = complete_digest(object_id, "complete-1", world.services())
    assert again.outcome is RepairOutcome.ALREADY_APPLIED
    assert world.item(location) == completed and completed["conflict_count"] == 1


def test_completion_is_refused_unless_the_digest_is_deferred() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    world.register(world.event(location))
    verified = str(world.item(location)["object_id"])
    with pytest.raises(RepairRefused, match="digest_not_deferred"):
        complete_digest(verified, "complete-1", world.services())
    unreadable_world = World()
    _, unreadable = _unreadable(unreadable_world)
    with pytest.raises(RepairRefused, match="not_registered_state"):
        complete_digest(unreadable, "complete-1", unreadable_world.services())


def test_a_completion_racing_one_with_the_same_digest_is_already_completed() -> None:
    world = World()
    location, object_id = _deferred(world, checksum=sha256_checksum(DATA))
    world.registry.before.append(
        ("update", lambda: complete_digest(object_id, "complete-2", world.services()))
    )
    result = complete_digest(object_id, "complete-1", world.services())
    assert result.outcome is RepairOutcome.ALREADY_COMPLETED
    item = world.item(location)
    assert list(item["repairs"]) == ["complete-2"]  # type: ignore[arg-type]
    assert item["review_hold"] is False


def test_a_completion_racing_a_different_digest_records_a_contradiction() -> None:
    world = World()
    location, object_id = _deferred(world)
    other = hashlib.sha256(b"something else").hexdigest()
    world.registry.before.append(
        (
            "update",
            lambda: world.memory.update(
                object_id,
                Update(set=(("content_sha256", other), ("digest_state", "verified"))),
            ),
        )
    )
    result = complete_digest(object_id, "complete-1", world.services())
    assert result.outcome is RepairOutcome.CONTRADICTION
    item = world.item(location)
    assert item["content_sha256"] == other and item["review_hold"] is True
    (entry,) = item["conflicts"].values()  # type: ignore[union-attr]
    assert entry["fields"] == "content_sha256"  # type: ignore[index]
    assert item["repairs"] == {}


def test_completion_of_a_version_now_missing_changes_nothing() -> None:
    world = World()
    location, object_id = _deferred(world)
    before = world.item(location)
    del world.reader.objects[location]
    result = complete_digest(object_id, "complete-1", world.services())
    assert (result.outcome, result.reason) == (RepairOutcome.READ_FAILED_AGAIN, "version_not_found")
    assert world.item(location) == before
