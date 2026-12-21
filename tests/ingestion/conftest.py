"""Registration tests run without network access: creating a socket raises."""

import socket

import pytest


class _BlockedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("network access is blocked during registration tests")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _BlockedSocket)
