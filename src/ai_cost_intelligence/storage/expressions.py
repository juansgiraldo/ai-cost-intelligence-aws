"""Conditional updates as DynamoDB expressions, with the in-memory registry's meaning.

An `Update` is applied by the in-memory registry when the item exists and meets every
condition. Here it becomes one `UpdateItem` whose condition expression is true exactly
when those conditions hold, and whose update expression makes exactly those changes, so
the same update means the same on both. Each condition is written so that its result
never depends on how DynamoDB compares values of different types, a missing attribute, or
the size of something that is not a map:

- `Equals(name, value)` requires the attribute to have the value's type before comparing
  it: `attribute_type(#a, :type) AND #a = :value`.
- `NotEquals(name, value)` holds when the attribute exists and differs in type or value:
  `attribute_exists(#a) AND (NOT attribute_type(#a, :type) OR #a <> :value)`.
- `Absent(name)` is `attribute_not_exists(#a)`.
- `EntryAbsent` and `EntryPresent` require the attribute to be a map, then test the entry:
  `attribute_type(#a, :M) AND attribute_not_exists(#a.#k)`, and the same with
  `attribute_exists`.
- `SizeBelow` and `SizeAtLeast` require a map, then count its entries:
  `attribute_type(#a, :M) AND size(#a) < :limit`, or `>=`.

Every condition expression starts with `attribute_exists(#object_id)`, because an
`UpdateItem` whose item is missing would otherwise create it, and the in-memory registry
never does. Every attribute name and map key goes through an expression attribute name,
so no reserved word or character in an operation id can change an expression's meaning.
The update expression sets attributes and map entries, removes attributes and adds to
numbers, as the in-memory registry does; a map entry is set only in a map that exists, and
a number is added only to a number or to nothing, which both registries refuse otherwise.
"""

from typing import Any

from ai_cost_intelligence.ingestion.records import (
    Absent,
    Attribute,
    Condition,
    EntryAbsent,
    EntryPresent,
    Equals,
    NotEquals,
    SizeAtLeast,
    SizeBelow,
    Update,
)
from ai_cost_intelligence.storage.attributes import Wire, to_wire

KEY = "object_id"


class _Placeholders:
    """Expression attribute names and values, numbered in the order they are first used."""

    def __init__(self) -> None:
        self.names: dict[str, str] = {}
        self.values: dict[str, Wire] = {}
        self._by_name: dict[str, str] = {}
        self._by_value: dict[str, str] = {}

    def name(self, name: str) -> str:
        if name not in self._by_name:
            placeholder = f"#n{len(self._by_name)}"
            self._by_name[name] = placeholder
            self.names[placeholder] = name
        return self._by_name[name]

    def path(self, name: str, key: str | None = None) -> str:
        top = self.name(name)
        return top if key is None else f"{top}.{self.name(key)}"

    def value(self, value: Attribute) -> str:
        wire = to_wire(value)
        identity = repr(sorted(wire.items()))
        if identity not in self._by_value:
            placeholder = f":v{len(self._by_value)}"
            self._by_value[identity] = placeholder
            self.values[placeholder] = wire
        return self._by_value[identity]

    def type_of(self, value: Attribute) -> str:
        kind = "BOOL" if isinstance(value, bool) else "N" if isinstance(value, int) else "S"
        return self.value(kind)

    def parameters(self) -> dict[str, Any]:
        found: dict[str, Any] = {"ExpressionAttributeNames": dict(self.names)}
        if self.values:
            found["ExpressionAttributeValues"] = dict(self.values)
        return found


def _condition(condition: Condition, p: _Placeholders) -> str:
    match condition:
        case Equals(name, value):
            path = p.path(name)
            return f"(attribute_type({path}, {p.type_of(value)}) AND {path} = {p.value(value)})"
        case NotEquals(name, value):
            path = p.path(name)
            return (
                f"(attribute_exists({path}) AND (NOT attribute_type({path}, {p.type_of(value)})"
                f" OR {path} <> {p.value(value)}))"
            )
        case Absent(name):
            return f"attribute_not_exists({p.path(name)})"
        case EntryAbsent(name, key):
            return (
                f"(attribute_type({p.path(name)}, {p.value('M')})"
                f" AND attribute_not_exists({p.path(name, key)}))"
            )
        case EntryPresent(name, key):
            return (
                f"(attribute_type({p.path(name)}, {p.value('M')})"
                f" AND attribute_exists({p.path(name, key)}))"
            )
        case SizeBelow(name, limit):
            path = p.path(name)
            return f"(attribute_type({path}, {p.value('M')}) AND size({path}) < {p.value(limit)})"
        case SizeAtLeast(name, limit):
            path = p.path(name)
            return f"(attribute_type({path}, {p.value('M')}) AND size({path}) >= {p.value(limit)})"


def put_new_parameters() -> dict[str, Any]:
    """The condition of the registration write: no item has this `object_id` yet."""
    p = _Placeholders()
    condition = f"attribute_not_exists({p.path(KEY)})"
    return {"ConditionExpression": condition, **p.parameters()}


def update_parameters(change: Update) -> dict[str, Any]:
    """The expressions of one `UpdateItem` that applies `change` as the in-memory registry
    does: on an existing item meeting every condition, all changes together."""
    p = _Placeholders()
    terms = [f"attribute_exists({p.path(KEY)})"]
    terms += [_condition(condition, p) for condition in change.conditions]
    assignments = [f"{p.path(name)} = {p.value(value)}" for name, value in change.set]
    assignments += [
        f"{p.path(name, key)} = {p.value(value)}" for name, key, value in change.entries
    ]
    clauses = []
    if assignments:
        clauses.append("SET " + ", ".join(assignments))
    if change.remove:
        clauses.append("REMOVE " + ", ".join(p.path(name) for name in change.remove))
    if change.add:
        additions = [f"{p.path(name)} {p.value(amount)}" for name, amount in change.add]
        clauses.append("ADD " + ", ".join(additions))
    return {
        "UpdateExpression": " ".join(clauses),
        "ConditionExpression": " AND ".join(terms),
        **p.parameters(),
    }
