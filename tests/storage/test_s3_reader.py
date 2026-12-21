"""The S3 reader's requests, the facts it reports, and how it reports each kind of failure."""

import hashlib
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_cost_intelligence.ingestion.checksums import IncompleteRead, S3Checksum, hash_version
from ai_cost_intelligence.ingestion.protocols import (
    KeyNotFound,
    ObjectLocation,
    ReadDenied,
    ReadUnavailable,
    VersionNotFound,
)
from ai_cost_intelligence.storage.s3 import S3Reader, reported_checksum

sys.path.insert(0, str(Path(__file__).parents[1] / "ingestion"))
from registration_support import GATEWAY_KEY, World

LOCATION = ObjectLocation("amzn-s3-demo-bucket1", "logs/a b+c.json.gz", "IYV3p45BT0ac8hjH")
OWNER = "111122223333"
EXPECTED = {
    "Bucket": "amzn-s3-demo-bucket1",
    "Key": "logs/a b+c.json.gz",
    "VersionId": "IYV3p45BT0ac8hjH",
    "ExpectedBucketOwner": OWNER,
}
MODIFIED = datetime(2026, 11, 3, 10, 15, 0, tzinfo=UTC)


class ClientError(Exception):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.response = {
            "Error": {"Code": code, "Message": "detail"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class Interrupted(Exception):
    """Stands in for the client library's connection and read errors."""


class _Exceptions:
    ClientError = ClientError


class Body:
    def __init__(self, data: bytes, fail_after: int | None = None) -> None:
        self.data = data
        self.fail_after = fail_after
        self.closed = False
        self.read = 0

    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]:
        for start in range(0, len(self.data), chunk_size):
            if self.fail_after is not None and start >= self.fail_after:
                raise Interrupted("connection reset")
            self.read += 1
            yield self.data[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeS3:
    exceptions = _Exceptions

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict]] = []

    def _answer(self, operation: str, parameters: dict) -> dict:
        self.calls.append((operation, parameters))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        assert isinstance(answer, dict)
        return answer

    def head_object(self, **parameters: object) -> dict:
        return self._answer("head_object", parameters)

    def get_object(self, **parameters: object) -> dict:
        return self._answer("get_object", parameters)


def _head(**extra: object) -> dict:
    return {
        "ContentLength": 5,
        "ETag": '"b1946ac92492d2347c6235b4d2611184"',
        "LastModified": MODIFIED,
        "VersionId": LOCATION.version_id,
        **extra,
    }


def _got(body: object, **extra: object) -> dict:
    """A `GetObject` answer for the version asked for."""
    return {"Body": body, "VersionId": LOCATION.version_id, **extra}


def _reader(*answers: object) -> tuple[S3Reader, FakeS3]:
    client = FakeS3(*answers)
    return S3Reader(client, transient=(Interrupted,)), client


def test_head_reads_the_exact_version_with_checksum_mode_and_the_expected_owner() -> None:
    reader, client = _reader(_head(ChecksumSHA256="abc=", ChecksumType="FULL_OBJECT"))
    facts = reader.head(LOCATION, OWNER)
    assert client.calls == [("head_object", {**EXPECTED, "ChecksumMode": "ENABLED"})]
    assert facts.size == 5
    assert facts.etag == "b1946ac92492d2347c6235b4d2611184"
    assert facts.last_modified == "2026-11-03T10:15:00Z"
    assert facts.checksum == S3Checksum("SHA256", "FULL_OBJECT", "abc=")


def test_the_time_is_reported_in_utc_and_a_multipart_etag_keeps_its_suffix() -> None:
    later = MODIFIED.astimezone(timezone(timedelta(hours=-5)))
    reader, _ = _reader(_head(LastModified=later, ETag='"d41d8cd98f00b204e9800998ecf8427e-9"'))
    facts = reader.head(LOCATION, OWNER)
    assert facts.last_modified == "2026-11-03T10:15:00Z"
    assert facts.etag == "d41d8cd98f00b204e9800998ecf8427e-9"


