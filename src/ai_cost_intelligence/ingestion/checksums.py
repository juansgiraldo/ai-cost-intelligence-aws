"""The S3-reported checksum, the computed SHA-256, and hashing a version within bounds.

Three values are kept apart. The ETag is opaque and never treated as a checksum. The
checksum S3 reports is recorded as reported, never verified by itself. The SHA-256 of the
stored bytes is computed here, and only from a complete read.

S3 reports a version's checksum as one value of a named algorithm with its type. Anything
else it reports is kept apart from that checksum, with a reason that says why it is not
one: no checksum at all (`not_reported`), a value without its type or a type without its
value (`incomplete_checksum`), an algorithm or type this package does not know
(`unsupported_checksum`), or more than one value at once (`ambiguous_checksum`). Only the
last is a contradiction: it is recorded as a conflict, with every value as reported.
"""

import base64
import hashlib
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

from ai_cost_intelligence.ingestion.records import Agreement, Attribute

ALGORITHMS = (
    "CRC32",
    "CRC32C",
    "CRC64NVME",
    "SHA1",
    "SHA256",
    "SHA512",
    "MD5",
    "XXHASH64",
    "XXHASH3",
    "XXHASH128",
)
"""Every algorithm S3 reports a checksum in; each is recorded as reported."""
CHECKSUM_TYPES = ("FULL_OBJECT", "COMPOSITE")
COMPUTABLE = ("CRC32", "SHA1", "SHA256")
"""Algorithms the standard library computes, so a full-object checksum can be compared."""

PROVENANCE = "s3:HeadObject"

NOT_REPORTED = "not_reported"
INCOMPLETE_CHECKSUM = "incomplete_checksum"
UNSUPPORTED_CHECKSUM = "unsupported_checksum"
AMBIGUOUS_CHECKSUM = "ambiguous_checksum"
UNRECORDED_REASONS = (INCOMPLETE_CHECKSUM, UNSUPPORTED_CHECKSUM, AMBIGUOUS_CHECKSUM)

EXCEEDS_DIGEST_LIMIT = "exceeds_digest_limit"
TIME_BUDGET_EXHAUSTED = "time_budget_exhausted"


@dataclass(frozen=True)
class S3Checksum:
    """The checksum S3 reports for a version: its algorithm, its type and its value."""

    algorithm: str
    type: str
    value: str

    def __post_init__(self) -> None:
        if self.algorithm not in ALGORITHMS:
            raise ValueError(f"unknown checksum algorithm {self.algorithm!r}")
        if self.type not in CHECKSUM_TYPES:
            raise ValueError(f"unknown checksum type {self.type!r}")
        if not self.value:
            raise ValueError("a checksum value must not be empty")

    @property
    def comparable(self) -> bool:
        """A composite checksum is built from part checksums and is never a digest of the
        whole content, so only a full-object checksum the standard library computes is
        compared."""
        return self.type == "FULL_OBJECT" and self.algorithm in COMPUTABLE

    def attribute(self) -> dict[str, Attribute]:
        return {
            "algorithm": self.algorithm,
            "type": self.type,
            "value": self.value,
            "provenance": PROVENANCE,
        }

    def identity(self) -> dict[str, str]:
        """What two reports of the checksum must share to agree."""
        return {"algorithm": self.algorithm, "type": self.type, "value": self.value}

    @classmethod
    def from_attribute(cls, value: Attribute | None) -> "S3Checksum | None":
        if not isinstance(value, dict):
            return None
        algorithm, kind, reported = value.get("algorithm"), value.get("type"), value.get("value")
        if not (isinstance(algorithm, str) and isinstance(kind, str) and isinstance(reported, str)):
            return None
        return cls(algorithm, kind, reported)


@dataclass(frozen=True)
class UnrecordedChecksum:
    """Checksum metadata S3 reported that is not one checksum: why, every value as reported
    by algorithm name, and the type as reported, if any."""

    reason: str
    reported: tuple[tuple[str, str], ...]
    type: str | None

    def __post_init__(self) -> None:
        if self.reason not in UNRECORDED_REASONS:
            raise ValueError(f"unknown reason {self.reason!r}")
        if self.reason == AMBIGUOUS_CHECKSUM and len(self.reported) < 2:
            raise ValueError("an ambiguous report has more than one value")
        if list(self.reported) != sorted(dict(self.reported).items()):
            raise ValueError("reported values are listed once each, by algorithm name")

    @property
    def ambiguous(self) -> bool:
        return self.reason == AMBIGUOUS_CHECKSUM


