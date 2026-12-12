"""The ask command's conversations, run as the installed command with a scripted model.

Every command runs in a process of its own, from a working directory outside the
repository, with sockets, name lookups and tracers blocked and recorded and tracing
switched on, through the real graph, the scripted model a JSON file describes and, where a
test stores the conversation, a session database. A script's fact ids are found by making
the same tool calls, in the same order, on an analyst of the same input.
"""

import copy
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from ask_support import DECODINGS, Ask, Facts, call, calls, submit, value, write_script

from ai_cost_intelligence import cli
from ai_cost_intelligence.analyst.source import open_published_run

QUESTION = "What is the variance?"
ASK_BILL = call("ask_clarification", {"question": "Which bill?", "options": ["V1", "V2"]})


@pytest.fixture
def ask(tmp_path: Path) -> Iterator[Ask]:
    work = tmp_path / "work dir"
    work.mkdir()
    runner = Ask(work, tmp_path / "guard", tmp_path / "attempts.log")
    yield runner
    runner.stop_all()


@pytest.fixture
def published(inputs) -> Path:
    return inputs.published("demo")


@pytest.fixture
def variance(published: Path) -> dict[str, Any]:
    """The variance fact, as the first financial_summary call of a conversation gives it."""
    return Facts.find(
        Facts(open_published_run(published)).read("financial_summary"), "variance_amount"
    )


def _answer(variance: dict[str, Any], **step: Any) -> dict[str, Any]:
    return calls(submit(value(variance)), **step)


def _script(ask: Ask, steps: list[dict[str, Any]], name: str = "script.json") -> str:
    return f"scripted:{write_script(ask.cwd / name, steps)}"


def _tree(directory: Path) -> dict[str, str]:
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


def _thread(listing: str) -> str:
    (line,) = [line for line in listing.splitlines() if line.startswith("  ")]
    return line.split()[0]


def _continuation(stderr: str) -> list[str]:
    """The command a stored conversation says continues it, without its program name."""
    lines = stderr.splitlines()
    (at,) = [i for i, line in enumerate(lines) if line.endswith("Continue it with:")]
    command = shlex.split(lines[at + 1])
    assert command[:2] == ["ai-cost-intelligence", "ask"]
    return command[1:]


# --- One question ------------------------------------------------------------------------


def test_one_question_is_answered_and_nothing_is_written(ask: Ask, published, variance) -> None:
    before = _tree(published)
    model = _script(
        ask, [calls(call("financial_summary")), _answer(variance, expect=["variance_amount"])]
    )
    completed = ask("ask", "--published", str(published), "--model", model, "--question", QUESTION)
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert out.startswith("\nQuestion 1: answered. Each statement was checked")
    assert f"S1  variance amount of period: {variance['value']} USD [calculated difference" in out
    assert "Financial review: REQUIRED" in out
    err = completed.stderr
    assert "Model: scripted, from " in err and "contacts no model service" in err
    assert "Session: not stored. Nothing is written" in err
    assert "Q1  financial_summary  ok" in err
    assert sorted(os.listdir(ask.cwd)) == ["script.json"]
    assert _tree(published) == before


def test_a_scenario_directory_is_answered_like_its_published_run(
    ask: Ask, inputs, published, variance
) -> None:
    model = _script(ask, [calls(call("financial_summary")), _answer(variance)])
    answers = []
    for option, path in (("--input", inputs.directory("demo")), ("--published", published)):
        completed = ask("ask", option, str(path), "--model", model, "--question", QUESTION)
        assert completed.returncode == cli.EXIT_OK, completed.stderr
        answers.append(completed.stdout)
    assert answers[0] == answers[1]


@pytest.mark.parametrize(
    ("steps", "status", "heading", "note"),
    [
        (
            [calls(call("financial_summary"))] + [calls(call("submit_answer", "WRONG"))] * 3,
            cli.EXIT_NO_ANSWER,
            "Question 1: no verified answer (repair_limit_reached).",
            None,
        ),
        (
            [{"text": "I will not answer that.", "stop": "guardrail_intervened"}],
            cli.EXIT_NO_ANSWER,
            "Question 1: the model refused to answer, so there is no answer.",
            None,
        ),
        (
            [{"text": "Thinking."}] * 8,
            cli.EXIT_NO_ANSWER,
            "Question 1: no verified answer (request_limit_reached).",
            None,
        ),
        (
            [{"error": "model_error"}],
            cli.EXIT_MODEL_ERROR,
            "Question 1: a model request failed, so the question ended.",
            "Scripted model: step 1 is a scripted model error",
        ),
        (
            [{"error": "unknown"}],
            cli.EXIT_MODEL_ERROR,
            "Question 1: the outcome of a model request is unknown. It stays counted",
            "Scripted model: step 1 is a scripted failure whose outcome is unknown",
        ),
        (
            [calls(call("financial_summary"))],
            cli.EXIT_MODEL_ERROR,
            "Question 1: a model request failed, so the question ended.",
            "the script has 1 step(s) and no response for the conversation's request 2",
        ),
        (
            [{"expect": ["a word nobody typed"], "text": "Hello."}],
            cli.EXIT_MODEL_ERROR,
            "Question 1: a model request failed, so the question ended.",
            "step 1 expected 'a word nobody typed', which the request did not hold",
        ),
    ],
    ids=["unverified", "refused", "request-limit", "model-error", "unknown", "exhausted", "expect"],
)
def test_each_outcome_of_one_question_has_its_own_status(
    ask: Ask, published, steps, status: int, heading: str, note: str | None
) -> None:
    model = _script(ask, steps)
    completed = ask("ask", "--published", str(published), "--model", model, "--question", QUESTION)
    assert completed.returncode == status, completed.stderr
    assert completed.stdout.startswith(f"\n{heading}")
    if status != cli.EXIT_OK:
        assert "No verified answer was produced" in completed.stdout
    if note is not None:
        assert note in completed.stderr


