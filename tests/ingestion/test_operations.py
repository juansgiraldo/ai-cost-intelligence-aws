"""An operator's requests for repair and digest completion: what is refused before anything
is read, what a repeated or retried request does, and what the answer and log may hold."""

import hashlib
import json
from typing import Any

import pytest
from registration_support import (
    BEDROCK_KEY,
    EVIDENCE_BUCKET,
    OWNER,
    World,
    deferred_registration,
    sha256_checksum,
    unreadable_registration,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.operations import (
    COMPLETE_DIGEST,
    MAX_REASON_LENGTH,
    REPAIR,
    InvalidRequest,
    OperationResult,
    handle_request,
    read_request,
)
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Update

DATA = b"one hour of invocation logs"
START_MARGIN = 76.0
OPERATION_ID = "repair-2026-12-22.1"
REASON = "Version restored from the replication bucket; ticket OPS-118 \u2014 checked twice"


def _handle(world: World, event: object, operation: str = REPAIR, **changes: Any):
    logged: list[dict[str, object]] = []
    result = handle_request(
        event,
        operation,
        world.services(**changes),
        start_margin_seconds=START_MARGIN,
        log=lambda record: logged.append(dict(record)),
    )
    assert logged == [result.record()]
    return result


def _repair_request(object_id: str, /, **changes: object) -> dict[str, object]:
    return {"object_id": object_id, "operation_id": OPERATION_ID, "reason": REASON, **changes}


def _completion_request(object_id: str, /, **changes: object) -> dict[str, object]:
    return {"object_id": object_id, "operation_id": OPERATION_ID, **changes}


def _restore(world: World, location: ObjectLocation, hidden) -> None:
    world.reader.objects[location] = hidden


def _untouched(world: World) -> tuple[int, int, int]:
    return world.reader.heads, world.reader.streams, world.memory.writes


def _shows_nothing_private(result: OperationResult) -> None:
    text = json.dumps(result.record())
    for value in (REASON, "OPS-118", BEDROCK_KEY, EVIDENCE_BUCKET, OWNER, "bedrock/"):
        assert value not in text, value


# Requests refused before anything is read


VALID_ID = "a" * 64


@pytest.mark.parametrize(
    ("event", "problem"),
    [
        (None, "request_not_an_object"),
        ([VALID_ID, OPERATION_ID, REASON], "request_not_an_object"),
        (json.dumps(_repair_request(VALID_ID)), "request_not_an_object"),
        ({"operation_id": OPERATION_ID, "reason": REASON}, "missing_object_id"),
        (_repair_request(VALID_ID, object_id=None), "missing_object_id"),
        (_repair_request(VALID_ID, object_id=" "), "missing_object_id"),
        (_repair_request(VALID_ID, object_id="A" * 64), "invalid_object_id"),
        (_repair_request(VALID_ID, object_id="a" * 63), "invalid_object_id"),
        (_repair_request(VALID_ID, object_id="a" * 64 + "\n"), "invalid_object_id"),
        (_repair_request(VALID_ID, object_id=BEDROCK_KEY), "invalid_object_id"),
        (_repair_request(VALID_ID, object_id=7), "invalid_object_id"),
        ({"object_id": VALID_ID, "reason": REASON}, "missing_operation_id"),
        (_repair_request(VALID_ID, operation_id=""), "missing_operation_id"),
        (_repair_request(VALID_ID, operation_id="-starts-with-a-dash"), "invalid_operation_id"),
        (_repair_request(VALID_ID, operation_id="has space"), "invalid_operation_id"),
        (_repair_request(VALID_ID, operation_id="x" * 129), "invalid_operation_id"),
        (_repair_request(VALID_ID, operation_id="caf\u00e9"), "invalid_operation_id"),
        (_repair_request(VALID_ID, operation_id=12), "invalid_operation_id"),
        ({"object_id": VALID_ID, "operation_id": OPERATION_ID}, "missing_reason"),
        (_repair_request(VALID_ID, reason=""), "missing_reason"),
        (_repair_request(VALID_ID, reason=" \t "), "missing_reason"),
        (_repair_request(VALID_ID, reason=["restored"]), "invalid_reason"),
        (_repair_request(VALID_ID, reason="restored\nthen checked"), "invalid_reason"),
        (_repair_request(VALID_ID, reason="restored\x00"), "invalid_reason"),
        (_repair_request(VALID_ID, reason="restored \ud800"), "invalid_reason"),
        (_repair_request(VALID_ID, reason="restored\u2028then checked"), "invalid_reason"),
        (_repair_request(VALID_ID, reason="restored\u2029then checked"), "invalid_reason"),
        (_repair_request(VALID_ID, reason="x" * (MAX_REASON_LENGTH + 1)), "invalid_reason"),
        (_repair_request(VALID_ID, bucket=EVIDENCE_BUCKET), "unexpected_field"),
        (_repair_request(VALID_ID, operation=REPAIR), "unexpected_field"),
    ],
)
def test_a_repair_request_that_is_not_exactly_its_fields_is_refused_unread(
    event: object, problem: str
) -> None:
    world = World()
    before = _untouched(world)
    result = _handle(world, event)
    assert result.record() == {
        "event": "registration_operation",
        "operation": REPAIR,
        "outcome": "invalid_request",
        "reason": problem,
    }
    assert _untouched(world) == before
    _shows_nothing_private(result)


@pytest.mark.parametrize(
    ("event", "problem"),
    [
        (_completion_request(VALID_ID, reason=REASON), "unexpected_field"),
        (_completion_request(VALID_ID, kind="repair"), "unexpected_field"),
        ({"operation_id": OPERATION_ID}, "missing_object_id"),
        ({"object_id": VALID_ID}, "missing_operation_id"),
    ],
)
def test_a_completion_request_names_no_reason_and_nothing_else(event, problem) -> None:
    """Digest completion records no reason, so one given to it is refused, not dropped."""
    world = World()
    result = _handle(world, event, COMPLETE_DIGEST)
    assert (result.outcome, result.reason) == ("invalid_request", problem)
    assert world.reader.heads == 0 and world.memory.writes == 0


def test_the_reason_is_kept_exactly_as_given() -> None:
    reason = "  restored\u00a0by the bucket owner \u2014 see OPS-118  "
    assert read_request(_repair_request(VALID_ID, reason=reason), REPAIR).reason == reason
    longest = "x" * MAX_REASON_LENGTH
    assert read_request(_repair_request(VALID_ID, reason=longest), REPAIR).reason == longest


def test_only_the_two_controlled_operations_are_requested() -> None:
    with pytest.raises(ValueError):
        read_request(_repair_request(VALID_ID), "register")
    with pytest.raises(InvalidRequest):
        read_request({}, COMPLETE_DIGEST)


# Repair


def test_a_repair_applies_once_and_records_the_operator_s_reason() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(
        world, DATA, checksum=sha256_checksum(DATA)
    )
    _restore(world, location, hidden)

    result = _handle(world, _repair_request(object_id))
    assert result.record() == {
        "event": "registration_operation",
        "operation": REPAIR,
        "outcome": "repaired",
        "object_id": object_id,
        "operation_id": OPERATION_ID,
    }
    item = world.item(location)
    assert item["processing_state"] == "registered"
    entry = item["repairs"][OPERATION_ID]  # type: ignore[index]
    assert entry["reason"] == REASON and entry["kind"] == "repair"  # type: ignore[index]
    assert entry["previous_state_reason"] == "version_not_found"  # type: ignore[index]
    _shows_nothing_private(result)


def test_a_repeated_repair_request_reads_nothing_and_changes_nothing() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    assert _handle(world, _repair_request(object_id)).outcome == "repaired"
    item, before = world.item(location), _untouched(world)

    again = _handle(world, _repair_request(object_id))
    assert (again.outcome, again.reason) == ("already_applied", None)
    assert _untouched(world) == before and world.item(location) == item


@pytest.mark.parametrize(
    "changed",
    ["a different reason", REASON + " ", REASON.replace("\u2014", "-"), REASON.upper()],
)
def test_a_repair_reason_changed_under_an_applied_operation_id_is_refused_unread(
    changed: str,
) -> None:
    """The operation id is bound to the reason it applied with, compared exactly: the same
    id with another reason is another operation, refused without reading the version, and
    the recorded reason is left as the first request gave it."""
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    assert _handle(world, _repair_request(object_id)).outcome == "repaired"
    item, before = world.item(location), _untouched(world)

    refused = _handle(world, _repair_request(object_id, reason=changed))
    assert refused.record() == {
        "event": "registration_operation",
        "operation": REPAIR,
        "outcome": "refused",
        "object_id": object_id,
        "operation_id": OPERATION_ID,
        "reason": "operation_id_conflict",
    }
    assert _untouched(world) == before and world.item(location) == item
    assert item["repairs"][OPERATION_ID]["reason"] == REASON  # type: ignore[index]
    assert changed not in json.dumps(refused.record())
    _shows_nothing_private(refused)
    assert _handle(world, _repair_request(object_id)).outcome == "already_applied"


def _deferring_budget() -> FixedBudget:
    """Enough time to start an operation, and too little left after that to hash."""
    return FixedBudget(START_MARGIN + 1, cost=START_MARGIN)


COMPLETION_ID = "complete-2026-12-22.1"


def test_a_completion_under_a_repairs_operation_id_is_refused_and_a_fresh_id_completes() -> None:
    """A repair that registers the version without its digest leaves the digest deferred.
    Completing it under the repair's operation id would otherwise be answered as if it had
    already applied; it is refused unread, and a new id completes the digest."""
    world = World()
    location, object_id, hidden = unreadable_registration(
        world, DATA, checksum=sha256_checksum(DATA)
    )
    _restore(world, location, hidden)
    repaired = _handle(world, _repair_request(object_id), budget=_deferring_budget())
    assert repaired.outcome == "repaired"
    item, before = world.item(location), _untouched(world)
    assert item["processing_state"] == "registered" and item["digest_state"] == "deferred"

    same_id = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert (same_id.outcome, same_id.reason) == ("refused", "operation_id_conflict")
    assert _untouched(world) == before and world.item(location) == item

    fresh = _completion_request(object_id, operation_id=COMPLETION_ID)
    assert _handle(world, fresh, COMPLETE_DIGEST).outcome == "completed"
    done = world.item(location)
    assert done["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert done["digest_state"] == "verified" and done["s3_checksum_agreement"] == "match"
    repairs = done["repairs"]
    assert isinstance(repairs, dict) and sorted(repairs) == sorted([OPERATION_ID, COMPLETION_ID])
    assert repairs[OPERATION_ID] == item["repairs"][OPERATION_ID]  # type: ignore[index]
    assert repairs[COMPLETION_ID]["kind"] == "digest_completion"  # type: ignore[index]

    assert _handle(world, _repair_request(object_id)).outcome == "already_applied"
    assert _handle(world, fresh, COMPLETE_DIGEST).outcome == "already_applied"


def test_a_repair_under_a_completions_operation_id_is_refused_unread() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    assert _handle(world, _completion_request(object_id), COMPLETE_DIGEST).outcome == "completed"
    item, before = world.item(location), _untouched(world)

    result = _handle(world, _repair_request(object_id))
    assert (result.outcome, result.reason) == ("refused", "operation_id_conflict")
    assert _untouched(world) == before and world.item(location) == item


def test_concurrent_repairs_under_one_id_with_different_reasons_apply_only_the_winner() -> None:
    """Two operators send the same operation id with different reasons. The first update
    applies with its reason; the other, which had already read the version and found a
    checksum mismatch the winner did not, keeps that finding and is told the id is taken."""
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA, checksum=wrong_checksum())
    _restore(world, location, hidden)
    winner_reason = "Restored by the storage team after the replication lag"
    winners: list[OperationResult] = []

    def winner() -> None:
        request = _repair_request(object_id, reason=winner_reason)
        winners.append(_handle(world, request, budget=_deferring_budget()))

    world.registry.before.append(("update", winner))
    loser = _handle(world, _repair_request(object_id))

    assert [result.outcome for result in winners] == ["repaired"]
    assert loser.record() == {
        "event": "registration_operation",
        "operation": REPAIR,
        "outcome": "not_applied",
        "object_id": object_id,
        "operation_id": OPERATION_ID,
        "reason": "operation_id_conflict",
        "conflicts": ["recorded"],
    }
    _shows_nothing_private(loser)
    item = world.item(location)
    assert (item["processing_state"], item["state_version"]) == ("registered", 1)
    assert item["digest_state"] == "deferred" and "content_sha256" not in item
    assert list(item["repairs"]) == [OPERATION_ID]  # type: ignore[arg-type]
    assert item["repairs"][OPERATION_ID]["reason"] == winner_reason  # type: ignore[index]
    assert item["review_hold"] is True and item["conflict_count"] == 1

    before = _untouched(world)
    again = _handle(world, _repair_request(object_id))
    assert (again.outcome, again.reason) == ("refused", "operation_id_conflict")
    assert _untouched(world) == before and world.item(location) == item
    resent = _handle(world, _repair_request(object_id, reason=winner_reason))
    assert resent.outcome == "already_applied" and world.item(location) == item
    fresh = _completion_request(object_id, operation_id=COMPLETION_ID)
    assert _handle(world, fresh, COMPLETE_DIGEST).outcome == "completed"
    done = world.item(location)
    assert done["s3_checksum_agreement"] == "mismatch" and done["conflict_count"] == 1
    assert done["repairs"][OPERATION_ID]["reason"] == winner_reason  # type: ignore[index]


def test_a_repair_whose_answer_was_lost_is_sent_again_and_found_applied() -> None:
    """The update applied but its answer never arrived, so the operator was told it failed;
    the same request sent again finds its operation recorded and reads nothing."""
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    world.registry.lose_applied.append("update")

    lost = _handle(world, _repair_request(object_id))
    assert (lost.outcome, lost.reason, lost.error) == ("failed", "unexpected_error", "ResponseLost")
    applied, before = world.item(location), _untouched(world)
    assert applied["repairs"][OPERATION_ID]["reason"] == REASON  # type: ignore[index]

    again = _handle(world, _repair_request(object_id))
    assert again.outcome == "already_applied"
    assert _untouched(world) == before and world.item(location) == applied


def test_a_repair_retried_by_the_client_after_a_lost_answer_reports_it_applied() -> None:
    """The client sent the applied update again itself; its condition then failed on the
    operation the first send recorded."""
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    world.registry.replay_applied.append("update")

    result = _handle(world, _repair_request(object_id))
    assert result.outcome == "already_applied"
    item = world.item(location)
    assert item["state_version"] == 1 and list(item["repairs"]) == [OPERATION_ID]  # type: ignore[arg-type]


def test_a_repair_that_still_cannot_read_the_version_is_answered_and_changes_nothing() -> None:
    world = World()
    location, object_id, _ = unreadable_registration(world, DATA)
    item = world.item(location)
    result = _handle(world, _repair_request(object_id))
    assert (result.outcome, result.reason) == ("read_failed_again", "version_not_found")
    assert world.item(location) == item


@pytest.mark.parametrize("state", ["registered", "held", "unregistered", "identity"])
def test_a_refused_repair_reads_the_item_and_writes_nothing(state: str) -> None:
    world = World()
    if state == "registered":
        location = world.store(BEDROCK_KEY, DATA)
        world.register(world.event(location))
        object_id, expected = str(world.item(location)["object_id"]), "not_unreadable"
    elif state == "held":
        location, object_id, hidden = unreadable_registration(world, DATA)
        _hold(world, object_id)
        _restore(world, location, hidden)
        expected = "held"
    elif state == "unregistered":
        object_id, expected = "b" * 64, "not_registered"
    else:
        location, object_id, _ = unreadable_registration(world, DATA)
        object_id, expected = _moved(world, object_id), "identity_mismatch"
    before = _untouched(world)

    result = _handle(world, _repair_request(object_id))
    assert (result.outcome, result.reason) == ("refused", expected)
    assert _untouched(world)[:2] == before[:2] and world.memory.writes == before[2]
    _shows_nothing_private(result)


def _hold(world: World, object_id: str) -> None:
    assert world.memory.update(object_id, Update(set=(("review_hold", True),))) is None


def _moved(world: World, object_id: str) -> str:
    """Store a copy of the registration under another object id, as a registry corrupted by
    hand would hold it, and return that id."""
    item = dict(world.item(object_id))
    item["object_id"] = "c" * 64
    assert world.memory.put_new(item) is None
    return "c" * 64


def test_a_failed_read_is_answered_by_its_reason_and_type_without_its_text() -> None:
    """The reader's error names the key; the answer names only what kind of failure it was."""
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    world.reader.denied.add(location)

    result = _handle(world, _repair_request(object_id))
    assert (result.outcome, result.reason, result.error) == ("failed", "read_denied", "ReadDenied")
    assert world.item(location)["processing_state"] == "unreadable"
    _shows_nothing_private(result)


def test_an_operation_is_not_started_with_too_little_time_left() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA)
    _restore(world, location, hidden)
    before = _untouched(world)

    result = _handle(world, _repair_request(object_id), budget=FixedBudget(START_MARGIN))
    assert (result.outcome, result.reason) == ("not_started", "time_remaining_below_start_margin")
    assert _untouched(world) == before
    assert _handle(world, _repair_request(object_id)).outcome == "repaired"


