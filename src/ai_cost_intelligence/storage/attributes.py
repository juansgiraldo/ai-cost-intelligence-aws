"""Registry items in DynamoDB's typed attribute format, and back.

An item holds strings, whole numbers, booleans and maps of them, and nothing else, so only
four of DynamoDB's types are used: `S`, `N`, `BOOL` and `M`. A boolean is always written as
`BOOL`, never as a number, so the two stay apart as they do in memory. A number is sent as
its decimal digits; one read back must be whole. An attribute of any other type, which no
registration ever writes, is refused rather than guessed at.
"""

from decimal import Decimal, InvalidOperation
from typing import Any, TypeAlias

from ai_cost_intelligence.ingestion.records import Attribute, Item, check_attribute

Wire: TypeAlias = dict[str, Any]
"""One attribute value as DynamoDB's low-level API sends and returns it."""


def to_wire(value: Attribute) -> Wire:
    """One value in DynamoDB's format. The value must be one an item can hold."""
    check_attribute("value", value)
    return _to_wire(value)


def _to_wire(value: Attribute) -> Wire:
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    return {"M": {key: _to_wire(inner) for key, inner in value.items()}}


def item_to_wire(item: Item) -> dict[str, Wire]:
    for name, value in item.items():
        check_attribute(name, value)
    return {name: _to_wire(value) for name, value in item.items()}


def from_wire(value: Wire) -> Attribute:
    """One value read from DynamoDB, which must be of a type an item holds."""
    if not isinstance(value, dict) or len(value) != 1:
        raise TypeError("an attribute value names exactly one type")
    ((kind, content),) = value.items()
    if kind == "S" and isinstance(content, str):
        return content
    if kind == "BOOL" and isinstance(content, bool):
        return content
    if kind == "N" and isinstance(content, str):
        return _whole(content)
    if kind == "M" and isinstance(content, dict):
        return {str(key): from_wire(inner) for key, inner in content.items()}
    raise TypeError(f"a registry item never holds an attribute of type {kind!r}")


def item_from_wire(item: dict[str, Wire]) -> Item:
    return {name: from_wire(value) for name, value in item.items()}


def _whole(digits: str) -> int:
    try:
        number = Decimal(digits)
    except InvalidOperation:
        raise TypeError(f"{digits!r} is not a number") from None
    if not number.is_finite() or number != number.to_integral_value():
        raise TypeError(f"{digits!r} is not a whole number")
    return int(number)
