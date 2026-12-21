"""The S3 reader's requests, the facts it reports, and how it reports each kind of failure."""

import hashlib
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_cost_intelligence.ingestion.checksums import (
    ALGORITHMS,
    IncompleteRead,
    S3Checksum,
    UnrecordedChecksum,
    hash_version,
)
from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.protocols import (
    KeyNotFound,
    ObjectLocation,
    ReadDenied,
    ReadUnavailable,
    VersionNotFound,
)
from ai_cost_intelligence.ingestion.records import Item, satisfied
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


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("kind", ["FULL_OBJECT", "COMPOSITE"])
def test_each_algorithm_is_reported_with_its_type(algorithm: str, kind: str) -> None:
    response = {f"Checksum{algorithm}": "value==", "ChecksumType": kind}
    assert reported_checksum(response) == S3Checksum(algorithm, kind, "value==")


def test_nothing_reported_is_no_checksum() -> None:
    assert reported_checksum({}) is None
    assert reported_checksum({"ChecksumSHA256": None, "ChecksumType": ""}) is None


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            {"ChecksumSHA256": "a=="},
            UnrecordedChecksum("incomplete_checksum", (("SHA256", "a=="),), None),
        ),
        (
            {"ChecksumType": "FULL_OBJECT"},
            UnrecordedChecksum("incomplete_checksum", (), "FULL_OBJECT"),
        ),
        (
            {"ChecksumSHA256": "", "ChecksumType": "FULL_OBJECT"},
            UnrecordedChecksum("incomplete_checksum", (), "FULL_OBJECT"),
        ),
        (
            {"ChecksumSHA256": "a==", "ChecksumType": "PARTIAL"},
            UnrecordedChecksum("unsupported_checksum", (("SHA256", "a=="),), "PARTIAL"),
        ),
        (
            {"ChecksumBLAKE3": "a==", "ChecksumType": "FULL_OBJECT"},
            UnrecordedChecksum("unsupported_checksum", (("BLAKE3", "a=="),), "FULL_OBJECT"),
        ),
        (
            {"ChecksumBLAKE3": "a=="},
            UnrecordedChecksum("unsupported_checksum", (("BLAKE3", "a=="),), None),
        ),
        (
            {"ChecksumSHA256": "a==", "ChecksumCRC32": "b==", "ChecksumType": "FULL_OBJECT"},
            UnrecordedChecksum(
                "ambiguous_checksum", (("CRC32", "b=="), ("SHA256", "a==")), "FULL_OBJECT"
            ),
        ),
        (
            {"ChecksumSHA256": "a==", "ChecksumBLAKE3": "b=="},
            UnrecordedChecksum("ambiguous_checksum", (("BLAKE3", "b=="), ("SHA256", "a==")), None),
        ),
    ],
)
def test_anything_but_one_known_checksum_is_kept_as_reported_with_its_reason(
    response: dict, expected: UnrecordedChecksum
) -> None:
    assert reported_checksum(response) == expected
    reader, _ = _reader(_head(**response))
    facts = reader.head(LOCATION, OWNER)
    assert facts.checksum is None and facts.unrecorded == expected
    assert facts.checksum_reason == expected.reason


def _with_headers(parsed: dict, headers: dict) -> dict:
    """A response with `parsed` fields and the raw headers botocore keeps beside them."""
    return {**parsed, "ResponseMetadata": {"HTTPHeaders": headers}}


def test_a_checksum_both_parsed_and_in_its_header_is_one_checksum() -> None:
    response = _with_headers(
        {"ChecksumSHA256": "a==", "ChecksumType": "FULL_OBJECT"},
        {"x-amz-checksum-sha256": "a==", "X-Amz-Checksum-Type": "FULL_OBJECT"},
    )
    assert reported_checksum(response) == S3Checksum("SHA256", "FULL_OBJECT", "a==")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (
            {"x-amz-checksum-future": "f=="},
            UnrecordedChecksum("unsupported_checksum", (("FUTURE", "f=="),), "FULL_OBJECT"),
        ),
        (
            {"x-amz-checksum-future": "f==", "x-amz-checksum-sha256": "a=="},
            UnrecordedChecksum(
                "ambiguous_checksum", (("FUTURE", "f=="), ("SHA256", "a==")), "FULL_OBJECT"
            ),
        ),
        (
            {"x-amz-checksum-sha256": "a==", "x-amz-checksum-mode": "ENABLED"},
            S3Checksum("SHA256", "FULL_OBJECT", "a=="),
        ),
        (
            {"x-amz-checksum-sha256": "a==", "x-amz-checksum-future": ""},
            S3Checksum("SHA256", "FULL_OBJECT", "a=="),
        ),
    ],
)
def test_a_checksum_header_counts_whether_or_not_it_was_parsed(headers: dict, expected) -> None:
    """`x-amz-checksum-future` is a synthetic algorithm, not one AWS is known to send."""
    parsed = {"ChecksumType": "FULL_OBJECT"}
    if "x-amz-checksum-sha256" in headers:
        parsed["ChecksumSHA256"] = headers["x-amz-checksum-sha256"]
    assert reported_checksum(_with_headers(parsed, headers)) == expected


