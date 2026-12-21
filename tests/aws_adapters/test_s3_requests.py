"""The S3 reader through a real boto3 client, answered offline with raw HTTP.

Each request is checked as botocore would send it, and each answer, headers and bodies
included, is parsed by botocore as it would parse S3's. A `HeadObject` that fails carries
no body, so its error code is only the HTTP status.
"""

import base64
import hashlib
import zlib

import pytest
from aws_support import Transport, s3_error, s3_ok, s3_status
from botocore import exceptions as aws

from ai_cost_intelligence.ingestion.checksums import (
    ALGORITHMS,
    CHECKSUM_TYPES,
    Digest,
    IncompleteRead,
    S3Checksum,
    UnrecordedChecksum,
    agreement,
    hash_version,
)
from ai_cost_intelligence.ingestion.protocols import (
    KeyNotFound,
    ObjectLocation,
    ReadDenied,
    ReadUnavailable,
    VersionNotFound,
)
from ai_cost_intelligence.ingestion.records import Agreement
from ai_cost_intelligence.storage import clients
from ai_cost_intelligence.storage.s3 import S3Reader

BUCKET = "amzn-s3-demo-bucket1"
KEY = "bedrock/AWSLogs/111122223333/a b+c=d.json.gz"
VERSION = "IYV3p45BT0ac8hjHg1houSdS1a.Mro8e"
OWNER = "111122223333"
LOCATION = ObjectLocation(BUCKET, KEY, VERSION)
DATA = b"the stored bytes of one version"


def _reader(*planned: object) -> tuple[S3Reader, Transport]:
    reader = clients.s3_reader("us-east-1")
    return reader, Transport(reader._client, *planned)


def _head_headers(**extra: str) -> dict[str, str]:
    return {
        "content-length": str(len(DATA)),
        "etag": '"0f343b0931126a20f133d67c2b018a3b"',
        "last-modified": "Tue, 03 Nov 2026 10:15:00 GMT",
        "x-amz-version-id": VERSION,
        **extra,
    }


def _get_headers(size: int = len(DATA), **extra: str) -> dict[str, str]:
    return {"content-length": str(size), "x-amz-version-id": VERSION, **extra}


def _unconfirmed(answered: str | None) -> dict[str, str]:
    """`GetObject` headers that name another version, or none."""
    headers = _get_headers()
    if answered is None:
        del headers["x-amz-version-id"]
    else:
        headers["x-amz-version-id"] = answered
    return headers


