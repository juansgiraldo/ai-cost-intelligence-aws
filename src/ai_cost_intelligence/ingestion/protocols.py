"""The four small interfaces registration depends on, and the errors they raise.

Registration reads object versions, writes and updates items, reads the time and asks how
much time is left through these protocols only. In-memory implementations stand in for them
in tests (`ingestion.memory`); adapters for S3 and DynamoDB implement them on AWS. Nothing
in this package imports an AWS library.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ai_cost_intelligence.ingestion.checksums import NOT_REPORTED, S3Checksum, UnrecordedChecksum
from ai_cost_intelligence.ingestion.records import Item, Update


@dataclass(frozen=True)
class ObjectLocation:
    """One object version: the only location any read of it uses."""

    bucket: str
    key: str
    version_id: str


@dataclass(frozen=True)
class HeadFacts:
    """What S3 reports about a version. The ETag is given without the quotes S3 puts around
    it, so it compares with the event's; `last_modified` is ISO-8601 UTC.

    `checksum` is the version's checksum when S3 reports exactly one, complete and known.
    Otherwise `unrecorded` holds whatever checksum metadata S3 did report, and both are None
    when it reported none."""

    size: int
    etag: str
    last_modified: str
    checksum: S3Checksum | None
    unrecorded: UnrecordedChecksum | None = None

    def __post_init__(self) -> None:
        if self.checksum is not None and self.unrecorded is not None:
            raise ValueError("a checksum is either recorded or unrecorded, never both")

    @property
    def checksum_reason(self) -> str | None:
        """Why no checksum is recorded, or None when one is."""
        if self.checksum is not None:
            return None
        return self.unrecorded.reason if self.unrecorded is not None else NOT_REPORTED


class VersionNotFound(Exception):
    """S3 reports that the version does not exist."""


class KeyNotFound(Exception):
    """S3 reports that no object has the key as given."""


class ReadDenied(Exception):
    """Access was denied: a configuration fault, retried and then dead-lettered."""


class ReadUnavailable(Exception):
    """Throttling or a server error: transient, so the notification is retried."""


class RegistrationMissing(Exception):
    """An update named an item that does not exist."""


class RegistryUnavailable(Exception):
    """Throttling, a server error or a failed connection: transient, so the operation is
    retried. A request whose response was lost may have been applied, which every
    registration operation is written to tolerate."""


class ObjectReader(Protocol):
    def head(self, location: ObjectLocation, expected_owner: str) -> HeadFacts:
        """The version's facts, read with checksum mode enabled.

        Raises `VersionNotFound`, `KeyNotFound`, `ReadDenied` or `ReadUnavailable`.
        """
        ...

    def stream(
        self, location: ObjectLocation, expected_owner: str, chunk_size: int
    ) -> Iterator[bytes]:
        """The version's stored bytes, in chunks of at most `chunk_size`, never buffered whole."""
        ...


class Registry(Protocol):
    def put_new(self, item: Item) -> Item | None:
        """Write `item` only if no item has its `object_id`.

        Returns None when written, or else the existing item as the same call found it,
        never one read afterwards. Raises `RegistryUnavailable` on a transient failure, and
        when the call cannot return the existing item.
        """
        ...

    def get(self, object_id: str) -> Item | None:
        """A consistent read of one item."""
        ...

    def update(self, object_id: str, change: Update) -> Item | None:
        """Apply `change` atomically if the item exists and meets every condition.

        Returns None when applied, or else the item as it stood when the conditions failed.
        Raises `RegistrationMissing` when there is no such item, and `RegistryUnavailable`
        on a transient failure.
        """
        ...


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time, timezone-aware."""
        ...


class Budget(Protocol):
    def remaining_seconds(self) -> float:
        """The time left before the invocation must return."""
        ...
