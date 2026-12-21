"""The reference table evaluates what DynamoDB documents, and refuses to guess the rest.

These tests pin the reference itself, so that a translation passing against it is known to
rely on documented behaviour only: each undocumented case is shown to be refused, and each
request DynamoDB refuses is shown to be refused here too.
"""

import pytest
from dynamodb_reference import ClientError, ReferenceTable, Undefined

TABLE = "registrations"
KEY = {"object_id": {"S": "id"}}


def _table(**attributes: dict) -> ReferenceTable:
    table = ReferenceTable(TABLE)
    table.items["id"] = {**KEY, **attributes}
    return table


def _update(
    table: ReferenceTable,
    update: str,
    condition: str | None,
    names: dict,
    values: dict | None = None,
):
    request = {
        "TableName": TABLE,
        "Key": KEY,
        "UpdateExpression": update,
        "ExpressionAttributeNames": names,
        "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
    }
    if condition is not None:
        request["ConditionExpression"] = condition
    if values:
        request["ExpressionAttributeValues"] = values
    return table.update_item(**request)


def _code(error: pytest.ExceptionInfo[ClientError]) -> str:
    return error.value.response["Error"]["Code"]


@pytest.mark.parametrize(
    ("stored", "condition", "values"),
    [
        # A comparison across types, which DynamoDB does not document.
        ({"N": "1"}, "#a = :v", {":v": {"BOOL": True}}),
        ({"S": "x"}, "#a <> :v", {":v": {"N": "1"}}),
        # A comparison with a missing attribute.
        (None, "#a <> :v", {":v": {"S": "x"}}),
        # The size of something that is not a map, or of nothing.
        ({"S": "abc"}, "size(#a) < :v", {":v": {"N": "5"}}),
        (None, "size(#a) >= :v", {":v": {"N": "0"}}),
        # A path through something that is not a map.
        ({"S": "x"}, "attribute_not_exists(#a.#k)", {}),
    ],
)
def test_an_undocumented_result_is_refused_not_guessed(stored, condition, values) -> None:
    table = _table(**({"a": stored} if stored is not None else {}))
    names = {"#a": "a", "#t": "touched"}
    if "#k" in condition:
        names["#k"] = "k"
    with pytest.raises(Undefined):
        _update(table, "SET #t = :t", condition, names, {**values, ":t": {"BOOL": True}})


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("attribute_type(#a, :n) AND #a = :one", False),  # false AND undefined
        ("NOT attribute_type(#a, :n) OR #a <> :one", True),  # true OR undefined
    ],
)
def test_a_guard_makes_an_undocumented_comparison_irrelevant(condition, expected) -> None:
    table = _table(a={"BOOL": True})
    values = {":n": {"S": "N"}, ":one": {"N": "1"}, ":t": {"BOOL": True}}
    names = {"#a": "a", "#t": "touched"}
    if expected:
        _update(table, "SET #t = :t", condition, names, values)
        assert table.items["id"]["touched"] == {"BOOL": True}
    else:
        with pytest.raises(ClientError) as failed:
            _update(table, "SET #t = :t", condition, names, values)
        assert _code(failed) == "ConditionalCheckFailedException"
        assert failed.value.response["Item"] == table.items["id"]


def test_not_binds_tighter_than_and_which_binds_tighter_than_or() -> None:
    table = _table(a={"N": "1"})
    names = {"#a": "a", "#t": "touched"}
    values = {":n": {"S": "N"}, ":t": {"BOOL": True}}
    # NOT x AND y OR z  ==  ((NOT x) AND y) OR z
    _update(
        table,
        "SET #t = :t",
        "NOT attribute_exists(#a) AND attribute_exists(#a) OR attribute_type(#a, :n)",
        names,
        values,
    )
    assert "touched" in table.items["id"]


def test_a_failed_condition_returns_the_old_item_only_when_asked() -> None:
    table = _table(a={"S": "x"})
    request = {
        "TableName": TABLE,
        "Key": KEY,
        "UpdateExpression": "REMOVE #a",
        "ConditionExpression": "attribute_not_exists(#a)",
        "ExpressionAttributeNames": {"#a": "a"},
    }
    with pytest.raises(ClientError) as failed:
        table.update_item(**request)
    assert "Item" not in failed.value.response
    with pytest.raises(ClientError) as failed:
        table.update_item(**request, ReturnValuesOnConditionCheckFailure="ALL_OLD")
    assert failed.value.response["Item"] == {**KEY, "a": {"S": "x"}}


@pytest.mark.parametrize(
    ("update", "names", "values"),
    [
        ("SET #a = :x", {"#a": "a", "#b": "b"}, {":x": {"S": "x"}}),  # unused name
        ("SET #a = :x", {"#a": "a"}, {":x": {"S": "x"}, ":y": {"S": "y"}}),  # unused value
        ("SET #a = :x", {"#a": "a"}, {}),  # undefined value
        ("SET #m.#k = :x, #m = :y", {"#m": "m", "#k": "k"}, {":x": {"S": "x"}, ":y": {"M": {}}}),
        ("SET #a = :x REMOVE #a", {"#a": "a"}, {":x": {"S": "x"}}),  # overlapping paths
        ("SET #n.#k = :x", {"#n": "missing", "#k": "k"}, {":x": {"S": "x"}}),  # no such map
        ("SET #s.#k = :x", {"#s": "s", "#k": "k"}, {":x": {"S": "x"}}),  # not a map
        ("ADD #s :one", {"#s": "s"}, {":one": {"N": "1"}}),  # not a number
        ("SET #o = :x", {"#o": "object_id"}, {":x": {"S": "x"}}),  # the key
    ],
)
def test_requests_dynamodb_refuses_are_refused(update, names, values) -> None:
    table = _table(s={"S": "text"})
    with pytest.raises(ClientError) as refused:
        table.update_item(
            TableName=TABLE,
            Key=KEY,
            UpdateExpression=update,
            ExpressionAttributeNames=names,
            **({"ExpressionAttributeValues": values} if values else {}),
        )
    assert _code(refused) == "ValidationException"
    assert table.items["id"] == {**KEY, "s": {"S": "text"}}


def test_a_failed_condition_on_an_invalid_update_is_undefined() -> None:
    table = _table(s={"S": "text"})
    with pytest.raises(Undefined):
        _update(
            table,
            "SET #s.#k = :x",
            "attribute_not_exists(#s)",
            {"#s": "s", "#k": "k"},
            {":x": {"S": "x"}},
        )


def test_add_counts_from_zero_and_set_replaces() -> None:
    table = _table(m={"M": {}})
    _update(
        table,
        "SET #m.#k = :x ADD #c :two",
        "attribute_exists(#m)",
        {"#m": "m", "#k": "k", "#c": "count"},
        {":x": {"S": "x"}, ":two": {"N": "2"}},
    )
    assert table.items["id"]["count"] == {"N": "2"}
    assert table.items["id"]["m"] == {"M": {"k": {"S": "x"}}}


def test_a_conditional_put_returns_the_existing_item() -> None:
    table = _table(a={"S": "x"})
    with pytest.raises(ClientError) as failed:
        table.put_item(
            TableName=TABLE,
            Item={**KEY, "a": {"S": "y"}},
            ConditionExpression="attribute_not_exists(#k)",
            ExpressionAttributeNames={"#k": "object_id"},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    assert _code(failed) == "ConditionalCheckFailedException"
    assert failed.value.response["Item"] == {**KEY, "a": {"S": "x"}}
    assert table.items["id"]["a"] == {"S": "x"}
