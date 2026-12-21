"""A write repeated by the client's own retry, after its first attempt was applied.

When a request's response is lost, the AWS client may send the same request again within
one call. The repeat meets the item the first attempt already changed: a conditional write
then fails and returns that item, as if a concurrent operation had applied first, and an
unconditional counter counts again. Every registration operation must end with the item it
would have written without the repeat, apart from the duplicate-notification telemetry.
"""

from collections.abc import Callable
from typing import Any

import pytest
from registration_support import (
    BEDROCK_KEY,
    LIFECYCLE_FIELDS,
    World,
    deferred_registration,
    fill_conflicts,
    sha256_checksum,
    unreadable_registration,
    without,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.registration import ConflictOutcome, Outcome
from ai_cost_intelligence.ingestion.repair import (
    RepairOutcome,
    complete_digest,
    repair_registration,
)

DATA = b"the bytes the registration hashed"
OTHER = b"Z" * len(DATA)


def _registration(world: World) -> tuple[str, Callable[[], Any]]:
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    return "put_new", lambda: world.register(world.event(location))


def _registration_with_mismatch(world: World) -> tuple[str, Callable[[], Any]]:
    location = world.store(BEDROCK_KEY, DATA, checksum=wrong_checksum())
    return "put_new", lambda: world.register(world.event(location))


def _conflict(world: World, existing: int = 0) -> tuple[str, Callable[[], Any]]:
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    world.register(world.event(location))
    fill_conflicts(world, str(world.item(location)["object_id"]), existing)
    world.reader.objects[location].served = OTHER
    return "update", lambda: world.register(world.event(location))


def _repair(world: World, checksum: object) -> tuple[str, Callable[[], Any]]:
    location, object_id, hidden = unreadable_registration(world, DATA, checksum=checksum)
    world.reader.objects[location] = hidden
    return "update", lambda: repair_registration(
        object_id, "version restored", "repair-1", world.services()
    )


def _completion(world: World, checksum: object) -> tuple[str, Callable[[], Any]]:
    _, object_id = deferred_registration(world, DATA, checksum=checksum)  # type: ignore[arg-type]
    return "update", lambda: complete_digest(object_id, "complete-1", world.services())


SCENARIOS: dict[str, Callable[[World], tuple[str, Callable[[], Any]]]] = {
    "registration": _registration,
    "registration with a checksum mismatch": _registration_with_mismatch,
    "conflicts": _conflict,
    "conflicts reaching a full map": lambda world: _conflict(world, 9),
    "conflicts against a full map": lambda world: _conflict(world, 10),
    "repair": lambda world: _repair(world, sha256_checksum(DATA)),
    "repair with a checksum mismatch": lambda world: _repair(world, wrong_checksum()),
    "digest completion": lambda world: _completion(world, sha256_checksum(DATA)),
    "digest completion with a checksum mismatch": lambda world: _completion(
        world, wrong_checksum()
    ),
}

EXPECTED = {
    "registration": (Outcome.REGISTERED, Outcome.ALREADY_REGISTERED),
    # The registration write carries the mismatch; the repeat finds it already recorded.
    "registration with a checksum mismatch": (Outcome.REGISTERED, Outcome.CONFLICT_RECORDED),
    "conflicts": (Outcome.CONFLICT_RECORDED, Outcome.CONFLICT_RECORDED),
    "conflicts reaching a full map": (Outcome.CONFLICT_RECORDED, Outcome.CONFLICT_RECORDED),
    "conflicts against a full map": (Outcome.CONFLICT_RECORDED, Outcome.CONFLICT_RECORDED),
    # The repeat finds its own operation applied, from the same bytes: nothing to add.
    "repair": (RepairOutcome.REPAIRED, RepairOutcome.ALREADY_APPLIED),
    "repair with a checksum mismatch": (RepairOutcome.REPAIRED, RepairOutcome.ALREADY_APPLIED),
    "digest completion": (RepairOutcome.COMPLETED, RepairOutcome.ALREADY_APPLIED),
    "digest completion with a checksum mismatch": (
        RepairOutcome.COMPLETED,
        RepairOutcome.ALREADY_APPLIED,
    ),
}


def _run(name: str, replay: bool) -> tuple[World, Any]:
    world = World()
    operation, act = SCENARIOS[name](world)
    if replay:
        world.registry.replay_applied.append(operation)
    result = act()
    assert world.registry.replay_applied == [], "the write was not repeated"
    return world, result


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_a_repeated_write_leaves_the_item_a_single_write_leaves(name: str) -> None:
    once, first = _run(name, replay=False)
    twice, repeated = _run(name, replay=True)

    assert (first.outcome, repeated.outcome) == EXPECTED[name]
    (single,) = once.memory.items().values()
    (replayed,) = twice.memory.items().values()
    assert without(replayed, *LIFECYCLE_FIELDS) == without(single, *LIFECYCLE_FIELDS)
    if repeated.outcome is Outcome.ALREADY_REGISTERED:
        # The repeated registration write finds the handler's own item: a duplicate.
        assert replayed["duplicate_notifications"] == 1
    # Whatever the repeat found again is reported as already placed, never as new.
    assert len(repeated.conflicts) == len(first.conflicts) or not first.conflicts
    assert all(
        outcome in (ConflictOutcome.ALREADY_RECORDED, ConflictOutcome.OVERFLOWED)
        for outcome in repeated.conflicts
    )


def test_a_repeated_duplicate_counts_again_as_telemetry() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    world.register(world.event(location))
    world.register(world.event(location))
    single = world.item(location)
    world.registry.replay_applied.append("update")
    assert world.register(world.event(location)).outcome is Outcome.ALREADY_REGISTERED
    replayed = world.item(location)
    assert replayed["duplicate_notifications"] == single["duplicate_notifications"] + 2  # type: ignore[operator]
    assert without(replayed, *LIFECYCLE_FIELDS) == without(single, *LIFECYCLE_FIELDS)
