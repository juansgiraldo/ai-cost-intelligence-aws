"""The repair and digest-completion Lambda functions, end to end through the real boto3
clients, offline.

The registration each request names is built by registering a version in memory, and the
DynamoDB stand-in answers `GetItem` with it on the wire, so the functions read, decide and
write exactly as they would on AWS.
"""

import copy
import hashlib
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

import pytest
from aws_support import Transport, dynamodb_error, dynamodb_ok, s3_ok

from ai_cost_intelligence.entrypoints.aws_lambda import operate_registration as function
from ai_cost_intelligence.ingestion.memory import (
    FixedBudget,
    FixedClock,
    MemoryReader,
    MemoryRegistry,
    StoredObject,
)
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Item
from ai_cost_intelligence.ingestion.registration import Services, Settings, register
from ai_cost_intelligence.ingestion.repair import repair_registration
from ai_cost_intelligence.ingestion.routes import load_routes
from ai_cost_intelligence.storage import timing
from ai_cost_intelligence.storage.attributes import item_to_wire

SAMPLES = Path(__file__).parents[1] / "fixtures" / "source-samples" / "s3-eventbridge"
BUCKET = "amzn-s3-demo-bucket1"
OWNER = "111122223333"
TABLE = "private-registry-7731"
KEY = "gateway/2026/11/03/payload-0001.json"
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
OPERATION_ID = "repair-2026-12-22.1"
REASON = "Version restored by the bucket owner \u2014 ticket OPS-118"
PRIVATE = (BUCKET, OWNER, TABLE, KEY, "gateway/", "OPS-118", DATA.decode())


class Context:
    def __init__(self, remaining_ms: int = 600_000) -> None:
        self.remaining_ms = remaining_ms
        self.aws_request_id = "c0ffee00-0000-4000-8000-000000000002"

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps(ROUTES), "utf-8")
    monkeypatch.setenv("REGISTRATION_TABLE", TABLE)
    monkeypatch.setenv("REGISTRATION_ROUTES_FILE", str(routes))
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(function, "_wiring", None)
    return routes


# Registrations, built in memory as registration itself would write them


def _event() -> dict[str, Any]:
    event = copy.deepcopy(json.loads((SAMPLES / "aws-docs-object-created.json").read_text()))
    event["detail"]["object"].update({"key": KEY, "size": len(DATA), "etag": ETAG})
    return event


def _location() -> ObjectLocation:
    detail = _event()["detail"]
    return ObjectLocation(BUCKET, KEY, detail["object"]["version-id"])


def _services(reader: MemoryReader, registry: MemoryRegistry, **changes: Any) -> Services:
    values: dict[str, Any] = {
        "routes": load_routes(json.dumps(ROUTES).encode()),
        "reader": reader,
        "registry": registry,
        "clock": FixedClock(),
        "budget": FixedBudget(),
        "settings": Settings(handler_version="test"),
    }
    values.update(changes)
    return Services(**values)


def _stored() -> MemoryReader:
    reader = MemoryReader()
    reader.add(_location(), StoredObject(DATA, etag=ETAG), OWNER)
    return reader


def _unreadable() -> tuple[str, Item]:
    """A registration of a version S3 reported missing."""
    registry = MemoryRegistry()
    result = register(_event(), _services(MemoryReader(), registry))
    item = registry.get(str(result.object_id))
    assert item is not None and item["processing_state"] == "unreadable"
    return str(result.object_id), item


def _repaired(object_id: str, item: Item) -> Item:
    """The same registration after this test's repair applied."""
    registry = MemoryRegistry()
    assert registry.put_new(item) is None
    repair_registration(object_id, REASON, OPERATION_ID, _services(_stored(), registry))
    repaired = registry.get(object_id)
    assert repaired is not None and repaired["processing_state"] == "registered"
    return repaired


def _deferred() -> tuple[str, Item]:
    registry = MemoryRegistry()
    result = register(_event(), _services(_stored(), registry, budget=FixedBudget(0.0)))
    item = registry.get(str(result.object_id))
    assert item is not None and item["digest_state"] == "deferred"
    return str(result.object_id), item


