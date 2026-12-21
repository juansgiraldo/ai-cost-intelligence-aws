"""A reference DynamoDB table for testing the registry's requests, offline.

It accepts the low-level `PutItem`, `GetItem` and `UpdateItem` requests a boto3 client
sends, stores items in DynamoDB's typed format, and evaluates condition and update
expressions as the DynamoDB Developer Guide and API Reference document them (read on
20 December 2026):

- `attribute_exists`, `attribute_not_exists` and `attribute_type` on a path, `size` of a
  map ("the number of child elements"), the comparisons `=`, `<>`, `<` and `>=`, and
  `NOT`, `AND` and `OR`, evaluated in that order of precedence after comparisons and
  functions;
- `SET` of an attribute, or of an entry in a map that exists ("You cannot update nested
  map attributes if the parent map does not exist", a `ValidationException`), `REMOVE`,
  which does nothing to an absent attribute, and `ADD` of a number, which "uses 0 as the
  initial value";
- an `UpdateItem` without a condition creates a missing item, as DynamoDB's does;
- a failed condition raises `ConditionalCheckFailedException`, carrying the item as it was
  when `ReturnValuesOnConditionCheckFailure` is `ALL_OLD`.

The reference is stricter than the documentation where that cannot hide a fault: it
refuses expression names or values that are undefined or unused, overlapping update paths,
a changed key and a number beyond 38 digits, each with `ValidationException`. Where the
documentation leaves a result open, it refuses to choose one: a comparison of values of
different types, or with a missing attribute, the size of anything but a map, and a path
through something that is not a map are *undefined*. They combine as unknown values do
(`false AND undefined` is false, `true OR undefined` is true), and a condition whose result
is undefined fails the test, as does a failed condition on an update that would also be
refused, since which error DynamoDB reports then is not documented. A translation that
passes here therefore depends only on documented behaviour.
"""

import copy
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ai_cost_intelligence.ingestion.records import Item
from ai_cost_intelligence.storage.attributes import item_from_wire
from ai_cost_intelligence.storage.dynamodb import DynamoRegistry

KEY = "object_id"
TYPES = frozenset(["S", "N", "BOOL", "M"])
UNDEFINED = object()
"""A result the documentation does not fix."""


class ClientError(Exception):
    """Shaped like botocore's: the parsed error response is in `response`."""

    def __init__(self, code: str, message: str = "", item: dict | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.response: dict[str, Any] = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": 400},
        }
        if item is not None:
            self.response["Item"] = item


class Undefined(AssertionError):
    """A condition's result depends on behaviour DynamoDB does not document."""


class _Exceptions:
    ClientError = ClientError


def _invalid(message: str) -> ClientError:
    return ClientError("ValidationException", message)


# Tokens and paths.

_TOKEN = re.compile(r"\s*(<>|>=|<=|[=<>(),.]|#[A-Za-z0-9_]+|:[A-Za-z0-9_]+|[A-Za-z_]+)")


def _tokens(expression: str) -> list[str]:
    found, position = [], 0
    expression = expression.strip()
    while position < len(expression):
        match = _TOKEN.match(expression, position)
        if match is None:
            raise _invalid(f"cannot read the expression at {expression[position:]!r}")
        found.append(match.group(1))
        position = match.end()
    return found


