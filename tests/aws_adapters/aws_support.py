"""Running the real boto3 clients offline: a transport that answers with raw HTTP.

`Transport` takes the place of a client's HTTP session, so serialization, signing,
response parsing, error handling and retries all run as they would against AWS, and
every request is recorded as it would have been sent. Each planned answer is a status,
headers and body bytes, or an exception to raise as the send fails.
"""

import io
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from botocore.awsrequest import AWSResponse


class RawBody:
    """The raw stream behind a response, as urllib3 would hand it to botocore."""

    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)
        self.closed = False

    def read(self, amount: int | None = None) -> bytes:
        return self._stream.read() if amount is None else self._stream.read(amount)

    @property
    def unread(self) -> bool:
        """Whether no byte of the body has been read."""
        return self._stream.tell() == 0

    def stream(self, **_: Any) -> Iterator[bytes]:
        yield self._stream.read()

    def close(self) -> None:
        self.closed = True


class Sent:
    def __init__(self, request: Any) -> None:
        self.method: str = request.method
        self.url: str = request.url
        self.headers = {name.lower(): _text(value) for name, value in request.headers.items()}
        body = request.body
        if hasattr(body, "read"):
            body = body.read()
        self.body: bytes = body if isinstance(body, bytes) else (body or "").encode("utf-8")

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def target(self) -> str:
        return self.headers.get("x-amz-target", "")

    @property
    def host(self) -> str:
        return urlsplit(self.url).netloc

    @property
    def key(self) -> str:
        return unquote(urlsplit(self.url).path.lstrip("/"))

    @property
    def query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.url).query, keep_blank_values=True)


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


class Transport:
    def __init__(self, client: Any, *planned: Any) -> None:
        self.planned = list(planned)
        self.sent: list[Sent] = []
        self.bodies: list[RawBody] = []
        client._endpoint.http_session = self

    def plan(self, *planned: Any) -> None:
        self.planned.extend(planned)

    def send(self, request: Any) -> AWSResponse:
        self.sent.append(Sent(request))
        if not self.planned:
            raise AssertionError("no planned answer for this request")
        planned = self.planned.pop(0)
        if isinstance(planned, BaseException):
            raise planned
        status, headers, body = planned
        raw = RawBody(body)
        self.bodies.append(raw)
        return AWSResponse(request.url, status, headers, raw)

    def close(self) -> None:
        pass


# DynamoDB answers, in its JSON 1.0 protocol.

JSON = {"content-type": "application/x-amz-json-1.0", "x-amzn-requestid": "req-0001"}


def dynamodb_ok(body: dict | None = None) -> tuple[int, dict, bytes]:
    return 200, JSON, json.dumps(body or {}).encode("utf-8")


def dynamodb_error(
    code: str, status: int = 400, *, headers: dict[str, str] | None = None, **members: Any
) -> tuple[int, dict, bytes]:
    body = {"__type": f"com.amazonaws.dynamodb.v20120810#{code}", "message": "detail", **members}
    return status, {**JSON, **(headers or {})}, json.dumps(body).encode("utf-8")


# S3 answers, in its REST XML protocol.


def s3_ok(headers: dict[str, str], body: bytes = b"") -> tuple[int, dict, bytes]:
    return 200, {"x-amz-request-id": "req-0001", **headers}, body


def s3_error(
    code: str, status: int, *, headers: dict[str, str] | None = None
) -> tuple[int, dict, bytes]:
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Error><Code>{code}</Code><Message>detail</Message><RequestId>req-0002</RequestId></Error>"
    ).encode()
    answer = {"content-type": "application/xml", "x-amz-request-id": "req-0002", **(headers or {})}
    return status, answer, body


def s3_status(status: int) -> tuple[int, dict, bytes]:
    """An answer without a body, as S3 gives to every `HeadObject` that fails."""
    return status, {"x-amz-request-id": "req-0003"}, b""


def no_null_or_empty(value: Any) -> bool:
    """Whether a DynamoDB request holds no NULL value and no empty string anywhere."""
    if isinstance(value, dict):
        if "NULL" in value or value.get("S") == "":
            return False
        return all(no_null_or_empty(inner) for inner in value.values())
    if isinstance(value, list):
        return all(no_null_or_empty(inner) for inner in value)
    return True
