"""Fixtures for the agent's tests, which need the optional agent dependencies.

Without them these tests are skipped, unless REQUIRE_AGENT_TESTS is set, as in the agent CI
job, where a missing dependency is an error. Every test runs with the network blocked:
any attempt to resolve a name or open a socket, from any thread, is recorded and fails the
test. Tracing is switched on in the environment for every test, so a test passes only if
the agent keeps it off by itself.
"""

import os
import socket
import sys
from pathlib import Path

import pytest

if not os.environ.get("REQUIRE_AGENT_TESTS"):
    pytest.importorskip("langgraph")
    pytest.importorskip("langchain_core")

sys.path.insert(0, str(Path(__file__).parents[1] / "analyst"))

from analyst_inputs import Inputs
from offline import (
    ATTEMPTS,
    TRACERS,
    TRACING_ENVIRONMENT,
    RecordedSocket,
    no_lookup,
    refuse_tracer,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch):
    ATTEMPTS.clear()
    monkeypatch.setattr(socket, "socket", RecordedSocket)
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    yield ATTEMPTS
    assert ATTEMPTS == [], f"network access was attempted: {ATTEMPTS}"


@pytest.fixture(autouse=True)
def tracing_requested(monkeypatch: pytest.MonkeyPatch):
    from langchain_core.tracers import langchain as tracers

    TRACERS.clear()
    # Refused before any client or background sender exists, so a leak fails the test
    # at once instead of leaving a sender retrying when the process exits.
    monkeypatch.setattr(tracers.LangChainTracer, "__init__", refuse_tracer)
    for name, value in TRACING_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    yield TRACERS
    assert TRACERS == [], "tracing was attempted"


@pytest.fixture(scope="session")
def inputs(tmp_path_factory: pytest.TempPathFactory) -> Inputs:
    return Inputs(tmp_path_factory.mktemp("agent-inputs"))