def test_one_question_needing_a_clarification_exits_without_waiting(ask: Ask, published) -> None:
    model = _script(ask, [calls(call("financial_summary")), calls(ASK_BILL)])
    process = ask.start(
        "ask", "--published", str(published), "--model", model, "--question", QUESTION
    )
    # Standard input stays open: the command must end without reading it.
    status = process.wait(timeout=120)
    out, err = process.stdout.read(), process.stderr.read()
    process.stdin.close()
    ask.check_offline()
    assert status == cli.EXIT_CLARIFICATION, err
    assert "Question 1: the analyst asks for a clarification before answering." in out
    assert "V2 (revision cur-2026-10-final)" in out
    assert "nothing was stored, so it cannot be continued" in err
    assert sorted(os.listdir(ask.cwd)) == ["script.json"]


def test_a_stored_clarification_is_replied_to_in_another_process_then_forgotten(
    ask: Ask, published, variance
) -> None:
    steps = [
        calls(call("financial_summary")),
        calls(ASK_BILL),
        _answer(variance, expect=["the final bill"]),
    ]
    model = _script(ask, steps)
    database = "sessions/analyst.db"
    first = ask(
        "ask", "--published", str(published), "--model", model,
        "--session-db", database, "--question", QUESTION,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_CLARIFICATION, first.stderr
    assert "The question waits for a clarification." in first.stderr
    continued = _continuation(first.stderr)
    assert continued[-2:] == ["--model", model]
    assert stat.S_IMODE((ask.cwd / database).stat().st_mode) & 0o077 == 0

    listed = ask("ask", "--session-db", database, "--list-sessions")
    assert listed.returncode == cli.EXIT_OK, listed.stderr
    thread = _thread(listed.stdout)
    assert f"{thread}  awaiting_clarification  published run {published}" in listed.stdout

    second = ask(*continued, "--question", "the final bill")
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert "--question is sent as the reply" in second.stderr
    assert second.stdout.startswith("\nQuestion 1: answered.")
    assert "Resumed: 1 question(s) asked and 2 model request(s) made" in second.stderr

    listed = ask("ask", "--session-db", database, "--list-sessions")
    assert f"{thread}  idle  published run" in listed.stdout
    assert "1 question(s)  last outcome answered" in listed.stdout
    forgotten = ask("ask", "--session-db", database, "--forget", thread)
    assert forgotten.returncode == cli.EXIT_OK, forgotten.stderr
    assert "This is not secure erasure" in forgotten.stdout
    listed = ask("ask", "--session-db", database, "--list-sessions")
    assert listed.stdout.startswith(f"Conversations stored in {database}: 0")
    refused = ask("ask", "--session-db", database, "--resume", thread, "--model", model)
    assert refused.returncode == cli.EXIT_SESSION_ERROR
    assert "unknown_thread" in refused.stderr


# --- Conversations -----------------------------------------------------------------------


def test_a_conversation_answers_follow_ups_and_shows_activity_and_evidence(
    ask: Ask, published, variance
) -> None:
    steps = [calls(call("financial_summary")), _answer(variance), _answer(variance)]
    evidence = variance["evidence"][0]
    lines = [QUESTION, "And the same figure again?", ":activity", f":evidence {evidence} E999"]
    completed = ask(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        stdin="\n".join([*lines, ":evidence", ":what", ":quit", "never asked"]) + "\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert completed.stderr == ""
    assert "Type a question. Commands: :evidence E3, :activity, :sent, :quit." in out
    assert "Question 1: answered." in out and "Question 2: answered." in out
    assert out.count(f"variance amount of period: {variance['value']} USD") == 2
    assert "Tool activity:\n  Q1  financial_summary  ok" in out
    assert out.count("Tool activity:") == 1, "the follow-up read nothing new"
    assert (
        f"{evidence}  report_section: pointer /financial/period/comparison/variance_amount" in out
    )
    assert "E999  not an evidence id returned in this conversation" in out
    assert "Usage: :evidence E3 [E4 ...]" in out
    assert (
        "Unknown command :what. Commands: :evidence E3, :activity, :sent, :quit. Nothing was sent."
        in out
    )
    assert "never asked" not in out and "Question 3" not in out


def test_a_clarification_is_answered_in_the_conversation_and_shown_as_sent(
    ask: Ask, published, variance
) -> None:
    steps = [
        calls(call("financial_summary")),
        calls(ASK_BILL),
        _answer(variance, expect=["the final bill"]),
    ]
    completed = ask(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        stdin=f"{QUESTION}\nthe final bill\n:sent\n:quit\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert "Question 1: the analyst asks for a clarification before answering." in out
    assert "reply> " in out and "Question 1: answered." in out
    sent = out[out.index("Requests this process handed to the model: 3.") :]
    assert "Not shown:" not in sent
    assert "not the provider's wire format" in sent
    assert "Request 3 (question 1, its request 3): a response came back" in sent
    assert f"question 1, as typed: {QUESTION}" in sent
    assert '"reply": "the final bill"' in sent
    assert "instructions: You answer questions about one reconciliation report" in sent


def test_a_stored_conversation_continues_in_another_process_with_its_coverage_stated(
    ask: Ask, published, variance
) -> None:
    model = _script(ask, [calls(call("financial_summary")), _answer(variance), _answer(variance)])
    database = "analyst.db"
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=f"{QUESTION}\n:quit\n",
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    thread = _thread(ask("ask", "--session-db", database, "--list-sessions").stdout)
    assert f"Session: kept as {thread} in {database} from the first question on." in first.stdout

    second = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        stdin="Is it still the same?\n:sent\n:quit\n",
    )  # fmt: skip
    assert second.returncode == cli.EXIT_OK, second.stderr
    out = second.stdout
    assert f"Conversation about the published run {published}" in out
    assert (
        "Resumed: 1 question(s) asked and 2 model request(s) made so far, 0 with an unknown" in out
    )
    assert "Question 2: answered." in out
    sent = out[out.index("Requests this process handed to the model: 1.") :]
    assert (
        "Not shown: 2 request(s) made before this process opened the conversation, 0 of them "
        "with an unknown outcome. They were not recorded." in sent
    )
    assert "Request 1 (question 2, its request 1)" in sent and "Request 2 " not in sent
    assert f"question 1, as typed: {QUESTION}" in sent
    assert "question 2, as typed: Is it still the same?" in sent


def test_reasoning_never_shows_and_interim_text_shows_only_as_sent(
    ask: Ask, published, variance
) -> None:
    first = {"text": "INTERIM-TEXT", "reasoning": "SECRET-REASONING"}
    steps = [calls(call("financial_summary"), **first), _answer(variance)]
    completed = ask(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        stdin=f"{QUESTION}\n:activity\n:sent\n:quit\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert "SECRET-REASONING" not in out + completed.stderr
    sent_at = out.index("Requests this process handed to the model:")
    assert "INTERIM-TEXT" not in out[:sent_at]
    assert "model: text: INTERIM-TEXT; call financial_summary {} [" in out[sent_at:]
    assert "1 reasoning or other non-text block(s), not shown" in out[sent_at:]


def test_model_and_report_text_reach_the_terminal_escaped(ask: Ask, published, variance) -> None:
    trick = "Pick\u202eone\u0007\u001b[2J"
    steps = [
        calls(call("financial_summary"), call("evil\u001b[2J")),
        calls(call("ask_clarification", {"question": trick, "options": ["V2"]})),
        calls(submit(value(variance), prose="It is \u202e[S1]\u2066.\nSecond line.")),
    ]
    completed = ask(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        stdin=f"{QUESTION}\nthe\u202efinal\n:activity\n:sent\n:quit\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    shown = completed.stdout + completed.stderr
    for raw in ("\u202e", "\u2066", "\u0007", "\u001b"):
        assert raw not in shown, repr(raw)
    out = completed.stdout
    assert "Pick\\u202eone\\u0007\\u001b[2J" in out
    assert "Q1  unknown tool  invalid_argument (unknown_tool)" in out
    assert "  It is \\u202e[S1]\\u2066.\n  Second line." in out
    assert "call evil\\u001b[2J {}" in out
    assert "question 1, as typed: What is the variance?" in out


# --- Ending, interruption and locks ------------------------------------------------------


def test_end_of_input_ends_a_conversation_and_releases_its_thread(
    ask: Ask, published, variance
) -> None:
    empty = ask("ask", "--published", str(published), "--model", _script(ask, [{"text": "x"}]))
    assert empty.returncode == cli.EXIT_OK, empty.stderr
    assert empty.stdout.endswith("> \n")

    steps = [calls(call("financial_summary")), calls(ASK_BILL), _answer(variance)]
    model = _script(ask, steps, "clarify.json")
    database = "analyst.db"
    paused = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=f"{QUESTION}\n",
    )  # fmt: skip
    assert paused.returncode == cli.EXIT_OK, paused.stderr
    assert (
        "The clarification still waits for a reply. The conversation is stored as" in paused.stdout
    )
    continued = ask(*_continuation(paused.stdout), "--question", "the final bill")
    assert continued.returncode == cli.EXIT_OK, continued.stderr
    assert continued.stdout.startswith("\nQuestion 1: answered.")


def test_a_stop_during_a_request_is_never_resent_when_resumed(
    ask: Ask, published, variance
) -> None:
    steps = [calls(call("financial_summary")), {"interrupt": True}, _answer(variance)]
    model = _script(ask, steps)
    database = "analyst.db"
    stopped = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        "--question", QUESTION,
    )  # fmt: skip
    assert stopped.returncode == cli.EXIT_INTERRUPTED, stopped.stderr
    assert "Stopped. Nothing more is asked or sent." in stopped.stderr
    assert "is not sent again" in stopped.stderr
    listed = ask("ask", "--session-db", database, "--list-sessions")
    thread = _thread(listed.stdout)
    assert f"{thread}  stopped" in listed.stdout

    resumed = ask(*_continuation(stopped.stderr), stdin=":sent\n:quit\n")
    assert resumed.returncode == cli.EXIT_OK, resumed.stderr
    out = resumed.stdout
    assert "Question 1 stopped part way in an earlier run, so it continues now." in out
    assert "Question 1: the outcome of a model request is unknown." in out
    assert "Requests this process handed to the model: 0." in out
    assert (
        "Not shown: 2 request(s) made before this process opened the conversation, 1 of them" in out
    )
    listed = ask("ask", "--session-db", database, "--list-sessions")
    assert f"{thread}  idle" in listed.stdout and "request_outcome_unknown" in listed.stdout


def _read_until(process: subprocess.Popen[str], ending: str, limit: float = 120) -> str:
    """Standard output up to and including `ending`, read without waiting for more."""
    seen, deadline = "", time.monotonic() + limit
    descriptor = process.stdout.fileno()
    os.set_blocking(descriptor, False)
    while not seen.endswith(ending):
        assert time.monotonic() < deadline, seen
        try:
            chunk = os.read(descriptor, 4096)
        except BlockingIOError:
            time.sleep(0.02)
            continue
        assert chunk, f"the command ended early: {seen}"
        seen += chunk.decode("utf-8")
    return seen


def test_an_interrupt_at_the_prompt_ends_the_command_and_frees_the_thread(
    ask: Ask, published, variance
) -> None:
    model = _script(ask, [calls(call("financial_summary")), _answer(variance)])
    process = ask.start(
        "ask", "--published", str(published), "--model", model, "--session-db", "analyst.db"
    )
    banner = _read_until(process, "> ")
    thread = banner.split("Session: kept as ")[1].split()[0]
    process.stdin.write(f"{QUESTION}\n")
    process.stdin.flush()
    answered = _read_until(process, "> ")
    assert "Question 1: answered." in answered
    status = ask.interrupt(process)
    os.set_blocking(process.stdout.fileno(), True)
    out, err = process.stdout.read(), process.stderr.read()
    process.stdin.close()
    ask.check_offline()
    assert status == cli.EXIT_INTERRUPTED, err
    assert "Stopped. Nothing more is asked or sent." in out
    assert f"The conversation is stored as {thread} in analyst.db." in out
    forgotten = ask("ask", "--session-db", "analyst.db", "--forget", thread)
    assert forgotten.returncode == cli.EXIT_OK, forgotten.stderr


def test_an_interrupt_before_any_question_stores_nothing(ask: Ask, published) -> None:
    process = ask.start(
        "ask", "--published", str(published), "--model", _script(ask, [{"text": "x"}]),
        "--session-db", "analyst.db",
    )  # fmt: skip
    _read_until(process, "> ")
    status = ask.interrupt(process)
    os.set_blocking(process.stdout.fileno(), True)
    out = process.stdout.read()
    process.stdin.close()
    process.stderr.close()
    assert status == cli.EXIT_INTERRUPTED
    assert "Stopped. Nothing more is asked or sent.\nNothing was stored." in out
    listed = ask("ask", "--session-db", "analyst.db", "--list-sessions")
    assert listed.stdout.startswith("Conversations stored in analyst.db: 0")


def test_a_thread_open_in_one_process_is_refused_to_another(ask: Ask, published, variance) -> None:
    model = _script(ask, [calls(call("financial_summary")), _answer(variance), _answer(variance)])
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", "analyst.db",
        "--question", QUESTION,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    continued = _continuation(first.stderr)
    holder = ask.start(*continued)
    _read_until(holder, "> ")
    busy = ask(*continued, "--question", "Again?")
    assert busy.returncode == cli.EXIT_SESSION_ERROR
    assert "in_use: another process has the thread open" in busy.stderr
    holder.stdin.close()
    assert holder.wait(timeout=60) == cli.EXIT_OK
    holder.stdout.close()
    holder.stderr.close()
    again = ask(*continued, "--question", "Again?")
    assert again.returncode == cli.EXIT_OK, again.stderr
    assert again.stdout.startswith("\nQuestion 2: answered.")


@pytest.mark.parametrize("error", ["RuntimeError", "BrokenPipeError"])
def test_a_failing_tool_is_a_defect_and_the_thread_is_released(
    ask: Ask, published, error: str
) -> None:
    """A tool that raises BrokenPipeError is a defect too, never a closed output."""
    model = _script(ask, [calls(call("financial_summary"))])
    database = "analyst.db"
    completed = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        "--question", QUESTION, break_tool="financial_summary", break_with=error,
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_INTERNAL_ERROR
    assert "internal error: an unexpected exception occurred" in completed.stderr
    assert f"{error}: a tool failed unexpectedly" in completed.stderr
    thread = _thread(ask("ask", "--session-db", database, "--list-sessions").stdout)
    forgotten = ask("ask", "--session-db", database, "--forget", thread)
    assert forgotten.returncode == cli.EXIT_OK, forgotten.stderr


# --- Standard output closed by its reader -----------------------------------------------


def test_a_conversation_whose_output_is_closed_asks_and_stores_nothing(
    ask: Ask, published, variance
) -> None:
    """The opening lines cannot be written, so no question is read or sent."""
    steps = [calls(call("financial_summary")), _answer(variance)]
    completed = ask.closed(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        "--session-db", "analyst.db", stdin=f"{QUESTION}\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""
    listed = ask("ask", "--session-db", "analyst.db", "--list-sessions")
    assert listed.stdout.startswith("Conversations stored in analyst.db: 0")


@pytest.mark.parametrize("entry", ["command", "module"])
def test_a_one_shot_answer_to_a_closed_output_is_stored_and_its_thread_released(
    ask: Ask, published, variance, entry: str
) -> None:
    steps = [calls(call("financial_summary")), _answer(variance), _answer(variance)]
    model = _script(ask, steps)
    completed = ask.closed(
        "ask", "--published", str(published), "--model", model, "--session-db", "analyst.db",
        "--question", QUESTION, entry=entry,
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert "Traceback" not in completed.stderr and "Exception ignored" not in completed.stderr
    listed = ask("ask", "--session-db", "analyst.db", "--list-sessions").stdout
    assert "1 question(s)  last outcome answered" in listed
    again = ask(
        "ask", "--session-db", "analyst.db", "--resume", _thread(listed), "--model", model,
        "--question", "And again?",
    )  # fmt: skip
    assert again.returncode == cli.EXIT_OK, again.stderr
    assert again.stdout.startswith("\nQuestion 2: answered.")


class _ClosedAfter(io.TextIOBase):
    """A standard output whose reader leaves once `text` has been written: every write
    after that fails as a closed pipe does."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.written = ""

    def write(self, text: str) -> int:
        if self.text in self.written:
            raise BrokenPipeError(32, "Broken pipe")
        self.written += text
        return len(text)


def test_a_conversation_stops_at_once_when_its_reader_leaves(
    ask: Ask, published, variance, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The reader leaves after the first answer. The prompt that follows cannot be
    written, so the second question is never read or sent, and the thread is released."""
    steps = [calls(call("financial_summary")), _answer(variance), _answer(variance)]
    model = _script(ask, steps)
    database = str(ask.cwd / "analyst.db")
    output = _ClosedAfter("Question 1: answered.")
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(f"{QUESTION}\nNever asked?\n".encode()))
    )
    argv = ["ask", "--published", str(published), "--model", model, "--session-db", database]
    assert cli.main(argv) == cli.EXIT_OUTPUT_CLOSED
    monkeypatch.undo()
    assert capsys.readouterr().err == ""
    assert "Question 1: answered." in output.written and "Never asked" not in output.written
    listed = ask("ask", "--session-db", database, "--list-sessions").stdout
    assert "1 question(s)  last outcome answered" in listed
    again = ask(
        "ask", "--session-db", database, "--resume", _thread(listed), "--model", model,
        "--question", "And again?",
    )  # fmt: skip
    assert again.returncode == cli.EXIT_OK, again.stderr
    assert again.stdout.startswith("\nQuestion 2: answered.")


# --- Refusals ----------------------------------------------------------------------------


def test_a_session_database_inside_the_input_is_refused_before_anything_is_written(
    ask: Ask, inputs
) -> None:
    scenario = inputs.directory("demo")
    before = _tree(scenario)
    model = _script(ask, [{"text": "never sent"}])
    completed = ask(
        "ask", "--input", str(scenario), "--model", model,
        "--session-db", str(scenario / "analyst.db"), "--question", QUESTION,
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_SESSION_ERROR
    assert "location: the session database is inside the input directory" in completed.stderr
    assert _tree(scenario) == before


def test_a_conversation_whose_input_went_away_is_not_resumed(
    ask: Ask, published, variance, tmp_path: Path
) -> None:
    copy = tmp_path / "copy of the run"
    copy.mkdir()
    for name in cli.OUTPUT_FILES:
        (copy / name).write_bytes((published / name).read_bytes())
    model = _script(ask, [calls(call("financial_summary")), _answer(variance)])
    first = ask(
        "ask", "--published", str(copy), "--model", model, "--session-db", "analyst.db",
        "--question", QUESTION,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    (copy / "report.json").unlink()
    refused = ask(*_continuation(first.stderr), "--question", "Again?")
    assert refused.returncode == cli.EXIT_SESSION_ERROR
    assert "input: the thread's input cannot be read" in refused.stderr


_FORMAT = '"format": "ai-cost-intelligence-scripted-model/v1"'


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json", "the script is not valid JSON"),
        ('{"format": "other/v1", "steps": [{"text": "x"}]}', '"format" must be'),
        (f'{{{_FORMAT}, {_FORMAT}, "steps": []}}', "the member 'format' appears twice"),
        (f'{{{_FORMAT}, "steps": []}}', '"steps" must be a list of 1 to 1000 steps'),
        (f'{{{_FORMAT}, "steps": [3]}}', "step 1 must be an object"),
        (f'{{{_FORMAT}, "steps": [{{"say": "x"}}]}}', "step 1 has unknown member(s): say"),
        (f'{{{_FORMAT}, "steps": [{{"error": "boom"}}]}}', '"error" must be "model_error"'),
        (f'{{{_FORMAT}, "steps": [{{"error": "unknown", "text": "x"}}]}}', "stands alone"),
        (f'{{{_FORMAT}, "steps": [{{"interrupt": false}}]}}', '"interrupt" must be true'),
        (f'{{{_FORMAT}, "steps": [{{"calls": {{}}}}]}}', '"calls" must be a list'),
        (
            f'{{{_FORMAT}, "steps": [{{"calls": [{{"name": "overview", "arguments": 3}}]}}]}}',
            '"arguments" must be an object or a string',
        ),
        (f'{{{_FORMAT}, "steps": [{{"usage": [1]}}]}}', '"usage" must be two non-negative'),
        (f'{{{_FORMAT}, "steps": [{{"usage": [NaN, 1]}}]}}', "NaN is not a JSON number"),
        (f'{{{_FORMAT}, "steps": [{{"expect": "x"}}]}}', '"expect" must be a list'),
        (None, "cannot read the script"),
    ],
)
def test_a_malformed_script_is_refused_before_the_input_is_read(
    ask: Ask, content: str | None, message: str
) -> None:
    path = ask.cwd / "script.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    completed = ask(
        "ask", "--input", "no such scenario", "--model", f"scripted:{path}", "--question", QUESTION
    )
    assert completed.returncode == cli.EXIT_MODEL_ERROR, completed.stderr
    assert f"invalid scripted model {path}: " in completed.stderr
    assert message in completed.stderr
    assert completed.stdout == ""


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def _with_argument(text: str) -> str:
    """A script whose one call's `text` argument is the JSON `text`, six levels down."""
    call_text = '{"name": "find", "arguments": {"text": ' + text + "}}"
    return "{" + _FORMAT + ', "steps": [{"calls": [' + call_text + "]}]}"


# Nesting the decoder itself refuses, and nesting it accepts but copying cannot handle.
_DECODER_REFUSES = 100_000
_COPYING_FAILS = 600


def test_the_nesting_cases_reach_the_limits_they_are_named_for() -> None:
    with pytest.raises(RecursionError):
        json.loads(_nested(_DECODER_REFUSES))
    accepted = json.loads(_nested(_COPYING_FAILS))
    with pytest.raises(RecursionError):
        copy.deepcopy(accepted)


@pytest.mark.parametrize(
    ("argument", "message"),
    [
        ("1e999", "the number 1e999 is too large to be held as a number"),
        ("-1e999", "the number -1e999 is too large to be held as a number"),
        ("9" * 5000, "the integer 999999999999...(5000 characters) is outside the range"),
        ("-" + "9" * 5000, "the integer -99999999999...(5001 characters) is outside the range"),
        (str(2**63), "the integer 9223372036854775808 is outside the range a script may hold"),
        (str(-(2**63) - 1), "the integer -9223372036854775809 is outside the range"),
        (_nested(_DECODER_REFUSES), "the script nests objects and lists deeper than 32 levels"),
        (_nested(_COPYING_FAILS), "the script nests objects and lists deeper than 32 levels"),
        (_nested(27), "the script nests objects and lists deeper than 32 levels"),
        ('"a\\ud800b"', "the script holds text with an unpaired surrogate (U+D800)"),
        ('["ok", "\\udfff"]', "the script holds text with an unpaired surrogate (U+DFFF)"),
        ('{"k\\udc00": 1}', "the script holds a member name with an unpaired surrogate"),
    ],
    ids=[
        "overflow",
        "negative-overflow",
        "integer-past-conversion-limit",
        "negative-integer-past-conversion-limit",
        "integer-past-64-bits",
        "negative-integer-past-64-bits",
        "nesting-the-decoder-refuses",
        "nesting-copying-cannot-handle",
        "one-level-past-the-limit",
        "lone-surrogate",
        "lone-surrogate-in-a-list",
        "lone-surrogate-in-a-member-name",
    ],
)
def test_an_unsupported_number_text_or_nesting_is_refused_before_anything_else(
    ask: Ask, published, argument: str, message: str
) -> None:
    path = ask.cwd / "script.json"
    path.write_text(_with_argument(argument), encoding="utf-8")
    model = f"scripted:{path}"
    runs = [
        ("ask", "--input", "no such scenario", "--model", model, "--question", QUESTION),
        ("ask", "--published", str(published), "--model", model,
         "--session-db", "sessions/analyst.db", "--question", QUESTION),
        ("ask", "--published", str(published), "--model", model,
         "--session-db", "sessions/analyst.db"),
    ]  # fmt: skip
    for args in runs:
        completed = ask(*args, stdin=f"{QUESTION}\n:quit\n")
        assert completed.returncode == cli.EXIT_MODEL_ERROR, (args, completed.stderr)
        assert completed.stderr.startswith(f"{cli.PROG}: error: invalid scripted model {path}: ")
        assert message in completed.stderr
        assert "Traceback" not in completed.stderr
        assert completed.stdout == ""
        assert sorted(p.name for p in ask.cwd.iterdir()) == ["script.json"], args


def test_finite_odd_arguments_and_the_deepest_nesting_play_store_and_resume(
    ask: Ask, published, variance
) -> None:
    """A float where text belongs is refused by the analyst, as a model's mistake is, and
    arguments nested to the limit are stored; resuming replays both identically."""
    steps = [
        calls(call("find", {"text": 1.5}), call("find", {"text": json.loads(_nested(26))})),
        calls(call("financial_summary")),
        _answer(variance),
        _answer(variance),
    ]
    model = _script(ask, steps)
    database = "analyst.db"
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=f"{QUESTION}\n:activity\n:quit\n",
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    assert "Question 1: answered." in first.stdout
    refused = "Q1  find  invalid_argument (invalid_value)  0 rows"
    assert f"> {refused}\n{refused}\nQ1  financial_summary  ok  2 rows\n" in first.stdout

    thread = _thread(ask("ask", "--session-db", database, "--list-sessions").stdout)
    second = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        stdin="Is it still the same?\n:quit\n",
    )  # fmt: skip
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert "Resumed: 1 question(s) asked and 3 model request(s) made so far" in second.stdout
    assert "Question 2: answered." in second.stdout


