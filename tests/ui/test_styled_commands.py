"""The demo and run commands with the ui extra installed, on a terminal and off it.

On a terminal the summary is laid out with Rich; with --plain, with TERM=dumb, without Rich,
or on a stream that is not a terminal, it is the plain summary byte for byte. Either way the
same files are published with the same bytes, errors and exit statuses are unchanged, and a
reader that closes the output still ends the command quietly with EXIT_OUTPUT_CLOSED. The
installed command is also run under a real pseudo-terminal, at a normal and a narrow width.
"""

import io
import json
import os
import sys
from pathlib import Path

import pytest
from ui_support import ClosedTerminal, Terminal, flat, plain, under_terminal

from ai_cost_intelligence import cli

SCENARIOS = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
FILES = ("report.json", "report.md", "run-manifest.json")


def run(monkeypatch, argv: list[str], stdout: io.StringIO) -> tuple[int, str, str]:
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    status = cli.main(argv)
    return status, stdout.getvalue(), stderr.getvalue()


def files(directory: Path) -> dict[str, bytes]:
    return {name: (directory / name).read_bytes() for name in FILES}


def test_the_demo_summary_is_styled_on_a_terminal_and_publishes_the_same_bytes(
    monkeypatch, tmp_path
) -> None:
    status, plain_out, _ = run(
        monkeypatch, ["demo", "--output", str(tmp_path / "a")], io.StringIO()
    )
    assert status == cli.EXIT_OK and plain_out.startswith("Run complete for scenario")
    status, styled, err = run(monkeypatch, ["demo", "--output", str(tmp_path / "b")], Terminal())
    assert status == cli.EXIT_OK and err == ""
    text = plain(styled)
    assert "╭─ Run complete" in text and "SYNTHETIC DATA" in text
    assert flat("Variance (actual usage minus estimate)") in flat(text)
    assert flat("0.120015 USD (3.000375% of the estimate), outside tolerance") in flat(text)
    assert files(tmp_path / "a") == files(tmp_path / "b")


@pytest.mark.parametrize("how", ["--plain", "TERM=dumb", "without rich"])
def test_plain_text_is_printed_byte_for_byte_when_asked_or_needed(monkeypatch, tmp_path, how):
    target = str(tmp_path / "out")
    status, expected, _ = run(monkeypatch, ["demo", "--output", target], io.StringIO())
    assert status == cli.EXIT_OK
    argv = ["demo", "--output", target, "--force"]
    if how == "--plain":
        argv.append("--plain")
    elif how == "TERM=dumb":
        monkeypatch.setenv("TERM", "dumb")
    else:
        monkeypatch.setitem(sys.modules, "rich", None)
    status, shown, _ = run(monkeypatch, argv, Terminal())
    assert status == cli.EXIT_OK
    assert shown == expected


def test_a_closed_terminal_ends_quietly_after_publishing(monkeypatch, tmp_path) -> None:
    status, _, err = run(monkeypatch, ["demo", "--output", str(tmp_path / "out")], ClosedTerminal())
    assert status == cli.EXIT_OUTPUT_CLOSED
    assert "Traceback" not in err and "internal error" not in err
    assert sorted(os.listdir(tmp_path / "out")) == sorted(FILES)


def test_errors_and_their_statuses_are_unchanged(monkeypatch, tmp_path) -> None:
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("x")
    results = [
        run(monkeypatch, ["demo", "--output", str(occupied)], stream)
        for stream in (io.StringIO(), Terminal())
    ]
    assert results[0] == results[1]
    assert results[0][0] == cli.EXIT_OUTPUT_ERROR
    missing = [
        run(monkeypatch, ["run", "--input", str(tmp_path / "none"), "--output", "o"], stream)
        for stream in (io.StringIO(), Terminal())
    ]
    assert missing[0] == missing[1] and missing[0][0] == cli.EXIT_INPUT_ERROR


@pytest.mark.parametrize("scenario", ["provisional-only", "correction-after-final"])
def test_run_styles_any_scenario(monkeypatch, tmp_path, scenario) -> None:
    argv = ["run", "--input", str(SCENARIOS / scenario), "--output", str(tmp_path / "out")]
    status, shown, _ = run(monkeypatch, argv, Terminal())
    assert status == cli.EXIT_OK
    text = plain(shown)
    assert "╭─ Run complete" in text
    document = json.loads((tmp_path / "out" / "report.json").read_text())
    expected = cli._billing_summary(document["billing"])
    assert flat(expected) in flat(text)


def test_help_names_plain_for_every_command(monkeypatch) -> None:
    for command in ("demo", "run", "ask"):
        stdout = io.StringIO()
        with pytest.raises(SystemExit) as stopped:
            run(monkeypatch, [command, "--help"], stdout)
        assert stopped.value.code == 0
        assert "--plain" in stdout.getvalue()


# --- Under a pseudo-terminal ---------------------------------------------------------------


@pytest.mark.parametrize("columns", [100, 50])
def test_the_installed_command_styles_its_summary_on_a_real_terminal(
    offline_env, tmp_path, columns
) -> None:
    status, shown = under_terminal(["demo", "--output", "out"], offline_env, tmp_path, columns)
    assert status == cli.EXIT_OK, shown
    text = plain(shown)
    assert "╭─ Run complete" in text and "…" not in text
    assert all(len(line) <= columns for line in text.splitlines())
    assert flat("4.664014 USD allocated") in flat(text)
    status, shown = under_terminal(
        ["demo", "--output", "out", "--force", "--plain"], offline_env, tmp_path, columns
    )
    assert status == cli.EXIT_OK
    assert shown.startswith("Run complete for scenario demo-bedrock-2026-10 (synthetic data).")
    assert "\x1b" not in shown