# Answers on the wire


def _found(item: Item) -> tuple:
    return dynamodb_ok({"Item": item_to_wire(item)})


def _head() -> tuple:
    return s3_ok(
        {
            "content-length": str(len(DATA)),
            "etag": f'"{ETAG}"',
            "last-modified": "Tue, 03 Nov 2026 10:15:00 GMT",
            "x-amz-version-id": _location().version_id,
        }
    )


def _get() -> tuple:
    headers = {"content-length": str(len(DATA)), "x-amz-version-id": _location().version_id}
    return s3_ok(headers, DATA)


def _wired(*s3_answers: object, dynamodb_answers: tuple = ()) -> tuple[Transport, Transport]:
    shared = function.wiring()
    s3 = Transport(shared.reader._client, *s3_answers)  # type: ignore[attr-defined]
    dynamodb = Transport(shared.registry._client, *dynamodb_answers)  # type: ignore[attr-defined]
    return s3, dynamodb


def _repair(object_id: str, **changes: object) -> dict[str, object]:
    return {"object_id": object_id, "operation_id": OPERATION_ID, "reason": REASON, **changes}


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert out.endswith("\n") and all(line.startswith("{") for line in lines), out
    return [json.loads(line) for line in lines]


def _strings(value: object) -> list[str]:
    """Every string a DynamoDB request carries, however deeply nested."""
    if isinstance(value, dict):
        return [s for inner in value.values() for s in _strings(inner)]
    if isinstance(value, list):
        return [s for inner in value for s in _strings(inner)]
    return [value] if isinstance(value, str) else []


def _private_values_absent(*texts: str) -> None:
    for text in texts:
        for value in PRIVATE + (REASON,):
            assert value not in text, value


# Repair


def test_a_repair_reads_the_stored_location_and_records_the_reason_unchanged(capsys) -> None:
    object_id, item = _unreadable()
    s3, dynamodb = _wired(_head(), _get(), dynamodb_answers=(_found(item), dynamodb_ok()))

    answer = function.repair(_repair(object_id), Context())
    assert answer == {
        "event": "registration_operation",
        "operation": "repair_registration",
        "outcome": "repaired",
        "object_id": object_id,
        "operation_id": OPERATION_ID,
    }
    get, update = dynamodb.sent
    assert get.target.endswith("GetItem") and get.json["ConsistentRead"] is True
    assert update.target.endswith("UpdateItem")
    assert REASON in _strings(update.json["ExpressionAttributeValues"])
    assert [(sent.method, sent.key) for sent in s3.sent] == [("HEAD", KEY), ("GET", KEY)]
    assert all(sent.query["versionId"] == [_location().version_id] for sent in s3.sent)

    (line,) = _lines(capsys)
    assert {name: line[name] for name in answer} == answer
    assert line["level"] == "INFO" and line["request_id"] == Context().aws_request_id
    _private_values_absent(json.dumps(answer), json.dumps(line))


def test_a_repair_whose_update_answer_was_lost_reports_it_applied(backoff) -> None:
    """The update applied but its answer timed out; the client sent it again, and its
    condition then failed on the operation already recorded, returning the item."""
    from botocore.exceptions import ReadTimeoutError

    object_id, item = _unreadable()
    lost = ReadTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")
    applied = dynamodb_error(
        "ConditionalCheckFailedException", Item=item_to_wire(_repaired(object_id, item))
    )
    s3, dynamodb = _wired(_head(), _get(), dynamodb_answers=(_found(item), lost, applied))

    answer = function.repair(_repair(object_id), Context())
    assert answer["outcome"] == "already_applied"
    _, first, second = dynamodb.sent
    assert first.json == second.json and len(dynamodb.sent) == 3
    assert [sent.method for sent in s3.sent] == ["HEAD", "GET"]


