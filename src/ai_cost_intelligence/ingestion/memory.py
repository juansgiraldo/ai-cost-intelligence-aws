"""In-memory stand-ins for the object store, the registry, the clock and the time budget.

They implement the protocols in `ingestion.protocols` with the same semantics registration
relies on: a conditional put that returns the existing item, and single-item updates applied
atomically, all conditions together, or not at all. The registry refuses any attribute that
is an empty string or of a type an item cannot hold, and any update that touches an identity
field or `discovered_at`, so tests catch a registration that would break either rule. The
empty-string rule is registration's own: DynamoDB accepts an empty string outside a key,
but registration always omits an absent value and gives its reason. It
refuses what DynamoDB refuses too: an entry set in an attribute that is not a map, and a
number added to an attribute that is not a number. Items are copied map by map on the way
in and out, so no two attributes ever share a map, as in a store that serializes them.
"""

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ai_cost_intelligence.ingestion.checksums import S3Checksum, UnrecordedChecksum
from ai_cost_intelligence.ingestion.protocols import (
    HeadFacts,
    KeyNotFound,
    ObjectLocation,
    ReadDenied,
    ReadUnavailable,
    RegistrationMissing,
    VersionNotFound,
)
from ai_cost_intelligence.ingestion.records import (
    Attribute,
    Item,
    Update,
    check_attributes,
    mapping,
    number,
    satisfied,
)


@dataclass
class StoredObject:
    """One version's bytes and what S3 would report about it.

    `served` replaces the bytes a read returns, to imitate a read that ends early or runs
    past the reported length.
    """

    data: bytes
    etag: str = "d41d8cd98f00b204e9800998ecf8427e"
    last_modified: str = "2026-11-03T10:15:00Z"
    checksum: S3Checksum | None = None
    unrecorded: UnrecordedChecksum | None = None
    served: bytes | None = None


@dataclass
class MemoryReader:
    """Versions by location. A location that is absent reports its version missing, or its
    key missing when listed in `missing_keys`; `denied` and `unavailable` raise those errors."""

    objects: dict[ObjectLocation, StoredObject] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    missing_keys: set[ObjectLocation] = field(default_factory=set)
    denied: set[ObjectLocation] = field(default_factory=set)
    unavailable: set[ObjectLocation] = field(default_factory=set)
    heads: int = 0
    streams: int = 0
    chunks_read: int = 0

    def add(self, location: ObjectLocation, stored: StoredObject, owner: str) -> None:
        self.objects[location] = stored
        self.owners[location.bucket] = owner

    def _find(self, location: ObjectLocation, expected_owner: str) -> StoredObject:
        if (
            location in self.denied
            or self.owners.get(location.bucket, expected_owner) != expected_owner
        ):
            raise ReadDenied(location.key)
        if location in self.unavailable:
            raise ReadUnavailable(location.key)
        if location in self.missing_keys:
            raise KeyNotFound(location.key)
        stored = self.objects.get(location)
        if stored is None:
            raise VersionNotFound(location.version_id)
        return stored

    def head(self, location: ObjectLocation, expected_owner: str) -> HeadFacts:
        self.heads += 1
        stored = self._find(location, expected_owner)
        return HeadFacts(
            size=len(stored.data),
            etag=stored.etag,
            last_modified=stored.last_modified,
            checksum=stored.checksum,
            unrecorded=stored.unrecorded,
        )

    def stream(
        self, location: ObjectLocation, expected_owner: str, chunk_size: int
    ) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        stored = self._find(location, expected_owner)
        self.streams += 1
        data = stored.data if stored.served is None else stored.served
        return self._chunks(data, chunk_size)

    def _chunks(self, data: bytes, chunk_size: int) -> Iterator[bytes]:
        for start in range(0, len(data), chunk_size):
            self.chunks_read += 1
            yield data[start : start + chunk_size]


def _fresh(value: Attribute) -> Attribute:
    """A copy in which every map is a new one, as a stored and reread item is: unlike
    `copy.deepcopy`, two attributes that held the same map object never share it."""
    if isinstance(value, dict):
        return {key: _fresh(inner) for key, inner in value.items()}
    return value


def _fresh_item(item: Item) -> Item:
    return {name: _fresh(value) for name, value in item.items()}


class MemoryRegistry:
    """Items by `object_id`. Every operation runs under one lock, so each is atomic."""

    def __init__(self) -> None:
        self._items: dict[str, Item] = {}
        self._lock = threading.Lock()
        self.writes = 0

    def put_new(self, item: Item) -> Item | None:
        check_attributes(item)
        object_id = item.get("object_id")
        if not isinstance(object_id, str):
            raise TypeError("an item needs a string object_id")
        with self._lock:
            existing = self._items.get(object_id)
            if existing is not None:
                return _fresh_item(existing)
            self._items[object_id] = _fresh_item(item)
            self.writes += 1
            return None

    def get(self, object_id: str) -> Item | None:
        with self._lock:
            item = self._items.get(object_id)
            return _fresh_item(item) if item is not None else None

    def update(self, object_id: str, change: Update) -> Item | None:
        with self._lock:
            current = self._items.get(object_id)
            if current is None:
                raise RegistrationMissing(object_id)
            if not all(satisfied(current, condition) for condition in change.conditions):
                return _fresh_item(current)
            updated = _fresh_item(current)
            for name, value in change.set:
                updated[name] = _fresh(value)
            for name, key, value in change.entries:
                entries = mapping(updated, name)
                if entries is None:
                    raise ValueError(f"cannot set an entry in {name!r}, which is not a map")
                entries[key] = _fresh(value)
            for name in change.remove:
                updated.pop(name, None)
            for name, amount in change.add:
                if name in updated and number(updated, name) is None:
                    raise ValueError(f"cannot add to {name!r}, which is not a number")
                updated[name] = (number(updated, name) or 0) + amount
            check_attributes(updated)
            self._items[object_id] = updated
            self.writes += 1
            return None

    def items(self) -> dict[str, Item]:
        with self._lock:
            return {object_id: _fresh_item(item) for object_id, item in self._items.items()}


class FixedClock:
    """A clock that advances by `step` each time it is read."""

    def __init__(
        self,
        start: datetime = datetime(2026, 11, 3, 10, 20, tzinfo=UTC),
        step: timedelta = timedelta(seconds=1),
    ) -> None:
        self._next = start
        self._step = step

    def now(self) -> datetime:
        current = self._next
        self._next += self._step
        return current


class FixedBudget:
    """A time budget that loses `cost` seconds each time it is asked."""

    def __init__(self, remaining: float = 900.0, cost: float = 0.0) -> None:
        self._remaining = remaining
        self._cost = cost

    def remaining_seconds(self) -> float:
        current = self._remaining
        self._remaining -= self._cost
        return current