def test_a_header_and_parsed_field_that_disagree_are_refused() -> None:
    response = _with_headers(
        {"ChecksumSHA256": "a==", "ChecksumType": "FULL_OBJECT"},
        {"x-amz-checksum-sha256": "b==", "x-amz-checksum-type": "FULL_OBJECT"},
    )
    with pytest.raises(ReadUnavailable, match="two values"):
        reported_checksum(response)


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


SHA256_OF_HELLO = "LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ="
WRONG_SHA256 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _register_reported(**checksums: str) -> Item:
    """Register `hello` through the S3 reader, with HeadObject reporting `checksums`."""
    world = World()
    location = world.store(GATEWAY_KEY, b"hello")
    reader, _ = _reader(
        _head(VersionId=location.version_id, **checksums),
        _got(Body(b"hello"), VersionId=location.version_id),
    )
    world.register(world.event(location), reader=reader)
    return world.item(location)


def _claimable(item: Item) -> bool:
    return all(satisfied(item, condition) for condition in claim_conditions(0))


def test_a_checksum_of_an_algorithm_registration_cannot_compute_is_recorded() -> None:
    item = _register_reported(ChecksumSHA512="c2hhNTEy", ChecksumType="FULL_OBJECT")
    assert item["s3_checksum"] == {
        "algorithm": "SHA512",
        "type": "FULL_OBJECT",
        "value": "c2hhNTEy",
        "provenance": "s3:HeadObject",
    }
    assert "s3_checksum_reason" not in item
    assert item["s3_checksum_agreement"] == "not_comparable"
    assert item["review_hold"] is False and _claimable(item)


def test_a_wrong_comparable_checksum_beside_another_is_never_hidden() -> None:
    """Two checksums in one answer are ambiguous: neither is recorded as the checksum, both
    are kept in a conflict, and the hold makes the registration unclaimable."""
    item = _register_reported(
        ChecksumSHA256=WRONG_SHA256, ChecksumSHA512="c2hhNTEy", ChecksumType="FULL_OBJECT"
    )
    assert "s3_checksum" not in item
    assert item["s3_checksum_reason"] == "ambiguous_checksum"
    assert item["review_hold"] is True and not _claimable(item)
    (record,) = item["conflicts"].values()
    assert record["fields"] == "s3_checksum"
    assert json.loads(record["observed"]) == {
        "reported": {"SHA256": WRONG_SHA256, "SHA512": "c2hhNTEy"},
        "type": "FULL_OBJECT",
    }


def test_two_checksums_that_would_both_agree_are_still_ambiguous() -> None:
    item = _register_reported(
        ChecksumSHA256=SHA256_OF_HELLO, ChecksumCRC32="NhCmhg==", ChecksumType="FULL_OBJECT"
    )
    assert item["s3_checksum_reason"] == "ambiguous_checksum"
    assert item["review_hold"] is True and not _claimable(item)


@pytest.mark.parametrize(
    ("reported", "reason"),
    [
        ({}, "not_reported"),
        ({"ChecksumSHA256": SHA256_OF_HELLO}, "incomplete_checksum"),
        ({"ChecksumType": "FULL_OBJECT"}, "incomplete_checksum"),
        ({"ChecksumSHA256": SHA256_OF_HELLO, "ChecksumType": "PARTIAL"}, "unsupported_checksum"),
        ({"ChecksumBLAKE3": "Ymxha2Uz", "ChecksumType": "FULL_OBJECT"}, "unsupported_checksum"),
    ],
)
def test_each_unrecorded_checksum_keeps_its_own_reason(reported: dict, reason: str) -> None:
    item = _register_reported(**reported)
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == reason
    assert item["s3_checksum_agreement"] == "not_comparable"
    assert item["review_hold"] is False and _claimable(item)
