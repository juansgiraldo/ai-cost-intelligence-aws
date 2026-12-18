"""Check the committed S3 EventBridge examples against what the registration contract says of them.

`docs/raw-object-registration.md` relies on two "Object Created" examples from the S3 User
Guide. These tests pin their digests, so a changed file is noticed, and check every property
the contract and the provenance record state about them. They read the files only: no code in
this repository registers objects yet.
"""

import json
import re
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "tests" / "fixtures" / "source-samples" / "s3-eventbridge"
PUT_OBJECT = "aws-docs-object-created.json"
MULTIPART = "aws-docs-object-created-multipart-upload.json"
DIGESTS = {
    PUT_OBJECT: "255937c459697d721d8ffef90dae8bcbc71edc8f305a8ae8b9e5c64b71ee30ec",
    MULTIPART: "57a4e1dc4d7dcd31702355cafb0da8f4969d98ee5298e2f1a9b7ee68c92f4a8d",
}
DOCUMENTED_REASONS = {"PutObject", "POST Object", "CopyObject", "CompleteMultipartUpload"}


def load(name: str) -> dict[str, Any]:
    document = json.loads((SAMPLES / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_the_folder_holds_exactly_the_two_documented_examples() -> None:
    assert sorted(path.name for path in SAMPLES.iterdir()) == sorted(DIGESTS)


@pytest.mark.parametrize("name", sorted(DIGESTS))
def test_each_example_matches_its_recorded_digest(name: str) -> None:
    data = (SAMPLES / name).read_bytes()
    assert sha256(data).hexdigest() == DIGESTS[name]
    assert data.endswith(b"}\n")
    assert not any(line.endswith((b" ", b"\t")) for line in data.split(b"\n"))


@pytest.mark.parametrize("name", sorted(DIGESTS))
def test_each_example_is_an_object_created_event_registration_could_accept(name: str) -> None:
    event = load(name)
    detail = event["detail"]
    bucket = detail["bucket"]["name"]

    assert event["source"] == "aws.s3"
    assert event["detail-type"] == "Object Created"
    assert re.fullmatch(r"\d{12}", event["account"])
    assert f"arn:aws:s3:::{bucket}" in event["resources"]
    assert re.fullmatch(r"1\.\d+", detail["event-version"])
    assert detail["object"]["key"]
    assert detail["object"]["version-id"] not in ("", "null")
    assert detail["reason"] in DOCUMENTED_REASONS


@pytest.mark.parametrize("name", sorted(DIGESTS))
def test_the_envelope_and_detail_versions_are_not_schema_versions(name: str) -> None:
    event = load(name)
    assert event["version"] == "0"
    assert event["detail"]["version"] == "0"
    assert event["detail"]["event-version"] == "1.3"


def test_the_put_object_example_carries_every_optional_object_fact() -> None:
    detail = load(PUT_OBJECT)["detail"]
    assert detail["reason"] == "PutObject"
    assert set(detail["object"]) == {"key", "size", "etag", "version-id", "sequencer"}
    assert re.fullmatch(r"[0-9a-f]{32}", detail["object"]["etag"])
    assert "aws-generated-tags" in detail["bucket"]


def test_the_multipart_example_shows_a_multipart_etag_and_an_extra_block() -> None:
    detail = load(MULTIPART)["detail"]
    assert detail["reason"] == "CompleteMultipartUpload"
    assert detail["object"]["etag"].endswith("-9")
    assert set(detail["multipart-upload-event-data"]) == {"upload-id"}


def test_the_examples_cannot_show_whether_keys_are_url_encoded() -> None:
    for name in DIGESTS:
        key = load(name)["detail"]["object"]["key"]
        assert re.fullmatch(r"[A-Za-z0-9-]+", key)


@pytest.mark.parametrize(
    "path",
    ["tests/fixtures/source-samples/README.md", "THIRD-PARTY-NOTICES.md"],
)
def test_each_example_is_listed_with_its_provenance(path: str) -> None:
    text = (ROOT / path).read_text(encoding="utf-8")
    for name in DIGESTS:
        assert f"s3-eventbridge/{name}" in text
