"""The registration Lambda function, end to end through the real boto3 clients, offline.

The handler is configured through its environment as Lambda would configure it, builds
its clients itself, and each client's HTTP session is then replaced by a stand-in that
answers with raw HTTP, so the SQS batch, the EventBridge bodies, the S3 reads and the
DynamoDB writes all take the path they would on AWS.
"""

import copy
import hashlib
import json
import logging
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from aws_support import Transport, dynamodb_error, dynamodb_ok, s3_ok, s3_status

from ai_cost_intelligence.entrypoints.aws_lambda import register_raw_object as function
from ai_cost_intelligence.ingestion.batch import BatchRejected
from ai_cost_intelligence.storage import timing

SAMPLES = Path(__file__).parents[1] / "fixtures" / "source-samples" / "s3-eventbridge"
BUCKET = "amzn-s3-demo-bucket1"
OWNER = "111122223333"
TABLE = "registrations"
ROUTES = {
    "schema": "registration-routes/v1",
    "buckets": [{"name": BUCKET, "owner_account": OWNER}],
    "routes": [
        {
            "route_id": "gateway-payloads",
            "bucket": BUCKET,
            "key_prefix": "gateway/",
            "source_profile": "litellm-standard-logging-payload/1.111.1",
            "layout": "unbatched",
            "scope": {"kind": "gateway_namespace", "namespace": "gateway-production"},
        }
    ],
}
DATA = b'{"id": "payload-0001"}'
ETAG = hashlib.md5(DATA, usedforsecurity=False).hexdigest()


class Context:
    """The part of Lambda's context object the function reads."""

    def __init__(self, remaining_ms: int = 170_000) -> None:
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The function's environment, and a fresh execution environment for each test."""
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps(ROUTES), "utf-8")
    monkeypatch.setenv("REGISTRATION_TABLE", TABLE)
    monkeypatch.setenv("REGISTRATION_ROUTES_FILE", str(routes))
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(function, "_wiring", None)
    return routes


def _event(key: str) -> dict:
    event = copy.deepcopy(json.loads((SAMPLES / "aws-docs-object-created.json").read_text()))
    detail = event["detail"]["object"]
    detail.update({"key": key, "size": len(DATA), "etag": ETAG})
    return event


def _record(body: object, message_id: str) -> dict:
    return {
        "messageId": message_id,
        "receiptHandle": f"receipt-{message_id}",
        "body": json.dumps(body) if not isinstance(body, str) else body,
        "attributes": {"ApproximateReceiveCount": "1"},
        "messageAttributes": {},
        "eventSource": "aws:sqs",
        "eventSourceARN": "arn:aws:sqs:us-east-1:111122223333:registration",
        "awsRegion": "us-east-1",
    }


def _wired(*s3_answers: object, dynamodb_answers: tuple = ()) -> tuple[Transport, Transport]:
    shared = function.wiring()
    s3 = Transport(shared.reader._client, *s3_answers)  # type: ignore[attr-defined]
    dynamodb = Transport(shared.registry._client, *dynamodb_answers)  # type: ignore[attr-defined]
    return s3, dynamodb


def _head(version_id: str) -> tuple:
    return s3_ok(
        {
            "content-length": str(len(DATA)),
            "etag": f'"{ETAG}"',
            "last-modified": "Tue, 03 Nov 2026 10:15:00 GMT",
            "x-amz-version-id": version_id,
        }
    )


def _get(version_id: str) -> tuple:
    return s3_ok({"content-length": str(len(DATA)), "x-amz-version-id": version_id}, DATA)


def _logged(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == function.__name__
    ]


def test_a_mixed_batch_registers_what_it_can_and_names_the_rest(caplog, backoff) -> None:
    caplog.set_level(logging.INFO, logger=function.__name__)
    good, slow = _event("gateway/2026/11/03/payload-0001.json"), _event("gateway/slow.json")
    version_id = good["detail"]["object"]["version-id"]
    s3, dynamodb = _wired(
        _head(version_id),
        _get(version_id),
        s3_status(503),
        s3_status(503),
        dynamodb_answers=(dynamodb_ok(),),
    )
    batch = {
        "Records": [
            _record(good, "m-1"),
            _record(slow, "m-2"),
            _record("{not json", "m-3"),
        ]
    }

    response = function.handler(batch, Context())

    assert response == {"batchItemFailures": [{"itemIdentifier": "m-2"}, {"itemIdentifier": "m-3"}]}
    assert [sent.method for sent in s3.sent] == ["HEAD", "GET", "HEAD", "HEAD"]
    assert len(backoff) == 1
    (put,) = dynamodb.sent
    item = put.json["Item"]
    assert item["processing_state"] == {"S": "registered"}
    assert item["handler_version"] == {"S": version("ai-cost-intelligence-aws")}
    logged = _logged(caplog)
    assert [(r.get("message_id"), r.get("outcome"), r.get("reason")) for r in logged] == [
        ("m-1", "registered", None),
        ("m-2", "failed", "read_unavailable"),
        ("m-3", "failed", "malformed_message"),
        (None, None, None),
    ]
    assert logged[-1]["event"] == "registration_batch" and logged[-1]["retried_message_ids"] == 2
    text = json.dumps(logged)
    for secret in ("payload-0001", "slow.json", "gateway/", DATA.decode()):
        assert secret not in text