@pytest.mark.parametrize("algorithm", ["CRC32", "CRC32C", "CRC64NVME", "SHA1", "SHA256"])
@pytest.mark.parametrize("kind", ["FULL_OBJECT", "COMPOSITE"])
def test_each_handled_algorithm_is_reported_with_its_type(algorithm: str, kind: str) -> None:
    response = {f"Checksum{algorithm}": "value==", "ChecksumType": kind}
    assert reported_checksum(response) == S3Checksum(algorithm, kind, "value==")


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"ChecksumSHA256": "value=="},  # no type
        {"ChecksumSHA256": "value==", "ChecksumType": "PARTIAL"},
        {"ChecksumSHA512": "value==", "ChecksumType": "FULL_OBJECT"},
        {"ChecksumMD5": "value==", "ChecksumType": "FULL_OBJECT"},
        {"ChecksumXXHASH64": "value==", "ChecksumType": "FULL_OBJECT"},
        {"ChecksumSHA256": "a==", "ChecksumCRC32": "b==", "ChecksumType": "FULL_OBJECT"},
        {"ChecksumSHA256": "", "ChecksumType": "FULL_OBJECT"},
    ],
)
def test_a_checksum_is_never_guessed(response: dict) -> None:
    assert reported_checksum(response) is None


def test_a_head_404_is_resolved_by_one_get_of_the_same_version() -> None:
    for code, error in (("NoSuchVersion", VersionNotFound), ("NoSuchKey", KeyNotFound)):
        reader, client = _reader(ClientError("404", 404), ClientError(code, 404))
        with pytest.raises(error):
            reader.head(LOCATION, OWNER)
        assert client.calls == [
            ("head_object", {**EXPECTED, "ChecksumMode": "ENABLED"}),
            ("get_object", EXPECTED),
        ]


def test_a_head_404_whose_version_a_get_then_finds_is_retried_and_its_body_closed() -> None:
    body = Body(b"hello")
    reader, _ = _reader(ClientError("404", 404), _got(body))
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)
    assert body.closed and body.read == 0


@pytest.mark.parametrize(
    "code",
    [
        "403",
        "AccessDenied",
        "AllAccessDisabled",
        "ExpiredToken",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
    ],
)
def test_access_denied_is_a_configuration_fault(code: str) -> None:
    reader, _ = _reader(ClientError(code, 403))
    with pytest.raises(ReadDenied):
        reader.head(LOCATION, OWNER)
    reader, _ = _reader(ClientError(code, 403))
    with pytest.raises(ReadDenied):
        reader.stream(LOCATION, OWNER, 4)


@pytest.mark.parametrize(
    "failure",
    [
        ClientError("SlowDown", 503),
        ClientError("500", 500),
        ClientError("InternalError", 500),
        ClientError("405", 405),
        Interrupted("timeout"),
    ],
)
def test_throttling_server_errors_connections_and_anything_else_are_retried(
    failure: BaseException,
) -> None:
    reader, _ = _reader(failure)
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)
    reader, _ = _reader(failure)
    with pytest.raises(ReadUnavailable):
        reader.stream(LOCATION, OWNER, 4)


@pytest.mark.parametrize("answered", ["another", None])
def test_a_head_that_does_not_confirm_the_version_is_never_used(answered: str | None) -> None:
    response = _head(VersionId=answered)
    if answered is None:
        del response["VersionId"]
    reader, _ = _reader(response)
    with pytest.raises(ReadUnavailable, match="version"):
        reader.head(LOCATION, OWNER)


def _rejected_get(answered: str | None, body: Body) -> dict:
    answer = _got(body, VersionId=answered)
    if answered is None:
        del answer["VersionId"]
    return answer


@pytest.mark.parametrize("answered", ["another", None])
def test_a_stream_that_does_not_confirm_the_version_is_closed_unread(answered: str | None) -> None:
    body = Body(b"hello")
    reader, _ = _reader(_rejected_get(answered, body))
    with pytest.raises(ReadUnavailable, match="version"):
        reader.stream(LOCATION, OWNER, 4)
    assert body.closed and body.read == 0