def test_a_repair_that_finds_a_contradiction_reports_the_conflict_it_recorded() -> None:
    world = World()
    location, object_id, hidden = unreadable_registration(world, DATA, size=len(DATA) + 1)
    _restore(world, location, hidden)

    result = _handle(world, _repair_request(object_id))
    assert (result.outcome, result.conflicts) == ("contradiction", ("recorded",))
    item = world.item(location)
    assert item["review_hold"] is True and item["processing_state"] == "unreadable"
    assert OPERATION_ID not in item["repairs"]  # type: ignore[operator]


# Digest completion


def test_a_completion_applies_once_and_a_repeat_reads_nothing() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=sha256_checksum(DATA))

    result = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert result.record() == {
        "event": "registration_operation",
        "operation": COMPLETE_DIGEST,
        "outcome": "completed",
        "object_id": object_id,
        "operation_id": OPERATION_ID,
    }
    item = world.item(location)
    assert item["content_sha256"] == hashlib.sha256(DATA).hexdigest()
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "match"
    before = _untouched(world)

    again = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert again.outcome == "already_applied"
    assert _untouched(world) == before and world.item(location) == item


def test_a_completion_whose_answer_was_lost_is_found_applied_when_sent_again() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    world.registry.lose_applied.append("update")

    lost = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert lost.outcome == "failed" and lost.reason == "unexpected_error"
    completed, before = world.item(location), _untouched(world)
    assert completed["digest_state"] == "verified"

    again = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert again.outcome == "already_applied" and _untouched(world) == before