def _sha256(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def test_head_reads_the_exact_version_with_checksum_mode_and_the_expected_owner() -> None:
    reader, transport = _reader(
        s3_ok(
            _head_headers(
                **{"x-amz-checksum-sha256": _sha256(DATA), "x-amz-checksum-type": "FULL_OBJECT"}
            )
        )
    )
    facts = reader.head(LOCATION, OWNER)
    (sent,) = transport.sent
    assert sent.method == "HEAD"
    assert sent.host == f"{BUCKET}.s3.us-east-1.amazonaws.com"
    assert sent.key == KEY
    assert sent.query == {"versionId": [VERSION]}
    assert sent.headers["x-amz-expected-bucket-owner"] == OWNER
    assert sent.headers["x-amz-checksum-mode"] == "ENABLED"
    assert facts.size == len(DATA)
    assert facts.etag == "0f343b0931126a20f133d67c2b018a3b"
    assert facts.last_modified == "2026-11-03T10:15:00Z"
    assert facts.checksum == S3Checksum("SHA256", "FULL_OBJECT", _sha256(DATA))


@pytest.mark.parametrize("algorithm", ALGORITHMS)
@pytest.mark.parametrize("kind", ["FULL_OBJECT", "COMPOSITE"])
def test_each_checksum_header_is_reported(algorithm: str, kind: str) -> None:
    headers = {f"x-amz-checksum-{algorithm.lower()}": "dmFsdWU=", "x-amz-checksum-type": kind}
    reader, _ = _reader(s3_ok(_head_headers(**headers)))
    assert reader.head(LOCATION, OWNER).checksum == S3Checksum(algorithm, kind, "dmFsdWU=")


def test_every_checksum_header_the_sdk_parses_is_an_algorithm_recorded() -> None:
    """The pinned SDK's `HeadObject` output names exactly the algorithms recorded."""
    model = clients.s3_client("us-east-1").meta.service_model
    shape = model.operation_model("HeadObject")
    members = [name for name in shape.output_shape.members if name.startswith("Checksum")]
    assert sorted(members) == sorted([*(f"Checksum{name}" for name in ALGORITHMS), "ChecksumType"])
    assert shape.output_shape.members["ChecksumType"].enum == sorted(CHECKSUM_TYPES)


def test_two_checksum_headers_are_ambiguous_and_both_kept() -> None:
    headers = {
        "x-amz-checksum-sha256": "c2hhMjU2",
        "x-amz-checksum-sha512": "c2hhNTEy",
        "x-amz-checksum-type": "FULL_OBJECT",
    }
    reader, _ = _reader(s3_ok(_head_headers(**headers)))
    facts = reader.head(LOCATION, OWNER)
    assert facts.checksum is None
    assert facts.unrecorded == UnrecordedChecksum(
        "ambiguous_checksum", (("SHA256", "c2hhMjU2"), ("SHA512", "c2hhNTEy")), "FULL_OBJECT"
    )


# Synthetic compatibility cases: `x-amz-checksum-future` stands for an algorithm S3 might
# add after the pinned SDK. It is not observed AWS behaviour. Botocore leaves such a header
# out of the parsed `Checksum*` fields and keeps it only among the raw response headers.


def test_a_checksum_header_the_sdk_does_not_parse_is_unsupported_not_absent() -> None:
    headers = {"x-amz-checksum-future": "ZnV0dXJl", "x-amz-checksum-type": "FULL_OBJECT"}
    reader, _ = _reader(s3_ok(_head_headers(**headers)))
    facts = reader.head(LOCATION, OWNER)
    assert facts.checksum is None
    assert facts.unrecorded == UnrecordedChecksum(
        "unsupported_checksum", (("FUTURE", "ZnV0dXJl"),), "FULL_OBJECT"
    )


def test_a_checksum_header_the_sdk_does_not_parse_beside_a_sha256_is_ambiguous() -> None:
    headers = {
        "x-amz-checksum-future": "ZnV0dXJl",
        "x-amz-checksum-sha256": _sha256(DATA),
        "x-amz-checksum-type": "FULL_OBJECT",
    }
    reader, _ = _reader(s3_ok(_head_headers(**headers)))
    facts = reader.head(LOCATION, OWNER)
    assert facts.checksum is None
    assert facts.unrecorded == UnrecordedChecksum(
        "ambiguous_checksum", (("FUTURE", "ZnV0dXJl"), ("SHA256", _sha256(DATA))), "FULL_OBJECT"
    )


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, "not_reported"),
        ({"x-amz-checksum-sha256": "c2hhMjU2"}, "incomplete_checksum"),
        ({"x-amz-checksum-future": "ZnV0dXJl"}, "unsupported_checksum"),
        ({"x-amz-checksum-type": "FULL_OBJECT"}, "incomplete_checksum"),
        (
            {"x-amz-checksum-sha256": "c2hhMjU2", "x-amz-checksum-type": "PARTIAL"},
            "unsupported_checksum",
        ),
    ],
)
def test_each_other_checksum_report_keeps_its_reason(headers: dict, reason: str) -> None:
    reader, _ = _reader(s3_ok(_head_headers(**headers)))
    facts = reader.head(LOCATION, OWNER)
    assert facts.checksum is None and facts.checksum_reason == reason


@pytest.mark.parametrize(
    ("code", "error"), [("NoSuchVersion", VersionNotFound), ("NoSuchKey", KeyNotFound)]
)
def test_a_head_404_is_named_by_one_get_of_the_same_version(code: str, error: type) -> None:
    reader, transport = _reader(s3_status(404), s3_error(code, 404))
    with pytest.raises(error):
        reader.head(LOCATION, OWNER)
    head, get = transport.sent
    assert (head.method, get.method) == ("HEAD", "GET")
    assert get.key == KEY and get.query == {"versionId": [VERSION]}
    assert get.headers["x-amz-expected-bucket-owner"] == OWNER


def test_access_denied_is_not_retried() -> None:
    reader, transport = _reader(s3_status(403))
    with pytest.raises(ReadDenied):
        reader.head(LOCATION, OWNER)
    reader, transport = _reader(s3_error("AccessDenied", 403))
    with pytest.raises(ReadDenied):
        reader.stream(LOCATION, OWNER, 4)
    assert len(transport.sent) == 1