@pytest.mark.parametrize("answered", ["another", None])
def test_a_diagnostic_get_that_does_not_confirm_the_version_is_closed_unread(
    answered: str | None,
) -> None:
    body = Body(b"hello")
    reader, _ = _reader(ClientError("404", 404), _rejected_get(answered, body))
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)
    assert body.closed and body.read == 0


@pytest.mark.parametrize("answered", ["another", None])
def test_rejected_bytes_never_reach_a_registration(answered: str | None) -> None:
    """A version whose `GetObject` answer is refused fails the notification, so it is
    retried, and nothing, least of all a digest, is written."""
    world = World()
    location = world.store(GATEWAY_KEY, b"hello")
    body = Body(b"hello")
    reader, client = _reader(
        _head(VersionId=location.version_id),
        _rejected_get(answered, body),
    )
    with pytest.raises(ReadUnavailable):
        world.register(world.event(location), reader=reader)
    assert [operation for operation, _ in client.calls] == ["head_object", "get_object"]
    assert body.closed and body.read == 0
    assert world.memory.items() == {}


@pytest.mark.parametrize("missing", ["ContentLength", "ETag", "LastModified"])
def test_head_facts_must_all_be_reported(missing: str) -> None:
    response = _head()
    del response[missing]
    reader, _ = _reader(response)
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)


def test_the_stream_is_read_in_chunks_and_hashes_to_the_digest() -> None:
    data = b"0123456789abcdef"
    body = Body(data)
    reader, client = _reader(_got(body))
    digest = hash_version(
        lambda: reader.stream(LOCATION, OWNER, 4),
        size=len(data),
        checksum=None,
        max_bytes=None,
        remaining_seconds=None,
        margin_seconds=0.0,
    )
    assert client.calls == [("get_object", EXPECTED)]
    assert body.read == 4 and body.closed
    assert digest.sha256 == hashlib.sha256(data).hexdigest()  # type: ignore[union-attr]


def test_a_stream_closed_unread_closes_its_body() -> None:
    body = Body(b"hello")
    reader, _ = _reader(_got(body))
    stream = reader.stream(LOCATION, OWNER, 2)
    stream.close()  # type: ignore[attr-defined]
    assert body.closed and body.read == 0
    assert next(stream, None) is None


def test_a_deferral_before_the_first_chunk_closes_the_body_unread() -> None:
    body = Body(b"hello")
    reader, _ = _reader(_got(body))
    times = iter([100.0, 10.0])
    result = hash_version(
        lambda: reader.stream(LOCATION, OWNER, 2),
        size=5,
        checksum=None,
        max_bytes=None,
        remaining_seconds=lambda: next(times),
        margin_seconds=60.0,
    )
    assert getattr(result, "reason", None) == "time_budget_exhausted"
    assert body.closed and body.read == 0


def test_an_interrupted_read_is_retried_and_its_body_closed() -> None:
    body = Body(b"0123456789", fail_after=4)
    reader, _ = _reader(_got(body))
    with pytest.raises(ReadUnavailable, match="interrupted"):
        hash_version(
            lambda: reader.stream(LOCATION, OWNER, 2),
            size=10,
            checksum=None,
            max_bytes=None,
            remaining_seconds=None,
            margin_seconds=0.0,
        )
    assert body.closed


def test_a_body_shorter_than_the_reported_size_is_an_incomplete_read() -> None:
    reader, _ = _reader(_got(Body(b"abc")))
    with pytest.raises(IncompleteRead):
        hash_version(
            lambda: reader.stream(LOCATION, OWNER, 2),
            size=5,
            checksum=None,
            max_bytes=None,
            remaining_seconds=None,
            margin_seconds=0.0,
        )


def test_a_chunk_size_must_be_positive_and_a_body_present() -> None:
    reader, _ = _reader()
    with pytest.raises(ValueError):
        reader.stream(LOCATION, OWNER, 0)
    reader, _ = _reader({"VersionId": LOCATION.version_id})
    with pytest.raises(ReadUnavailable):
        reader.stream(LOCATION, OWNER, 4)
