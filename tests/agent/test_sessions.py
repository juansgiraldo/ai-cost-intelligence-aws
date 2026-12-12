"""Stored conversations across processes: the real graph, the real SQLite checkpointer and
a scripted model, offline.

Each conversation is written by a child process (`session_child.py`) and continued,
checked or tampered with by another process, so nothing survives a restart except the
session database. Children run with the network and tracing blocked and report any
attempt. A child can die on purpose part way through a model request or a tool step.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from agent_scripts import find_fact, submit, value
from analyst_inputs import SCENARIOS
from langchain_core.messages import AIMessage

from ai_cost_intelligence.analyst.agent.graph import Agent
from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel, call, respond
from ai_cost_intelligence.analyst.agent.session import (
    forget_session,
    list_sessions,
    resume_session,
    start_session,
)
from ai_cost_intelligence.analyst.agent.state import calls_of, registry_digests
from ai_cost_intelligence.analyst.agent.store import SessionError, SessionStore, StrictSerializer
from ai_cost_intelligence.analyst.limits import Limits
from ai_cost_intelligence.analyst.source import open_scenario

CHILD = Path(__file__).with_name("session_child.py")
DIED = 17


def _spec(db: Path, **spec: Any) -> str:
    if isinstance(spec.get("limits"), Limits):
        spec["limits"] = asdict(spec["limits"])
    return json.dumps({"db": str(db), **spec})


def _child(db: Path, *, died: bool = False, **spec: Any) -> dict[str, Any]:
    run = subprocess.run(
        [sys.executable, str(CHILD), _spec(db, **spec)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if died:
        assert run.returncode == DIED, run.stderr
        return {}
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout.strip().splitlines()[-1])
    assert result["attempts"] == [] and result["tracers"] == []
    return result


def _start(db: Path, directory: Path, script: str, *ops: list[str], **spec: Any) -> dict:
    return _child(db, input=["scenario", str(directory)], script=script, ops=list(ops), **spec)


def _resume(db: Path, thread: str, script: str, *ops: list[str], **spec: Any) -> dict:
    return _child(db, thread=thread, script=script, ops=list(ops), **spec)


def _variance(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount")))


@pytest.fixture
def scenario(inputs, tmp_path: Path) -> Path:
    """A copy of the demo scenario that a test may change."""
    target = tmp_path / "input" / "demo"
    shutil.copytree(inputs.directory("demo"), target)
    return target


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "sessions" / "agent.db"


def _only_thread(db: Path) -> str:
    (summary,) = list_sessions(db)
    return summary.thread


# --- Continuing across processes ---------------------------------------------------------


def test_a_follow_up_cites_facts_delivered_before_a_restart(scenario: Path, db: Path) -> None:
    first = _start(db, scenario, "variance", ["ask", "What is the variance?"])
    assert first["turns"] == [["answered", "answered", 1]]
    second = _resume(db, first["thread"], "cite", ["ask", "And the variance again?"])
    assert second["turns"] == [["answered", "answered", 2]]
    assert second["requests"] == 1
    conversation = second["conversation"]
    (statement,) = conversation["questions"][1]["statements"]
    cited = dict(statement[1])["fact"]
    assert conversation["delivered"][cited] == 1, "the fact was delivered before the restart"
    assert len(conversation["ledger"]) == 1 and conversation["budget"]["requests"] == 3


def test_answers_given_in_two_processes_resume_in_a_third(scenario: Path, db: Path) -> None:
    first = _start(db, scenario, "variance", ["ask", "What is the variance?"])
    thread = first["thread"]
    second = _resume(db, thread, "variance", ["ask", "And the variance again?"])
    assert second["turns"] == [["answered", "answered", 2]]
    third = _resume(db, thread, "cite", ["ask", "Once more?"])
    assert third["turns"] == [["answered", "answered", 3]]
    # Each process numbers its calls from the start, so the stored submissions reuse ids:
    # every acceptance is matched to the response it closes, not to an id.
    store = SessionStore.read_only(db)
    try:
        messages = (store.latest(thread) or {})["messages"]
    finally:
        store.close()
    submitted = [
        c.id
        for m in messages
        if isinstance(m, AIMessage)
        for c in calls_of(m)
        if c.name == "submit_answer"
    ]
    assert len(submitted) == 3 and len(set(submitted)) < 3
    resume_session(db, thread, ScriptedChatModel()).close()


def test_a_clarification_paused_in_one_process_is_answered_in_another(
    scenario: Path, db: Path
) -> None:
    first = _start(db, scenario, "clarify", ["ask", "What is the variance?"])
    assert first["turns"] == [["awaiting_clarification", "clarification", 1]]
    (summary,) = list_sessions(db)
    assert (summary.state, summary.questions) == ("awaiting_clarification", 1)
    second = _resume(db, first["thread"], "cite", ["reply", "The total bill"])
    assert second["turns"] == [["answered", "answered", 1]]
    question = second["conversation"]["budget"]["question"]
    assert (question["requests"], second["requests"]) == (3, 1), "the reply kept its budget"
    assert second["conversation"]["questions"][0]["clarifications"] == 1


def test_tool_and_repair_budgets_carry_over_a_restart(scenario: Path, db: Path) -> None:
    limits = Limits(question_tool_calls=3)
    first = _start(db, scenario, "budget_first", ["ask", "What is the variance?"], limits=limits)
    question = first["conversation"]["budget"]["question"]
    assert (question["tool_calls"], question["repairs"], question["requests"]) == (2, 1, 3)
    second = _resume(db, first["thread"], "budget_second", ["reply", "The total"], limits=limits)
    assert second["turns"] == [["unverified", "repair_limit_reached", 1]]
    question = second["conversation"]["budget"]["question"]
    assert (question["tool_calls"], question["repairs"], question["requests"]) == (3, 2, 6)
    withheld = [a for a in second["activity"] if a["status"] == "withheld"]
    assert [(a["tool"], a["reason"]) for a in withheld] == [
        ("billing_history", "tool_limit_reached")
    ]


def test_request_and_conversation_budgets_carry_over_restarts(scenario: Path, db: Path) -> None:
    limits = Limits(conversation_requests=5, question_requests=3)
    first = _start(db, scenario, "three_reads", ["ask", "First?"], limits=limits)
    assert first["turns"] == [["unverified", "request_limit_reached", 1]]
    second = _resume(db, first["thread"], "three_reads", ["ask", "Second?"], limits=limits)
    assert second["turns"] == [["unverified", "conversation_request_limit_reached", 2]]
    assert second["requests"] == 2 and second["conversation"]["budget"]["requests"] == 5
    third = _resume(db, first["thread"], "never", ["ask", "Third?"], limits=limits)
    assert third["turns"] == [["not_started", "conversation_request_limit_reached", None]]
    assert third["requests"] == 0


def test_a_session_made_under_other_limits_is_refused(scenario: Path, db: Path) -> None:
    first = _start(db, scenario, "variance", ["ask", "What is the variance?"])
    refused = _resume(db, first["thread"], "never", limits=Limits(question_tool_calls=3))
    assert refused == {"error": "budget", "attempts": [], "tracers": []}


# --- Interrupted runs ----------------------------------------------------------------------


def test_a_request_interrupted_by_a_dead_process_is_never_sent_again(
    scenario: Path, db: Path
) -> None:
    _start(db, scenario, "die_in_request", ["ask", "What is the variance?"], died=True)
    thread = _only_thread(db)
    assert list_sessions(db)[0].state == "stopped"

    resumed = _resume(db, thread, "never", ["resume"])
    assert resumed["turns"] == [["model_error", "request_outcome_unknown", 1]]
    assert resumed["requests"] == 0
    budget = resumed["conversation"]["budget"]
    assert (budget["requests"], budget["unknown_requests"], budget["reservation"]) == (1, 1, None)

    again = _resume(db, thread, "never", ["resume"], ["resume"])
    assert again["turns"] == [["model_error", "request_outcome_unknown", 1]] * 2
    assert again["requests"] == 0 and len(again["outcomes"]) == 1

    later = _resume(db, thread, "variance", ["ask", "Again: what is the variance?"])
    assert later["turns"] == [["answered", "answered", 2]] and later["requests"] == 2
    assert later["conversation"]["budget"]["requests"] == 3


def test_a_tool_step_cut_short_by_a_dead_process_is_rebuilt_from_its_checkpoint(
    scenario: Path, db: Path
) -> None:
    _start(db, scenario, "tools", ["ask", "What is the variance?"], die_after_calls=2, died=True)
    thread = _only_thread(db)
    resumed = _resume(db, thread, "cite", ["resume"])
    assert resumed["turns"] == [["answered", "answered", 1]] and resumed["requests"] == 1

    # The same conversation run in one go, with nothing interrupted.
    model = ScriptedChatModel(
        steps=[
            respond(
                call("financial_summary"),
                call("overview"),
                call("find", {"text": 1.5}),
                call("discrepancies"),
                call("billing_history"),
            ),
            _variance,
        ]
    )
    reference = Agent(open_scenario(scenario), model)
    assert reference.ask("What is the variance?").status == "answered"
    assert resumed["conversation"] == reference.conversation.state()
    assert resumed["registry"] == registry_digests(reference.analyst)
    assert len(resumed["conversation"]["ledger"]) == 5


# --- Refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize("replacement", ["other_figures", "text_only"])
def test_a_changed_scenario_is_refused(inputs, scenario: Path, db: Path, replacement: str) -> None:
    thread = _start(db, scenario, "variance", ["ask", "What is the variance?"])["thread"]
    shutil.rmtree(scenario)
    if replacement == "other_figures":
        shutil.copytree(SCENARIOS / "missing-price", scenario)
    else:  # the same figures, with report text changed behind its handles
        shutil.copytree(inputs.directory("demo:injected"), scenario)
    with pytest.raises(SessionError) as refused:
        resume_session(db, thread, ScriptedChatModel())
    assert refused.value.code == "input_changed"


def test_a_changed_published_run_is_refused(inputs, tmp_path: Path, db: Path) -> None:
    published = tmp_path / "input" / "published"
    shutil.copytree(inputs.published("demo"), published)
    thread = _child(
        db,
        input=["published_run", str(published)],
        script="variance",
        ops=[["ask", "What is the variance?"]],
    )["thread"]
    report = published / "report.json"
    report.write_bytes(report.read_bytes() + b"\n")
    with pytest.raises(SessionError) as refused:
        resume_session(db, thread, ScriptedChatModel())
    assert refused.value.code == "input"


def _tamper(db: Path, thread: str, change: Any) -> None:
    """Change the thread's last checkpoint as someone editing the file could."""
    serde = StrictSerializer()
    with closing(sqlite3.connect(db)) as connection, connection:
        row = connection.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints WHERE thread_id = ? "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (thread,),
        ).fetchone()
        checkpoint = serde.loads_typed((row[1], row[2]))
        type_tag, data = change(checkpoint, serde)
        connection.execute(
            "UPDATE checkpoints SET type = ?, checkpoint = ? WHERE checkpoint_id = ?",
            (type_tag, data, row[0]),
        )


