"""The registry on DynamoDB: one item per object version, keyed by `object_id`.

Each operation is one single-item request, so it is atomic as the in-memory registry's are:

- `put_new` is a `PutItem` conditional on `attribute_not_exists(object_id)`. When the
  condition fails, `ReturnValuesOnConditionCheckFailure: ALL_OLD` returns the existing item
  in the same call. That item is the only one that shows what the put failed against: a
  separate read could return a later write, so a failure without it raises
  `RegistryUnavailable` and the notification is retried, and nothing else is read.
- `get` is a strongly consistent `GetItem`.
- `update` is one `UpdateItem` with the expressions `expressions.update_parameters` builds,
  and `ALL_OLD` on a failed condition, so the item is returned as it stood when the
  conditions failed, without a second read. A failure that returns no item means the item
  does not exist, because every condition starts by requiring it.

Throttling, server errors and failed connections raise `RegistryUnavailable`, so the
operation is retried. A request DynamoDB refuses as invalid raises `ValueError`, as the
in-memory registry does for the same update. Any other error, such as access denied or a
missing table, is a configuration fault and is raised as it is.
"""

from typing import Any, Protocol

from ai_cost_intelligence.ingestion.protocols import RegistrationMissing, RegistryUnavailable
from ai_cost_intelligence.ingestion.records import Item, Update
from ai_cost_intelligence.storage.attributes import item_from_wire, item_to_wire
from ai_cost_intelligence.storage.errors import error_code
from ai_cost_intelligence.storage.expressions import (
    KEY,
    put_new_parameters,
    update_parameters,
)

CONDITION_FAILED = "ConditionalCheckFailedException"
TRANSIENT_CODES = frozenset(
    [
        "InternalServerError",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "ThrottlingException",
        "TransactionConflictException",
    ]
)
INVALID_CODES = frozenset(["ValidationException"])


class DynamoClient(Protocol):
    """The part of a boto3 DynamoDB client the registry uses."""

    @property
    def exceptions(self) -> Any: ...

    def put_item(self, **parameters: Any) -> dict[str, Any]: ...

    def get_item(self, **parameters: Any) -> dict[str, Any]: ...

    def update_item(self, **parameters: Any) -> dict[str, Any]: ...


class _ConditionFailed(Exception):
    def __init__(self, item: Item | None) -> None:
        super().__init__("the condition failed")
        self.item = item


class DynamoRegistry:
    """The `Registry` protocol on one DynamoDB table.

    `transient` lists the client library's errors for a failed or interrupted connection,
    which are retried like throttling.
    """

    def __init__(
        self,
        client: DynamoClient,
        table: str,
        *,
        transient: tuple[type[BaseException], ...] = (),
    ) -> None:
        if not table:
            raise ValueError("a table name is required")
        self._client = client
        self._table = table
        self._transient = transient

    def _key(self, object_id: str) -> dict[str, Any]:
        if not isinstance(object_id, str) or not object_id:
            raise TypeError("an object_id is a non-empty string")
        return {KEY: {"S": object_id}}

    def _call(self, operation: str, **parameters: Any) -> dict[str, Any]:
        method = getattr(self._client, operation)
        try:
            response: dict[str, Any] = method(TableName=self._table, **parameters)
        except self._client.exceptions.ClientError as error:
            code, status = error_code(error)
            if code == CONDITION_FAILED:
                old = error.response.get("Item")
                raise _ConditionFailed(item_from_wire(old) if old else None) from None
            if code in TRANSIENT_CODES or status >= 500:
                raise RegistryUnavailable(f"{operation}: {code or status}") from error
            if code in INVALID_CODES:
                raise ValueError(f"DynamoDB refused the {operation} request: {code}") from error
            raise
        except self._transient as error:
            raise RegistryUnavailable(f"{operation}: {type(error).__name__}") from error
        return response

    def put_new(self, item: Item) -> Item | None:
        object_id = item.get(KEY)
        if not isinstance(object_id, str):
            raise TypeError("an item needs a string object_id")
        try:
            self._call(
                "put_item",
                Item=item_to_wire(item),
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
                **put_new_parameters(),
            )
        except _ConditionFailed as failed:
            if failed.item is None:
                raise RegistryUnavailable(
                    "PutItem failed its condition without returning the existing item"
                ) from None
            return failed.item
        return None

    def get(self, object_id: str) -> Item | None:
        response = self._call("get_item", Key=self._key(object_id), ConsistentRead=True)
        found = response.get("Item")
        return item_from_wire(found) if found else None

    def update(self, object_id: str, change: Update) -> Item | None:
        try:
            self._call(
                "update_item",
                Key=self._key(object_id),
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
                **update_parameters(change),
            )
        except _ConditionFailed as failed:
            if failed.item is None:
                raise RegistrationMissing(object_id) from None
            return failed.item
        return None
