"""The boto3 clients: their configuration, and that building them sends nothing.

A full registration then runs through both real clients, answered offline, from the
documented S3 event to the conditional write of the registration.
"""

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from aws_support import Transport, dynamodb_ok, no_null_or_empty, s3_ok

from ai_cost_intelligence.ingestion.memory import FixedBudget, FixedClock
from ai_cost_intelligence.ingestion.registration import Outcome, Services, Settings, register
from ai_cost_intelligence.ingestion.routes import load_routes
from ai_cost_intelligence.storage import clients

SAMPLES = Path(__file__).parents[1] / "fixtures" / "source-samples" / "s3-eventbridge"


@pytest.mark.parametrize(
    ("build", "connect", "read", "attempts"),
    [
        (clients.s3_client, 5, 10, 2),
        (clients.dynamodb_client, 2, 4, 3),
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


def test_the_margin_covers_a_stalled_chunk_and_two_registry_writes() -> None:
    """The arithmetic behind the timeouts: the 60-second margin must cover one chunk read
    that stalls until its read timeout, and two registry writes that use every attempt,
    with botocore's standard backoff of at most 2**attempt seconds between them."""
    write = sum(
        clients.DYNAMODB_CONNECT_TIMEOUT_SECONDS + clients.DYNAMODB_READ_TIMEOUT_SECONDS
        for _ in range(clients.DYNAMODB_MAX_ATTEMPTS)
    ) + sum(2**attempt for attempt in range(clients.DYNAMODB_MAX_ATTEMPTS - 1))
    assert (
        clients.S3_READ_TIMEOUT_SECONDS + 2 * write
        < Settings(handler_version="t").time_margin_seconds
    )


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


def test_a_documented_event_registers_through_both_real_clients() -> None:
    event = json.loads((SAMPLES / "aws-docs-object-created.json").read_text("utf-8"))
    event = copy.deepcopy(event)
    detail = event["detail"]["object"]
    detail["key"] = "gateway/2026/11/03/payload-0001.json"
    data = b'{"id": "payload-0001"}'
    detail["size"] = len(data)
    bucket = event["detail"]["bucket"]["name"]
    reader = clients.s3_reader("us-east-1")
    registry = clients.dynamodb_registry("registrations", "us-east-1")
    etag = hashlib.md5(data, usedforsecurity=False).hexdigest()
    s3 = Transport(
        reader._client,
        s3_ok(
            {
                "content-length": str(len(data)),
                "etag": f'"{etag}"',
                "last-modified": "Tue, 03 Nov 2026 10:15:00 GMT",
                "x-amz-version-id": detail["version-id"],
            }
        ),
        s3_ok({"content-length": str(len(data))}, data),
    )
    dynamodb = Transport(registry._client, dynamodb_ok())
    services = Services(
        routes=load_routes(json.dumps(ROUTES).encode()),
        reader=reader,
        registry=registry,
        clock=FixedClock(),
        budget=FixedBudget(),
        settings=Settings(handler_version="test"),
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
