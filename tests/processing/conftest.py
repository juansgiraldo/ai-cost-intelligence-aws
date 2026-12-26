"""Processing tests run without network access: creating a socket or resolving a name raises."""

import socket

import pytest


class _BlockedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("network access is blocked during processing tests")


def _no_lookup(*args: object, **kwargs: object) -> list[object]:
    raise OSError("name lookups are blocked during processing tests")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    monkeypatch.setattr(socket, "getaddrinfo", _no_lookup)