def test_a_repair_that_failed_is_sent_again_unchanged_and_found_applied(backoff, capsys) -> None:
    """Every attempt's answer was lost, so the operator was told the repair failed; it had
    applied, and the same request sent again reads nothing from S3."""
    object_id, item = _unreadable()
    unavailable = dynamodb_error("InternalServerError", 500)
    s3, dynamodb = _wired(
        _head(), _get(), dynamodb_answers=(_found(item), unavailable, unavailable)
    )
    failed = function.repair(_repair(object_id), Context())
    assert (failed["outcome"], failed["reason"], failed["error"]) == (
        "failed",
        "registry_unavailable",
        "RegistryUnavailable",
    )

    s3.sent.clear()
    dynamodb.sent.clear()
    dynamodb.plan(_found(_repaired(object_id, item)))
    again = function.repair(_repair(object_id), Context())
    assert again["outcome"] == "already_applied"
    assert s3.sent == [] and [sent.target.split(".")[-1] for sent in dynamodb.sent] == ["GetItem"]
    _private_values_absent(capsys.readouterr().out)


def test_a_repair_reason_changed_under_an_applied_id_is_refused_after_one_read(capsys) -> None:
    """The applied entry records the first reason; a request under its id with another
    reason reads the item, nothing from S3, writes nothing and quotes neither reason."""
    object_id, item = _unreadable()
    s3, dynamodb = _wired(dynamodb_answers=(_found(_repaired(object_id, item)),))
    changed = "Version restored from the replica \u2014 ticket OPS-119"
    answer = function.repair(_repair(object_id, reason=changed), Context())
    assert (answer["outcome"], answer["reason"]) == ("refused", "operation_id_conflict")
    assert s3.sent == [] and [sent.target.split(".")[-1] for sent in dynamodb.sent] == ["GetItem"]
    out = capsys.readouterr().out
    _private_values_absent(json.dumps(answer), out)
    assert "OPS-119" not in json.dumps(answer) + out


def test_a_refused_repair_reads_only_the_item_and_writes_nothing() -> None:
    object_id, item = _deferred()
    s3, dynamodb = _wired(dynamodb_answers=(_found(item),))
    answer = function.repair(_repair(object_id), Context())
    assert (answer["outcome"], answer["reason"]) == ("refused", "not_unreadable")
    assert s3.sent == [] and len(dynamodb.sent) == 1


def test_a_repair_of_a_registration_that_does_not_exist_is_refused() -> None:
    s3, dynamodb = _wired(dynamodb_answers=(dynamodb_ok(),))
    answer = function.repair(_repair("d" * 64), Context())
    assert (answer["outcome"], answer["reason"]) == ("refused", "not_registered")
    assert s3.sent == [] and len(dynamodb.sent) == 1


@pytest.mark.parametrize(
    "request_",
    [
        {"object_id": "e" * 64, "operation_id": OPERATION_ID},
        {"object_id": KEY, "operation_id": OPERATION_ID, "reason": REASON},
        {"object_id": "e" * 64, "operation_id": OPERATION_ID, "reason": REASON, "bucket": BUCKET},
        {"bucket": BUCKET, "key": KEY, "version_id": "v1", "reason": REASON},
        f'{{"object_id": "{"e" * 64}", "operation_id": "x", "reason": "r"}}',
    ],
)
def test_an_invalid_request_sends_nothing_and_echoes_nothing(capsys, request_) -> None:
    s3, dynamodb = _wired()
    answer = function.repair(request_, Context())
    assert answer["outcome"] == "invalid_request"
    assert set(answer) == {"event", "operation", "outcome", "reason"}
    assert s3.sent == [] and dynamodb.sent == []
    _private_values_absent(json.dumps(answer), capsys.readouterr().out)


