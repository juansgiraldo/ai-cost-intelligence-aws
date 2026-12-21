"""The object reader on Amazon S3: version-specific reads that name the bucket owner.

Every request names the version id and the expected bucket owner, so no read ever reaches
the latest version of a key or a bucket in another account. Every answer must also confirm
that version: one that names another version, or none, is refused, its body closed unread,
so no byte of an unconfirmed version is hashed.

- `head` is `HeadObject` with checksum mode enabled. The ETag loses the quotes S3 puts
  around it, and `LastModified` becomes ISO-8601 UTC. The stored checksum is the one value
  S3 reports, of any algorithm it names, with its type. Whatever else S3 reports is passed
  on as reported, never guessed: a value without a type or a type without a value is
  incomplete, an algorithm or type the reader does not know is unsupported, and more than
  one value is ambiguous, which registration records as a conflict.
- `stream` is `GetObject`, read in chunks of at most the given size and never buffered
  whole. The returned iterator closes the response body when closed, read or not.

A `HeadObject` response has no body, so S3's 404 cannot say whether the version or the key
is missing. Only then does the reader make one `GetObject` for the same version, whose
error body names `NoSuchVersion` or `NoSuchKey`; it closes any body unread. Access denied
raises `ReadDenied`. Throttling, server errors, failed connections and interrupted reads
raise `ReadUnavailable`, and so does any other error, so the notification fails and is
retried, and then dead-lettered if it persists.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, NoReturn, Protocol

from ai_cost_intelligence.ingestion.checksums import (
    ALGORITHMS,
    AMBIGUOUS_CHECKSUM,
    CHECKSUM_TYPES,
    INCOMPLETE_CHECKSUM,
    UNSUPPORTED_CHECKSUM,
    S3Checksum,
    UnrecordedChecksum,
)
from ai_cost_intelligence.ingestion.protocols import (
    HeadFacts,
    KeyNotFound,
    ObjectLocation,
    ReadDenied,
    ReadUnavailable,
    VersionNotFound,
)
from ai_cost_intelligence.storage.errors import error_code

MISSING_VERSION = "NoSuchVersion"
MISSING_KEY = "NoSuchKey"
DENIED_CODES = frozenset(
    [
        "403",
        "AccessDenied",
        "AllAccessDisabled",
        "ExpiredToken",
        "InvalidAccessKeyId",
        "InvalidToken",
        "SignatureDoesNotMatch",
    ]
)


class Body(Protocol):
    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]: ...

    def close(self) -> None: ...


class S3Client(Protocol):
    """The part of a boto3 S3 client the reader uses."""

    @property
    def exceptions(self) -> Any: ...

    def head_object(self, **parameters: Any) -> dict[str, Any]: ...

    def get_object(self, **parameters: Any) -> dict[str, Any]: ...


class Chunks:
    """A version's bytes in chunks, from one `GetObject` response body."""

    def __init__(self, body: Body, chunk_size: int, transient: tuple[type[BaseException], ...]):
        self._body = body
        self._chunks = body.iter_chunks(chunk_size)
        self._transient = transient
        self.closed = False

    def __iter__(self) -> "Chunks":
        return self

    def __next__(self) -> bytes:
        if self.closed:
            raise StopIteration
        try:
            return next(self._chunks)
        except StopIteration:
            raise
        except self._transient as error:
            raise ReadUnavailable(f"the read was interrupted: {type(error).__name__}") from error

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._body.close()


