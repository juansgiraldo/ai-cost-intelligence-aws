"""The exact DynamoDB requests behind registration's writes, and items in DynamoDB's format.

Each expected expression is written out by hand, so a change to a translation shows up
here as a change to the request DynamoDB would receive.
"""

import pytest

from ai_cost_intelligence.ingestion.claims import claim_conditions, commit_conditions
from ai_cost_intelligence.ingestion.records import (
    MAX_CONFLICTS,
    Absent,
    Update,
    conflict,
    place_conflicts,
)
from ai_cost_intelligence.storage.attributes import (
    from_wire,
    item_from_wire,
    item_to_wire,
    to_wire,
)
from ai_cost_intelligence.storage.expressions import put_new_parameters, update_parameters

EXISTS = "attribute_exists(#n0)"


def test_the_registration_write_requires_a_new_object_id() -> None:
    assert put_new_parameters() == {
        "ConditionExpression": "attribute_not_exists(#n0)",
        "ExpressionAttributeNames": {"#n0": "object_id"},
    }


def test_a_duplicate_sets_the_time_and_counts_with_only_the_existence_condition() -> None:
    change = Update(
        set=(("last_notified_at", "2026-11-03T10:20:00Z"),),
        add=(("duplicate_notifications", 1),),
    )
    assert update_parameters(change) == {
        "UpdateExpression": "SET #n1 = :v0 ADD #n2 :v1",
        "ConditionExpression": EXISTS,
        "ExpressionAttributeNames": {
            "#n0": "object_id",
            "#n1": "last_notified_at",
            "#n2": "duplicate_notifications",
        },
        "ExpressionAttributeValues": {":v0": {"S": "2026-11-03T10:20:00Z"}, ":v1": {"N": "1"}},
    }


def test_a_claim_compares_each_value_only_with_a_value_of_its_type() -> None:
    change = Update(
        conditions=claim_conditions(4),
        set=(("processing_state", "claimed"),),
        add=(("state_version", 1),),
    )
    parameters = update_parameters(change)
    assert parameters["ConditionExpression"] == (
        "attribute_exists(#n0)"
        " AND (attribute_type(#n1, :v0) AND #n1 = :v1)"
        " AND (attribute_type(#n2, :v2) AND #n2 = :v3)"
        " AND (attribute_type(#n3, :v4) AND #n3 = :v5)"
        " AND (attribute_type(#n4, :v0) AND #n4 = :v6)"
        " AND (attribute_exists(#n5) AND (NOT attribute_type(#n5, :v0) OR #n5 <> :v7))"
    )
    assert parameters["UpdateExpression"] == "SET #n1 = :v8 ADD #n2 :v9"
    assert parameters["ExpressionAttributeNames"] == {
        "#n0": "object_id",
        "#n1": "processing_state",
        "#n2": "state_version",
        "#n3": "review_hold",
        "#n4": "digest_state",
        "#n5": "object_role",
    }
    assert parameters["ExpressionAttributeValues"] == {
        ":v0": {"S": "S"},
        ":v1": {"S": "registered"},
        ":v2": {"S": "N"},
        ":v3": {"N": "4"},
        ":v4": {"S": "BOOL"},
        ":v5": {"BOOL": False},
        ":v6": {"S": "verified"},
        ":v7": {"S": "unrecognized_object"},
        ":v8": {"S": "claimed"},
        ":v9": {"N": "1"},
    }


def test_a_commit_requires_the_claimed_state_version_and_no_hold() -> None:
    change = Update(conditions=commit_conditions(5, "claimed"), set=(("processing_state", "done"),))
    assert update_parameters(change)["ConditionExpression"] == (
        "attribute_exists(#n0)"
        " AND (attribute_type(#n1, :v0) AND #n1 = :v1)"
        " AND (attribute_type(#n2, :v2) AND #n2 = :v3)"
        " AND (attribute_type(#n3, :v4) AND #n3 = :v5)"
    )


def _found(n: int):
    return conflict(source="test", fields=("size",), stored=n, observed=n + 1, at="t")