def _edit(edit: Any) -> Any:
    def change(checkpoint: dict, serde: StrictSerializer) -> tuple[str, bytes]:
        edit(checkpoint["channel_values"])
        return serde.dumps_typed(checkpoint)

    return change


def _set_fact_question(values: dict) -> None:
    delivered = values["conversation"]["delivered"]
    delivered[next(iter(delivered))] = 2


def _change_result_message(values: dict) -> None:
    from langchain_core.messages import ToolMessage

    for index, message in enumerate(values["messages"]):
        if isinstance(message, ToolMessage) and '"facts"' in message.content:
            values["messages"][index] = ToolMessage(
                message.content.replace('"facts":[', '"facts":[ ', 1),
                tool_call_id=message.tool_call_id,
            )
            return


def _remove_call(values: dict) -> None:
    # Remove a logged call and keep the counters consistent with the shorter log: only
    # the results the model was sent still show the call.
    conversation = values["conversation"]
    removed = conversation["ledger"].pop(2)
    question = conversation["budget"]["question"]
    question["tool_calls"] -= 1
    question["result_bytes"] -= removed["bytes"]


def _unapproved(checkpoint: dict, serde: StrictSerializer) -> tuple[str, bytes]:
    from decimal import Decimal

    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    checkpoint["channel_values"]["turn"]["usage"] = [Decimal(1)]
    return JsonPlusSerializer().dumps_typed(checkpoint)


