"""Fixtures for the styled terminal output's tests, which need the optional ui extra (Rich).

Without Rich these tests are skipped, unless REQUIRE_UI_TESTS is set, when a missing
dependency is an error. Network access is blocked in the test process, and in every command
a test starts, through a `sitecustomize` module placed first on its path.
"""

import os
import socket
import sys
from pathlib import Path

import pytest

if os.environ.get("REQUIRE_UI_TESTS"):
    import rich  # noqa: F401  (required: without the ui extra every test here fails)
else:
    pytest.importorskip("rich")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analyst"))

from analyst_inputs import Inputs

_GUARD = """\
import socket


class _BlockedSocket(socket.socket):
    def __init__(self, *args, **kwargs):
        raise OSError("network access is blocked during ui tests")


socket.socket = _BlockedSocket
"""


class _BlockedSocket(socket.socket):
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise OSError("network access is blocked during ui tests")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _BlockedSocket)


@pytest.fixture(autouse=True)
def terminal_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A colour terminal of known width, whatever the test runner's environment says."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("LINES", "50")
    for name in ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def inputs(tmp_path_factory: pytest.TempPathFactory) -> Inputs:
    return Inputs(tmp_path_factory.mktemp("ui-inputs"))


@pytest.fixture(scope="session")
def offline_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    guard = tmp_path_factory.mktemp("network-guard")
    (guard / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "LANG"))}
    env["PYTHONPATH"] = str(guard)
    env["PYTHONIOENCODING"] = "utf-8"
    env["TERM"] = "xterm-256color"
    for name in ("COLUMNS", "LINES", "NO_COLOR", "FORCE_COLOR", "PYTHONSAFEPATH"):
        env.pop(name, None)
    return env
