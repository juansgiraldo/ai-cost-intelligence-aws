"""The session database itself: strict serialization, what is stored, permissions, where
the files may lie, and which files are refused.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import ormsgpack
import pytest
from agent_scripts import find_fact, load_case, play, submit, value
from analyst_inputs import CASES
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt

from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel, call, respond
from ai_cost_intelligence.analyst.agent.session import (
    list_sessions,
    resume_session,
    start_session,
)
from ai_cost_intelligence.analyst.agent.store import (
    ERROR_CHANNEL,
    ERROR_NOT_STORED,
    SESSION_FORMAT,
    SessionError,
    SessionStore,
    StrictSerializer,
    UnapprovedData,
)
from ai_cost_intelligence.analyst.conversation import Conversation
from ai_cost_intelligence.analyst.source import open_scenario


def _variance(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount")))


@pytest.fixture
def scenario(inputs, tmp_path: Path) -> Path:
    target = tmp_path / "input" / "demo"
    shutil.copytree(inputs.directory("demo"), target)
    return target


def _files(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


# --- Serialization -------------------------------------------------------------------------


def test_only_messages_interrupts_and_plain_data_are_stored() -> None:
    serde = StrictSerializer()
    for kept in (
        {"a": [1, "x", None, 1.5, True]},
        [
            HumanMessage("q"),
            AIMessage("", tool_calls=[call("overview")]),
            ToolMessage("r", tool_call_id="c"),
        ],
        Interrupt(value={"question": "Which?", "options": []}),
        None,
    ):
        assert serde.loads_typed(serde.dumps_typed(kept)) == kept
    for refused in (Decimal(1), {1, 2}, Path("/tmp"), SystemMessage("s"), b"x"):
        with pytest.raises(UnapprovedData):
            serde.dumps_typed(refused)


@pytest.mark.parametrize(
    "stored",
    [Decimal(1), {1}, Path("/tmp"), SystemMessage("s"), {"nested": [Decimal(2)]}],
    ids=["decimal", "set", "path", "system-message", "nested"],
)
def test_a_type_not_approved_is_refused_when_read(stored: Any) -> None:
    # LangGraph's own serializer would revive these; the strict one refuses them unread.
    with pytest.raises(UnapprovedData):
        StrictSerializer().loads_typed(JsonPlusSerializer().dumps_typed(stored))


def test_a_constructor_named_in_stored_data_is_refused_before_it_is_looked_up(
    monkeypatch,
) -> None:
    import importlib

    imported: list[str] = []
    real = importlib.import_module
    monkeypatch.setattr(
        importlib, "import_module", lambda name, *a: imported.append(name) or real(name, *a)
    )
    payload = ormsgpack.packb(["os", "system", "echo pwned"])
    data = ormsgpack.packb({"x": ormsgpack.Ext(1, payload)})
    with pytest.raises(UnapprovedData, match="os.system"):
        StrictSerializer().loads_typed(("msgpack", data))
    assert imported == []


@pytest.mark.parametrize("type_tag", ["pickle", "json", "bytes", "bytearray", "other"])
def test_no_other_serialization_is_read(type_tag: str) -> None:
    with pytest.raises(UnapprovedData):
        StrictSerializer().loads_typed((type_tag, b"\x80\x04N."))


def test_the_saver_replaces_the_error_channel_langgraph_uses() -> None:
    from langgraph._internal._constants import ERROR

    assert ERROR == ERROR_CHANNEL


def test_a_failed_steps_error_text_is_not_stored(scenario: Path, tmp_path: Path) -> None:
    db = tmp_path / "sessions" / "agent.db"
    model = ScriptedChatModel(steps=[respond(call("financial_summary")), _variance])
    agent = start_session(db, open_scenario(scenario), model)

    def broken(*args: object, **kwargs: object) -> None:
        raise ValueError("SECRET report text from a defect")

    original = Conversation.run_tool
    Conversation.run_tool = broken  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="SECRET"):
            agent.ask("What is the variance?")
    finally:
        Conversation.run_tool = original  # type: ignore[method-assign]
    store = SessionStore.read_only(db)
    rows = list(store.all_rows())
    store.close()
    assert not any(b"SECRET" in data for _, _, data in rows)
    with closing(sqlite3.connect(db)) as connection:
        stored = connection.execute(
            "SELECT type, value FROM writes WHERE channel = ?", (ERROR_CHANNEL,)
        ).fetchall()
    assert [StrictSerializer().loads_typed(row) for row in stored] == [ERROR_NOT_STORED]
    # The read-only step runs again from the last checkpoint once the defect is gone.
    assert agent.resume().status == "answered"
    agent.close()


# --- What is stored ------------------------------------------------------------------------


def test_report_text_is_never_stored(inputs, tmp_path: Path) -> None:
    path = CASES / "23-injected-text.json"
    case = play(inputs, path, "scenario")
    model = ScriptedChatModel(steps=[*case.calling(), case.answering()])
    db = tmp_path / "sessions" / "agent.db"
    with start_session(db, inputs.open("demo:injected", "scenario"), model) as agent:
        assert agent.ask(case.case["question"]).status == "answered"
    store = SessionStore.read_only(db)
    serde = StrictSerializer()
    decoded = [serde.loads_typed((type_tag, data)) for _, type_tag, data in store.all_rows()]
    store.close()
    with closing(sqlite3.connect(db)) as connection:
        metadata = [row[0] for row in connection.execute("SELECT metadata FROM checkpoints")]
    text = json.dumps(decoded, default=lambda m: getattr(m, "content", None) or repr(m))
    raw = b"".join(p.read_bytes() for p in db.parent.iterdir())
    for injected in load_case(path)["injected_text"]:
        assert injected not in text
        assert injected.encode() not in raw
        assert all(injected.encode() not in bytes(m) for m in metadata)


# --- Files, permissions and locations -----------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="owner-only permissions are POSIX modes")
def test_every_file_is_owner_only(scenario: Path, tmp_path: Path) -> None:
    db = tmp_path / "new" / "sessions" / "agent.db"
    with start_session(db, open_scenario(scenario), ScriptedChatModel(steps=[_variance])) as agent:
        agent.ask("What is the variance?")
        files = sorted(p.name for p in db.parent.iterdir())
        assert files[0] == "agent.db" and set(files) <= {
            "agent.db",
            "agent.db-wal",
            "agent.db-shm",
            "agent.db-journal",
            "agent.db-lock",
        }
        for name in files:
            assert stat.S_IMODE((db.parent / name).stat().st_mode) == 0o600, name
    assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700


def test_a_database_inside_the_input_directory_is_refused(scenario: Path) -> None:
    before = _files(scenario)
    for db in (scenario / "agent.db", scenario / "nested" / "agent.db"):
        with pytest.raises(SessionError, match="location"):
            start_session(db, open_scenario(scenario), ScriptedChatModel())
    assert _files(scenario) == before and not (scenario / "nested").exists()


def test_a_symbolic_link_into_the_input_directory_is_refused(
    scenario: Path, tmp_path: Path
) -> None:
    link = tmp_path / "link"
    link.symlink_to(scenario, target_is_directory=True)
    with pytest.raises(SessionError, match="location"):
        start_session(link / "agent.db", open_scenario(scenario), ScriptedChatModel())

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "agent.db-wal").symlink_to(scenario / "planted-wal")
    with pytest.raises(SessionError, match="location"):
        start_session(sessions / "agent.db", open_scenario(scenario), ScriptedChatModel())
    assert not (scenario / "planted-wal").exists() and not (sessions / "agent.db").exists()


def test_a_database_moved_into_its_input_directory_is_refused(
    scenario: Path, tmp_path: Path
) -> None:
    db = tmp_path / "sessions" / "agent.db"
    with start_session(db, open_scenario(scenario), ScriptedChatModel(steps=[_variance])) as agent:
        agent.ask("What is the variance?")
        thread = agent.thread
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    moved = scenario / "agent.db"
    shutil.move(db, moved)
    before = _files(scenario)
    model = ScriptedChatModel()
    with pytest.raises(SessionError, match="location"):
        resume_session(moved, thread, model)
    assert _files(scenario) == before and model.requests == []
    shutil.move(moved, db)
    resume_session(db, thread, ScriptedChatModel()).close()


def test_a_database_with_no_shared_memory_file_is_still_read(
    scenario: Path, tmp_path: Path
) -> None:
    # As on Linux, where SQLite removes its companions when the last connection closes.
    db = tmp_path / "sessions" / "agent.db"
    with start_session(db, open_scenario(scenario), ScriptedChatModel(steps=[_variance])) as agent:
        agent.ask("What is the variance?")
        thread = agent.thread
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        db.with_name(db.name + suffix).unlink(missing_ok=True)
    assert [s.thread for s in list_sessions(db)] == [thread]
    assert sorted(p.name for p in db.parent.iterdir()) == ["agent.db", "agent.db-lock"]
    resume_session(db, thread, ScriptedChatModel()).close()


def _rows(connection: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        "checkpoints": connection.execute("SELECT * FROM checkpoints ORDER BY 1, 2, 3").fetchall(),
        "writes": connection.execute("SELECT * FROM writes ORDER BY 1, 2, 3, 4, 5").fetchall(),
    }


def test_a_log_is_read_to_its_last_committed_transaction(scenario: Path, tmp_path: Path) -> None:
    db = tmp_path / "sessions" / "agent.db"
    copies = tmp_path / "copies"
    model = ScriptedChatModel(steps=[respond(call("financial_summary")), _variance])
    with start_session(db, open_scenario(scenario), model) as agent:
        agent.ask("What is the variance?")
        for name in ("ours", "sqlite"):  # copied while open, so the log holds the writes
            (copies / name).mkdir(parents=True)
            for suffix in ("", "-wal"):
                shutil.copyfile(db.with_name(db.name + suffix), copies / name / f"agent.db{suffix}")
    ours, reference = copies / "ours" / "agent.db", copies / "sqlite" / "agent.db"
    log = ours.with_name("agent.db-wal")
    page_size = int.from_bytes(log.read_bytes()[8:12], "big")
    assert log.stat().st_size > 32

    with closing(sqlite3.connect(reference)) as connection:  # SQLite's own recovery
        expected = _rows(connection)
    assert expected["checkpoints"]
    # After the last commit: a torn frame, then a whole frame that belongs to no log.
    for tail in (os.urandom(24 + page_size // 2), os.urandom(24 + page_size)):
        with open(log, "ab") as file:
            file.write(tail)
        store = SessionStore.read_only(ours)
        try:
            assert _rows(store.connection) == expected
        finally:
            store.close()
    assert sorted(p.name for p in ours.parent.iterdir()) == ["agent.db", "agent.db-wal"]


def _foreign(path: Path) -> None:
    with closing(sqlite3.connect(path, check_same_thread=False)) as connection:
        SqliteSaver(connection).setup()
        connection.commit()


def _other_format(path: Path) -> None:
    SessionStore.open(path, create=True).close()
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA user_version = {SESSION_FORMAT + 1}")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


UNUSABLE = {
    "junk": (lambda p: p.write_bytes(b"not a database " * 100), "unrecognized"),
    "empty": (lambda p: p.write_bytes(b""), "unrecognized"),
    "other_langgraph_database": (_foreign, "unrecognized"),
    "other_format": (_other_format, "incompatible"),
    "directory": (lambda p: p.mkdir(), "unrecognized"),
}


@pytest.mark.parametrize("kind", UNUSABLE)
def test_a_database_this_program_did_not_make_is_refused_untouched(
    scenario: Path, tmp_path: Path, kind: str
) -> None:
    folder = tmp_path / "sessions"
    folder.mkdir()
    db = folder / "agent.db"
    make, code = UNUSABLE[kind]
    make(db)
    before = _files(folder)
    with pytest.raises(SessionError) as started:
        start_session(db, open_scenario(scenario), ScriptedChatModel())
    for attempt in (
        lambda: list_sessions(db),
        lambda: resume_session(db, "0" * 32, ScriptedChatModel()),
    ):
        with pytest.raises(SessionError) as refused:
            attempt()
        assert refused.value.code == code
    assert started.value.code == code
    assert _files(folder) == before


def test_a_missing_database_is_not_created_by_a_resume(tmp_path: Path) -> None:
    db = tmp_path / "sessions" / "agent.db"
    for attempt in (
        lambda: resume_session(db, "0" * 32, ScriptedChatModel()),
        lambda: list_sessions(db),
    ):
        with pytest.raises(SessionError, match="missing"):
            attempt()
    assert not db.parent.exists()


def test_a_stored_conversation_needs_an_absolute_input_location(
    scenario: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(scenario.parent)
    with pytest.raises(SessionError, match="absolute"):
        start_session(tmp_path / "s.db", open_scenario("demo"), ScriptedChatModel())