class _Reader:
    def __init__(self, expression: str, names: dict[str, str], values: dict[str, Any]):
        self.tokens = _tokens(expression)
        self.position = 0
        self.names = names
        self.values = values
        self.used_names: set[str] = set()
        self.used_values: set[str] = set()

    def peek(self) -> str | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self, expected: str | None = None) -> str:
        token = self.peek()
        if token is None or (expected is not None and token.upper() != expected.upper()):
            raise _invalid(f"expected {expected or 'more'} but found {token!r}")
        self.position += 1
        return token

    def done(self) -> bool:
        return self.position == len(self.tokens)

    def path(self) -> tuple[str, ...]:
        parts = [self._name()]
        while self.peek() == ".":
            self.take(".")
            parts.append(self._name())
        return tuple(parts)

    def _name(self) -> str:
        token = self.take()
        if not token.startswith("#"):
            raise _invalid(f"this reference requires names as placeholders, found {token!r}")
        if token not in self.names:
            raise _invalid(f"undefined expression attribute name {token}")
        self.used_names.add(token)
        return self.names[token]

    def value(self) -> dict:
        token = self.take()
        if not token.startswith(":"):
            raise _invalid(f"expected a value placeholder, found {token!r}")
        if token not in self.values:
            raise _invalid(f"undefined expression attribute value {token}")
        self.used_values.add(token)
        return self.values[token]


# Evaluating paths and conditions on an item in DynamoDB's typed format.


def _resolve(item: dict, path: tuple[str, ...]) -> Any:
    """The value at `path`, None when it does not exist, UNDEFINED through a non-map."""
    current: Any = {"M": item}
    for part in path:
        if "M" not in current:
            return UNDEFINED
        if part not in current["M"]:
            return None
        current = current["M"][part]
    return current


def _kind(value: dict) -> str:
    (kind,) = value.keys()
    return kind


def _same(first: dict, second: dict) -> bool:
    kind = _kind(first)
    if kind == "N":
        return Decimal(first["N"]) == Decimal(second["N"])
    if kind == "M":
        a, b = first["M"], second["M"]
        return a.keys() == b.keys() and all(
            _kind(a[key]) == _kind(b[key]) and _same(a[key], b[key]) for key in a
        )
    return first == second


def _and(results: list[Any]) -> Any:
    if any(result is False for result in results):
        return False
    return True if all(result is True for result in results) else UNDEFINED


def _or(results: list[Any]) -> Any:
    if any(result is True for result in results):
        return True
    return False if all(result is False for result in results) else UNDEFINED


class _Condition:
    def __init__(self, reader: _Reader, item: dict) -> None:
        self.r = reader
        self.item = item

    def evaluate(self) -> Any:
        result = self._or()
        if not self.r.done():
            raise _invalid(f"unexpected {self.r.peek()!r}")
        return result

    def _or(self) -> Any:
        results = [self._and()]
        while (self.r.peek() or "").upper() == "OR":
            self.r.take("OR")
            results.append(self._and())
        return _or(results) if len(results) > 1 else results[0]

    def _and(self) -> Any:
        results = [self._not()]
        while (self.r.peek() or "").upper() == "AND":
            self.r.take("AND")
            results.append(self._not())
        return _and(results) if len(results) > 1 else results[0]

    def _not(self) -> Any:
        if (self.r.peek() or "").upper() == "NOT":
            self.r.take("NOT")
            result = self._not()
            return UNDEFINED if result is UNDEFINED else not result
        return self._primary()

    def _primary(self) -> Any:
        token = self.r.peek()
        if token == "(":
            self.r.take("(")
            result = self._or()
            self.r.take(")")
            return result
        if token in ("attribute_exists", "attribute_not_exists", "attribute_type"):
            return self._function(self.r.take())
        first = self._operand()
        comparator = self.r.take()
        if comparator not in ("=", "<>", "<", "<=", ">", ">="):
            raise _invalid(f"expected a comparator, found {comparator!r}")
        return _compare(first, comparator, self._operand())

    def _function(self, name: str) -> Any:
        self.r.take("(")
        found = _resolve(self.item, self.r.path())
        if name == "attribute_type":
            self.r.take(",")
            wanted = self.r.value()
            if _kind(wanted) != "S" or wanted["S"] not in TYPES | {
                "SS",
                "NS",
                "BS",
                "L",
                "B",
                "NULL",
            }:
                raise _invalid(f"attribute_type needs a type name, got {wanted}")
            self.r.take(")")
            if found is UNDEFINED:
                return UNDEFINED
            return found is not None and _kind(found) == wanted["S"]
        self.r.take(")")
        if found is UNDEFINED:
            return UNDEFINED
        exists = found is not None
        return exists if name == "attribute_exists" else not exists

    def _operand(self) -> Any:
        token = self.r.peek()
        if token == "size":
            self.r.take("size")
            self.r.take("(")
            found = _resolve(self.item, self.r.path())
            self.r.take(")")
            if found is None or found is UNDEFINED or _kind(found) != "M":
                return UNDEFINED
            return {"N": str(len(found["M"]))}
        if token is not None and token.startswith(":"):
            return self.r.value()
        found = _resolve(self.item, self.r.path())
        return UNDEFINED if found is None else found


