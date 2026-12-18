"""Contradictions and unknowns, conflict recording within its bound, and the preservation of
discovery time, identity and advanced processing state."""

import copy

import pytest
from registration_support import (
    BEDROCK_KEY,
    LIFECYCLE_FIELDS,
    ROUTES,
    ResponseLost,
    World,
    fill_conflicts,
    routes_document,
    sha256_checksum,
    without,
)

from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.memory import FixedBudget, StoredObject
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import IDENTITY_FIELDS, Conflict, Update, conflict
from ai_cost_intelligence.ingestion.registration import ConflictOutcome, Outcome, record_conflicts
from ai_cost_intelligence.ingestion.routes import load_routes

LIFECYCLE = ("duplicate_notifications", "last_notified_at")


def _registered(world: World, data: bytes = b"hello") -> ObjectLocation:
    location = world.store(BEDROCK_KEY, data)
    assert world.register(world.event(location)).outcome is Outcome.REGISTERED
    return location


def _report_etag(world: World, location: ObjectLocation, etag: str) -> None:
    """Make S3 report a different ETag for the same version, a contradiction."""
    stored = world.reader.objects[location]
    world.reader.objects[location] = StoredObject(stored.data, etag=etag, checksum=stored.checksum)


def _contradict(world: World, location: ObjectLocation, n: int) -> None:
    _report_etag(world, location, f"{n:032x}")
    result = world.register(world.event(location))
    assert result.outcome is Outcome.CONFLICT_RECORDED


def _claim(world: World, location: ObjectLocation) -> None:
    item = world.item(location)
    seen = item["state_version"]
    assert isinstance(seen, int)
    claim = Update(
        conditions=claim_conditions(seen),
        set=(("processing_state", "claimed"),),
        add=(("state_version", 1),),
    )
    assert world.memory.update(str(item["object_id"]), claim) is None


def test_a_contradiction_is_recorded_once_and_sets_the_hold() -> None:
    world = World()
    location = _registered(world)
    before = world.item(location)
    world.reader.objects[location] = StoredObject(b"HELLO!", etag=str(before["s3_etag"]))
    result = world.register(world.event(location))
    assert result.outcome is Outcome.CONFLICT_RECORDED
    assert result.conflicts == (ConflictOutcome.RECORDED, ConflictOutcome.RECORDED)
    item = world.item(location)
    assert item["review_hold"] is True and item["conflict_count"] == 2
    recorded = item["conflicts"]
    assert isinstance(recorded, dict)
    assert sorted(entry["fields"] for entry in recorded.values()) == ["content_sha256", "size"]  # type: ignore[index]
    assert item["size"] == 5 and item["content_sha256"] == before["content_sha256"]
    assert item["duplicate_notifications"] == 0

    again = world.register(world.event(location))
    assert again.conflicts == (ConflictOutcome.ALREADY_RECORDED, ConflictOutcome.ALREADY_RECORDED)
    assert world.item(location) == item


def test_two_concurrent_recorders_of_the_same_conflict_apply_it_once() -> None:
    world = World()
    location = _registered(world)
    _report_etag(world, location, "f" * 32)
    first = world.prepare(world.event(location))
    second = world.prepare(world.event(location))
    assert world.commit(first).conflicts == (ConflictOutcome.RECORDED,)
    assert world.commit(second).conflicts == (ConflictOutcome.ALREADY_RECORDED,)
    assert world.item(location)["conflict_count"] == 1


def test_an_unknown_value_is_never_a_conflict_and_is_never_filled_by_a_duplicate() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, b"hello")
    world.register(world.event(location), budget=FixedBudget(remaining=0.0))
    deferred = world.item(location)
    assert deferred["digest_state"] == "deferred" and "content_sha256" not in deferred
    result = world.register(world.event(location))
    assert result.outcome is Outcome.ALREADY_REGISTERED
    after = world.item(location)
    assert without(after, *LIFECYCLE) == without(deferred, *LIFECYCLE)


def test_an_event_sourced_registration_is_not_contradicted_by_missing_event_facts() -> None:
    world = World()
    event = World().event(ObjectLocation("amzn-s3-demo-bucket1", BEDROCK_KEY, "v1"))
    world.register(event)
    trimmed = copy.deepcopy(event)
    del trimmed["detail"]["object"]["size"], trimmed["detail"]["object"]["etag"]
    assert world.register(trimmed).outcome is Outcome.ALREADY_REGISTERED


def test_a_changed_classification_is_one_contradiction_and_a_changed_digest_alone_is_not() -> None:
    world = World()
    location = _registered(world)
    reformatted = load_routes(routes_document() + b"\n\n")
    assert reformatted.digest != world.routes.digest
    world.routes = reformatted
    assert world.register(world.event(location)).outcome is Outcome.ALREADY_REGISTERED

    renamed = copy.deepcopy(ROUTES)
    renamed["routes"][0]["route_id"] = "bedrock-logs-renamed"
    world.routes = load_routes(routes_document(renamed))
    result = world.register(world.event(location))
    assert result.conflicts == (ConflictOutcome.RECORDED,)
    item = world.item(location)
    (entry,) = item["conflicts"].values()  # type: ignore[union-attr]
    assert entry["fields"] == "route_id,batch_key"  # type: ignore[index]
    assert item["route_id"] == "bedrock-invocation-logs"