def test_valid_unicode_escapes_in_a_script_play_store_and_resume_unchanged(
    ask: Ask, published, variance
) -> None:
    words = "\U0001f4c8 caf\u00e9 \u65e5\u672c"
    steps = [calls(call("find", {"text": words}), call("financial_summary")), _answer(variance)]
    model = _script(ask, [*steps, _answer(variance)])
    script = (ask.cwd / "script.json").read_text("utf-8")
    assert "\\ud83d\\udcc8 caf\\u00e9" in script, "written as surrogate pair escapes"
    database = "analyst.db"
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=f"{QUESTION}\n:activity\n:sent\n:quit\n",
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    assert "Q1  find  ok  0 rows" in first.stdout
    shown = f"call find {json.dumps({'text': words})}"  # :sent writes JSON in ASCII
    assert shown in first.stdout
    thread = _thread(ask("ask", "--session-db", database, "--list-sessions").stdout)
    second = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        stdin="Still?\n:sent\n:quit\n",
    )  # fmt: skip
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert "Question 2: answered." in second.stdout
    assert shown in second.stdout


# --- Input that is not text --------------------------------------------------------------

EMOJI_QUESTION = "Was ist die Abweichung \U0001f4c8, caf\u00e9?"
NOT_TEXT = [
    (b"Q\xff?", "it is not utf-8 text (byte 2 of the line, 0xff, cannot be decoded)"),
    # A surrogate encoded as UTF-8 bytes, which a strict decoder refuses.
    (b"\xed\xa0\x80 lone", "it is not utf-8 text (byte 1 of the line, 0xed, cannot be decoded)"),
]


