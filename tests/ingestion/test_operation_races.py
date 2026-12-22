"""Controlled operations that lose their conditional update, and checksums S3 reports only
after registration.

A repair or digest completion that loses still read the version, so what it found is kept:
contradictions and checksum mismatches go through the idempotent conflict operation, and the
winner's identity, discovery time, state and digest stay as the winner wrote them. An
operation id prevents a second application of the same operation; it does not hide evidence
that a concurrent run of it read differently, and it is bound to the operation that took
it: a run under the same id for another reason, or of the other kind, is not that operation.
"""

import hashlib

import pytest
from registration_support import (
    LIFECYCLE_FIELDS,
    ResponseLost,
    World,
    crc32_checksum,
    deferred_registration,
    fill_conflicts,
    sha256_checksum,
    unreadable_registration,
    without,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.checksums import IncompleteRead, S3Checksum
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.records import Item, Update
from ai_cost_intelligence.ingestion.registration import ConflictOutcome, Outcome
from ai_cost_intelligence.ingestion.repair import (
    RepairOutcome,
    RepairRefused,
    RepairResult,
    complete_digest,
    repair_registration,
)

DATA = b"one version's bytes"
OTHER = b"X" * len(DATA)
"""Bytes of the same length that a concurrent read could return instead."""


def _fields(item: Item) -> list[str]:
    conflicts = item["conflicts"]
    assert isinstance(conflicts, dict)
    return sorted(str(entry["fields"]) for entry in conflicts.values())  # type: ignore[index]


def _won(result: RepairResult, expected: RepairOutcome) -> None:
    assert result.outcome is expected, result


def _repair(
    world: World,
    object_id: str,
    operation_id: str,
    reason: str = "version restored",
    **services: object,
) -> RepairResult:
    return repair_registration(object_id, reason, operation_id, world.services(**services))


def _complete(world: World, object_id: str, operation_id: str) -> RepairResult:
    return complete_digest(object_id, operation_id, world.services())


# A repair that loses to another repair


def _repair_race(
    world: World, checksum: S3Checksum, *, winner_budget: float = 900.0
) -> tuple[str, RepairResult]:
    """An unreadable registration becomes readable; `repair-2` reads and hashes it, and
    `repair-1` applies first. Returns the object id and `repair-2`'s result."""
    location, object_id, stored = unreadable_registration(world, DATA, checksum=checksum)
    world.reader.objects[location] = stored
    world.registry.before.append(
        (
            "update",
            lambda: _won(
                _repair(world, object_id, "repair-1", budget=FixedBudget(remaining=winner_budget)),
                RepairOutcome.REPAIRED,
            ),
        )
    )
    return object_id, _repair(world, object_id, "repair-2")


def test_a_repair_mismatch_is_kept_when_a_deferred_repair_applies_first() -> None:
    world = World()
    object_id, result = _repair_race(world, wrong_checksum(), winner_budget=0.0)
    assert result.outcome is RepairOutcome.NOT_APPLIED and result.reason == "not_unreadable"
    item = world.item(object_id)
    assert (item["processing_state"], item["state_version"]) == ("registered", 1)
    assert item["digest_state"] == "deferred" and "content_sha256" not in item
    assert list(item["repairs"]) == ["repair-1"]  # type: ignore[arg-type]
    assert item["review_hold"] is True and _fields(item) == ["s3_checksum"]
    assert item["conflict_count"] == 1


def test_a_repair_mismatch_and_digest_are_kept_when_a_matching_repair_applies_first() -> None:
    world = World()
    location, object_id, stored = unreadable_registration(
        world, DATA, checksum=sha256_checksum(DATA)
    )
    stored.served = OTHER
    world.reader.objects[location] = stored

    def winner() -> None:
        stored.served = None
        _won(_repair(world, object_id, "repair-1"), RepairOutcome.REPAIRED)

    world.registry.before.append(("update", winner))
    result = _repair(world, object_id, "repair-2")
    assert result.outcome is RepairOutcome.CONTRADICTION
    item = world.item(object_id)
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert (item["digest_state"], item["s3_checksum_agreement"]) == ("verified", "match")
    assert item["state_version"] == 1 and list(item["repairs"]) == ["repair-1"]  # type: ignore[arg-type]
    assert item["review_hold"] is True
    assert _fields(item) == ["content_sha256", "s3_checksum"]


def test_a_losing_repairs_finding_survives_a_lost_response_a_retry_redelivery_and_completion() -> (
    None
):
    world = World()
    world.registry.lose_after("update", 2)
    with pytest.raises(ResponseLost):
        _repair_race(world, wrong_checksum(), winner_budget=0.0)
    (object_id,) = world.memory.items()
    held = world.item(object_id)
    assert _fields(held) == ["s3_checksum"] and held["review_hold"] is True

    with pytest.raises(RepairRefused, match="not_unreadable"):
        _repair(world, object_id, "repair-2")
    location = next(iter(world.reader.objects))
    redelivered = world.register(world.event(location))
    assert redelivered.conflicts == (ConflictOutcome.ALREADY_RECORDED,)
    assert world.item(object_id) == held

    _won(_complete(world, object_id, "complete-1"), RepairOutcome.COMPLETED)
    done = world.item(object_id)
    assert done["conflicts"] == held["conflicts"] and done["conflict_count"] == 1
    assert done["s3_checksum_agreement"] == "mismatch" and done["review_hold"] is True


def test_a_mismatch_both_repairs_found_is_recorded_once() -> None:
    world = World()
    object_id, result = _repair_race(world, wrong_checksum())
    assert result.outcome is RepairOutcome.NOT_APPLIED
    item = world.item(object_id)
    assert item["s3_checksum_agreement"] == "mismatch"
    assert _fields(item) == ["s3_checksum"] and item["conflict_count"] == 1


def test_a_losing_repairs_mismatch_against_a_full_map_sets_overflow_and_the_hold() -> None:
    world = World()
    location, object_id, stored = unreadable_registration(world, DATA, checksum=wrong_checksum())
    fill_conflicts(world, object_id)
    full = world.item(object_id)["conflicts"]
    world.reader.objects[location] = stored
    world.registry.before.append(
        (
            "update",
            lambda: _won(
                _repair(world, object_id, "repair-1", budget=FixedBudget(remaining=0.0)),
                RepairOutcome.REPAIRED,
            ),
        )
    )
    _repair(world, object_id, "repair-2")
    item = world.item(object_id)
    assert item["conflicts"] == full and item["conflict_count"] == 10
    assert item["conflicts_overflow"] is True and item["review_hold"] is True
    assert item["digest_state"] == "deferred" and item["state_version"] == 1


def test_a_repair_retried_after_it_applied_reads_nothing() -> None:
    world = World()
    location, object_id, stored = unreadable_registration(
        world, DATA, checksum=sha256_checksum(DATA)
    )
    world.reader.objects[location] = stored
    world.registry.lose.append("update")
    with pytest.raises(ResponseLost):
        _repair(world, object_id, "repair-1")
    heads, streams = world.reader.heads, world.reader.streams
    _won(_repair(world, object_id, "repair-1"), RepairOutcome.ALREADY_APPLIED)
    assert (world.reader.heads, world.reader.streams) == (heads, streams)


# Runs under one operation id that are not the same operation


def _same_id_race(world: World, checksum: S3Checksum, *, loser_reads_other: bool) -> RepairResult:
    """`repair-1` with reason `loser` reads the version, `OTHER` bytes if asked, and then
    `repair-1` with reason `winner` reads the stored bytes and applies first, deferring its
    digest unless the loser read other bytes."""
    location, object_id, stored = unreadable_registration(world, DATA, checksum=checksum)
    world.reader.objects[location] = stored
    stored.served = OTHER if loser_reads_other else None
    budget = FixedBudget(remaining=900.0 if loser_reads_other else 0.0)

    def winner() -> None:
        stored.served = None
        _won(_repair(world, object_id, "repair-1", "winner", budget=budget), RepairOutcome.REPAIRED)

    world.registry.before.append(("update", winner))
    return _repair(world, object_id, "repair-1", "loser")


def _only_the_winner_applied(world: World) -> Item:
    (item,) = world.memory.items().values()
    assert (item["processing_state"], item["state_version"]) == ("registered", 1)
    repairs = item["repairs"]
    assert isinstance(repairs, dict) and list(repairs) == ["repair-1"]
    assert repairs["repair-1"]["reason"] == "winner"  # type: ignore[index]
    assert item["review_hold"] is True
    object_id = str(item["object_id"])
    with pytest.raises(RepairRefused, match="operation_id_conflict"):
        _repair(world, object_id, "repair-1", "loser")
    _won(_repair(world, object_id, "repair-1", "winner"), RepairOutcome.ALREADY_APPLIED)
    return item


def test_a_repair_losing_to_one_with_its_id_and_another_reason_keeps_its_mismatch() -> None:
    """The winner defers its digest, so only the loser computed the mismatch: it is recorded,
    and the loser is told the id is taken rather than that its own operation applied."""
    world = World()
    result = _same_id_race(world, wrong_checksum(), loser_reads_other=False)
    assert (result.outcome, result.reason) == (RepairOutcome.NOT_APPLIED, "operation_id_conflict")
    assert result.conflicts == (ConflictOutcome.RECORDED,)
    item = _only_the_winner_applied(world)
    assert item["digest_state"] == "deferred" and "content_sha256" not in item
    assert _fields(item) == ["s3_checksum"] and item["conflict_count"] == 1


def test_a_repair_losing_to_one_with_its_id_and_another_reason_keeps_its_contradiction() -> None:
    world = World()
    result = _same_id_race(world, sha256_checksum(DATA), loser_reads_other=True)
    assert (result.outcome, result.reason) == (
        RepairOutcome.CONTRADICTION,
        "operation_id_conflict",
    )
    assert result.conflicts == (ConflictOutcome.RECORDED, ConflictOutcome.RECORDED)
    item = _only_the_winner_applied(world)
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert (item["digest_state"], item["s3_checksum_agreement"]) == ("verified", "match")
    assert _fields(item) == ["content_sha256", "s3_checksum"]


def test_a_completion_whose_id_another_operation_takes_first_is_not_applied() -> None:
    """Only a hand-edited item can take a completion's id with another operation while it
    hashes; the completion keeps its mismatch and leaves the digest deferred, rather than
    reporting the digest completed."""
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=wrong_checksum())
    taken = Update(entries=(("repairs", "complete-1", {"kind": "repair", "reason": "x"}),))
    world.registry.before.append(
        ("update", lambda: world.memory.update(object_id, taken))  # type: ignore[func-returns-value]
    )
    result = _complete(world, object_id, "complete-1")
    assert (result.outcome, result.reason) == (RepairOutcome.NOT_APPLIED, "operation_id_conflict")
    assert result.conflicts == (ConflictOutcome.RECORDED,)
    item = world.item(location)
    assert item["digest_state"] == "deferred" and "content_sha256" not in item
    assert item["review_hold"] is True and _fields(item) == ["s3_checksum"]