def test_eleven_different_conflicts_fill_the_map_and_set_the_overflow_flag() -> None:
    world = World()
    location = _registered(world)
    for n in range(10):
        _contradict(world, location, n)
    full = world.item(location)
    assert full["conflict_count"] == 10 and full["conflicts_overflow"] is False
    _contradict(world, location, 10)
    item = world.item(location)
    assert item["conflicts"] == full["conflicts"] and item["conflict_count"] == 10
    assert item["conflicts_overflow"] is True and item["review_hold"] is True


def test_repeated_overflow_is_idempotent() -> None:
    world = World()
    location = _registered(world)
    for n in range(11):
        _contradict(world, location, n)
    after_first_overflow = world.item(location)

    _contradict(world, location, 10)
    assert world.item(location) == after_first_overflow

    world.registry.lose_after("update", 1)
    _report_etag(world, location, f"{10:032x}")
    with pytest.raises(ResponseLost):
        world.register(world.event(location))
    assert world.item(location) == after_first_overflow
    assert world.register(world.event(location)).conflicts == (ConflictOutcome.OVERFLOWED,)
    assert world.item(location) == after_first_overflow

    for n in range(11, 15):
        _contradict(world, location, n)
    assert world.item(location) == after_first_overflow


def test_two_different_conflicts_overflowing_concurrently_never_exceed_the_bound() -> None:
    world = World()
    location = _registered(world)
    for n in range(9):
        _contradict(world, location, n)
    _report_etag(world, location, "a" * 32)
    first = world.prepare(world.event(location))
    _report_etag(world, location, "b" * 32)
    second = world.prepare(world.event(location))
    assert world.commit(first).conflicts == (ConflictOutcome.RECORDED,)
    assert world.commit(second).conflicts == (ConflictOutcome.OVERFLOWED,)
    item = world.item(location)
    assert item["conflict_count"] == 10 and len(item["conflicts"]) == 10  # type: ignore[arg-type]
    assert item["conflicts_overflow"] is True


def test_a_late_notification_leaves_identity_discovery_and_advanced_state_as_they_are() -> None:
    world = World()
    location = _registered(world)
    _claim(world, location)
    claimed = world.item(location)
    assert (claimed["processing_state"], claimed["state_version"]) == ("claimed", 1)

    world.register(world.event(location))
    after_duplicate = world.item(location)
    assert without(after_duplicate, *LIFECYCLE) == without(claimed, *LIFECYCLE)

    _contradict(world, location, 1)
    after_conflict = world.item(location)
    for name in (*IDENTITY_FIELDS, "discovered_at", "processing_state", "state_version"):
        assert after_conflict[name] == claimed[name], name
    assert after_conflict["review_hold"] is True


def test_no_update_may_change_identity_or_discovery_time() -> None:
    for name in (*IDENTITY_FIELDS, "discovered_at"):
        with pytest.raises(ValueError, match=name):
            Update(set=((name, "x"),))
        with pytest.raises(ValueError, match=name):
            Update(remove=(name,))


def test_an_update_may_set_several_entries_of_one_map_but_each_only_once() -> None:
    Update(entries=(("conflicts", "a", "x"), ("conflicts", "b", "y")))
    with pytest.raises(ValueError, match="at most once"):
        Update(entries=(("conflicts", "a", "x"), ("conflicts", "a", "y")))
    with pytest.raises(ValueError, match="at most once"):
        Update(entries=(("conflicts", "a", "x"),), set=(("conflicts", {}),))


def _finding(n: int) -> Conflict:
    return conflict(
        source="test",
        fields=("s3_etag",),
        stored={"s3_etag": "a"},
        observed={"s3_etag": f"{n:032x}"},
        at="2026-11-03T10:30:00.000000Z",
    )


def test_several_conflicts_are_recorded_by_one_update() -> None:
    world = World()
    object_id = str(world.item(_registered(world))["object_id"])
    writes = world.memory.writes
    found = [_finding(1), _finding(2), _finding(1)]
    outcomes = record_conflicts(world.registry, object_id, found, 5)
    assert outcomes == (ConflictOutcome.RECORDED,) * 3
    item = world.item(object_id)
    assert world.memory.writes == writes + 1
    assert item["conflict_count"] == 2 and len(item["conflicts"]) == 2  # type: ignore[arg-type]
    assert item["review_hold"] is True

    again = record_conflicts(world.registry, object_id, found, 5, item)
    assert again == (ConflictOutcome.ALREADY_RECORDED,) * 3
    assert world.memory.writes == writes + 1