def test_a_registry_fault_is_answered_by_its_kind_without_its_text(capsys) -> None:
    """The SDK's error names the table; the answer and the log name only the error's type."""
    object_id, _ = _unreadable()
    s3, dynamodb = _wired(dynamodb_answers=(dynamodb_error("AccessDeniedException"),))
    answer = function.repair(_repair(object_id), Context())
    assert (answer["outcome"], answer["reason"], answer["error"]) == (
        "failed",
        "unexpected_error",
        "ClientError",
    )
    assert s3.sent == [] and len(dynamodb.sent) == 1
    _private_values_absent(json.dumps(answer), capsys.readouterr().out)


def test_an_operation_is_not_started_with_too_little_time_left() -> None:
    s3, dynamodb = _wired()
    margin_ms = int(timing.message_start_allowance() * 1000)
    answer = function.repair(_repair("f" * 64), Context(margin_ms))
    assert (answer["outcome"], answer["reason"]) == (
        "not_started",
        "time_remaining_below_start_margin",
    )
    assert s3.sent == [] and dynamodb.sent == []


# Digest completion


def test_a_deferred_digest_is_completed_in_one_conditional_update(capsys) -> None:
    object_id, item = _deferred()
    s3, dynamodb = _wired(_head(), _get(), dynamodb_answers=(_found(item), dynamodb_ok()))
    request_ = {"object_id": object_id, "operation_id": "complete-1"}

    answer = function.complete_digest(request_, Context())
    assert answer == {
        "event": "registration_operation",
        "operation": "complete_digest",
        "outcome": "completed",
        "object_id": object_id,
        "operation_id": "complete-1",
    }
    _, update = dynamodb.sent
    values = _strings(update.json["ExpressionAttributeValues"])
    assert hashlib.sha256(DATA).hexdigest() in values and "verified" in values
    names = {value: name for name, value in update.json["ExpressionAttributeNames"].items()}
    condition = update.json["ConditionExpression"]
    assert f"attribute_not_exists({names['content_sha256']})" in condition
    assert f"attribute_not_exists({names['repairs']}.{names['complete-1']})" in condition
    assert [sent.method for sent in s3.sent] == ["HEAD", "GET"]
    _private_values_absent(json.dumps(answer), capsys.readouterr().out)


def test_a_completion_request_with_a_reason_is_refused_unread() -> None:
    object_id, _ = _deferred()
    s3, dynamodb = _wired()
    answer = function.complete_digest(
        {"object_id": object_id, "operation_id": "complete-1", "reason": REASON}, Context()
    )
    assert (answer["outcome"], answer["reason"]) == ("invalid_request", "unexpected_field")
    assert s3.sent == [] and dynamodb.sent == []


# Configuration and import


def test_a_refused_configuration_fails_the_invocation_before_the_request_is_read(
    configured, capsys
) -> None:
    configured.write_text(
        json.dumps({**ROUTES, "routes": [{**ROUTES["routes"][0], "bucket": "private-4471"}]}),
        "utf-8",
    )
    with pytest.raises(function.ConfigurationError) as refused:
        function.repair(_repair("a" * 64), Context())
    formatted = "".join(traceback.format_exception(refused.value))
    (line,) = _lines(capsys)
    assert line["event"] == "registration_configuration_refused" and line["level"] == "ERROR"
    for value in ("private-4471", BUCKET, OWNER, REASON):
        assert value not in formatted and value not in json.dumps(line)
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    assert function._wiring is None


@pytest.mark.parametrize("variable", ["REGISTRATION_TABLE", "AWS_REGION"])
def test_a_missing_setting_is_named_and_tried_again(monkeypatch, variable: str) -> None:
    value = os.environ[variable]
    monkeypatch.delenv(variable)
    with pytest.raises(function.ConfigurationError, match=variable):
        function.complete_digest({}, Context())
    monkeypatch.setenv(variable, value)
    _wired()
    assert function.complete_digest({}, Context())["outcome"] == "invalid_request"


def test_importing_the_functions_builds_nothing_and_loads_no_sdk() -> None:
    script = """
import sys
from ai_cost_intelligence.entrypoints.aws_lambda import operate_registration as function
print(function._wiring is None, "boto3" in sys.modules, "botocore" in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "False", "False"]