# A digest completion that loses to another completion


def _completion_race(
    world: World, *, winner: str, loser_reads_other: bool
) -> tuple[str, RepairResult]:
    """Two completions of one deferred digest that read different bytes: the loser reads
    first and the winner applies before the loser's update."""
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    stored = world.reader.objects[location]
    stored.served = OTHER if loser_reads_other else None

    def run_winner() -> None:
        stored.served = None if loser_reads_other else OTHER
        _won(_complete(world, object_id, winner), RepairOutcome.COMPLETED)

    world.registry.before.append(("update", run_winner))
    return object_id, _complete(world, object_id, "complete-1")


@pytest.mark.parametrize("loser_reads_other", [True, False])
@pytest.mark.parametrize("winner", ["complete-1", "complete-2"])
def test_completions_that_read_different_bytes_record_every_finding(
    winner: str, loser_reads_other: bool
) -> None:
    world = World()
    object_id, result = _completion_race(world, winner=winner, loser_reads_other=loser_reads_other)
    assert result.outcome is RepairOutcome.CONTRADICTION
    item = world.item(object_id)
    applied = hashlib.sha256(OTHER if not loser_reads_other else DATA).hexdigest()
    assert item["content_sha256"] == applied and item["digest_state"] == "verified"
    assert list(item["repairs"]) == [winner]  # type: ignore[arg-type]
    assert (item["processing_state"], item["state_version"]) == ("registered", 0)
    assert item["review_hold"] is True
    assert _fields(item) == ["content_sha256", "s3_checksum"] and item["conflict_count"] == 2


