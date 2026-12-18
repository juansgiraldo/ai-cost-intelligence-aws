"""The registration record, the single-item updates that change it, and conflict records.

A registration is one item per object version. Its attributes are strings, whole numbers,
booleans and maps of the same, which is all a registry item holds. A value that is unknown
or does not apply is left out, and a companion `<field>_reason` attribute names why; no
attribute is ever null or an empty string.

Every change after the registration write is an `Update`: the conditions it requires and the
changes it makes to one item, applied atomically or not at all. Describing them as data keeps
every condition in this package, where it is tested, and leaves a registry only to apply them.
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import TypeAlias

Attribute: TypeAlias = str | int | bool | dict[str, "Attribute"]
Item: TypeAlias = dict[str, Attribute]

SCHEMA = "raw-object-registration/v1"
MAX_CONFLICTS = 10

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
    """Refuse an item holding an empty string, or a value of a type an item cannot hold."""
    for name, value in item.items():
        _check_attribute(name, value)


def _check_attribute(name: str, value: object) -> None:
    if not name:
        raise ValueError("attribute names must not be empty")
    if isinstance(value, str):
        if not value:
            raise ValueError(f"attribute {name!r} is an empty string")
    elif isinstance(value, dict):
        for key, inner in value.items():
            if not isinstance(key, str):
                raise TypeError(f"map {name!r} has a key that is not a string")
            _check_attribute(f"{name}.{key}", inner)
    elif not isinstance(value, int):
        raise TypeError(f"attribute {name!r} has unsupported type {type(value).__name__}")


# Conditions an update requires. A registry evaluates them on the current item, all at once.


@dataclass(frozen=True)
class Equals:
    name: str
    value: Attribute


@dataclass(frozen=True)
class NotEquals:
    """The attribute exists and differs from `value`."""

    name: str
    value: Attribute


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
    `entries` sets an entry inside a map attribute, and `add` increments a number.
    """

    conditions: tuple[Condition, ...] = ()
    set: tuple[tuple[str, Attribute], ...] = ()
    entries: tuple[tuple[str, str, Attribute], ...] = ()
    remove: tuple[str, ...] = ()
    add: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        touched = [name for name, _ in self.set] + list(self.remove)
        touched += [name for name, _, _ in self.entries] + [name for name, _ in self.add]
        frozen = sorted(set(touched) & set(WRITE_ONCE_FIELDS))
        if frozen:
            raise ValueError(f"an update may not change {', '.join(frozen)}")
        if len(set(touched)) != len(touched):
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
    """How an update that carries a conflict must treat the conflict map it read."""

    conditions: tuple[Condition, ...]
    set: tuple[tuple[str, Attribute], ...]
    entries: tuple[tuple[str, str, Attribute], ...] = ()
    add: tuple[tuple[str, int], ...] = ()


def place_conflict(found: Conflict, current: Item) -> ConflictPlacement:
    """Record `found` in the map as `current` holds it: a new entry while there is room, the
    overflow flag when the map is full, and the hold alone when it is already recorded.

    The conditions require the map to be as it was read, so a concurrent change makes the
    update fail instead of exceeding the bound.
    """
    hold: tuple[tuple[str, Attribute], ...] = (("review_hold", True),)
    entries = mapping(current, "conflicts") or {}
    if found.fingerprint in entries:
        return ConflictPlacement((EntryPresent("conflicts", found.fingerprint),), hold)
    absent = EntryAbsent("conflicts", found.fingerprint)
    if len(entries) >= MAX_CONFLICTS:
        return ConflictPlacement(
            (absent, SizeAtLeast("conflicts", MAX_CONFLICTS)),
            (*hold, ("conflicts_overflow", True)),
        )
    return ConflictPlacement(
        (absent, SizeBelow("conflicts", MAX_CONFLICTS)),
        hold,
        entries=(("conflicts", found.fingerprint, found.record),),
        add=(("conflict_count", 1),),
    )
