"""Fixtures for the AWS adapter tests, which need the optional `aws` dependencies.

Without boto3 these tests are skipped, unless REQUIRE_AWS_TESTS is set, as in the `aws` CI
job, where a missing dependency is an error. Every test runs with dummy credentials only,
no instance metadata, no AWS configuration files and no endpoint taken from the
environment. Any attempt to resolve a name or open a socket is recorded and fails the
test, and retry backoff is recorded instead of slept.
"""

import os
import socket

import pytest

if not os.environ.get("REQUIRE_AWS_TESTS"):
    pytest.importorskip("boto3")

import botocore.endpoint

ATTEMPTS: list[str] = []

AWS_ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIATESTNOTAREALKEY0",
    "AWS_SECRET_ACCESS_KEY": "test-secret-that-must-never-be-printed",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": "/nonexistent/aws-config",
    "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent/aws-credentials",
    # A closed local port: an endpoint taken from the environment would fail at once.
    "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
}


class RecordedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        ATTEMPTS.append(f"socket{args}")
        raise OSError("network access is blocked during AWS adapter tests")


def _no_lookup(*args: object, **kwargs: object) -> list[object]:
    ATTEMPTS.append(f"getaddrinfo{args[:2]}")
    raise OSError("name lookups are blocked during AWS adapter tests")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    for name, value in AWS_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    ATTEMPTS.clear()
    monkeypatch.setattr(socket, "socket", RecordedSocket)
    monkeypatch.setattr(socket, "getaddrinfo", _no_lookup)
    yield
    assert ATTEMPTS == [], f"network access was attempted: {ATTEMPTS}"


@pytest.fixture(autouse=True)
def backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The delays botocore's retries would have slept, recorded instead."""
    delays: list[float] = []
    monkeypatch.setattr(botocore.endpoint.time, "sleep", delays.append)
    return delays