def test_a_losing_completion_skips_a_mismatch_already_recorded() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    stored = world.reader.objects[location]
    stored.served = OTHER
    candidate = world.prepare(world.event(location))
    assert candidate.finding is not None
    world.commit(candidate)
    assert _fields(world.item(object_id)) == ["s3_checksum"]

    def run_winner() -> None:
        stored.served = None
        _won(_complete(world, object_id, "complete-2"), RepairOutcome.COMPLETED)

    world.registry.before.append(("update", run_winner))
    result = _complete(world, object_id, "complete-1")
    assert result.outcome is RepairOutcome.CONTRADICTION
    assert _fields(world.item(object_id)) == ["content_sha256", "s3_checksum"]


def test_a_losing_completions_findings_against_a_full_map_set_overflow_and_the_hold() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    fill_conflicts(world, object_id)
    full = world.item(object_id)["conflicts"]
    stored = world.reader.objects[location]
    stored.served = OTHER

    def run_winner() -> None:
        stored.served = None
        _won(_complete(world, object_id, "complete-2"), RepairOutcome.COMPLETED)

    world.registry.before.append(("update", run_winner))
    _complete(world, object_id, "complete-1")
    item = world.item(object_id)
    assert item["conflicts"] == full and item["conflicts_overflow"] is True
    assert item["review_hold"] is True
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()


