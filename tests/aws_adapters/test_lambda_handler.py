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
import os
import subprocess
import sys
import traceback
from importlib.metadata import version
from pathlib import Path

import pytest
from aws_support import Transport, dynamodb_error, dynamodb_ok, s3_ok, s3_status

from ai_cost_intelligence.entrypoints.aws_lambda import register_raw_object as function
from ai_cost_intelligence.entrypoints.aws_lambda import runtime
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


def _logged(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    """Each line written, without the time, level and request id every line carries."""
    envelope = ("timestamp", "level", "request_id")
    return [
        {name: value for name, value in line.items() if name not in envelope}
        for line in _lines(capsys)
    ]


def test_a_mixed_batch_registers_what_it_can_and_names_the_rest(capsys, backoff) -> None:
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
    logged = _logged(capsys)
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


def test_an_invocation_that_is_not_an_sqs_batch_fails_whole(capsys) -> None:
    s3, dynamodb = _wired()
    with pytest.raises(BatchRejected):
        function.handler({"Records": [{"eventSource": "aws:sqs"}]}, Context())
    assert _logged(capsys) == [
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
    monkeypatch, capsys, variable: str
) -> None:
    value = os.environ[variable]
    monkeypatch.delenv(variable)
    with pytest.raises(function.ConfigurationError, match=variable):
        function.handler({"Records": []}, Context())
    assert _logged(capsys) == [
        {"event": "registration_configuration_refused", "problem": f"{variable} is not set"}
    ]
    monkeypatch.setenv(variable, value)
    assert function.handler({"Records": []}, Context()) == {"batchItemFailures": []}


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (None, "cannot be read"),
        (b"{}", "does not satisfy the route configuration schema"),
        (b"not json", "is not valid JSON"),
        (b'{"schema": 1, "schema": 2}', "repeats a key"),
        (b'{"schema": 1e999}', "has a number that is not finite"),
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


# What the function writes, as CloudWatch receives it


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    """Every line the function wrote to standard output, each one JSON object on its own."""
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert out.endswith("\n") and all(line.startswith("{") for line in lines), out
    return [json.loads(line) for line in lines]


def test_each_record_is_written_as_one_json_line_at_its_documented_paths(capsys) -> None:
    foreign = _event("gateway/a.json")
    foreign["account"] = "999988887777"
    _wired()
    context = Context()
    context.aws_request_id = "c0ffee00-0000-4000-8000-000000000001"
    function.handler({"Records": [_record(foreign, "m-1")]}, context)
    message, batch = _lines(capsys)
    assert message["event"] == "registration_message"
    assert (message["outcome"], message["reason"]) == ("dropped", "account_not_bucket_owner")
    assert message["acknowledged"] is True and message["message_id"] == "m-1"
    assert batch["event"] == "registration_batch" and batch["records"] == 1
    for line in (message, batch):
        assert line["level"] == "INFO"
        assert line["request_id"] == "c0ffee00-0000-4000-8000-000000000001"
        assert line["timestamp"].endswith("Z")


def test_a_refused_configuration_is_one_json_line_too(capsys, monkeypatch) -> None:
    monkeypatch.delenv("REGISTRATION_TABLE")
    with pytest.raises(function.ConfigurationError):
        function.handler({"Records": []}, Context())
    (line,) = _lines(capsys)
    assert line["event"] == "registration_configuration_refused"
    assert line["level"] == "ERROR" and line["problem"] == "REGISTRATION_TABLE is not set"


# Route configurations that cannot be trusted


PRIVATE_BUCKET = "private-finance-evidence-4471"


def _repeated_owner() -> str:
    text = json.dumps(ROUTES)
    good = f'"owner_account": "{OWNER}"'
    return text.replace(good, f'{good}, "owner_account": "999988887777"', 1)


def test_a_repeated_owner_fails_before_any_request_and_a_corrected_file_recovers(
    configured, capsys
) -> None:
    configured.write_text(_repeated_owner(), "utf-8")
    with pytest.raises(function.ConfigurationError, match="repeats a key"):
        function.handler({"Records": [_record(_event("gateway/a.json"), "m-1")]}, Context())
    assert function._wiring is None

    configured.write_text(json.dumps(ROUTES), "utf-8")
    event = _event("gateway/payload.json")
    version_id = event["detail"]["object"]["version-id"]
    s3, dynamodb = _wired(_head(version_id), _get(version_id), dynamodb_answers=(dynamodb_ok(),))
    assert function.handler({"Records": [_record(event, "m-1")]}, Context()) == {
        "batchItemFailures": []
    }
    assert len(s3.sent) == 2 and len(dynamodb.sent) == 1


@pytest.mark.parametrize(
    "document",
    [
        # A route in a bucket the configuration does not list.
        {**ROUTES, "routes": [{**ROUTES["routes"][0], "bucket": PRIVATE_BUCKET}]},
        # A bucket whose owner is not an account.
        {**ROUTES, "buckets": [{"name": PRIVATE_BUCKET, "owner_account": "not-an-account"}]},
    ],
)
def test_a_refused_configuration_exposes_no_value_from_it(configured, capsys, document) -> None:
    configured.write_text(json.dumps(document), "utf-8")
    with pytest.raises(function.ConfigurationError) as refused:
        function.handler({"Records": []}, Context())
    formatted = "".join(traceback.format_exception(refused.value))
    written = capsys.readouterr().out
    for value in (PRIVATE_BUCKET, OWNER, "not-an-account", "gateway/"):
        assert value not in formatted and value not in written
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    assert "REGISTRATION_ROUTES_FILE" in str(refused.value)


def test_records_are_not_also_passed_to_the_runtime_s_own_handler(capsys) -> None:
    """Lambda's runtime installs its handler on the root logger; a record passed to it too
    would reach CloudWatch a second time, prefixed and no longer one JSON object."""
    seen: list[str] = []

    class Root(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.name)

    root = Root()
    logging.getLogger().addHandler(root)
    try:
        _wired()
        function.handler({"Records": []}, Context())
    finally:
        logging.getLogger().removeHandler(root)
    assert runtime.LOGGER.name not in seen
    assert [line["event"] for line in _lines(capsys)] == ["registration_batch"]
