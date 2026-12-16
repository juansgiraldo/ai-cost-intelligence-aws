"""When a command styles its output, checked with or without the ui extra installed.

A stream is styled only when it is a terminal, --plain was not given, TERM is not dumb and
Rich can be imported. Importing the command line or the ui package never imports Rich, and
a command whose output is piped prints its plain text without loading Rich at all.
With REQUIRE_UI_TESTS set, a missing Rich fails the test that needs it instead of skipping.
"""

import io
import os
import subprocess
import sys

import pytest

from ai_cost_intelligence import ui


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class _Detached(io.StringIO):
    def isatty(self) -> bool:
        raise ValueError("I/O operation on closed file")


@pytest.fixture(autouse=True)
def _colour_terminal(monkeypatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")


def test_plain_text_is_kept_off_a_terminal_and_when_asked_for(monkeypatch) -> None:
    assert ui.terminal_console(io.StringIO()) is None
    assert ui.terminal_console(_Detached()) is None
    assert ui.terminal_console(_Terminal(), plain=True) is None
    monkeypatch.setenv("TERM", "dumb")
    assert ui.terminal_console(_Terminal()) is None


def test_plain_text_is_kept_without_rich(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "rich", None)
    assert ui.terminal_console(_Terminal()) is None


def test_a_terminal_is_styled_when_rich_is_installed() -> None:
    if os.environ.get("REQUIRE_UI_TESTS"):
        import rich  # noqa: F401
    else:
        pytest.importorskip("rich")
    console = ui.terminal_console(_Terminal())
    assert console is not None
    assert (console.is_terminal, console.soft_wrap) == (True, False)


_PIPED_DEMO = """
import sys
from ai_cost_intelligence import cli, ui
assert "rich" not in sys.modules, "imported by the command line"
status = cli.main(["demo", "--output", sys.argv[1]])
assert status == cli.EXIT_OK, status
assert "rich" not in sys.modules, "imported by a piped demo"
"""


def test_a_piped_command_never_loads_rich(tmp_path) -> None:
    finished = subprocess.run(
        [sys.executable, "-c", _PIPED_DEMO, str(tmp_path / "out")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout.startswith("Run complete for scenario demo-bedrock-2026-10")
