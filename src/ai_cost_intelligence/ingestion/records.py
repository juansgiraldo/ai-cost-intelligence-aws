"""The registration record, the single-item updates that change it, and conflict records.

A registration is one item per object version. Its attributes are strings, whole numbers,
booleans and maps of the same, which is all a registry item holds. A value that is unknown
or does not apply is left out, and a companion `<field>_reason` attribute names why; no
attribute is ever null or an empty string. Refusing empty strings is this package's own
rule, stricter than DynamoDB, which accepts one in any attribute but a key. Names and map
keys are never empty, strings are valid Unicode, and whole numbers have at most 38 digits,
as DynamoDB requires, so an item or update the in-memory registry accepts is one DynamoDB
accepts too.

Every change after the registration write is an `Update`: the conditions it requires and the
changes it makes to one item, applied atomically or not at all. Describing them as data keeps
every condition in this package, where it is tested, and leaves a registry only to apply them.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import TypeAlias

Attribute: TypeAlias = str | int | bool | dict[str, "Attribute"]
Item: TypeAlias = dict[str, Attribute]

SCHEMA = "raw-object-registration/v1"
MAX_CONFLICTS = 10
MAX_NUMBER = 10**38 - 1
"""The largest whole number an attribute may hold: DynamoDB keeps 38 significant digits."""

IDENTITY_FIELDS = ("object_id", "bucket", "key", "version_id")
"""Written once, by the registration write, and never changed."""

WRITE_ONCE_FIELDS = (*IDENTITY_FIELDS, "discovered_at")
"""Fields no update may set or remove."""


class State(StrEnum):
    """The processing states registration sets."""

    REGISTERED = "registered"
    UNROUTED = "unrouted"
    UNREADABLE = "unreadable"


class DigestState(StrEnum):
    VERIFIED = "verified"
    DEFERRED = "deferred"


class Agreement(StrEnum):
    """How the computed digest compares with the checksum S3 reports."""

    MATCH = "match"
    MISMATCH = "mismatch"
    NOT_COMPARABLE = "not_comparable"


class FactsSource(StrEnum):
    HEAD = "head"
    EVENT = "event"


def reason_field(name: str) -> str:
    """The companion attribute that says why `name` is absent."""
    return f"{name}_reason"


def put(item: Item, name: str, value: Attribute | None, reason: str) -> None:
    """Set `name`, or record why it is absent."""
    if value is None:
        item[reason_field(name)] = reason
    else:
        item[name] = value


def text(item: Item, name: str) -> str | None:
    value = item.get(name)
    return value if isinstance(value, str) else None


def number(item: Item, name: str) -> int | None:
    value = item.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def flag(item: Item, name: str) -> bool:
    return item.get(name) is True


def mapping(item: Item, name: str) -> dict[str, Attribute] | None:
    value = item.get(name)
    return value if isinstance(value, dict) else None


def check_attributes(item: Item) -> None:
    """Refuse an item holding a value a registry item cannot hold: an empty name or map key,
    a string that is not valid Unicode, a number beyond 38 digits, or another type, as
    DynamoDB refuses them, and an empty string, by this package's own stricter rule."""
    for name, value in item.items():
        check_attribute(name, value)


def check_attribute(name: str, value: object) -> None:
    """Refuse one named value that a registry item cannot hold."""
    if not isinstance(name, str) or not name:
        raise ValueError("attribute names and map keys must be non-empty strings")
    _check_text(name, "name")
    if isinstance(value, str):
        if not value:
            raise ValueError(f"attribute {name!r} is an empty string")
        _check_text(value, f"attribute {name!r}")
    elif isinstance(value, bool):
        pass
    elif isinstance(value, int):
        if abs(value) > MAX_NUMBER:
            raise ValueError(f"attribute {name!r} has more than 38 digits")
    elif isinstance(value, dict):
        for key, inner in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"map {name!r} has a key that is not a non-empty string")
            check_attribute(f"{name}.{key}", inner)
    else:
        raise TypeError(f"attribute {name!r} has unsupported type {type(value).__name__}")