def test_conflicts_that_fit_are_added_as_entries_while_the_map_has_room() -> None:
    first, second = _found(1), _found(2)
    placement = place_conflicts((first, second), {"conflicts": {}})
    change = Update(
        conditions=placement.conditions,
        set=placement.set,
        entries=placement.entries,
        add=placement.add,
    )
    parameters = update_parameters(change)
    assert parameters["ConditionExpression"] == (
        "attribute_exists(#n0)"
        " AND (attribute_type(#n1, :v0) AND attribute_not_exists(#n1.#n2))"
        " AND (attribute_type(#n1, :v0) AND attribute_not_exists(#n1.#n3))"
        " AND (attribute_type(#n1, :v0) AND size(#n1) < :v1)"
    )
    assert parameters["UpdateExpression"] == (
        "SET #n4 = :v2, #n1.#n2 = :v3, #n1.#n3 = :v4 ADD #n5 :v5"
    )
    names = parameters["ExpressionAttributeNames"]
    assert (names["#n2"], names["#n3"]) == (first.fingerprint, second.fingerprint)
    assert (names["#n4"], names["#n5"]) == ("review_hold", "conflict_count")
    values = parameters["ExpressionAttributeValues"]
    assert values[":v0"] == {"S": "M"} and values[":v1"] == {"N": str(MAX_CONFLICTS - 1)}
    assert values[":v2"] == {"BOOL": True} and values[":v5"] == {"N": "2"}
    assert from_wire(values[":v3"]) == first.record


def test_conflicts_against_a_full_map_set_overflow_on_the_condition_that_it_is_full() -> None:
    full = {f"{n:064x}": {"fields": "other"} for n in range(MAX_CONFLICTS)}
    placement = place_conflicts((_found(1),), {"conflicts": full})
    change = Update(conditions=placement.conditions, set=placement.set)
    parameters = update_parameters(change)
    assert parameters["ConditionExpression"] == (
        "attribute_exists(#n0)"
        " AND (attribute_type(#n1, :v0) AND attribute_not_exists(#n1.#n2))"
        " AND (attribute_type(#n1, :v0) AND size(#n1) >= :v1)"
    )
    assert parameters["UpdateExpression"] == "SET #n3 = :v2, #n4 = :v2"
    assert parameters["ExpressionAttributeValues"][":v1"] == {"N": "10"}


def test_absent_and_remove_translate_directly() -> None:
    change = Update(
        conditions=(Absent("s3_checksum"),),
        set=(("s3_checksum", {"algorithm": "SHA256"}),),
        remove=("s3_checksum_reason",),
    )
    assert update_parameters(change) == {
        "UpdateExpression": "SET #n1 = :v0 REMOVE #n2",
        "ConditionExpression": "attribute_exists(#n0) AND attribute_not_exists(#n1)",
        "ExpressionAttributeNames": {
            "#n0": "object_id",
            "#n1": "s3_checksum",
            "#n2": "s3_checksum_reason",
        },
        "ExpressionAttributeValues": {":v0": {"M": {"algorithm": {"S": "SHA256"}}}},
    }


def test_an_operation_id_with_any_characters_is_only_ever_a_name_placeholder() -> None:
    operation = "op #1: a.b = :c AND OR NOT size()"
    change = Update(
        conditions=(Absent("x"),),
        entries=(("repairs", operation, {"kind": "repair"}),),
    )
    parameters = update_parameters(change)
    assert operation not in parameters["UpdateExpression"]
    assert operation not in parameters["ConditionExpression"]
    assert operation in parameters["ExpressionAttributeNames"].values()


# Items in DynamoDB's typed format.


def test_an_item_round_trips_with_booleans_kept_apart_from_numbers() -> None:
    item = {
        "object_id": "id",
        "review_hold": False,
        "conflict_count": 0,
        "state_version": 1,
        "flag": True,
        "conflicts": {"fp": {"fields": "size", "n": -3}},
        "repairs": {},
    }
    wire = item_to_wire(item)
    assert wire["review_hold"] == {"BOOL": False} and wire["conflict_count"] == {"N": "0"}
    assert wire["flag"] == {"BOOL": True} and wire["state_version"] == {"N": "1"}
    assert wire["repairs"] == {"M": {}}
    back = item_from_wire(wire)
    assert back == item
    assert type(back["review_hold"]) is bool and type(back["conflict_count"]) is int


@pytest.mark.parametrize(
    ("digits", "expected"),
    [("100", 100), ("1E+2", 100), ("1.0E2", 100), ("-0", 0), ("9" * 38, 10**38 - 1)],
)
def test_whole_numbers_are_read_in_any_form_dynamodb_returns(digits: str, expected: int) -> None:
    found = from_wire({"N": digits})
    assert found == expected and type(found) is int


@pytest.mark.parametrize(
    "value",
    [
        {"N": "1.5"},
        {"N": "NaN"},
        {"N": "x"},
        {"NULL": True},
        {"L": []},
        {"SS": ["a"]},
        {"B": b"x"},
        {"S": "a", "N": "1"},
        {},
    ],
)
def test_a_value_no_registration_writes_is_refused_when_read(value: dict) -> None:
    with pytest.raises(TypeError):
        from_wire(value)


@pytest.mark.parametrize("value", ["", "\ud800", 10**38, {"": 1}, None, 1.5, [1]])
def test_a_value_dynamodb_would_refuse_is_refused_when_written(value: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        to_wire(value)  # type: ignore[arg-type]
