"""The DynamoDB registry's requests, its use of the old item a failed condition returns, and
how it reports each kind of failure."""

import pytest
from dynamodb_reference import ClientError, ReferenceTable

from ai_cost_intelligence.ingestion.protocols import RegistrationMissing, RegistryUnavailable
from ai_cost_intelligence.ingestion.records import Equals, Update
from ai_cost_intelligence.storage.dynamodb import DynamoRegistry

ITEM = {"object_id": "obj", "review_hold": False, "conflicts": {}, "state_version": 0}


class Interrupted(Exception):
    """Stands in for the client library's connection errors."""


class FailingTable(ReferenceTable):
    """A reference table that fails chosen calls before answering them, or answers a failed
    condition without the old item."""

    def __init__(self) -> None:
        super().__init__()
        self.failures: list[tuple[str, BaseException]] = []
        self.drop_old_item = False
        self.after_failed_put: list[dict] = []
        """Updates applied by another writer just after a put fails, before it answers."""

    def _maybe_fail(self, operation: str) -> None:
        for index, (name, error) in enumerate(self.failures):
            if name == operation:
                del self.failures[index]
                raise error

    def put_item(self, **request):
        self._maybe_fail("put_item")
        try:
            return super().put_item(**request)
        except ClientError as error:
            if self.drop_old_item:
                error.response.pop("Item", None)
            for intervening in self.after_failed_put:
                super().update_item(**intervening)
                self.requests.pop()  # another writer's request, not the registry's
            self.after_failed_put.clear()
            raise

    def get_item(self, **request):
        self._maybe_fail("get_item")
        return super().get_item(**request)

    def update_item(self, **request):
        self._maybe_fail("update_item")
        return super().update_item(**request)


def _registry() -> tuple[DynamoRegistry, FailingTable]:
    table = FailingTable()
    return DynamoRegistry(table, table.name, transient=(Interrupted,)), table


def _error(code: str, status: int = 400) -> ClientError:
    error = ClientError(code, "detail")
    error.response["ResponseMetadata"]["HTTPStatusCode"] = status
    return error