def test_a_second_completion_under_a_new_id_is_refused() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    assert _handle(world, _completion_request(object_id), COMPLETE_DIGEST).outcome == "completed"
    item, before = world.item(location), _untouched(world)

    other = _handle(world, _completion_request(object_id, operation_id="other"), COMPLETE_DIGEST)
    assert (other.outcome, other.reason) == ("refused", "digest_not_deferred")
    assert world.item(location) == item and _untouched(world)[:2] == before[:2]


def test_a_completion_that_finds_a_mismatch_records_it_with_the_digest() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA, checksum=wrong_checksum())

    result = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert (result.outcome, result.conflicts) == ("completed", ())
    item = world.item(location)
    assert item["digest_state"] == "verified" and item["s3_checksum_agreement"] == "mismatch"
    assert item["review_hold"] is True and item["conflict_count"] == 1


def test_a_completion_cut_short_writes_nothing_and_can_be_sent_again() -> None:
    world = World()
    location, object_id = deferred_registration(world, DATA)
    item = world.item(location)
    world.reader.objects[location].served = DATA[:5]

    result = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert (result.outcome, result.reason, result.error) == (
        "failed",
        "incomplete_read",
        "IncompleteRead",
    )
    assert world.item(location) == item
    world.reader.objects[location].served = None
    assert _handle(world, _completion_request(object_id), COMPLETE_DIGEST).outcome == "completed"


def test_completion_is_refused_for_a_registration_that_is_not_registered() -> None:
    world = World()
    _, object_id, _ = unreadable_registration(world, DATA)
    result = _handle(world, _completion_request(object_id), COMPLETE_DIGEST)
    assert (result.outcome, result.reason) == ("refused", "not_registered_state")
    assert world.reader.heads == 1  # the registration's own HeadObject, nothing since
