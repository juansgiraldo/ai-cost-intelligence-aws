"""What each kind of checksum report becomes, in every operation that reads one.

S3 reports one checksum, or none, or something that is not one checksum: incomplete,
unsupported or ambiguous. Registration, a repeated notification, repair and digest
completion all treat each kind the same way. Only one checksum is ever recorded, a
checksum once recorded is never replaced or removed, and a report of more than one is a
conflict that sets the hold, with every value kept, so no ambiguous report leaves a
registration claimable and none hides a mismatch.
"""

import json

import pytest
from registration_support import (
    BEDROCK_KEY,
    LIFECYCLE_FIELDS,
    World,
    deferred_registration,
    sha256_checksum,
    unreadable_registration,
    without,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.checksums import S3Checksum, UnrecordedChecksum
from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.records import Item, satisfied
from ai_cost_intelligence.ingestion.registration import Outcome
from ai_cost_intelligence.ingestion.repair import (
    RepairOutcome,
    complete_digest,
    repair_registration,
)

DATA = b"stored bytes of one version"
SHA512 = S3Checksum("SHA512", "FULL_OBJECT", "c2hhNTEy")
AMBIGUOUS = UnrecordedChecksum(
    "ambiguous_checksum",
    (("SHA256", wrong_checksum().value), ("SHA512", "c2hhNTEy")),
    "FULL_OBJECT",
)
INCOMPLETE = UnrecordedChecksum("incomplete_checksum", (("SHA256", "c2hhMjU2"),), None)
UNSUPPORTED = UnrecordedChecksum("unsupported_checksum", (("BLAKE3", "Ymxha2Uz"),), "FULL_OBJECT")


def _claimable(item: Item) -> bool:
    return all(satisfied(item, condition) for condition in claim_conditions(0))


def _reports(world: World, location: object, report: object) -> None:
    """Make S3 report `report` for the stored version from now on."""
    stored = world.reader.objects[location]  # type: ignore[index]
    stored.checksum = report if isinstance(report, S3Checksum) else None
    stored.unrecorded = report if isinstance(report, UnrecordedChecksum) else None


def _ambiguity_records(item: Item) -> list[dict]:
    return [
        record
        for record in item["conflicts"].values()  # type: ignore[union-attr]
        if json.loads(record["stored"]) is None
    ]


def _assert_ambiguity_kept(item: Item) -> None:
    (record,) = _ambiguity_records(item)
    assert record["fields"] == "s3_checksum"
    assert json.loads(record["observed"]) == {
        "reported": {"SHA256": wrong_checksum().value, "SHA512": "c2hhNTEy"},
        "type": "FULL_OBJECT",
    }
    assert item["review_hold"] is True and not _claimable(item)


# Registration


@pytest.mark.parametrize("deferred", [False, True])
def test_an_ambiguous_report_registers_held_with_every_value(deferred: bool) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    _reports(world, location, AMBIGUOUS)
    budget = FixedBudget(remaining=0.0 if deferred else 900.0)
    assert world.register(world.event(location), budget=budget).outcome is Outcome.REGISTERED
    item = world.item(location)
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == "ambiguous_checksum"
    assert item["digest_state"] == ("deferred" if deferred else "verified")
    _assert_ambiguity_kept(item)


@pytest.mark.parametrize(
    ("report", "reason"),
    [
        (None, "not_reported"),
        (INCOMPLETE, "incomplete_checksum"),
        (UNSUPPORTED, "unsupported_checksum"),
    ],
)
def test_other_reports_register_claimable_with_their_reason(report, reason: str) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    _reports(world, location, report)
    world.register(world.event(location))
    item = world.item(location)
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == reason
    assert item["s3_checksum_agreement"] == "not_comparable"
    assert item["conflicts"] == {} and _claimable(item)


def test_a_checksum_registration_cannot_compute_is_recorded_and_never_compared() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=SHA512)
    world.register(world.event(location))
    item = world.item(location)
    assert item["s3_checksum"] == SHA512.attribute()
    assert item["s3_checksum_agreement"] == "not_comparable" and _claimable(item)


# A repeated notification