def _compare(first: Any, comparator: str, second: Any) -> Any:
    if first is UNDEFINED or second is UNDEFINED or _kind(first) != _kind(second):
        return UNDEFINED
    if comparator in ("=", "<>"):
        equal = _same(first, second)
        return equal if comparator == "=" else not equal
    if _kind(first) != "N":
        return UNDEFINED
    a, b = Decimal(first["N"]), Decimal(second["N"])
    return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[comparator]


# Applying update expressions.


@dataclass
class _Action:
    clause: str
    path: tuple[str, ...]
    value: dict | None


def _actions(reader: _Reader) -> list[_Action]:
    actions: list[_Action] = []
    seen: set[str] = set()
    while not reader.done():
        clause = reader.take().upper()
        if clause not in ("SET", "REMOVE", "ADD") or clause in seen:
            raise _invalid(f"unexpected or repeated clause {clause!r}")
        seen.add(clause)
        while True:
            path = reader.path()
            if clause == "SET":
                reader.take("=")
                actions.append(_Action(clause, path, reader.value()))
            elif clause == "ADD":
                actions.append(_Action(clause, path, reader.value()))
            else:
                actions.append(_Action(clause, path, None))
            if reader.peek() != ",":
                break
            reader.take(",")
    return actions


def _overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    shorter = min(len(first), len(second))
    return first[:shorter] == second[:shorter]


def _apply(item: dict, actions: list[_Action]) -> dict:
    for index, action in enumerate(actions):
        if action.path[0] == KEY:
            raise _invalid("cannot update a key attribute")
        if any(_overlap(action.path, other.path) for other in actions[index + 1 :]):
            raise _invalid("two document paths overlap")
    updated = copy.deepcopy(item)
    for action in actions:
        *parents, last = action.path
        container: Any = {"M": updated}
        for part in parents:
            container = container["M"].get(part) if "M" in container else None
            if container is None or "M" not in container:
                raise _invalid("the document path provided in the update expression is invalid")
        target = container["M"]
        if action.clause == "SET":
            target[last] = copy.deepcopy(action.value)
        elif action.clause == "REMOVE":
            target.pop(last, None)
        else:
            assert action.value is not None
            if _kind(action.value) != "N":
                raise _invalid("this reference adds numbers only")
            current = target.get(last, {"N": "0"})
            if _kind(current) != "N":
                raise _invalid("an operand in the update expression has an incorrect data type")
            total = Decimal(current["N"]) + Decimal(action.value["N"])
            if len(total.as_tuple().digits) > 38:
                raise _invalid("number overflow")
            target[last] = {"N": str(total)}
    return updated


# The table.


