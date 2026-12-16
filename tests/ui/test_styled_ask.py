"""The ask command with the ui extra installed, played by a scripted model.

A one-shot question writes its header and tool activity to standard error and its outcome
to standard output; each stream is styled only where it is a terminal. --plain, a pipe or a
file gets the plain text byte for byte, every outcome keeps its exit status, a closed reader
still ends the command with EXIT_OUTPUT_CLOSED, a conversation's commands stay plain, and a
hosted model's disclosure and agreement are printed exactly as without the extra.
"""

import io
import math
import os
import sys
from pathlib import Path
from typing import Any

import pytest

if not os.environ.get("REQUIRE_AGENT_TESTS"):
    pytest.importorskip("langgraph")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from ask_support import call, calls, write_script
from ui_support import ClosedTerminal, Terminal, flat, plain, under_terminal

from ai_cost_intelligence import cli
from ai_cost_intelligence.analyst.agent import terminal
from ai_cost_intelligence.analyst.agent.choice import ScriptedChoice
from ai_cost_intelligence.analyst.source import open_published_run

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "scripted-models"
VARIANCE = str(EXAMPLES / "demo-variance.json")
QUESTION = "What is the variance?"


@pytest.fixture(scope="module")
def published(inputs) -> Path:
    return inputs.published("demo")


def ask(monkeypatch, argv: list[str], stdout, stderr, stdin: str = "") -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    status = cli.main(["ask", *argv])
    return status, stdout.getvalue(), stderr.getvalue()


def one_question(published: Path, model: str = VARIANCE) -> list[str]:
    return ["--published", str(published), "--model", f"scripted:{model}", "--question", QUESTION]


def test_one_question_is_styled_on_a_terminal(monkeypatch, published) -> None:
    status, out, err = ask(monkeypatch, one_question(published), Terminal(), Terminal())
    assert status == cli.EXIT_OK
    header, answer = plain(err), plain(out)
    assert "DECLARED SYNTHETIC" in header and "SCRIPTED" in header
    assert flat("consistency, not authenticity") in flat(header)
    assert flat("Not shown: who wrote the files, or that the evidence behind them is genuine.") in (
        flat(header)
    )
    assert flat("contacts no model service") in flat(header)
    assert flat("Q1 financial_summary ok 2 rows") in flat(header)
    assert "S1  Usage variance" in answer
    assert "0.1200150000 USD" in answer and "[E10, E3]" in answer
    assert "calculated difference · net cost where stated, else unblended, per row" in answer
    assert "Model explanation — meaning not verified" in answer
    assert "Reading conditions  none" in answer
    assert flat("E10report_section:pointer/financial/period/comparison/variance_amount") in flat(
        answer
    )
    assert "…" not in answer + header


def test_plain_and_piped_output_is_unchanged(monkeypatch, published) -> None:
    expected = ask(monkeypatch, one_question(published), io.StringIO(), io.StringIO())
    assert expected[0] == cli.EXIT_OK
    assert expected[1].startswith("\nQuestion 1: answered. Each statement was checked")
    styled_off = ask(monkeypatch, [*one_question(published), "--plain"], Terminal(), Terminal())
    assert styled_off == expected
    # Standard output piped while standard error is a terminal: only the header is styled.
    status, out, err = ask(monkeypatch, one_question(published), io.StringIO(), Terminal())
    assert (status, out) == expected[:2]
    assert "Conversation about the published run" not in plain(err) and "SCRIPTED" in err


def _script(tmp_path: Path, steps: list[dict[str, Any]]) -> str:
    return str(write_script(tmp_path / "script.json", steps))


@pytest.mark.parametrize(
    ("steps", "status", "heading"),
    [
        (
            [calls(call("financial_summary"))] + [calls(call("submit_answer", "WRONG"))] * 3,
            cli.EXIT_NO_ANSWER,
            "Question 1: no verified answer (repair_limit_reached).",
        ),
        (
            [calls(call("ask_clarification", {"question": "Which bill?", "options": ["V1"]}))],
            cli.EXIT_CLARIFICATION,
            "Question 1: the analyst asks for a clarification before answering.",
        ),
    ],
)
def test_every_outcome_keeps_its_exit_status(
    monkeypatch, published, tmp_path, steps, status, heading
):
    model = _script(tmp_path, steps)
    plain_run = ask(monkeypatch, one_question(published, model), io.StringIO(), io.StringIO())
    styled = ask(monkeypatch, one_question(published, model), Terminal(), Terminal())
    assert plain_run[0] == styled[0] == status
    assert heading in plain_run[1]
    assert flat(heading) in flat(styled[1])


def test_a_closed_terminal_ends_the_question_quietly(monkeypatch, published) -> None:
    status, _, err = ask(monkeypatch, one_question(published), ClosedTerminal(), Terminal())
    assert status == cli.EXIT_OUTPUT_CLOSED
    assert "Traceback" not in err and "internal error" not in err


def test_a_conversation_styles_answers_and_keeps_its_commands_plain(monkeypatch, published):
    argv = ["--published", str(published), "--model", f"scripted:{VARIANCE}"]
    plain_run = ask(
        monkeypatch, argv, io.StringIO(), io.StringIO(), f"{QUESTION}\n:evidence E10\n:quit\n"
    )
    status, out, err = ask(
        monkeypatch, argv, Terminal(), Terminal(), f"{QUESTION}\n:evidence E10\n:quit\n"
    )
    assert plain_run[0] == status == cli.EXIT_OK and err == plain_run[2]
    text = plain(out)
    assert "Type a question. Commands: :evidence E3, :activity, :sent, :quit." in text
    assert "S1  Usage variance" in text
    evidence = "E10  report_section: pointer /financial/period/comparison/variance_amount"
    # Piped input is not echoed, so each command's reply follows its prompt on one line.
    assert f"> {evidence}\n" in plain_run[1] and f"> {evidence}\n" in text


