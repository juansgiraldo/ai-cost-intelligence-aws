"""Opt-in sessions: conversations stored in a session database, to resume in a later run.

Without a session database an agent keeps its checkpoints in memory and writes nothing.
With one, each conversation is a thread of the database, bound to one input for its life:

- `start_session` checks that the database would lie outside the input's directory,
  creates the database if there is none, takes the new thread's lock and returns an agent;
- `resume_session` reads the thread's input from the database without writing to it,
  opens that input again through the same readers, checks the location, takes the lock,
  and only then rebuilds and checks the conversation (see `Agent.resume`);
- `list_sessions` reads every thread without writing, and `forget_session` deletes one
  thread's rows once it holds that thread's lock.

A thread's lock is taken before anything could send a model request, and a second
holder, in this process or another, is refused. Resuming never sends a request on its
own: the agent continues only when asked, and a request left unsettled by a stopped run
is reported as `request_outcome_unknown` and never sent.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from ai_cost_intelligence.analyst.limits import LIMITS, Limits
from ai_cost_intelligence.analyst.source import (
    InputKind,
    ReportInput,
    open_published_run,
    open_scenario,
)
from ai_cost_intelligence.scenario.json_input import InputError

from .graph import Agent
from .resume import ResumeRefused
from .store import SessionError, SessionStore, ThreadLock, check_outside, new_thread, valid_thread

__all__ = [
    "SessionSummary",
    "forget_session",
    "list_sessions",
    "resume_session",
    "start_session",
]

_OPENERS: dict[str, Callable[[str], ReportInput]] = {
    str(InputKind.SCENARIO): open_scenario,
    str(InputKind.PUBLISHED_RUN): open_published_run,
}


@dataclass(frozen=True)
class SessionSummary:
    """One stored thread: its input, its questions and how its last question ended.

    `state` is idle, awaiting_clarification, stopped (a run stopped part way and can be
    resumed) or unreadable (the thread's record does not decode).
    """

    thread: str
    state: str
    kind: str | None = None
    location: str | None = None
    questions: int = 0
    last_outcome: str | None = None


def start_session(
    path: str | os.PathLike[str],
    report: ReportInput,
    model: BaseChatModel,
    limits: Limits = LIMITS,
) -> Agent:
    """A new conversation stored in the session database at `path`."""
    if not os.path.isabs(report.location):
        raise SessionError("input", "a stored conversation needs its input's absolute location")
    check_outside(Path(os.path.abspath(path)).resolve(), report.location)
    store = SessionStore.open(path, create=True)
    return _agent(store, new_thread(), report, model, limits, restore=False)


def resume_session(
    path: str | os.PathLike[str],
    thread: str,
    model: BaseChatModel,
    limits: Limits = LIMITS,
) -> Agent:
    """The stored conversation `thread`, rebuilt and checked, ready to continue."""
    valid_thread(thread)
    report = _bound_input(path, thread)
    store = SessionStore.open(path)
    return _agent(store, thread, report, model, limits, restore=True)


def list_sessions(path: str | os.PathLike[str]) -> list[SessionSummary]:
    """Every thread in the database, read without writing to it."""
    store = SessionStore.read_only(path)
    try:
        return [_summary(store, thread) for thread in store.threads()]
    finally:
        store.close()


def forget_session(path: str | os.PathLike[str], thread: str) -> None:
    """Delete one thread's rows. Others are untouched. This is not secure erasure."""
    valid_thread(thread)
    _bound_input(path, thread, reopen=False)
    store = SessionStore.open(path)
    try:
        lock = store.lock(thread)
        try:
            store.forget(thread)
        finally:
            lock.release()
    finally:
        store.close()


def _bound_input(
    path: str | os.PathLike[str], thread: str, *, reopen: bool = True
) -> ReportInput | None:
    """Read the thread's input from the database without writing, open it again if asked,
    and check that the database and its companions lie outside the input's directory."""
    store = SessionStore.read_only(path)
    try:
        if thread not in store.threads():
            raise SessionError("unknown_thread", "the database holds no such thread")
        try:
            values = store.latest(thread) or {}
        except SessionError:
            raise
        except Exception as error:  # noqa: BLE001 - whatever fails to decode is unreadable
            raise SessionError("unreadable", f"the thread does not decode ({error})") from None
        identity = values.get("input")
        if (
            not isinstance(identity, dict)
            or identity.get("kind") not in _OPENERS
            or type(identity.get("location")) is not str
        ):
            raise SessionError("unreadable", "the thread names no input")
        location = identity["location"]
        check_outside(store.path, location)
    finally:
        store.close()
    if not reopen:
        return None
    try:
        return _OPENERS[identity["kind"]](location)
    except InputError as error:
        raise SessionError("input", f"the thread's input cannot be read ({error})") from None


def _agent(
    store: SessionStore,
    thread: str,
    report: ReportInput | None,
    model: BaseChatModel,
    limits: Limits,
    *,
    restore: bool,
) -> Agent:
    assert report is not None
    lock: ThreadLock | None = None

    def close() -> None:
        try:
            if lock is not None:
                lock.release()
        finally:
            store.close()

    try:
        lock = store.lock(thread)
        return Agent(
            report,
            model,
            limits,
            thread=thread,
            checkpointer=store.saver,
            restore=restore,
            on_close=close,
        )
    except ResumeRefused as error:
        close()
        raise SessionError(error.code, str(error)) from None
    except BaseException:
        close()
        raise


def _summary(store: SessionStore, thread: str) -> SessionSummary:
    try:
        values: dict[str, Any] = store.latest(thread) or {}
        identity = values["input"]
        conversation = values["conversation"]
        questions = conversation["questions"]
        outcomes = values.get("outcomes", [])
        if conversation["pending"] is not None:
            state = "awaiting_clarification"
        elif questions and questions[-1]["status"] == "open" or values.get("incoming"):
            state = "stopped"
        else:
            state = "idle"
        return SessionSummary(
            thread=thread,
            state=state,
            kind=identity["kind"],
            location=identity["location"],
            questions=len(questions),
            last_outcome=outcomes[-1]["reason"] if outcomes else None,
        )
    except Exception:  # noqa: BLE001 - a listing reports an unreadable thread, not fails
        return SessionSummary(thread=thread, state="unreadable")