def _check_text(value: str, what: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{what} is not valid Unicode text") from None


# Conditions an update requires. A registry evaluates them on the current item, all at once.


def _check_compared(value: Attribute) -> None:
    if isinstance(value, dict):
        raise TypeError("conditions compare strings, numbers and booleans, never maps")
    check_attribute("value", value)


@dataclass(frozen=True)
class Equals:
    """The attribute exists, has the type of `value` and equals it."""

    name: str
    value: Attribute

    def __post_init__(self) -> None:
        _check_compared(self.value)


@dataclass(frozen=True)
class NotEquals:
    """The attribute exists and differs from `value`, in type or in value."""

    name: str
    value: Attribute

    def __post_init__(self) -> None:
        _check_compared(self.value)


@dataclass(frozen=True)
class Absent:
    name: str


@dataclass(frozen=True)
class EntryAbsent:
    """The map `name` has no entry `key`."""

    name: str
    key: str


@dataclass(frozen=True)
class EntryPresent:
    name: str
    key: str


@dataclass(frozen=True)
class SizeBelow:
    """The map `name` holds fewer than `limit` entries."""

    name: str
    limit: int


@dataclass(frozen=True)
class SizeAtLeast:
    name: str
    limit: int


Condition: TypeAlias = (
    Equals | NotEquals | Absent | EntryAbsent | EntryPresent | SizeBelow | SizeAtLeast
)


@dataclass(frozen=True)
class Update:
    """A conditional change to one existing item.

    The item must exist and meet every condition; then every change is applied together.
    `entries` sets entries inside map attributes, which must already exist, and `add`
    increments a number, counting from zero when the attribute is absent. Each attribute,
    and each entry of a map, is changed at most once, and an update changes something.
    Every name, key and value must be one an item can hold.
    """

    conditions: tuple[Condition, ...] = ()
    set: tuple[tuple[str, Attribute], ...] = ()
    entries: tuple[tuple[str, str, Attribute], ...] = ()
    remove: tuple[str, ...] = ()
    add: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        if not (self.set or self.entries or self.remove or self.add):
            raise ValueError("an update must change something")
        for name, value in self.set:
            check_attribute(name, value)
        for name, key, value in self.entries:
            check_attribute(name, {key: value})
        for name in self.remove:
            check_attribute(name, True)
        for name, amount in self.add:
            check_attribute(name, amount)
            if isinstance(amount, bool):
                raise TypeError("an update adds whole numbers, not booleans")
        for condition in self.conditions:
            check_attribute(condition.name, True)
            if isinstance(condition, EntryAbsent | EntryPresent):
                check_attribute(condition.name, {condition.key: True})
        touched = [name for name, _ in self.set] + list(self.remove)
        touched += [name for name, _ in self.add]
        maps = {name for name, _, _ in self.entries}
        frozen = sorted((set(touched) | maps) & set(WRITE_ONCE_FIELDS))
        if frozen:
            raise ValueError(f"an update may not change {', '.join(frozen)}")
        paths = [(name, key) for name, key, _ in self.entries]
        if (
            len(set(touched)) != len(touched)
            or len(set(paths)) != len(paths)
            or maps & set(touched)
        ):
            raise ValueError("an update changes each attribute at most once")


def satisfied(item: Item, condition: Condition) -> bool:
    """Whether `item` meets `condition`."""
    match condition:
        case Equals(name, value):
            return name in item and _same(item[name], value)
        case NotEquals(name, value):
            return name in item and not _same(item[name], value)
        case Absent(name):
            return name not in item
        case EntryAbsent(name, key):
            entries = mapping(item, name)
            return entries is not None and key not in entries
        case EntryPresent(name, key):
            entries = mapping(item, name)
            return entries is not None and key in entries
        case SizeBelow(name, limit):
            entries = mapping(item, name)
            return entries is not None and len(entries) < limit
        case SizeAtLeast(name, limit):
            entries = mapping(item, name)
            return entries is not None and len(entries) >= limit


def _same(first: Attribute, second: Attribute) -> bool:
    """Equality that keeps booleans apart from numbers, as a registry does."""
    return type(first) is type(second) and first == second


# Conflicts.


@dataclass(frozen=True)
class Conflict:
    """A contradiction or checksum mismatch, keyed by a fingerprint of what disagreed.

    The fingerprint covers the field names and both values only, never when or by which
    operation the disagreement was found, so every operation that finds the same one
    records it once.
    """

    fingerprint: str
    record: dict[str, Attribute]


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def conflict(
    *, source: str, fields: tuple[str, ...], stored: object, observed: object, at: str
) -> Conflict:
    """A conflict between what is recorded (`stored`) and what was found (`observed`)."""
    fingerprint = sha256(
        canonical({"fields": list(fields), "stored": stored, "observed": observed}).encode()
    ).hexdigest()
    record: dict[str, Attribute] = {
        "fields": ",".join(fields),
        "stored": canonical(stored),
        "observed": canonical(observed),
        "source": source,
        "recorded_at": at,
    }
    return Conflict(fingerprint=fingerprint, record=record)


@dataclass(frozen=True)
class ConflictPlacement:
    """How an update that carries conflicts must treat the conflict map it read, and where
    each conflict ends up: added to the map, flagged by overflow, or already recorded."""

    conditions: tuple[Condition, ...]
    set: tuple[tuple[str, Attribute], ...]
    entries: tuple[tuple[str, str, Attribute], ...] = ()
    add: tuple[tuple[str, int], ...] = ()
    recorded: tuple[str, ...] = ()
    overflowed: tuple[str, ...] = ()


def place_conflict(found: Conflict, current: Item) -> ConflictPlacement:
    """Record `found` in the map as `current` holds it: a new entry while there is room, the
    overflow flag when the map is full, and the hold alone when it is already recorded."""
    return place_conflicts((found,), current)


def place_conflicts(found: Sequence[Conflict], current: Item) -> ConflictPlacement:
    """Record every conflict in `found` in one update, against the map as `current` holds it.

    New fingerprints become entries while the map has room, and those that do not fit set the
    overflow flag; fingerprints already in the map are left as they are. Any conflict sets the
    hold. The conditions require the map to be as it was read, as far as the placement depends
    on it, so a concurrent change makes the update fail instead of exceeding the bound or
    recording a fingerprint twice.
    """
    entries = mapping(current, "conflicts") or {}
    ordered: list[Conflict] = []
    for conflict in found:
        if all(conflict.fingerprint != kept.fingerprint for kept in ordered):
            ordered.append(conflict)
    new = [conflict for conflict in ordered if conflict.fingerprint not in entries]
    room = max(MAX_CONFLICTS - len(entries), 0)
    added, overflowed = new[:room], new[room:]
    conditions: list[Condition] = [
        EntryPresent("conflicts", c.fingerprint) for c in ordered if c.fingerprint in entries
    ]
    conditions += [EntryAbsent("conflicts", conflict.fingerprint) for conflict in new]
    if added and overflowed:
        conditions += [
            SizeAtLeast("conflicts", len(entries)),
            SizeBelow("conflicts", len(entries) + 1),
        ]
    elif overflowed:
        conditions.append(SizeAtLeast("conflicts", MAX_CONFLICTS))
    elif added:
        conditions.append(SizeBelow("conflicts", MAX_CONFLICTS - len(added) + 1))
    changes: list[tuple[str, Attribute]] = [("review_hold", True)]
    if overflowed:
        changes.append(("conflicts_overflow", True))
    return ConflictPlacement(
        tuple(conditions),
        tuple(changes),
        entries=tuple(("conflicts", c.fingerprint, c.record) for c in added),
        add=(("conflict_count", len(added)),) if added else (),
        recorded=tuple(c.fingerprint for c in added),
        overflowed=tuple(c.fingerprint for c in overflowed),
    )
