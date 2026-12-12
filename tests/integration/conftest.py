"""Integration and command-line tests run without network access.

Creating a socket raises, both inside the test process and inside every command-line
subprocess the tests start. Subprocesses load the same guard through a `sitecustomize`
module placed first on their `PYTHONPATH`, so a network call anywhere in a run fails the
test instead of passing unnoticed.
"""

import os
import socket
from pathlib import Path

import pytest

_GUARD = """\
import socket


class _BlockedSocket(socket.socket):
    def __init__(self, *args, **kwargs):
        raise OSError("network access is blocked during command-line tests")


socket.socket = _BlockedSocket
"""


class _BlockedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("network access is blocked during integration tests")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _BlockedSocket)


@pytest.fixture(scope="session")
def offline_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Environment for subprocesses: the socket guard first on the path, UTF-8 output."""
    guard = tmp_path_factory.mktemp("network-guard")
    (guard / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(guard), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])]
    )
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONSAFEPATH", None)
    return env


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A working directory outside the repository."""
    directory = tmp_path / "work dir"
    directory.mkdir()
    repository = Path(__file__).resolve().parents[2]
    assert not directory.resolve().is_relative_to(repository)
    return directory
