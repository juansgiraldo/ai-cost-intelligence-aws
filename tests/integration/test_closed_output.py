"""Standard output closed by the program reading it, as when a command is piped to `head`.

The command stops quietly with EXIT_OUTPUT_CLOSED, through the console command and through
`python -m`, whether the closure shows while it writes or only when it flushes its output
at the end, and for --help and --version as well as for a command's output: no traceback,
and no complaint from the interpreter as it exits. `demo` and `run` have published their
files by then, and they stay. Invalid arguments are still a usage error. Only standard
output's own closure is treated so: a tool that raises BrokenPipeError is still a defect,
and any other failure to write standard output is still an internal error.

The installed-command tests run offline, outside the repository, through the same guard as
every other ask test. The in-process tests give `main` a standard output that fails in a
chosen way at a chosen step.
"""

import errno
import io
import os
import shutil
import sys
from importlib.resources import as_file
from pathlib import Path

import pytest
from ask_support import ENTRY_POINTS, Ask

from ai_cost_intelligence import cli
from ai_cost_intelligence.analyst import tools
from ai_cost_intelligence.application.inputs import demo_scenario_directory


@pytest.fixture(scope="module")
def published(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("closed output")
    scenario = root / "demo scenario"
    with as_file(demo_scenario_directory()) as packaged:
        shutil.copytree(packaged, scenario)
    output = root / "demo published"
    assert cli.main(["run", "--input", str(scenario), "--output", str(output)]) == 0
    return output


@pytest.fixture
def ask(outside: Path, tmp_path: Path) -> Ask:
    return Ask(outside, tmp_path / "guard", tmp_path / "attempts.log")


def _published_files(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


# --- In process --------------------------------------------------------------------------


class _Failing(io.TextIOBase):
    """A standard output that fails with `error` at its first write or at its first flush,
    keeping what it was given before."""

    def __init__(self, step: str, error: OSError) -> None:
        self.step = step
        self.error = error
        self.written: list[str] = []

    def write(self, text: str) -> int:
        if self.step == "write":
            raise self.error
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        if self.step == "flush":
            raise self.error


_CLOSED = BrokenPipeError(errno.EPIPE, "Broken pipe")


@pytest.mark.parametrize("step", ["write", "flush"])
def test_demo_publishes_then_stops_quietly_when_its_output_is_closed(
    step: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(sys, "stdout", _Failing(step, _CLOSED))
    output = tmp_path / "out"
    assert cli.main(["demo", "--output", str(output)]) == cli.EXIT_OUTPUT_CLOSED
    assert capsys.readouterr().err == ""
    assert _published_files(output) == sorted(cli.OUTPUT_FILES)


@pytest.mark.parametrize("step", ["write", "flush"])
@pytest.mark.parametrize(
    "mode", [["--tool", "financial_summary"], ["--preview-data"]], ids=["tool", "preview"]
)
def test_ask_without_a_model_stops_quietly_when_its_output_is_closed(
    published: Path, step: str, mode: list[str], monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(sys, "stdout", _Failing(step, _CLOSED))
    status = cli.main(["ask", "--published", str(published), *mode])
    assert status == cli.EXIT_OUTPUT_CLOSED
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("step", ["write", "flush"])
@pytest.mark.parametrize(
    "error",
    [OSError(errno.EIO, "Input/output error"), OSError(errno.ENOSPC, "No space left on device")],
    ids=["EIO", "ENOSPC"],
)
@pytest.mark.parametrize("command", ["demo", "ask"])
def test_any_other_failure_to_write_is_still_reported(
    published: Path,
    tmp_path: Path,
    step: str,
    error: OSError,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setattr(sys, "stdout", _Failing(step, error))
    if command == "demo":
        argv = ["demo", "--output", str(tmp_path / "out")]
    else:
        argv = ["ask", "--published", str(published), "--tool", "financial_summary"]
    assert cli.main(argv) == cli.EXIT_INTERNAL_ERROR
    shown = capsys.readouterr().err
    assert "internal error: an unexpected exception occurred" in shown
    assert f"OSError: [Errno {error.errno}] {error.strerror}" in shown


def test_a_tool_raising_broken_pipe_is_a_defect_not_a_closed_output(
    published: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def broken(self, tool, arguments):
        raise BrokenPipeError(errno.EPIPE, "a tool failed unexpectedly")

    monkeypatch.setattr(tools.Analyst, "call", broken)
    status = cli.main(["ask", "--published", str(published), "--tool", "financial_summary"])
    assert status == cli.EXIT_INTERNAL_ERROR
    shown = capsys.readouterr()
    assert shown.out == ""
    assert "internal error: an unexpected exception occurred" in shown.err
    assert "BrokenPipeError: [Errno 32] a tool failed unexpectedly" in shown.err


_EARLY_EXITS = {
    "help": ["--help"],
    "version": ["--version"],
    "ask help": ["ask", "--help"],
    "demo help": ["demo", "--help"],
    "run help": ["run", "--help"],
}


@pytest.mark.parametrize("step", ["write", "flush"])
@pytest.mark.parametrize("argv", list(_EARLY_EXITS.values()), ids=list(_EARLY_EXITS))
def test_help_and_version_stop_quietly_when_their_output_is_closed(
    step: str, argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """argparse ignores an OSError from writing help, so the closure must not reach it as
    one, and what it buffered is flushed before the interpreter exits."""
    monkeypatch.setattr(sys, "stdout", _Failing(step, _CLOSED))
    assert cli.main(argv) == cli.EXIT_OUTPUT_CLOSED
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("step", ["write", "flush"])
@pytest.mark.parametrize(
    "error",
    [OSError(errno.EIO, "Input/output error"), OSError(errno.ENOSPC, "No space left on device")],
    ids=["EIO", "ENOSPC"],
)
@pytest.mark.parametrize("argv", list(_EARLY_EXITS.values()), ids=list(_EARLY_EXITS))
def test_help_and_version_whose_output_fails_otherwise_are_still_reported(
    step: str, error: OSError, argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """argparse ignores an OSError from its own write, so a failed write must reach the
    internal-error report rather than end as a silent exit 0."""
    monkeypatch.setattr(sys, "stdout", _Failing(step, error))
    assert cli.main(argv) == cli.EXIT_INTERNAL_ERROR
    shown = capsys.readouterr().err
    assert "internal error: an unexpected exception occurred" in shown
    assert shown.rstrip().endswith(f"OSError: [Errno {error.errno}] {error.strerror}")
    assert "_WriteFailed" not in shown


@pytest.mark.parametrize("step", ["write", "flush"])
def test_invalid_arguments_with_a_closed_output_are_still_a_usage_error(
    step: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(sys, "stdout", _Failing(step, _CLOSED))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["no-such-command"])
    assert stopped.value.code == cli.EXIT_USAGE_ERROR
    assert "invalid choice: 'no-such-command'" in capsys.readouterr().err


def test_a_closed_descriptor_is_pointed_at_the_null_device_for_the_flush_at_exit(
    published: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """What could not be written stays buffered, and the interpreter flushes standard
    output again as it exits. Once the command has stopped, that flush succeeds."""
    reader, writer = os.pipe()
    os.close(reader)
    stream = open(writer, "w", encoding="utf-8")  # noqa: SIM115 - closed below
    try:
        monkeypatch.setattr(sys, "stdout", stream)
        status = cli.main(["ask", "--published", str(published), "--preview-data"])
        assert status == cli.EXIT_OUTPUT_CLOSED
        stream.write("written after the reader left")
        stream.flush()
    finally:
        monkeypatch.undo()
        stream.close()
    assert capsys.readouterr().err == ""


# --- The installed command ---------------------------------------------------------------


@pytest.mark.parametrize("entry", sorted(ENTRY_POINTS))
@pytest.mark.parametrize(
    "mode", [["--tool", "financial_summary"], ["--preview-data"]], ids=["tool", "preview"]
)
def test_ask_to_a_closed_pipe_stops_quietly(
    ask: Ask, published: Path, entry: str, mode: list[str]
) -> None:
    completed = ask.closed("ask", "--published", str(published), *mode, entry=entry)
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""


@pytest.mark.parametrize("entry", sorted(ENTRY_POINTS))
def test_a_reader_that_leaves_part_way_stops_the_preview_quietly(
    ask: Ask, published: Path, entry: str
) -> None:
    whole = ask("ask", "--published", str(published), "--preview-data")
    assert whole.returncode == cli.EXIT_OK, whole.stderr
    # More than a pipe holds (64 KiB on Linux and macOS), so a write fails part way.
    assert len(whole.stdout.encode("utf-8")) > 80 * 1024
    completed, kept = ask.head(
        "ask", "--published", str(published), "--preview-data", keep=200, entry=entry
    )
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""
    assert kept == whole.stdout.encode("utf-8")[:200]


@pytest.mark.parametrize("entry", sorted(ENTRY_POINTS))
def test_demo_to_a_closed_pipe_publishes_and_stops_quietly(ask: Ask, entry: str) -> None:
    completed = ask.closed("demo", "--output", "out", entry=entry)
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""
    assert _published_files(ask.cwd / "out") == sorted(cli.OUTPUT_FILES)


@pytest.mark.parametrize("entry", sorted(ENTRY_POINTS))
@pytest.mark.parametrize("argv", list(_EARLY_EXITS.values()), ids=list(_EARLY_EXITS))
def test_help_and_version_to_a_closed_pipe_stop_quietly(
    ask: Ask, entry: str, argv: list[str]
) -> None:
    shown = ask(*argv)
    assert shown.returncode == cli.EXIT_OK, shown.stderr
    assert shown.stdout and shown.stderr == ""
    completed = ask.closed(*argv, entry=entry)
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""


@pytest.mark.parametrize("entry", sorted(ENTRY_POINTS))
@pytest.mark.parametrize(
    "argv", [["no-such-command"], ["ask"], ["demo", "--no-such-option"]],
    ids=["command", "ask without a source", "option"],
)  # fmt: skip
def test_invalid_arguments_to_a_closed_pipe_are_still_a_usage_error(
    ask: Ask, entry: str, argv: list[str]
) -> None:
    completed = ask.closed(*argv, entry=entry)
    assert completed.returncode == cli.EXIT_USAGE_ERROR
    assert completed.stderr.startswith("usage: ai-cost-intelligence")
    assert "error:" in completed.stderr
    assert "Exception" not in completed.stderr


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
def test_an_installed_tool_raising_broken_pipe_is_a_defect(
    ask: Ask, published: Path, closed: bool
) -> None:
    run = ask.closed if closed else ask
    completed = run(
        "ask", "--published", str(published), "--tool", "financial_summary",
        break_tool="financial_summary", break_with="BrokenPipeError",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_INTERNAL_ERROR
    assert "internal error: an unexpected exception occurred" in completed.stderr
    assert "BrokenPipeError: a tool failed unexpectedly" in completed.stderr
