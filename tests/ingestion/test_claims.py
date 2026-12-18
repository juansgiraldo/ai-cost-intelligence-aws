"""The claim contract: what a later claim on a registration must require, exercised against
the in-memory registry as a conditional update."""

import pytest
from registration_support import (
    BEDROCK_KEY,
    CUR_BUCKET,
    World,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.claims import claim_conditions, commit_conditions
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Update, conflict
from ai_cost_intelligence.ingestion.registration import ConflictOutcome, record_conflict

DATA = b"claimable bytes"


def _claim(world: World, object_id: str, seen: int) -> bool:
    change = Update(
        conditions=claim_conditions(seen),
        set=(("processing_state", CLAIMED),),
        add=(("state_version", 1),),
    )
    return world.memory.update(object_id, change) is None


CLAIMED = "processing"
"""The state a claim moves a registration to, in these tests."""


def _commit(world: World, object_id: str, claimed: int) -> bool:
    change = Update(
        conditions=commit_conditions(claimed, CLAIMED),
        set=(("processing_state", "processed"),),
        add=(("state_version", 1),),
    )
    return world.memory.update(object_id, change) is None


def _registered(world: World, key: str = BEDROCK_KEY, **options: object) -> str:
    budget = options.pop("budget", None)
    location = world.store(key, DATA, **options)  # type: ignore[arg-type]
    changes = {"budget": budget} if budget is not None else {}
    world.register(world.event(location), **changes)
    return str(world.item(location)["object_id"])


def test_a_clean_verified_registration_can_be_claimed_and_committed() -> None:
    world = World()
    object_id = _registered(world)
    assert _claim(world, object_id, seen=0)
    assert not _claim(world, object_id, seen=0)
    assert _commit(world, object_id, claimed=1)
    item = world.item(object_id)
    assert (item["processing_state"], item["state_version"]) == ("processed", 2)


def test_a_stale_state_version_cannot_claim() -> None:
    world = World()
    object_id = _registered(world)
    assert not _claim(world, object_id, seen=1)


def test_a_held_registration_cannot_be_claimed() -> None:
    world = World()
    object_id = _registered(world, checksum=wrong_checksum())
    assert world.item(object_id)["review_hold"] is True
    assert not _claim(world, object_id, seen=0)


def test_a_deferred_digest_cannot_be_claimed() -> None:
    world = World()
    object_id = _registered(world, budget=FixedBudget(remaining=0.0))
    assert world.item(object_id)["digest_state"] == "deferred"
    assert not _claim(world, object_id, seen=0)


@pytest.mark.parametrize(
    ("bucket", "key"),
    [
        (CUR_BUCKET, "cur/ai-cost-export/metadata/notes.json"),
        ("amzn-s3-demo-bucket1", "bedrock/AWSLogs/111122223333/BedrockModelInvocationLogs/x.txt"),
        (
            CUR_BUCKET,
            "cur/ai-cost-export/data/BILLING_PERIOD=2026-11/tmp/ai-cost-export-00001.csv.gz",
        ),
    ],
)
def test_an_unrecognized_object_is_registered_but_never_claimable(bucket: str, key: str) -> None:
    world = World()
    object_id = _registered(world, key, bucket=bucket)
    item = world.item(object_id)
    assert item["processing_state"] == "registered" and item["object_role"] == "unrecognized_object"
    assert "batch_key" not in item and item["batch_key_reason"] == "layout_not_recognized"
    assert item["digest_state"] == "verified" and item["review_hold"] is False
    assert not _claim(world, object_id, seen=0)


def test_unrouted_and_unreadable_registrations_cannot_be_claimed() -> None:
    world = World()
    unrouted = _registered(world, "elsewhere/file.json")
    assert world.item(unrouted)["processing_state"] == "unrouted"
    assert not _claim(world, unrouted, seen=0)

    location = ObjectLocation("amzn-s3-demo-bucket1", BEDROCK_KEY, "missing-version")
    world.register(world.event(location))
    unreadable = world.item(location)
    assert unreadable["processing_state"] == "unreadable"
    assert not _claim(world, str(unreadable["object_id"]), seen=0)


def test_a_hold_set_between_claim_and_commit_stops_the_commit() -> None:
    world = World()
    object_id = _registered(world)
    assert _claim(world, object_id, seen=0)
    found = conflict(
        source="review",
        fields=("s3_etag",),
        stored={"s3_etag": "a"},
        observed={"s3_etag": "b"},
        at="2026-11-03T10:30:00.000000Z",
    )
    assert record_conflict(world.registry, object_id, found, 5) is ConflictOutcome.RECORDED
    item = world.item(object_id)
    assert item["processing_state"] == "processing" and item["state_version"] == 1
    assert not _commit(world, object_id, claimed=1)


def test_a_registration_cannot_be_committed_without_being_claimed() -> None:
    """The commit requires the claimed state, so supplying the current `state_version` of a
    `registered` item does not move it straight to the committed state."""
    world = World()
    object_id = _registered(world)
    assert not _commit(world, object_id, claimed=0)
    item = world.item(object_id)
    assert (item["processing_state"], item["state_version"]) == ("registered", 0)


@pytest.mark.parametrize("state", ["registered", "unrouted", "unreadable", ""])
def test_an_initial_state_is_never_a_claimed_state(state: str) -> None:
    with pytest.raises(ValueError, match="claimed state"):
        commit_conditions(0, state)