def _session_bytes(directory: Path) -> bytes:
    """Every byte of a session database and its journal files."""
    return b"".join(p.read_bytes() for p in sorted(directory.glob("analyst.db*")))


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
def test_interactive_lines_that_are_not_text_are_refused_and_valid_text_is_kept_exactly(
    ask: Ask, published, variance, decoding: str
) -> None:
    follow_up = "Und jetzt \U0001f9fe?"
    steps = [
        calls(call("financial_summary"), expect=[EMOJI_QUESTION]),
        _answer(variance),
        _answer(variance, expect=[follow_up]),
    ]
    model = _script(ask, steps)
    database = "analyst.db"
    typed = b"".join(line + b"\n" for line, _ in NOT_TEXT)
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=typed + f"{EMOJI_QUESTION}\n:sent\n:quit\n".encode(),
        **ask.decoding(decoding),
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    out = first.stdout
    for _, why in NOT_TEXT:
        assert f"That line was not used, because {why}. Nothing was sent. Type it again." in out
    assert "Question 1: answered." in out and "Question 2" not in out
    sent = out[out.index("Requests this process handed to the model: 2.") :]
    assert f"question 1, as typed: {EMOJI_QUESTION}" in sent
    assert "\ufffd" not in out and "Q?" not in out

    thread = _thread(ask("ask", "--session-db", database, "--list-sessions").stdout)
    second = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        stdin=b"\xff\n" + f"{follow_up}\n:sent\n:quit\n".encode(),
        **ask.decoding(decoding),
    )  # fmt: skip
    assert second.returncode == cli.EXIT_OK, second.stderr
    out = second.stdout
    assert "Resumed: 1 question(s) asked and 2 model request(s) made so far" in out
    assert "That line was not used, because it is not utf-8 text (byte 1 of the line" in out
    assert "Question 2: answered." in out
    sent = out[out.index("Requests this process handed to the model: 1.") :]
    assert f"question 1, as typed: {EMOJI_QUESTION}" in sent
    assert f"question 2, as typed: {follow_up}" in sent
    stored = _session_bytes(ask.cwd)
    assert EMOJI_QUESTION.encode() in stored and follow_up.encode() in stored
    assert b"Q?" not in stored and "\ufffd".encode() not in stored


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
def test_a_clarification_reply_that_is_not_text_leaves_the_clarification_waiting(
    ask: Ask, published, variance, decoding: str
) -> None:
    reply = "the final bill \U0001f9fe"
    steps = [calls(call("financial_summary")), calls(ASK_BILL), _answer(variance, expect=[reply])]
    completed = ask(
        "ask", "--published", str(published), "--model", _script(ask, steps),
        stdin=f"{QUESTION}\n".encode() + b"the \xff bill\n" + f"{reply}\n:sent\n:quit\n".encode(),
        **ask.decoding(decoding),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert (
        "That line was not used, because it is not utf-8 text (byte 5 of the line, 0xff, cannot "
        "be decoded). Nothing was sent. The clarification still waits for a reply. Type it again."
        in out
    )
    assert out.count("reply> ") == 2
    assert "Question 1: answered." in out
    sent = out[out.index("Requests this process handed to the model: 3.") :]
    assert f'"reply": {json.dumps(reply)}' in sent  # :sent writes JSON in ASCII


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
def test_a_stored_clarification_survives_replies_that_are_not_text(
    ask: Ask, published, variance, decoding: str
) -> None:
    steps = [
        calls(call("financial_summary")),
        calls(ASK_BILL),
        _answer(variance, expect=["the final bill"]),
    ]
    model = _script(ask, steps)
    database = "analyst.db"
    first = ask(
        "ask", "--published", str(published), "--model", model, "--session-db", database,
        stdin=f"{QUESTION}\n".encode() + b"\xff\n",
        **ask.decoding(decoding),
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    assert "The clarification still waits for a reply." in first.stdout
    listed = ask("ask", "--session-db", database, "--list-sessions")
    thread = _thread(listed.stdout)
    assert f"{thread}  awaiting_clarification" in listed.stdout

    refused = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        "--question", os.fsdecode(b"the \xff bill"), **ask.decoding(decoding),
    )  # fmt: skip
    assert refused.returncode == cli.EXIT_USAGE_ERROR, refused.stderr
    assert (
        "--question was not used, because it is not utf-8 text (byte 5, 0xff, cannot be "
        "decoded); nothing was read or sent" in refused.stderr
    )
    assert (
        f"{thread}  awaiting_clarification"
        in ask("ask", "--session-db", database, "--list-sessions").stdout
    )

    replied = ask(
        "ask", "--session-db", database, "--resume", thread, "--model", model,
        "--question", "the final bill", **ask.decoding(decoding),
    )  # fmt: skip
    assert replied.returncode == cli.EXIT_OK, replied.stderr
    assert "Resumed: 1 question(s) asked and 2 model request(s) made" in replied.stderr
    assert replied.stdout.startswith("\nQuestion 1: answered.")
    stored = _session_bytes(ask.cwd)
    assert b"the final bill" in stored
    assert b"the ? bill" not in stored and "the \ufffd bill".encode() not in stored


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
def test_a_one_shot_question_that_is_not_text_is_refused_before_anything_is_read(
    ask: Ask, decoding: str
) -> None:
    completed = ask(
        "ask", "--input", "no such scenario", "--model", "scripted:no-such-script.json",
        "--session-db", "analyst.db", "--question", os.fsdecode(b"Q\xff?"),
        **ask.decoding(decoding),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_USAGE_ERROR
    assert (
        "--question was not used, because it is not utf-8 text (byte 2, 0xff, cannot be "
        "decoded); nothing was read or sent" in completed.stderr
    )
    assert completed.stdout == ""
    assert os.listdir(ask.cwd) == []


def test_every_session_and_conversation_command_stays_offline_and_untraced(
    ask: Ask, published, variance
) -> None:
    """Each run above checks its own attempts; this one runs every mode in a row."""
    model = _script(ask, [calls(call("financial_summary")), _answer(variance)])
    runs = [
        ("ask", "--published", str(published), "--model", model, "--question", QUESTION),
        ("ask", "--published", str(published), "--model", model, "--session-db", "a.db"),
        ("ask", "--session-db", "a.db", "--list-sessions"),
        ("ask", "--published", str(published), "--preview-data"),
        ("ask", "--published", str(published), "--tool", "overview"),
    ]
    for args in runs:
        completed = ask(*args, stdin=f"{QUESTION}\n:quit\n")
        assert completed.returncode == cli.EXIT_OK, (args, completed.stderr)
    assert json.loads(ask(*runs[-1]).stdout)["tool"] == "overview"


def test_the_documented_scripted_example_prints_what_the_documentation_shows(ask: Ask) -> None:
    repository = Path(__file__).resolve().parents[2]
    script = repository / "examples" / "scripted-models" / "demo-variance.json"
    documented = (repository / "docs" / "command-line.md").read_text("utf-8")
    shown = documented.split("standard output reads:\n\n```text\n")[1].split("```")[0]
    assert ask("demo", "--output", "output/demo").returncode == cli.EXIT_OK
    completed = ask(
        "ask", "--published", "output/demo", "--model", f"scripted:{script}",
        "--question", "What is the variance?",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    assert completed.stdout.strip() == shown.strip()
    assert "It plays a fixed script and contacts no model service" in completed.stderr


_ELIDED = re.compile(r"^\[\.\.\..*\]$")
_PROMPT = re.compile(r"^(?:reply)?> ")


def _matches(documented: list[str], printed: list[str]) -> bool:
    """Whether the printed lines are the documented ones, where a line `[...]` stands for
    any number of printed lines and every other line must match exactly, in order."""
    segments: list[list[str]] = [[]]
    for line in documented:
        if _ELIDED.match(line):
            segments.append([])
        else:
            segments[-1].append(line)
    at = 0
    for number, segment in enumerate(segments):
        if number == 0:
            if printed[: len(segment)] != segment:
                return False
            at = len(segment)
            continue
        found = next(
            (i for i in range(at, len(printed) - len(segment) + 1)
             if printed[i : i + len(segment)] == segment),
            None,
        )  # fmt: skip
        if found is None:
            return False
        at = found + len(segment)
    return at == len(printed) or not segments[-1]


def test_the_analyst_guide_transcripts_are_what_the_command_prints(ask: Ask) -> None:
    repository = Path(__file__).resolve().parents[2]
    guide = (repository / "docs" / "analyst.md").read_text("utf-8")
    blocks = [block.split("```")[0] for block in guide.split("```text\n")[1:]]
    started, resumed = [block for block in blocks if block.startswith("$ ")]
    shutil.copytree(
        repository / "examples" / "scripted-models", ask.cwd / "examples" / "scripted-models"
    )
    assert ask("demo", "--output", "./output/demo").returncode == cli.EXIT_OK
    shown_home = "/home/you/ai-cost-intelligence-aws"
    shown_thread = re.search(r"Session: kept as ([0-9a-f]{32}) ", started).group(1)
    thread = None
    for block in (started, resumed):
        for command in block.split("$ ")[1:]:
            lines = command.rstrip("\n").split("\n")
            argv = shlex.split(lines[0])
            assert argv[0] == "ai-cost-intelligence"
            if thread is not None:
                argv = [thread if a == shown_thread else a for a in argv]
            typed = [_PROMPT.sub("", line, count=1) for line in lines[1:] if _PROMPT.match(line)]
            expected = [line for line in lines[1:] if not _PROMPT.match(line)]
            while expected and expected[-1] == "":
                expected.pop()
            completed = ask(*argv[1:], stdin="".join(f"{line}\n" for line in typed))
            assert completed.returncode == cli.EXIT_OK, completed.stderr
            assert completed.stderr == ""
            if thread is None:
                thread = re.search(r"Session: kept as ([0-9a-f]{32}) ", completed.stdout).group(1)
            printed = [
                _PROMPT.sub("", line, count=1)
                .replace(str(ask.cwd.resolve()), shown_home)
                .replace(thread, shown_thread)
                for line in completed.stdout.split("\n")
            ]
            while printed and printed[-1] == "":
                printed.pop()
            assert _matches(expected, printed), "\n".join(printed)