class _Hasher(Protocol):
    def update(self, data: bytes, /) -> None: ...

    def digest(self) -> bytes: ...


class _Crc32:
    def __init__(self) -> None:
        self._value = 0

    def update(self, chunk: bytes) -> None:
        self._value = zlib.crc32(chunk, self._value)

    def digest(self) -> bytes:
        return self._value.to_bytes(4, "big")


class StreamDigest:
    """SHA-256 of the bytes, and on the same pass the reported algorithm when comparable."""

    def __init__(self, checksum: S3Checksum | None) -> None:
        self._sha256 = hashlib.sha256()
        self._checksum = checksum if checksum is not None and checksum.comparable else None
        self._other: _Hasher | None = None
        if self._checksum is not None:
            algorithm = self._checksum.algorithm
            self._other = _Crc32() if algorithm == "CRC32" else hashlib.new(algorithm.lower())

    def update(self, chunk: bytes) -> None:
        self._sha256.update(chunk)
        if self._other is not None:
            self._other.update(chunk)

    def result(self) -> "Digest":
        computed = None
        if self._other is not None:
            computed = base64.b64encode(self._other.digest()).decode("ascii")
        return Digest(sha256=self._sha256.hexdigest(), computed_checksum=computed)


@dataclass(frozen=True)
class Digest:
    """A complete digest: the SHA-256, and the reported algorithm's value in S3's base64
    form when the reported checksum is comparable."""

    sha256: str
    computed_checksum: str | None


@dataclass(frozen=True)
class Deferred:
    """No digest was computed; `reason` says why. Nothing partial is kept."""

    reason: str


class IncompleteRead(Exception):
    """The stream ended before, or ran past, the length S3 reported."""


def agreement(checksum: S3Checksum | None, digest: Digest) -> Agreement:
    if checksum is None or not checksum.comparable or digest.computed_checksum is None:
        return Agreement.NOT_COMPARABLE
    return Agreement.MATCH if digest.computed_checksum == checksum.value else Agreement.MISMATCH


def hash_version(
    open_stream: Callable[[], Iterator[bytes]],
    *,
    size: int,
    checksum: S3Checksum | None,
    max_bytes: int | None,
    remaining_seconds: Callable[[], float] | None,
    margin_seconds: float,
) -> Digest | Deferred:
    """Hash the stored bytes of one version, or defer.

    A version larger than `max_bytes` is deferred before any byte is read. The remaining time
    is checked against the margin before the stream is opened and again before every chunk,
    the first included, because opening the stream can itself use up the margin; when the
    margin is reached hashing stops and is deferred, discarding the hash state. The check is
    cooperative: it cannot interrupt a read already blocked inside the stream, so the reader's
    own timeouts and the invocation's time limit must leave room for one chunk. The digest is accepted only when the bytes
    read are exactly `size`; anything else raises `IncompleteRead`. Without `max_bytes` and
    `remaining_seconds`, as when a deferred digest is completed, the version is always hashed whole.
    """
    if size < 0:
        raise ValueError("size must not be negative")
    if max_bytes is not None and size > max_bytes:
        return Deferred(EXCEEDS_DIGEST_LIMIT)
    if remaining_seconds is not None and remaining_seconds() <= margin_seconds:
        return Deferred(TIME_BUDGET_EXHAUSTED)
    digest = StreamDigest(checksum)
    stream = open_stream()
    read = 0
    try:
        while True:
            if remaining_seconds is not None and remaining_seconds() <= margin_seconds:
                return Deferred(TIME_BUDGET_EXHAUSTED)
            chunk = next(stream, None)
            if chunk is None:
                break
            read += len(chunk)
            if read > size:
                raise IncompleteRead(f"the stream ran past the reported length of {size} bytes")
            digest.update(chunk)
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
    if read != size:
        raise IncompleteRead(f"the stream ended after {read} of {size} bytes")
    return digest.result()
