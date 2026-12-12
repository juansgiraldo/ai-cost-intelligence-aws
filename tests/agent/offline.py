"""Network and tracing guards for the agent's tests, in the test process and its children.

Any attempt to resolve a name or open a socket is recorded and refused, and so is any
attempt to build a LangSmith tracer, before a client or a background sender exists.
Tracing is switched on in the environment, so a run stays untraced only if the agent
keeps it off by itself.
"""

import os
import socket

ATTEMPTS: list[str] = []
TRACERS: list[str] = []

TRACING_ENVIRONMENT = {
    "LANGSMITH_TRACING": "true",
    "LANGCHAIN_TRACING_V2": "true",
    "LANGSMITH_API_KEY": "not-a-key",
    # A closed local port: a leak fails at once, even after the block is lifted at exit.
    "LANGSMITH_ENDPOINT": "http://127.0.0.1:9",
}


class RecordedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        ATTEMPTS.append(f"socket{args}")
        raise OSError("network access is blocked during agent tests")


def no_lookup(*args: object, **kwargs: object) -> list:
    ATTEMPTS.append(f"getaddrinfo{args[:2]}")
    raise OSError("name lookups are blocked during agent tests")


def refuse_tracer(self: object, *args: object, **kwargs: object) -> None:
    TRACERS.append("LangChainTracer")
    raise RuntimeError("tracing was attempted during an agent test")


def block_everything() -> None:
    """Install every guard for the rest of a child process's life."""
    from langchain_core.tracers import langchain as tracers

    socket.socket = RecordedSocket  # type: ignore[misc]
    socket.getaddrinfo = no_lookup  # type: ignore[assignment]
    tracers.LangChainTracer.__init__ = refuse_tracer  # type: ignore[method-assign]
    os.environ.update(TRACING_ENVIRONMENT)