def test_a_throttled_registry_write_retries_only_its_message(backoff) -> None:
    first, second = _event("gateway/a.json"), _event("gateway/b.json")
    version_id = first["detail"]["object"]["version-id"]
    throttled = dynamodb_error("ProvisionedThroughputExceededException")
    _, dynamodb = _wired(
        _head(version_id),
        _get(version_id),
        _head(version_id),
        _get(version_id),
        dynamodb_answers=(throttled, throttled, dynamodb_ok()),
    )
    response = function.handler(
        {"Records": [_record(first, "m-1"), _record(second, "m-2")]}, Context()
    )
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    assert len(dynamodb.sent) == 3


def test_messages_are_not_started_when_too_little_time_remains() -> None:
    s3, dynamodb = _wired()
    event = _event("gateway/a.json")
    margin_ms = int(timing.message_start_allowance() * 1000)
    response = function.handler(
        {"Records": [_record(event, "m-1"), _record(event, "m-2")]}, Context(margin_ms)
    )
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}, {"itemIdentifier": "m-2"}]}
    assert s3.sent == [] and dynamodb.sent == []


def test_the_start_margin_is_the_modeled_allowance_for_one_message() -> None:
    shared = function.wiring()
    assert shared.start_margin_seconds == timing.message_start_allowance() == 76
    assert shared.start_margin_seconds >= shared.settings.time_margin_seconds


def test_an_invocation_that_is_not_an_sqs_batch_fails_whole(caplog) -> None:
    caplog.set_level(logging.INFO, logger=function.__name__)
    s3, dynamodb = _wired()
    with pytest.raises(BatchRejected):
        function.handler({"Records": [{"eventSource": "aws:sqs"}]}, Context())
    assert _logged(caplog) == [
        {"event": "registration_batch_refused", "reason": "missing_message_id"}
    ]
    assert s3.sent == [] and dynamodb.sent == []


def test_the_clients_are_built_once_per_execution_environment() -> None:
    first = function.wiring()
    _wired()
    function.handler({"Records": []}, Context())
    assert function.wiring() is first


@pytest.mark.parametrize(
    "variable", ["REGISTRATION_TABLE", "REGISTRATION_ROUTES_FILE", "AWS_REGION"]
)
def test_a_missing_setting_fails_the_invocation_and_is_tried_again(
    monkeypatch, caplog, variable: str
) -> None:
    caplog.set_level(logging.INFO, logger=function.__name__)
    value = function.os.environ[variable]
    monkeypatch.delenv(variable)
    with pytest.raises(function.ConfigurationError, match=variable):
        function.handler({"Records": []}, Context())
    assert _logged(caplog) == [
        {"event": "registration_configuration_refused", "problem": f"{variable} is not set"}
    ]
    monkeypatch.setenv(variable, value)
    assert function.handler({"Records": []}, Context()) == {"batchItemFailures": []}


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (None, "cannot be read"),
        (b"{}", "is not a route configuration"),
        (b"not json", "is not a route configuration"),
    ],
)
def test_routes_that_cannot_be_read_fail_the_invocation(configured, content, problem) -> None:
    if content is None:
        configured.unlink()
    else:
        configured.write_bytes(content)
    with pytest.raises(function.ConfigurationError, match=problem):
        function.handler({"Records": []}, Context())
    assert function._wiring is None


def test_importing_the_function_builds_nothing_and_loads_no_sdk() -> None:
    script = """
import sys
from ai_cost_intelligence.entrypoints.aws_lambda import register_raw_object as function
print(function._wiring is None, "boto3" in sys.modules, "botocore" in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "False", "False"]