def test_every_request_names_the_table_and_reads_consistently() -> None:
    registry, table = _registry()
    assert registry.put_new(ITEM) is None
    assert registry.get("obj") == ITEM
    assert registry.update("obj", Update(set=(("review_hold", True),))) is None
    (put, get, update) = table.requests
    assert put[0] == "put_item" and put[1]["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"
    assert put[1]["Item"]["review_hold"] == {"BOOL": False}
    assert get == (
        "get_item",
        {"TableName": "registrations", "Key": {"object_id": {"S": "obj"}}, "ConsistentRead": True},
    )
    assert update[1]["Key"] == {"object_id": {"S": "obj"}}
    assert update[1]["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"
    assert "ReturnValues" not in update[1]


def test_a_failed_put_returns_the_existing_item_from_the_same_call() -> None:
    registry, table = _registry()
    registry.put_new(ITEM)
    assert registry.put_new({**ITEM, "review_hold": True}) == ITEM
    assert [name for name, _ in table.requests] == ["put_item", "put_item"]


def _intervening_update(table: FailingTable) -> dict:
    """Another writer's update of the item to `state_version` 1."""
    return {
        "TableName": table.name,
        "Key": {"object_id": {"S": "obj"}},
        "UpdateExpression": "SET #v = :v",
        "ExpressionAttributeNames": {"#v": "state_version"},
        "ExpressionAttributeValues": {":v": {"N": "1"}},
    }


def test_a_failed_put_without_the_old_item_is_unavailable_and_reads_nothing() -> None:
    """Only the item the failed call itself returns describes what the put failed against,
    so a failure without it is reported as transient and nothing else is read."""
    registry, table = _registry()
    registry.put_new(ITEM)
    table.drop_old_item = True
    with pytest.raises(RegistryUnavailable):
        registry.put_new({**ITEM, "review_hold": True})
    assert [name for name, _ in table.requests] == ["put_item", "put_item"]


def test_an_intervening_write_never_stands_in_for_the_item_a_put_failed_against() -> None:
    registry, table = _registry()
    registry.put_new(ITEM)
    table.drop_old_item = True
    table.after_failed_put.append(_intervening_update(table))
    with pytest.raises(RegistryUnavailable):
        registry.put_new({**ITEM, "review_hold": True})
    assert table.plain()["obj"]["state_version"] == 1
    assert "get_item" not in [name for name, _ in table.requests]


def test_the_item_a_failed_put_returns_is_the_one_it_failed_against() -> None:
    """With the old item in the failure, a write that follows it changes nothing returned."""
    registry, table = _registry()
    registry.put_new(ITEM)
    table.after_failed_put.append(_intervening_update(table))
    assert registry.put_new({**ITEM, "review_hold": True}) == ITEM
    assert table.plain()["obj"]["state_version"] == 1
    assert [name for name, _ in table.requests] == ["put_item", "put_item"]


def test_a_failed_update_returns_the_item_without_a_second_read() -> None:
    registry, table = _registry()
    registry.put_new(ITEM)
    change = Update(conditions=(Equals("review_hold", True),), set=(("state_version", 1),))
    assert registry.update("obj", change) == ITEM
    assert [name for name, _ in table.requests] == ["put_item", "update_item"]
    assert table.writes == 1


def test_an_update_of_a_missing_item_creates_nothing() -> None:
    registry, table = _registry()
    with pytest.raises(RegistrationMissing):
        registry.update("missing", Update(set=(("review_hold", True),)))
    assert table.items == {}
    assert registry.get("missing") is None


@pytest.mark.parametrize(
    "code",
    [
        "ProvisionedThroughputExceededException",
        "ThrottlingException",
        "RequestLimitExceeded",
        "InternalServerError",
        "ServiceUnavailable",
        "TransactionConflictException",
    ],
)
@pytest.mark.parametrize("operation", ["put_item", "get_item", "update_item"])
def test_throttling_and_server_errors_are_transient(code: str, operation: str) -> None:
    registry, table = _registry()
    registry.put_new(ITEM)
    table.failures.append((operation, _error(code)))
    with pytest.raises(RegistryUnavailable, match=code):
        _call(registry, operation)


def _call(registry: DynamoRegistry, operation: str) -> object:
    if operation == "put_item":
        return registry.put_new({**ITEM, "object_id": "other"})
    if operation == "get_item":
        return registry.get("obj")
    return registry.update("obj", Update(set=(("review_hold", True),)))


@pytest.mark.parametrize("operation", ["put_item", "get_item", "update_item"])
def test_an_unnamed_server_error_and_a_failed_connection_are_transient(operation: str) -> None:
    registry, table = _registry()
    registry.put_new(ITEM)
    table.failures.append((operation, _error("", 503)))
    with pytest.raises(RegistryUnavailable):
        _call(registry, operation)
    table.failures.append((operation, Interrupted("connection reset")))
    with pytest.raises(RegistryUnavailable, match="Interrupted"):
        _call(registry, operation)


def test_a_request_dynamodb_refuses_is_a_value_error() -> None:
    registry, _ = _registry()
    registry.put_new({**ITEM, "label": "text"})
    with pytest.raises(ValueError, match="ValidationException"):
        registry.update("obj", Update(entries=(("label", "k", "x"),)))
    assert registry.get("obj") == {**ITEM, "label": "text"}


@pytest.mark.parametrize(
    "code", ["AccessDeniedException", "ResourceNotFoundException", "UnrecognizedClientException"]
)
def test_a_configuration_fault_is_raised_as_it_is(code: str) -> None:
    registry, table = _registry()
    table.failures.append(("put_item", _error(code)))
    with pytest.raises(ClientError) as raised:
        registry.put_new(ITEM)
    assert raised.value.response["Error"]["Code"] == code


def test_a_table_is_required_and_an_item_needs_a_string_id() -> None:
    table = ReferenceTable()
    with pytest.raises(ValueError):
        DynamoRegistry(table, "")
    registry = DynamoRegistry(table, table.name)
    with pytest.raises(TypeError):
        registry.put_new({"object_id": 1})  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        registry.get("")