@pytest.mark.parametrize(
    "answer",
    [
        s3_status(503),
        s3_status(500),
        aws.ConnectTimeoutError(endpoint_url=f"https://{BUCKET}.s3.us-east-1.amazonaws.com"),
    ],
)
def test_transient_failures_are_retried_twice_then_reported(answer, backoff) -> None:
    reader, transport = _reader(answer, answer)
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)
    assert len(transport.sent) == clients.S3_MAX_ATTEMPTS == 2
    assert len(backoff) == 1


def _hash(reader: S3Reader, size: int, checksum: S3Checksum | None = None) -> Digest:
    result = hash_version(
        lambda: reader.stream(LOCATION, OWNER, 8),
        size=size,
        checksum=checksum,
        max_bytes=None,
        remaining_seconds=None,
        margin_seconds=0.0,
    )
    assert isinstance(result, Digest)
    return result


def test_the_stream_reads_the_exact_version_in_chunks_and_closes_its_body() -> None:
    reader, transport = _reader(s3_ok(_get_headers(), DATA))
    digest = _hash(reader, len(DATA))
    (sent,) = transport.sent
    assert sent.method == "GET" and sent.key == KEY and sent.query == {"versionId": [VERSION]}
    assert sent.headers["x-amz-expected-bucket-owner"] == OWNER
    assert "x-amz-checksum-mode" not in sent.headers
    assert "range" not in sent.headers
    assert digest.sha256 == hashlib.sha256(DATA).hexdigest()
    assert transport.bodies[0].closed


def test_the_client_returns_stored_bytes_unchecked_so_registration_finds_the_mismatch() -> None:
    wrong = base64.b64encode(zlib.crc32(b"other").to_bytes(4, "big")).decode()
    headers = _get_headers(**{"x-amz-checksum-crc32": wrong, "x-amz-checksum-type": "FULL_OBJECT"})
    reader, _ = _reader(s3_ok(headers, DATA))
    checksum = S3Checksum("CRC32", "FULL_OBJECT", wrong)
    assert agreement(checksum, _hash(reader, len(DATA), checksum)) is Agreement.MISMATCH


def test_a_body_that_ends_early_is_retried_and_its_body_closed() -> None:
    reader, transport = _reader(s3_ok(_get_headers(len(DATA) + 5), DATA))
    with pytest.raises(ReadUnavailable):
        _hash(reader, len(DATA) + 5)
    assert transport.bodies[0].closed


def test_a_body_longer_than_head_reported_is_an_incomplete_read() -> None:
    reader, transport = _reader(s3_ok(_get_headers(), DATA))
    with pytest.raises(IncompleteRead):
        _hash(reader, len(DATA) - 3)
    assert transport.bodies[0].closed


@pytest.mark.parametrize("answered", ["IYV3p45BT0ac8hjHanotherversion", None])
def test_a_head_that_does_not_confirm_the_version_is_refused(answered: str | None) -> None:
    headers = _head_headers()
    if answered is None:
        del headers["x-amz-version-id"]
    else:
        headers["x-amz-version-id"] = answered
    reader, _ = _reader(s3_ok(headers))
    with pytest.raises(ReadUnavailable, match="version"):
        reader.head(LOCATION, OWNER)


@pytest.mark.parametrize("answered", ["IYV3p45BT0ac8hjHanotherversion", None])
def test_a_stream_that_does_not_confirm_the_version_is_closed_unread(answered: str | None) -> None:
    reader, transport = _reader(s3_ok(_unconfirmed(answered), DATA))
    with pytest.raises(ReadUnavailable, match="version"):
        reader.stream(LOCATION, OWNER, 8)
    (body,) = transport.bodies
    assert body.closed and body.unread


@pytest.mark.parametrize("answered", ["IYV3p45BT0ac8hjHanotherversion", None])
def test_a_diagnostic_get_that_does_not_confirm_the_version_is_closed_unread(
    answered: str | None,
) -> None:
    reader, transport = _reader(s3_status(404), s3_ok(_unconfirmed(answered), DATA))
    with pytest.raises(ReadUnavailable):
        reader.head(LOCATION, OWNER)
    _, get_body = transport.bodies
    assert get_body.closed and get_body.unread