TAMPERING = {
    "logged_arguments": (
        _edit(lambda v: v["conversation"]["ledger"][0].update(arguments={"page": 9})),
        "ledger",
    ),
    "result_digest": (
        _edit(lambda v: v["conversation"]["ledger"][1].update(digest="0" * 64)),
        "ledger",
    ),
    "withheld_result": (
        _edit(lambda v: v["conversation"]["ledger"][2].update(delivered=False)),
        "ledger",
    ),
    "extra_delivered_fact": (
        _edit(lambda v: v["conversation"]["delivered"].update(F999=1)),
        "delivered",
    ),
    "fact_question": (_edit(_set_fact_question), "delivered"),
    "fact_registry": (_edit(lambda v: v["registry"]["facts"].__setitem__(1, "0" * 64)), "registry"),
    "handle_registry": (
        _edit(lambda v: v["registry"]["handles"].__setitem__(0, v["registry"]["handles"][0] + 1)),
        "registry",
    ),
    "request_count": (
        _edit(lambda v: v["conversation"]["budget"].update(requests=3)),
        "budget",
    ),
    "tool_count": (
        _edit(lambda v: v["conversation"]["budget"]["question"].update(tool_calls=1)),
        "budget",
    ),
    "question_text": (
        _edit(lambda v: v["conversation"]["questions"][0].update(text="Something else?")),
        "messages",
    ),
    "answer": (
        _edit(lambda v: v["conversation"]["questions"][0]["statements"][0].__setitem__(0, "x")),
        "conversation",
    ),
    "result_sent": (_edit(_change_result_message), "messages"),
    "call_removed": (_edit(_remove_call), "messages"),
    "reader_version": (_edit(lambda v: v["input"].update(reader_version="0.0.0")), "input_changed"),
    "unapproved_type": (_unapproved, "unapproved_data"),
}


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory, inputs) -> tuple[Path, Path, str]:
    root = tmp_path_factory.mktemp("stored")
    directory = root / "input" / "demo"
    shutil.copytree(inputs.directory("demo"), directory)
    db = root / "sessions" / "agent.db"
    thread = _start(db, directory, "tools", ["ask", "What is the variance?"])["thread"]
    return db, directory, thread