def test_conflicts_that_do_not_all_fit_fill_the_map_and_set_the_overflow_flag() -> None:
    world = World()
    object_id = str(world.item(_registered(world))["object_id"])
    for n in range(8):
        record_conflicts(world.registry, object_id, [_finding(100 + n)], 5)
    found = [_finding(1), _finding(2), _finding(3), _finding(100)]
    outcomes = record_conflicts(world.registry, object_id, found, 5)
    assert outcomes == (
        ConflictOutcome.RECORDED,
        ConflictOutcome.RECORDED,
        ConflictOutcome.OVERFLOWED,
        ConflictOutcome.ALREADY_RECORDED,
    )
    item = world.item(object_id)
    assert item["conflict_count"] == 10 and len(item["conflicts"]) == 10  # type: ignore[arg-type]
    assert item["conflicts_overflow"] is True and item["review_hold"] is True
    assert record_conflicts(world.registry, object_id, found, 5) == (
        ConflictOutcome.ALREADY_RECORDED,
        ConflictOutcome.ALREADY_RECORDED,
        ConflictOutcome.OVERFLOWED,
        ConflictOutcome.ALREADY_RECORDED,
    )
    assert world.item(object_id) == item


def test_a_placement_from_a_stale_read_is_retried_against_the_map_as_it_stands() -> None:
    world = World()
    object_id = str(world.item(_registered(world))["object_id"])
    stale = world.item(object_id)
    fill_conflicts(world, object_id)
    outcomes = record_conflicts(world.registry, object_id, [_finding(1), _finding(2)], 5, stale)
    assert outcomes == (ConflictOutcome.OVERFLOWED, ConflictOutcome.OVERFLOWED)
    item = world.item(object_id)
    assert item["conflict_count"] == 10 and item["conflicts_overflow"] is True


DATA = b"the bytes the winner hashed"
OTHER = b"Y" * len(DATA)
"""Bytes of the same length that a later read could return instead."""


@pytest.mark.parametrize("existing", [0, 9, 10])
def test_a_candidates_findings_are_recorded_by_one_update_that_survives_a_lost_response(
    existing: int,
) -> None:
    """A verified registration whose SHA-256 checksum matched; a later candidate reads
    different bytes, so its digest contradicts the stored one and mismatches the checksum.
    Both findings are recorded by one conditional update, so losing its response loses
    neither, and a retry or a fresh redelivery changes nothing."""
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    assert world.register(world.event(location)).outcome is Outcome.REGISTERED
    object_id = str(world.item(location)["object_id"])
    fill_conflicts(world, object_id, existing)
    winner = world.item(location)
    assert winner["s3_checksum_agreement"] == "match" and winner["digest_state"] == "verified"

    world.reader.objects[location].served = OTHER
    writes = world.memory.writes
    world.registry.lose_applied.append("update")
    with pytest.raises(ResponseLost):
        world.register(world.event(location))
    assert world.memory.writes == writes + 1

    held = world.item(location)
    added = {k: v for k, v in held["conflicts"].items() if k not in winner["conflicts"]}  # type: ignore[union-attr, operator]
    fields = sorted(str(entry["fields"]) for entry in added.values())  # type: ignore[index]
    expected = {0: ["content_sha256", "s3_checksum"], 9: ["content_sha256"], 10: []}[existing]
    assert fields == expected
    assert held["conflict_count"] == len(held["conflicts"]) == min(existing + 2, 10)  # type: ignore[arg-type]
    assert held["conflicts_overflow"] is (existing > 8)
    assert held["review_hold"] is True
    unchanged = ("conflicts", "conflict_count", "conflicts_overflow", "review_hold")
    assert without(held, *unchanged) == without(winner, *unchanged)

    retried = world.register(world.event(location))
    assert retried.outcome is Outcome.CONFLICT_RECORDED
    assert world.item(location) == held

    world.reader.objects[location].served = None
    redelivered = world.register(world.event(location))
    assert redelivered.outcome is Outcome.ALREADY_REGISTERED
    assert without(world.item(location), *LIFECYCLE_FIELDS) == without(held, *LIFECYCLE_FIELDS)


@pytest.mark.parametrize(
    ("existing", "outcomes"),
    [
        (0, (ConflictOutcome.RECORDED, ConflictOutcome.RECORDED)),
        (9, (ConflictOutcome.RECORDED, ConflictOutcome.OVERFLOWED)),
        (10, (ConflictOutcome.OVERFLOWED, ConflictOutcome.OVERFLOWED)),
    ],
)
def test_a_candidates_findings_report_where_each_was_placed(
    existing: int, outcomes: tuple[ConflictOutcome, ...]
) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    world.register(world.event(location))
    fill_conflicts(world, str(world.item(location)["object_id"]), existing)
    world.reader.objects[location].served = OTHER
    assert world.register(world.event(location)).conflicts == outcomes
    after = world.item(location)
    repeated = world.register(world.event(location)).conflicts
    assert repeated == tuple(
        ConflictOutcome.OVERFLOWED
        if o is ConflictOutcome.OVERFLOWED
        else ConflictOutcome.ALREADY_RECORDED
        for o in outcomes
    )
    assert world.item(location) == after