class _HostedScript(ScriptedChoice):
    """A scripted model presented as hosted, to show the disclosure and agreement."""

    hosted = True
    provider = "Example Provider"

    def __init__(self, path: str) -> None:
        super().__init__(terminal.load_script(path), path)
        self.label = "Example Provider, test profile. Hosted: requests leave this machine."

    def details(self) -> list[str]:
        return ["Requests may be charged to your account."]


@pytest.mark.parametrize("agree", [True, False])
def test_a_hosted_models_disclosure_and_agreement_are_unchanged(published, agree) -> None:
    shown = []
    for stream in (io.StringIO(), Terminal()):
        ending = terminal.converse(
            report=open_published_run(published),
            choice=_HostedScript(VARIANCE),
            database=None,
            thread=None,
            question=None,
            confirmed=agree,
            stdin=io.StringIO("no\n" if not agree else ":quit\n"),
            stdout=stream,
            stderr=io.StringIO(),
            continue_with=lambda thread: thread,
            styled=True,
        )
        assert ending == terminal.ENDED
        shown.append(stream.getvalue())
    disclosure = shown[0].split("Conversation about the published run")[0]
    assert disclosure.startswith("Hosted model: Example Provider, test profile.")
    assert "report text such as account ids" in disclosure
    assert "Requests may be charged to your account." in disclosure
    assert shown[1].startswith(disclosure)
    if agree:
        assert "Sending was agreed to with --yes." in disclosure
        assert "HOSTED" in plain(shown[1]) and "requests leave this machine" in plain(shown[1])
    else:
        assert shown[0] == shown[1]
        assert shown[0].endswith("Type yes to agree: Not agreed. Nothing was sent.\n")


@pytest.mark.parametrize("columns", [100, 50])
def test_the_installed_command_styles_an_answer_on_a_real_terminal(
    offline_env, tmp_path, published, columns
) -> None:
    status, shown = under_terminal(
        ["ask", *one_question(published)], offline_env, tmp_path, columns
    )
    assert status == cli.EXIT_OK, shown
    text = plain(shown)
    assert "…" not in text
    assert all(len(line) <= columns for line in text.splitlines())
    assert "S1  Usage variance" in text and "0.1200150000 USD" in text
    assert flat("Model explanation — meaning not verified") in flat(text)
    assert flat("[E10, E3]") in flat(text)


def _header(err: str) -> list[str]:
    """The styled header's lines: everything before the tool activity."""
    lines = plain(err).rstrip("\n").split("\n")
    return lines[: next(i for i, line in enumerate(lines) if line.startswith("Tools"))]


@pytest.mark.parametrize("width", [56, 60, 79])
def test_the_header_is_compact_on_a_narrow_terminal(monkeypatch, published, width) -> None:
    monkeypatch.setenv("COLUMNS", str(width))
    # The model is named as the README does, relative to the repository's top directory.
    monkeypatch.chdir(EXAMPLES.parents[1])
    model = str(Path(VARIANCE).relative_to(EXAMPLES.parents[1]))
    status, out, err = ask(monkeypatch, one_question(published, model), Terminal(), Terminal())
    assert status == cli.EXIT_OK
    header = _header(err)
    # Four lines, and the input's path wraps rather than being shortened.
    assert len(header) <= 3 + math.ceil(len(str(published)) / width)
    assert all(len(line) <= width for line in header)
    whole = flat("\n".join(header))
    for shown in (
        "DECLARED SYNTHETIC",
        "SCRIPTED",
        "session not stored",
        "Published run",
        "consistency, not authenticity",
        str(published),
        model,
    ):
        assert flat(shown) in whole
    assert "Limits" not in whole and "…" not in whole
    # The answer is unchanged by the compact header.
    assert "S1  Usage variance" in plain(out)


def test_a_stored_session_and_a_scenario_are_named_in_the_compact_header(
    monkeypatch, inputs, tmp_path
) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    database = tmp_path / "sessions" / "analyst.db"
    argv = [
        "--input",
        str(inputs.directory("demo")),
        "--model",
        f"scripted:{VARIANCE}",
        "--session-db",
        str(database),
        "--question",
        QUESTION,
    ]
    status, _, err = ask(monkeypatch, argv, Terminal(), Terminal())
    assert status == cli.EXIT_OK
    whole = flat("\n".join(_header(err)))
    assert flat("session stored") in whole and flat(str(database)) in whole
    assert flat("kept as") in whole and flat("private") in whole
    assert flat("Scenario  run in memory; nothing published") in whole
    assert flat(str(inputs.directory("demo"))) in whole


def test_a_hosted_model_is_named_in_the_compact_header(monkeypatch, published) -> None:
    monkeypatch.setenv("COLUMNS", "60")
    shown = []
    for stream in (io.StringIO(), Terminal()):
        terminal.converse(
            report=open_published_run(published),
            choice=_HostedScript(VARIANCE),
            database=None,
            thread=None,
            question=None,
            confirmed=True,
            stdin=io.StringIO(":quit\n"),
            stdout=stream,
            stderr=io.StringIO(),
            continue_with=lambda thread: thread,
            styled=True,
        )
        shown.append(stream.getvalue())
    disclosure = shown[0].split("Conversation about the published run")[0]
    assert shown[1].startswith(disclosure)
    header = flat(plain(shown[1][len(disclosure) :]))
    assert flat("HOSTED") in header and flat("requests leave this machine") in header
    assert flat("consistency, not authenticity") in header