def test_findings_of_a_losing_completion_survive_a_lost_response_and_redelivery() -> None:
    world = World()
    world.registry.lose_after("update", 2)
    with pytest.raises(ResponseLost):
        _completion_race(world, winner="complete-2", loser_reads_other=True)
    (object_id,) = world.memory.items()
    held = world.item(object_id)
    # Both findings are recorded by one update, so the lost response lost neither.
    assert _fields(held) == ["content_sha256", "s3_checksum"] and held["review_hold"] is True
    with pytest.raises(RepairRefused, match="digest_not_deferred"):
        _complete(world, object_id, "complete-1")
    location = next(iter(world.reader.objects))
    world.reader.objects[location].served = None
    assert world.register(world.event(location)).outcome is Outcome.ALREADY_REGISTERED
    assert without(world.item(object_id), *LIFECYCLE_FIELDS) == without(held, *LIFECYCLE_FIELDS)


def test_a_completion_retried_after_it_applied_reads_nothing() -> None:
    world = World()
    _, object_id = deferred_registration(world, DATA, checksum=wrong_checksum())
    world.registry.lose.append("update")
    with pytest.raises(ResponseLost):
        _complete(world, object_id, "complete-1")
    heads, streams = world.reader.heads, world.reader.streams
    _won(_complete(world, object_id, "complete-1"), RepairOutcome.ALREADY_APPLIED)
    assert (world.reader.heads, world.reader.streams) == (heads, streams)
    assert world.item(object_id)["conflict_count"] == 1