class S3Reader:
    """The `ObjectReader` protocol on S3.

    `transient` lists the client library's errors for a failed or interrupted connection
    or read.
    """

    def __init__(
        self, client: S3Client, *, transient: tuple[type[BaseException], ...] = ()
    ) -> None:
        self._client = client
        self._transient = transient

    @staticmethod
    def _parameters(location: ObjectLocation, expected_owner: str) -> dict[str, str]:
        return {
            "Bucket": location.bucket,
            "Key": location.key,
            "VersionId": location.version_id,
            "ExpectedBucketOwner": expected_owner,
        }

    def _call(self, operation: str, location: ObjectLocation, **parameters: Any) -> dict[str, Any]:
        method = getattr(self._client, operation)
        try:
            response: dict[str, Any] = method(**parameters)
        except self._client.exceptions.ClientError as error:
            code, _ = error_code(error)
            if code == MISSING_VERSION:
                raise VersionNotFound(location.version_id) from None
            if code == MISSING_KEY:
                raise KeyNotFound(location.key) from None
            if code in DENIED_CODES:
                raise ReadDenied(f"{operation}: {code}") from error
            if code == "404" and operation == "head_object":
                raise _Missing from None
            raise ReadUnavailable(f"{operation}: {code or 'unknown error'}") from error
        except self._transient as error:
            raise ReadUnavailable(f"{operation}: {type(error).__name__}") from error
        answered = response.get("VersionId")
        if answered != location.version_id:
            _close(response)
            if answered is None:
                raise ReadUnavailable(f"{operation} did not confirm the version it answered for")
            raise ReadUnavailable(f"{operation} answered for another version")
        return response

    def head(self, location: ObjectLocation, expected_owner: str) -> HeadFacts:
        parameters = self._parameters(location, expected_owner)
        try:
            response = self._call("head_object", location, ChecksumMode="ENABLED", **parameters)
        except _Missing:
            self._which_is_missing(location, parameters)
        size = response.get("ContentLength")
        etag = response.get("ETag")
        modified = response.get("LastModified")
        if not (isinstance(size, int) and isinstance(etag, str) and isinstance(modified, datetime)):
            raise ReadUnavailable("HeadObject did not report the size, ETag and time")
        reported = reported_checksum(response)
        return HeadFacts(
            size=size,
            etag=unquoted(etag),
            last_modified=iso_utc(modified),
            checksum=reported if isinstance(reported, S3Checksum) else None,
            unrecorded=reported if isinstance(reported, UnrecordedChecksum) else None,
        )

    def _which_is_missing(self, location: ObjectLocation, parameters: dict[str, str]) -> NoReturn:
        """Raise `VersionNotFound` or `KeyNotFound` for a 404 from `HeadObject`."""
        _close(self._call("get_object", location, **parameters))
        raise ReadUnavailable("HeadObject reported the version missing, but GetObject found it")

    def stream(
        self, location: ObjectLocation, expected_owner: str, chunk_size: int
    ) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        response = self._call("get_object", location, **self._parameters(location, expected_owner))
        body = response.get("Body")
        if body is None:
            raise ReadUnavailable("GetObject returned no body")
        return Chunks(body, chunk_size, self._transient)


def _close(response: dict[str, Any]) -> None:
    """Close a response's body, if it has one, without reading it."""
    body = response.get("Body")
    if body is not None:
        body.close()


class _Missing(Exception):
    """`HeadObject` answered 404, which names neither the version nor the key."""


def unquoted(etag: str) -> str:
    """The ETag without the double quotes S3 puts around it."""
    if len(etag) >= 2 and etag.startswith('"') and etag.endswith('"'):
        etag = etag[1:-1]
    if not etag:
        raise ReadUnavailable("HeadObject reported an empty ETag")
    return etag


def iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ReadUnavailable("HeadObject reported a time without a time zone")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


CHECKSUM_HEADER = "x-amz-checksum-"
NOT_CHECKSUM_VALUES = ("type", "mode", "algorithm")
"""Names after `x-amz-checksum-` that carry metadata about a checksum, not a value."""


def reported_checksum(response: dict[str, Any]) -> S3Checksum | UnrecordedChecksum | None:
    """What a `HeadObject` response reports about the stored checksum.

    The values are those of the parsed `Checksum*` fields together with every
    `x-amz-checksum-*` response header, since the SDK parses only the algorithms its model
    names and keeps any other header only among the raw headers. A value reported both ways
    counts once; the type and other metadata are not values.

    One value of a known algorithm with a known type is the checksum. No value and no type
    is None, nothing reported. Anything else is kept as reported, with its reason: more than
    one value is ambiguous whatever the algorithms; one value of an unknown algorithm, or
    with an unknown type, is unsupported; a value without a type, or a type without a
    value, is incomplete. A header and a parsed field that give one algorithm different
    values are refused as unavailable, since neither can be chosen.
    """
    values = {
        name.removeprefix("Checksum"): str(value)
        for name, value in response.items()
        if name.startswith("Checksum") and name != "ChecksumType" and value not in (None, "")
    }
    headers = (response.get("ResponseMetadata") or {}).get("HTTPHeaders") or {}
    for header, value in headers.items():
        name = str(header).lower()
        if not name.startswith(CHECKSUM_HEADER) or value in (None, ""):
            continue
        suffix = name.removeprefix(CHECKSUM_HEADER)
        if suffix in NOT_CHECKSUM_VALUES:
            continue
        algorithm = suffix.upper()
        if values.setdefault(algorithm, str(value)) != str(value):
            raise ReadUnavailable(f"HeadObject reported two values for checksum {algorithm}")
    kind = response.get("ChecksumType") or None
    if not values and kind is None:
        return None
    reported = tuple(sorted(values.items()))
    kind_text = str(kind) if kind is not None else None
    if len(values) > 1:
        return UnrecordedChecksum(AMBIGUOUS_CHECKSUM, reported, kind_text)
    if not values or kind is None:
        if values and next(iter(values)) not in ALGORITHMS:
            return UnrecordedChecksum(UNSUPPORTED_CHECKSUM, reported, kind_text)
        return UnrecordedChecksum(INCOMPLETE_CHECKSUM, reported, kind_text)
    ((algorithm, value),) = values.items()
    if algorithm not in ALGORITHMS or kind not in CHECKSUM_TYPES:
        return UnrecordedChecksum(UNSUPPORTED_CHECKSUM, reported, kind_text)
    return S3Checksum(algorithm, kind, value)