class ReferenceTable:
    """One table keyed by `object_id`, answering a boto3 DynamoDB client's calls."""

    exceptions = _Exceptions

    def __init__(self, name: str = "registrations") -> None:
        self.name = name
        self.items: dict[str, dict] = {}
        self.writes = 0
        self.requests: list[tuple[str, dict]] = []

    def _check(self, request: dict) -> tuple[dict, dict]:
        if request.get("TableName") != self.name:
            raise ClientError("ResourceNotFoundException", "no such table")
        names = request.get("ExpressionAttributeNames")
        values = request.get("ExpressionAttributeValues")
        for supplied in (names, values):
            if supplied is not None and not supplied:
                raise _invalid("expression attribute names and values must not be empty")
        names, values = names or {}, values or {}
        if any(not name for name in names.values()):
            raise _invalid("empty attribute name")
        return names, values

    def _used(self, readers: list[_Reader], names: dict, values: dict) -> None:
        used_names = set().union(*(r.used_names for r in readers))
        used_values = set().union(*(r.used_values for r in readers))
        if set(names) - used_names:
            raise _invalid(f"unused expression attribute names {sorted(set(names) - used_names)}")
        if set(values) - used_values:
            raise _invalid(
                f"unused expression attribute values {sorted(set(values) - used_values)}"
            )

    def _key(self, key: Any) -> str:
        if not isinstance(key, dict) or set(key) != {KEY} or set(key[KEY]) != {"S"}:
            raise _invalid("the key is object_id, a string")
        return key[KEY]["S"]

    def _condition(
        self, request: dict, item: dict | None, names: dict, values: dict
    ) -> tuple[bool, list[_Reader]]:
        expression = request.get("ConditionExpression")
        if expression is None:
            return True, []
        reader = _Reader(expression, names, values)
        result = _Condition(reader, item or {}).evaluate()
        if result is UNDEFINED:
            raise Undefined(f"the condition {expression!r} is undefined on {item}")
        return result, [reader]

    def _failed(self, request: dict, item: dict | None) -> ClientError:
        returned = item if request.get("ReturnValuesOnConditionCheckFailure") == "ALL_OLD" else None
        return ClientError(
            "ConditionalCheckFailedException",
            "The conditional request failed",
            copy.deepcopy(returned) if returned is not None else None,
        )

    def put_item(self, **request: Any) -> dict:
        self.requests.append(("put_item", copy.deepcopy(request)))
        names, values = self._check(request)
        item = request.get("Item")
        if not isinstance(item, dict) or KEY not in item:
            raise _invalid("the item needs its key")
        object_id = self._key({KEY: item[KEY]})
        current = self.items.get(object_id)
        passed, readers = self._condition(request, current, names, values)
        self._used(readers, names, values)
        if not passed:
            raise self._failed(request, current)
        self.items[object_id] = copy.deepcopy(item)
        self.writes += 1
        return {}

    def get_item(self, **request: Any) -> dict:
        self.requests.append(("get_item", copy.deepcopy(request)))
        self._check(request)
        object_id = self._key(request.get("Key"))
        found = self.items.get(object_id)
        return {} if found is None else {"Item": copy.deepcopy(found)}

    def update_item(self, **request: Any) -> dict:
        self.requests.append(("update_item", copy.deepcopy(request)))
        names, values = self._check(request)
        object_id = self._key(request.get("Key"))
        current = self.items.get(object_id)
        passed, readers = self._condition(request, current, names, values)
        update = _Reader(request.get("UpdateExpression") or "", names, values)
        actions = _actions(update)
        self._used([*readers, update], names, values)
        base = current if current is not None else {KEY: {"S": object_id}}
        if not passed:
            try:
                _apply(base, actions)
            except ClientError as invalid:
                raise Undefined(
                    "a failed condition on an invalid update: which error DynamoDB reports "
                    f"is not documented ({invalid})"
                ) from None
            raise self._failed(request, current)
        self.items[object_id] = _apply(base, actions)
        self.writes += 1
        return {}

    def plain(self) -> dict[str, Item]:
        return {object_id: item_from_wire(item) for object_id, item in self.items.items()}


class ReferenceRegistry(DynamoRegistry):
    """The DynamoDB registry on a reference table, with the in-memory registry's test
    helpers, so the registration tests can run against it unchanged."""

    def __init__(self) -> None:
        self.table = ReferenceTable()
        super().__init__(self.table, self.table.name)

    @property
    def writes(self) -> int:
        return self.table.writes

    def items(self) -> dict[str, Item]:
        return self.table.plain()
