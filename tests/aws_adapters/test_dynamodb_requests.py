"""The DynamoDB registry through a real boto3 client, answered offline with raw HTTP.

Each request is checked as botocore serialized it for the wire, and each answer is parsed by
botocore as it would parse DynamoDB's, so the expressions, the old item a failed condition
returns, error codes and retries are all exercised by the client library itself.
"""

import pytest
from aws_support import Transport, dynamodb_error, dynamodb_ok, no_null_or_empty
from botocore import exceptions as aws

from ai_cost_intelligence.ingestion.protocols import RegistrationMissing, RegistryUnavailable
from ai_cost_intelligence.ingestion.records import Update, conflict, place_conflicts
from ai_cost_intelligence.storage import clients
from ai_cost_intelligence.storage.attributes import item_to_wire
from ai_cost_intelligence.storage.dynamodb import DynamoRegistry

TABLE = "raw-object-registrations"
ITEM = {
    "object_id": "obj",
    "schema": "raw-object-registration/v1",
    "review_hold": False,
    "conflicts": {},
    "conflict_count": 0,
    "repairs": {},
    "state_version": 0,
}


def _registry(*planned: object) -> tuple[DynamoRegistry, Transport]:
    registry = clients.dynamodb_registry(TABLE, "eu-west-1")
    transport = Transport(registry._client, *planned)
    return registry, transport


def test_the_registration_write_is_one_conditional_put_item() -> None:
    registry, transport = _registry(dynamodb_ok())
    assert registry.put_new(ITEM) is None
    (sent,) = transport.sent
    assert sent.method == "POST" and sent.host == "dynamodb.eu-west-1.amazonaws.com"
    assert sent.target == "DynamoDB_20120810.PutItem"
    assert sent.json == {
        "TableName": TABLE,
        "Item": item_to_wire(ITEM),
        "ConditionExpression": "attribute_not_exists(#n0)",
        "ExpressionAttributeNames": {"#n0": "object_id"},
        "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
    }
    assert sent.json["Item"]["review_hold"] == {"BOOL": False}
    assert no_null_or_empty(sent.json)
    assert "AKIATESTNOTAREALKEY0" in sent.headers["authorization"]


def test_a_failed_put_returns_the_existing_item_parsed_from_the_error() -> None:
    existing = {**ITEM, "review_hold": True}
    registry, transport = _registry(
        dynamodb_error("ConditionalCheckFailedException", Item=item_to_wire(existing))
    )
    assert registry.put_new(ITEM) == existing
    assert len(transport.sent) == 1


def test_a_failed_put_without_the_item_is_unavailable_and_reads_nothing() -> None:
    """A newer item, as a read after another writer's update would return, is never sent
    for: only the failed call's own item describes what the put failed against."""
    newer = {**ITEM, "state_version": 1}
    registry, transport = _registry(
        dynamodb_error("ConditionalCheckFailedException"),
        dynamodb_ok({"Item": item_to_wire(newer)}),
    )
    with pytest.raises(RegistryUnavailable):
        registry.put_new(ITEM)
    (sent,) = transport.sent
    assert sent.target == "DynamoDB_20120810.PutItem"
    assert len(transport.planned) == 1


def test_a_conflict_update_is_sent_as_translated_and_a_failure_returns_the_item() -> None:
    found = conflict(source="test", fields=("size",), stored=1, observed=2, at="t")
    placement = place_conflicts((found,), ITEM)
    change = Update(
        conditions=placement.conditions,
        set=placement.set,
        entries=placement.entries,
        add=placement.add,
    )
    current = {**ITEM, "conflicts": {found.fingerprint: found.record}, "conflict_count": 1}
    registry, transport = _registry(
        dynamodb_ok(),
        dynamodb_error("ConditionalCheckFailedException", Item=item_to_wire(current)),
    )
    assert registry.update("obj", change) is None
    assert registry.update("obj", change) == current
    first, second = transport.sent
    assert first.target == "DynamoDB_20120810.UpdateItem"
    assert first.json == second.json
    assert first.json["Key"] == {"object_id": {"S": "obj"}}
    assert first.json["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"
    assert first.json["UpdateExpression"] == "SET #n3 = :v2, #n1.#n2 = :v3 ADD #n4 :v4"
    assert first.json["ConditionExpression"] == (
        "attribute_exists(#n0)"
        " AND (attribute_type(#n1, :v0) AND attribute_not_exists(#n1.#n2))"
        " AND (attribute_type(#n1, :v0) AND size(#n1) < :v1)"
    )
    assert first.json["ExpressionAttributeNames"]["#n2"] == found.fingerprint
    assert no_null_or_empty(first.json)


def test_an_update_of_a_missing_item_raises_and_creates_nothing() -> None:
    registry, transport = _registry(dynamodb_error("ConditionalCheckFailedException"))
    with pytest.raises(RegistrationMissing):
        registry.update("obj", Update(set=(("review_hold", True),)))
    assert transport.sent[0].json["ConditionExpression"] == "attribute_exists(#n0)"


def test_a_consistent_read_returns_the_item_or_none() -> None:
    registry, transport = _registry(dynamodb_ok({"Item": item_to_wire(ITEM)}), dynamodb_ok())
    assert registry.get("obj") == ITEM
    assert registry.get("other") is None
    assert all(sent.json["ConsistentRead"] is True for sent in transport.sent)


@pytest.mark.parametrize(
    "answer",
    [
        dynamodb_error("ProvisionedThroughputExceededException"),
        dynamodb_error("ThrottlingException"),
        dynamodb_error("InternalServerError", 500),
        dynamodb_error("ServiceUnavailable", 503),
        aws.EndpointConnectionError(endpoint_url="https://dynamodb.eu-west-1.amazonaws.com"),
        aws.ReadTimeoutError(endpoint_url="https://dynamodb.eu-west-1.amazonaws.com"),
    ],
)
def test_transient_failures_are_tried_twice_then_reported(answer, backoff) -> None:
    registry, transport = _registry(answer, answer, answer)
    with pytest.raises(RegistryUnavailable):
        registry.put_new(ITEM)
    assert len(transport.sent) == clients.DYNAMODB_MAX_ATTEMPTS == 2
    assert len(backoff) == 1 and len(transport.planned) == 1


def test_a_transient_failure_then_success_is_not_reported(backoff) -> None:
    registry, transport = _registry(dynamodb_error("InternalServerError", 500), dynamodb_ok())
    assert registry.update("obj", Update(set=(("review_hold", True),))) is None
    assert len(transport.sent) == 2 and len(backoff) == 1


def test_a_retry_after_a_lost_response_finds_the_handlers_own_item(backoff) -> None:
    """The first attempt was applied, but its response timed out; the client sends the same
    request again, whose condition now fails and returns the item the first one wrote."""
    lost = aws.ReadTimeoutError(endpoint_url="https://dynamodb.eu-west-1.amazonaws.com")
    registry, transport = _registry(
        lost, dynamodb_error("ConditionalCheckFailedException", Item=item_to_wire(ITEM))
    )
    assert registry.put_new(ITEM) == ITEM
    first, second = transport.sent
    assert first.json == second.json


@pytest.mark.parametrize(
    "code", ["ValidationException", "AccessDeniedException", "ResourceNotFoundException"]
)
def test_a_request_or_configuration_fault_is_not_retried(code: str) -> None:
    registry, transport = _registry(dynamodb_error(code))
    expected = ValueError if code == "ValidationException" else aws.ClientError
    with pytest.raises(expected):
        registry.put_new(ITEM)
    assert len(transport.sent) == 1