def test_a_later_ambiguous_report_holds_the_registration_and_keeps_its_checksum() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    world.register(world.event(location))
    recorded = world.item(location)["s3_checksum"]
    _reports(world, location, AMBIGUOUS)
    assert world.register(world.event(location)).outcome is Outcome.CONFLICT_RECORDED
    item = world.item(location)
    assert item["s3_checksum"] == recorded and "s3_checksum_reason" not in item
    assert item["s3_checksum_agreement"] == "match"
    _assert_ambiguity_kept(item)


@pytest.mark.parametrize("report", [None, INCOMPLETE, UNSUPPORTED])
def test_a_later_report_of_no_usable_checksum_changes_nothing_recorded(report) -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(DATA))
    world.register(world.event(location))
    before = world.item(location)
    _reports(world, location, report)
    assert world.register(world.event(location)).outcome is Outcome.ALREADY_REGISTERED
    assert without(world.item(location), *LIFECYCLE_FIELDS) == without(before, *LIFECYCLE_FIELDS)


# Repair


def test_a_repair_that_reads_an_ambiguous_report_applies_it_held() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    world.reader.objects[location] = hidden
    _reports(world, location, AMBIGUOUS)
    result = repair_registration(object_id, "version restored", "repair-1", world.services())
    assert result.outcome is RepairOutcome.REPAIRED
    item = world.item(object_id)
    assert item["processing_state"] == "registered"
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == "ambiguous_checksum"
    _assert_ambiguity_kept(item)


def test_a_repair_records_a_checksum_it_cannot_compute() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    world.reader.objects[location] = hidden
    _reports(world, location, SHA512)
    repair_registration(object_id, "version restored", "repair-1", world.services())
    item = world.item(object_id)
    assert item["s3_checksum"] == SHA512.attribute() and "s3_checksum_reason" not in item
    assert item["review_hold"] is False


# Digest completion


def test_completion_that_reads_an_ambiguous_report_completes_held_and_keeps_the_checksum() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    recorded = world.item(object_id)["s3_checksum"]
    _reports(world, location, AMBIGUOUS)
    result = complete_digest(object_id, "complete-1", world.services())
    assert result.outcome is RepairOutcome.COMPLETED
    item = world.item(object_id)
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "match"
    assert item["s3_checksum"] == recorded
    _assert_ambiguity_kept(item)


def test_completion_records_a_mismatch_and_an_ambiguous_report_in_one_update() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=wrong_checksum())
    _reports(world, location, AMBIGUOUS)
    result = complete_digest(object_id, "complete-1", world.services())
    assert result.outcome is RepairOutcome.COMPLETED
    item = world.item(object_id)
    assert item["s3_checksum_agreement"] == "mismatch"
    assert item["s3_checksum"] == wrong_checksum().attribute()
    assert len(item["conflicts"]) == 2 and item["conflict_count"] == 2  # type: ignore[arg-type]
    _assert_ambiguity_kept(item)


def test_completion_records_a_checksum_it_cannot_compute_reported_only_now() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    assert world.item(object_id)["s3_checksum_reason"] == "not_reported"
    _reports(world, location, SHA512)
    assert complete_digest(object_id, "complete-1", world.services()).outcome is (
        RepairOutcome.COMPLETED
    )
    item = world.item(object_id)
    assert item["s3_checksum"] == SHA512.attribute() and "s3_checksum_reason" not in item
    assert item["s3_checksum_agreement"] == "not_comparable" and item["review_hold"] is False


@pytest.mark.parametrize("report", [None, INCOMPLETE, UNSUPPORTED])
def test_completion_keeps_a_recorded_checksum_whatever_is_reported_now(report) -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))
    recorded = world.item(object_id)["s3_checksum"]
    _reports(world, location, report)
    assert complete_digest(object_id, "complete-1", world.services()).outcome is (
        RepairOutcome.COMPLETED
    )
    item = world.item(object_id)
    assert item["s3_checksum"] == recorded and item["s3_checksum_agreement"] == "match"
    assert item["review_hold"] is False


# One ambiguity, one conflict


def test_every_operation_records_the_same_ambiguity_once() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    _reports(world, location, AMBIGUOUS)
    world.register(world.event(location))
    complete_digest(object_id, "complete-1", world.services())
    world.register(world.event(location))
    item = world.item(object_id)
    assert len(_ambiguity_records(item)) == 1 and item["conflict_count"] == 1
