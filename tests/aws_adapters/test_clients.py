"""The boto3 clients: their configuration, and that building them sends nothing.

A full registration then runs through both real clients, answered offline, from the
documented S3 event to the conditional write of the registration.
"""

import base64
import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from aws_support import Transport, dynamodb_ok, no_null_or_empty, s3_ok

from ai_cost_intelligence.ingestion.memory import FixedBudget, FixedClock
from ai_cost_intelligence.ingestion.protocols import ReadUnavailable
from ai_cost_intelligence.ingestion.registration import Outcome, Services, Settings, register
from ai_cost_intelligence.ingestion.routes import load_routes
from ai_cost_intelligence.storage import clients, timing
from ai_cost_intelligence.storage.attributes import item_from_wire

SAMPLES = Path(__file__).parents[1] / "fixtures" / "source-samples" / "s3-eventbridge"


@pytest.mark.parametrize(
    ("build", "connect", "read", "attempts"),
    [
        (clients.s3_client, 2, 5, 2),
        (clients.dynamodb_client, 2, 4, 2),
    ],
)
def test_each_client_has_explicit_timeouts_bounded_retries_and_no_checksum_validation(
    build, connect: int, read: int, attempts: int
) -> None:
    client = build("eu-central-1")
    config = client.meta.config
    assert (config.connect_timeout, config.read_timeout) == (connect, read)
    assert config.retries == {"mode": "standard", "total_max_attempts": attempts}
    assert config.response_checksum_validation == "when_required"
    assert config.request_checksum_calculation == "when_required"
    assert client.meta.region_name == "eu-central-1"
    assert "127.0.0.1" not in client.meta.endpoint_url
    assert client.meta.endpoint_url.endswith("eu-central-1.amazonaws.com")


@pytest.mark.parametrize("build", [clients.s3_client, clients.dynamodb_client])
def test_building_a_client_resolves_credentials_from_the_standard_chain(build) -> None:
    """Credentials are looked up while the client is built, here from the environment the
    tests set, before any request; nothing is sent and nothing is contacted."""
    client = build("eu-central-1")
    credentials = client._request_signer._credentials
    assert credentials is not None
    assert credentials.access_key == "AKIATESTNOTAREALKEY0"
    assert credentials.method == "env"


def test_the_timing_model_uses_botocore_s_own_backoff_limits() -> None:
    from botocore.retries.standard import ExponentialBackoff

    assert ExponentialBackoff._MAX_BACKOFF == timing.MAX_BACKOFF_SECONDS
    assert ExponentialBackoff._RETRY_AFTER_MAX_ADDITIONAL == timing.RETRY_AFTER_EXTRA_SECONDS
    base = ExponentialBackoff._DEFAULT_BACKOFF_CONFIG["throttling_base_scale"]
    assert base == timing.THROTTLING_BASE_SECONDS
    configs = [
        ExponentialBackoff._DEFAULT_BACKOFF_CONFIG,
        *ExponentialBackoff._SERVICE_BACKOFF_CONFIG.values(),
    ]
    assert max(scale for config in configs for scale in config.values()) == base


def test_building_the_reader_and_registry_sends_nothing() -> None:
    reader = clients.s3_reader("us-east-1")
    registry = clients.dynamodb_registry("registrations", "us-east-1")
    s3 = Transport(reader._client)
    dynamodb = Transport(registry._client)
    assert s3.sent == [] and dynamodb.sent == []


@pytest.mark.parametrize("region", ["", None])
def test_a_region_is_required(region) -> None:
    with pytest.raises(ValueError):
        clients.s3_reader(region)
    with pytest.raises(ValueError):
        clients.dynamodb_registry("registrations", region)


