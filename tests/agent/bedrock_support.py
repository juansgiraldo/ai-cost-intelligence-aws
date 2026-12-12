"""Running the Bedrock adapter offline: stubbed responses and a transport that sends nothing.

A test builds the real adapter from a checked configuration and connects it with dummy
credentials, so the real botocore client exists. Responses then come either from botocore's
Stubber, which hands the client a parsed response, or from `Transport`, which stands in for
the HTTP session and hands it raw bytes, so parsing, retry handling and the adapter's checks
on the raw body all run. Every request the client makes is recorded where the test can read
it: the parameters it would serialize, or the request the transport was given.
"""

import json
from collections.abc import Iterator
from typing import Any, Self

import pytest
from botocore import exceptions as aws
from botocore.awsrequest import AWSResponse
from botocore.stub import Stubber

from ai_cost_intelligence.analyst.providers.bedrock import BedrockChoice
from ai_cost_intelligence.analyst.providers.bedrock_config import configure

SONNET = "us.anthropic.claude-sonnet-4-6"
HAIKU = "ca.anthropic.claude-haiku-5-5"
AWS_ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIATESTNOTAREALKEY0",
    "AWS_SECRET_ACCESS_KEY": "test-secret-that-must-never-be-printed",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": "/nonexistent/aws-config",
    "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent/aws-credentials",
}


def clean_aws_environment(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """Only dummy credentials, no metadata service and no configuration files."""
    import os

    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    for name, value in {**AWS_ENVIRONMENT, **values}.items():
        monkeypatch.setenv(name, value)


def connected(model: str = SONNET, region: str = "us-east-1", base: str | None = None):
    choice = BedrockChoice(configure(model, region, base))
    choice.connect()
    return choice


def response(*content: dict[str, Any], stop: str = "end_turn", tokens=(100, 20)) -> dict:
    """A Converse response, as botocore returns it parsed."""
    return {
        "output": {"message": {"role": "assistant", "content": list(content)}},
        "stopReason": stop,
        "usage": {
            "inputTokens": tokens[0],
            "outputTokens": tokens[1],
            "totalTokens": tokens[0] + tokens[1],
        },
        "metrics": {"latencyMs": 5},
    }


def text(value: str) -> dict[str, Any]:
    return {"text": value}


def use(name: str, arguments: dict[str, Any] | None = None, identifier: str = "") -> dict:
    return {
        "toolUse": {
            "toolUseId": identifier or f"tooluse_{name}",
            "name": name,
            "input": {} if arguments is None else arguments,
        }
    }


def calls_answer(*content: dict[str, Any]) -> dict:
    return response(*content, stop="tool_use")


class Stubbed:
    """The client's responses from botocore's Stubber, with each request's parameters."""

    def __init__(self, choice: BedrockChoice) -> None:
        self.client = choice.client
        self.stubber = Stubber(self.client)
        self.params: list[dict[str, Any]] = []
        self.client.meta.events.register(
            "before-parameter-build.bedrock-runtime.Converse",
            lambda params, **_: self.params.append(json.loads(json.dumps(params, default=str))),
        )

    def respond(self, *responses: dict) -> Self:
        for planned in responses:
            self.stubber.add_response("converse", planned)
        return self

    def fail(self, code: str, status: int, message: str = "detail") -> Self:
        self.stubber.add_client_error(
            "converse",
            service_error_code=code,
            service_message=message,
            http_status_code=status,
            response_meta={"RequestId": "req-0001"},
        )
        return self

    def __enter__(self) -> Self:
        self.stubber.activate()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stubber.deactivate()


class _Raw:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def stream(self, **_: Any) -> Iterator[bytes]:
        yield self.body


class Transport:
    """Stands in for the client's HTTP session. Each planned answer is raw HTTP: a status,
    headers and body bytes, or an exception to raise as the send fails."""

    def __init__(self, client: Any, *planned: Any) -> None:
        self.planned = list(planned)
        self.sent: list[dict[str, Any]] = []
        client._endpoint.http_session = self

    def send(self, request: Any) -> AWSResponse:
        body = request.body.decode("utf-8") if isinstance(request.body, bytes) else request.body
        self.sent.append(json.loads(body))
        planned = self.planned.pop(0) if self.planned else None
        if planned is None:
            raise AssertionError("no planned answer for this request")
        if isinstance(planned, BaseException):
            raise planned
        if isinstance(planned, type) and issubclass(planned, aws.BotoCoreError):
            raise planned(endpoint_url=request.url)
        status, headers, body = planned
        headers = {"content-type": "application/json", **headers}
        return AWSResponse(request.url, status, headers, _Raw(body))


def ok(parsed: dict) -> tuple[int, dict, bytes]:
    return 200, {}, json.dumps(parsed).encode("utf-8")


def raw(body: bytes | str, status: int = 200) -> tuple[int, dict, bytes]:
    return status, {}, body.encode("utf-8") if isinstance(body, str) else body


def error(code: str, status: int, message: str = "detail") -> tuple[int, dict, bytes]:
    headers = {
        "x-amzn-errortype": f"{code}:http://internal.amazon.com/coral/",
        "x-amzn-requestid": "req-0002",
    }
    return status, headers, json.dumps({"message": message}).encode("utf-8")