# A checksum S3 reports only after registration


COMPOSITE = sha256_checksum(DATA, kind="COMPOSITE")
CRC64 = S3Checksum("CRC64NVME", "FULL_OBJECT", "AAAAAAAAAAA=")


@pytest.mark.parametrize(
    ("reported", "agreement", "held"),
    [
        (sha256_checksum(DATA), "match", False),
        (crc32_checksum(DATA), "match", False),
        (wrong_checksum(), "mismatch", True),
        (CRC64, "not_comparable", False),
        (COMPOSITE, "not_comparable", False),
    ],
)
def test_completion_records_a_checksum_first_reported_after_registration(
    reported: S3Checksum, agreement: str, held: bool
) -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    assert world.item(object_id)["s3_checksum_reason"] == "not_reported"
    world.reader.objects[location].checksum = reported
    writes = world.memory.writes

    _won(_complete(world, object_id, "complete-1"), RepairOutcome.COMPLETED)
    assert world.memory.writes == writes + 1
    item = world.item(object_id)
    assert item["s3_checksum"] == reported.attribute() and "s3_checksum_reason" not in item
    assert item["s3_checksum_agreement"] == agreement and item["review_hold"] is held
    assert _fields(item) == (["s3_checksum"] if held else [])
    record = item["repairs"]["complete-1"]  # type: ignore[index]
    assert record["s3_checksum_recorded"] is True  # type: ignore[index]


def test_a_reported_checksum_that_contradicts_the_stored_one_is_a_conflict_and_nothing_is_hashed() -> (
    None
):
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    world.reader.objects[location].checksum = crc32_checksum(DATA)
    streams = world.reader.streams
    _won(_complete(world, object_id, "complete-1"), RepairOutcome.CONTRADICTION)
    item = world.item(object_id)
    assert item["s3_checksum"] == sha256_checksum(DATA).attribute()
    assert item["digest_state"] == "deferred" and "content_sha256" not in item
    assert _fields(item) == ["s3_checksum"] and item["review_hold"] is True
    assert world.reader.streams == streams


def test_an_incomplete_read_records_neither_the_digest_nor_a_newly_reported_checksum() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    before = world.item(object_id)
    world.reader.objects[location].checksum = sha256_checksum(DATA)
    world.reader.objects[location].served = DATA[:-1]
    with pytest.raises(IncompleteRead):
        _complete(world, object_id, "complete-1")
    assert world.item(object_id) == before


def test_concurrent_completions_that_see_the_same_new_checksum_record_one_mismatch() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    world.reader.objects[location].checksum = wrong_checksum()
    world.registry.before.append(
        ("update", lambda: _won(_complete(world, object_id, "complete-2"), RepairOutcome.COMPLETED))
    )
    _won(_complete(world, object_id, "complete-1"), RepairOutcome.ALREADY_COMPLETED)
    item = world.item(object_id)
    assert item["s3_checksum"] == wrong_checksum().attribute()
    assert list(item["repairs"]) == ["complete-2"]  # type: ignore[arg-type]
    assert _fields(item) == ["s3_checksum"] and item["conflict_count"] == 1


def test_a_completion_that_saw_a_different_new_checksum_records_the_contradiction() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    stored = world.reader.objects[location]
    stored.checksum = crc32_checksum(DATA)

    def run_winner() -> None:
        stored.checksum = sha256_checksum(DATA)
        _won(_complete(world, object_id, "complete-2"), RepairOutcome.COMPLETED)

    world.registry.before.append(("update", run_winner))
    _won(_complete(world, object_id, "complete-1"), RepairOutcome.CONTRADICTION)
    item = world.item(object_id)
    assert item["s3_checksum"] == sha256_checksum(DATA).attribute()
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert _fields(item) == ["s3_checksum"] and item["review_hold"] is True