def test_importing_the_clients_module_creates_no_session_or_client() -> None:
    script = """
import boto3
from ai_cost_intelligence.storage import clients
print(boto3.DEFAULT_SESSION is None)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"


ROUTES = {
    "schema": "registration-routes/v1",
    "buckets": [{"name": "amzn-s3-demo-bucket1", "owner_account": "111122223333"}],
    "routes": [
        {
            "route_id": "gateway-payloads",
            "bucket": "amzn-s3-demo-bucket1",
            "key_prefix": "gateway/",
            "source_profile": "litellm-standard-logging-payload/1.111.1",
            "layout": "unbatched",
            "scope": {"kind": "gateway_namespace", "namespace": "gateway-production"},
        }
    ],
}


DATA = b'{"id": "payload-0001"}'
ETAG = hashlib.md5(DATA, usedforsecurity=False).hexdigest()


def _event() -> dict:
    event = json.loads((SAMPLES / "aws-docs-object-created.json").read_text("utf-8"))
    event = copy.deepcopy(event)
    detail = event["detail"]["object"]
    detail["key"] = "gateway/2026/11/03/payload-0001.json"
    detail["size"] = len(DATA)
    detail["etag"] = ETAG
    return event


def _head_answer(version: str, **extra: str) -> tuple[int, dict, bytes]:
    return s3_ok(
        {
            "content-length": str(len(DATA)),
            "etag": f'"{ETAG}"',
            "last-modified": "Tue, 03 Nov 2026 10:15:00 GMT",
            "x-amz-version-id": version,
            **extra,
        }
    )


def _wired(*s3_answers: object, dynamodb_answers: tuple = ()) -> tuple:
    reader = clients.s3_reader("us-east-1")
    registry = clients.dynamodb_registry("registrations", "us-east-1")
    s3 = Transport(reader._client, *s3_answers)
    dynamodb = Transport(registry._client, *dynamodb_answers)
    services = Services(
        routes=load_routes(json.dumps(ROUTES).encode()),
        reader=reader,
        registry=registry,
        clock=FixedClock(),
        budget=FixedBudget(),
        settings=Settings(handler_version="test"),
    )
    return services, s3, dynamodb


def test_a_documented_event_registers_through_both_real_clients() -> None:
    event = _event()
    detail = event["detail"]["object"]
    bucket = event["detail"]["bucket"]["name"]
    data, etag = DATA, ETAG
    version = detail["version-id"]
    services, s3, dynamodb = _wired(
        _head_answer(version),
        s3_ok({"content-length": str(len(data)), "x-amz-version-id": version}, data),
        dynamodb_answers=(dynamodb_ok(),),
    )

    result = register(event, services)

    assert result.outcome is Outcome.REGISTERED
    head, get = s3.sent
    assert (head.method, get.method) == ("HEAD", "GET")
    assert head.host.startswith(bucket) and head.key == detail["key"]
    assert head.query == get.query == {"versionId": [detail["version-id"]]}
    (put,) = dynamodb.sent
    item = put.json["Item"]
    assert put.json["ConditionExpression"] == "attribute_not_exists(#n0)"
    assert item["object_id"] == {"S": result.object_id}
    assert item["content_sha256"] == {"S": hashlib.sha256(data).hexdigest()}
    assert item["s3_etag"] == {"S": etag}
    assert item["processing_state"] == {"S": "registered"}
    assert item["review_hold"] == {"BOOL": False}
    assert item["conflicts"] == {"M": {}} and item["repairs"] == {"M": {}}
    assert no_null_or_empty(put.json)


@pytest.mark.parametrize("answered", ["IYV3p45BT0ac8hjHanotherversion", None])
def test_bytes_from_an_unconfirmed_version_never_reach_the_registry(answered) -> None:
    """The notification fails and is retried: the body is closed unread, and no request
    reaches DynamoDB, so no digest of those bytes is stored."""
    event = _event()
    version = event["detail"]["object"]["version-id"]
    get_headers = {"content-length": str(len(DATA))}
    if answered is not None:
        get_headers["x-amz-version-id"] = answered
    services, s3, dynamodb = _wired(_head_answer(version), s3_ok(get_headers, DATA))
    with pytest.raises(ReadUnavailable):
        register(event, services)
    assert [sent.method for sent in s3.sent] == ["HEAD", "GET"]
    _, body = s3.bodies
    assert body.closed and body.unread
    assert dynamodb.sent == []


def _register_with_head(**head_headers: str) -> dict:
    """Register through both real clients, `HeadObject` answering with `head_headers` too,
    and return the item the registration write sent, as plain values."""
    event = _event()
    version = event["detail"]["object"]["version-id"]
    services, _, dynamodb = _wired(
        _head_answer(version, **head_headers),
        s3_ok({"content-length": str(len(DATA)), "x-amz-version-id": version}, DATA),
        dynamodb_answers=(dynamodb_ok(),),
    )
    assert register(event, services).outcome is Outcome.REGISTERED
    (put,) = dynamodb.sent
    return item_from_wire(put.json["Item"])


@pytest.mark.parametrize("algorithm", ["SHA512", "MD5", "XXHASH64", "XXHASH3", "XXHASH128"])
def test_a_checksum_registration_cannot_compute_is_recorded_from_the_wire(algorithm) -> None:
    item = _register_with_head(
        **{f"x-amz-checksum-{algorithm.lower()}": "dmFsdWU=", "x-amz-checksum-type": "COMPOSITE"}
    )
    assert item["s3_checksum"] == {
        "algorithm": algorithm,
        "type": "COMPOSITE",
        "value": "dmFsdWU=",
        "provenance": "s3:HeadObject",
    }
    assert item["s3_checksum_agreement"] == "not_comparable"
    assert item["review_hold"] is False


def test_a_wrong_sha256_beside_a_sha512_on_the_wire_holds_the_registration() -> None:
    wrong = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    item = _register_with_head(
        **{
            "x-amz-checksum-sha256": wrong,
            "x-amz-checksum-sha512": "c2hhNTEy",
            "x-amz-checksum-type": "FULL_OBJECT",
        }
    )
    assert "s3_checksum" not in item
    assert item["s3_checksum_reason"] == "ambiguous_checksum"
    assert item["review_hold"] is True
    (record,) = item["conflicts"].values()
    assert json.loads(record["observed"])["reported"] == {"SHA256": wrong, "SHA512": "c2hhNTEy"}


# Synthetic compatibility cases: `x-amz-checksum-future` stands for an algorithm S3 might
# add after the pinned SDK, not for anything AWS is known to send.


def test_an_algorithm_the_sdk_does_not_parse_registers_as_unsupported() -> None:
    item = _register_with_head(
        **{"x-amz-checksum-future": "ZnV0dXJl", "x-amz-checksum-type": "FULL_OBJECT"}
    )
    assert "s3_checksum" not in item
    assert item["s3_checksum_reason"] == "unsupported_checksum"
    assert item["review_hold"] is False and item["conflicts"] == {}


def test_an_algorithm_the_sdk_does_not_parse_beside_a_matching_sha256_holds() -> None:
    matching = base64.b64encode(hashlib.sha256(DATA).digest()).decode()
    item = _register_with_head(
        **{
            "x-amz-checksum-future": "ZnV0dXJl",
            "x-amz-checksum-sha256": matching,
            "x-amz-checksum-type": "FULL_OBJECT",
        }
    )
    assert "s3_checksum" not in item
    assert item["s3_checksum_reason"] == "ambiguous_checksum"
    assert item["review_hold"] is True
    (record,) = item["conflicts"].values()
    assert json.loads(record["observed"])["reported"] == {"FUTURE": "ZnV0dXJl", "SHA256": matching}


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, "not_reported"),
        ({"x-amz-checksum-sha256": "dmFsdWU="}, "incomplete_checksum"),
        (
            {"x-amz-checksum-sha256": "dmFsdWU=", "x-amz-checksum-type": "PARTIAL"},
            "unsupported_checksum",
        ),
    ],
)
def test_each_unrecorded_checksum_on_the_wire_keeps_its_reason(headers, reason) -> None:
    item = _register_with_head(**headers)
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == reason
    assert item["review_hold"] is False