def _copy(db: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
    return target


@pytest.mark.parametrize("change", TAMPERING)
def test_an_altered_record_is_refused(stored, tmp_path: Path, change: str) -> None:
    source, _, thread = stored
    db = _copy(source, tmp_path / "copy" / "agent.db")
    resume_session(db, thread, ScriptedChatModel()).close()  # the copy itself resumes
    edit, code = TAMPERING[change]
    _tamper(db, thread, edit)
    model = ScriptedChatModel()
    with pytest.raises(SessionError) as refused:
        resume_session(db, thread, model)
    assert refused.value.code == code, str(refused.value)
    assert model.requests == []


REPAIR_LIMITS = Limits(question_tool_calls=3)


@pytest.fixture(scope="module")
def paused(tmp_path_factory: pytest.TempPathFactory, inputs) -> dict[str, tuple[Path, str]]:
    """Questions paused for a clarification: one after two requests, and one after three
    requests, two tool calls, a rejected submission and its repair."""
    root = tmp_path_factory.mktemp("paused")
    directory = root / "input" / "demo"
    shutil.copytree(inputs.directory("demo"), directory)
    made = {}
    for name, script, limits in (
        ("clarified", "clarify", None),
        ("repaired", "budget_first", REPAIR_LIMITS),
    ):
        db = root / name / "agent.db"
        result = _start(db, directory, script, ["ask", "What is the variance?"], limits=limits)
        assert result["turns"] == [["awaiting_clarification", "clarification", 1]]
        made[name] = (db, result["thread"])
    return made


def _counters(**changed: int) -> Any:
    def edit(values: dict) -> None:
        budget = values["conversation"]["budget"]
        for name, count in changed.items():
            target = budget if name == "conversation_requests" else budget["question"]
            target["requests" if name == "conversation_requests" else name] = count

    return _edit(edit)


ACCOUNTING = {
    # The question's two requests, said to be none: eight more would have been allowed.
    "requests_cleared": ("clarified", _counters(requests=0)),
    "requests_lowered": ("clarified", _counters(requests=1)),
    "both_request_counts_lowered": ("repaired", _counters(requests=2, conversation_requests=2)),
    "repairs_lowered": ("repaired", _counters(repairs=0)),
    "submissions_lowered": ("repaired", _counters(submissions=0)),
}


@pytest.mark.parametrize("change", ACCOUNTING)
def test_a_question_counter_lower_than_its_messages_show_is_refused(
    paused, tmp_path: Path, change: str
) -> None:
    name, edit = ACCOUNTING[change]
    source, thread = paused[name]
    limits = REPAIR_LIMITS if name == "repaired" else Limits()
    db = _copy(source, tmp_path / "copy" / "agent.db")
    resume_session(db, thread, ScriptedChatModel(), limits).close()  # the copy resumes
    _tamper(db, thread, edit)
    model = ScriptedChatModel()
    with pytest.raises(SessionError) as refused:
        resume_session(db, thread, model, limits)
    assert refused.value.code == "budget", str(refused.value)
    assert model.requests == []


# --- Reading before the location is known ------------------------------------------------------


def _tree(directory: Path) -> dict[str, tuple[str, int, int]]:
    """Every file under `directory`: its content digest, size and modification time."""
    found = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() or path.is_symlink():
            info = path.lstat()
            content = path.read_bytes() if path.is_file() else os.readlink(path).encode()
            found[str(path.relative_to(directory))] = (
                hashlib.sha256(content).hexdigest(),
                info.st_size,
                info.st_mtime_ns,
            )
    return found


def _died(db: Path, scenario: Path) -> str:
    """A thread whose process died with a request out, its last writes only in the log."""
    _start(db, scenario, "die_in_request", ["ask", "What is the variance?"], died=True)
    log = db.with_name(db.name + "-wal")
    assert log.stat().st_size > 0
    return _only_thread(db)


def test_a_database_and_log_copied_into_the_input_are_refused_untouched(
    scenario: Path, db: Path
) -> None:
    thread = _died(db, scenario)
    copy = scenario / "agent.db"
    for suffix in ("", "-wal"):  # no shared-memory file: SQLite would create one to read
        shutil.copyfile(db.with_name(db.name + suffix), copy.with_name(copy.name + suffix))
    before = _tree(scenario)

    # The copy is read with its log's committed writes, which hold the stopped question.
    (summary,) = list_sessions(copy)
    assert (summary.thread, summary.state, summary.questions) == (thread, "stopped", 1)
    model = ScriptedChatModel()
    for attempt in (
        lambda: resume_session(copy, thread, model),
        lambda: forget_session(copy, thread),
    ):
        with pytest.raises(SessionError) as refused:
            attempt()
        assert refused.value.code == "location"
    assert model.requests == []
    assert _tree(scenario) == before

    resumed = _resume(db, thread, "never", ["resume"])  # the original, outside, still resumes
    assert resumed["turns"] == [["model_error", "request_outcome_unknown", 1]]


@pytest.mark.parametrize("suffix", ["-shm", "-wal", "-journal", "-lock"])
def test_no_companion_is_read_or_written_through_a_link(
    scenario: Path, db: Path, tmp_path: Path, suffix: str
) -> None:
    thread = _died(db, scenario)
    companion = db.with_name(db.name + suffix)
    planted = scenario / f"planted{suffix}"
    if companion.exists():
        shutil.move(companion, planted)
    companion.symlink_to(planted)
    before = _tree(scenario)
    model = ScriptedChatModel()
    for attempt in (
        lambda: list_sessions(db),
        lambda: resume_session(db, thread, model),
        lambda: forget_session(db, thread),
    ):
        with pytest.raises(SessionError) as refused:
            attempt()
        assert refused.value.code == "location"
    assert model.requests == [] and _tree(scenario) == before


# --- One process per thread ----------------------------------------------------------------


def test_a_thread_is_used_by_one_process_at_a_time(scenario: Path, db: Path) -> None:
    thread = _start(db, scenario, "variance", ["ask", "What is the variance?"])["thread"]
    holder = subprocess.Popen(
        [sys.executable, str(CHILD), _spec(db, thread=thread, script="never", hold=True)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert json.loads(holder.stdout.readline()) == {"ready": thread}
        model = ScriptedChatModel()
        with pytest.raises(SessionError) as refused:
            resume_session(db, thread, model)
        assert refused.value.code == "in_use" and model.requests == []
        with pytest.raises(SessionError, match="in_use"):
            forget_session(db, thread)
        other = _resume(db, thread, "variance", ["ask", "Again?"])
        assert other["error"] == "in_use"
    finally:
        holder.kill()  # no clean exit: the kernel ends its lock, no process id is trusted
        holder.wait()
    with resume_session(db, thread, ScriptedChatModel()) as agent:
        with pytest.raises(SessionError, match="in_use"):
            resume_session(db, thread, ScriptedChatModel())
        assert agent.conversation.budget.requests == 2
    resume_session(db, thread, ScriptedChatModel()).close()


def test_sessions_are_listed_and_forgotten_independently(scenario: Path, db: Path) -> None:
    kept = _start(db, scenario, "variance", ["ask", "What is the variance?"])["thread"]
    gone = _start(db, scenario, "clarify", ["ask", "Which bill?"])["thread"]
    summaries = {s.thread: s for s in list_sessions(db)}
    assert summaries[kept].state == "idle" and summaries[kept].last_outcome == "answered"
    assert summaries[gone].state == "awaiting_clarification"
    assert summaries[kept].location == str(scenario)

    forget_session(db, gone)
    assert [s.thread for s in list_sessions(db)] == [kept]
    with closing(sqlite3.connect(db)) as connection:
        for table in ("checkpoints", "writes"):
            count = connection.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = ?", (gone,)
            ).fetchone()[0]
            assert count == 0
    with pytest.raises(SessionError, match="unknown_thread"):
        resume_session(db, gone, ScriptedChatModel())
    with pytest.raises(SessionError, match="unknown_thread"):
        forget_session(db, gone)
    later = _resume(db, kept, "cite", ["ask", "Again?"])
    assert later["turns"] == [["answered", "answered", 2]]


def test_a_thread_id_must_be_one_this_program_makes(db: Path, scenario: Path) -> None:
    _start(db, scenario, "variance", ["ask", "What is the variance?"])
    for thread in ("", "../x", "A" * 32, "0" * 31):
        with pytest.raises(SessionError, match="unknown_thread"):
            resume_session(db, thread, ScriptedChatModel())


def test_starting_stores_nothing_until_a_question_is_asked(scenario: Path, db: Path) -> None:
    with start_session(db, open_scenario(scenario), ScriptedChatModel()) as agent:
        assert agent.values() == {}
    assert list_sessions(db) == []
    allowed = {db.name + suffix for suffix in ("", "-wal", "-shm", "-journal", "-lock")}
    assert set(os.listdir(db.parent)) <= allowed
