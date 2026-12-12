"""One conversation's questions, the tool results delivered in it, and its limits.

This is the plain-Python core a conversation runs on, whatever drives it. It runs the calls
a model makes, decides what reaches the model, and keeps the record that later checks and a
later resume depend on:

- Each analytical call is counted, executed, projected for the model and measured. A result
  is delivered only within the size limits; otherwise the model receives a short notice
  instead, and the facts the result held are never delivered.
- The delivery ledger records every executed call in order, with its result's digest and the
  fact ids it delivered, as plain data. Each call's name and arguments are logged exactly as
  given, malformed ones included: the arguments must be a JSON value, and the call runs on
  the logged copy, so what was executed and what was logged cannot differ. Replaying the
  executed calls in order against the same report rebuilds the same registries, and
  `Conversation.rebuild` does exactly that, refusing any record it cannot reproduce.
- An answer may cite a fact only if a delivered result held it, in this question or an
  earlier one. A fact the registry holds for any other reason cannot be cited.

Model requests are reserved and settled through the budget. This module does not call a
model; it only says what each call or submission leads to.
"""

import math
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Any

from ai_cost_intelligence.analyst.answer import Answer, Failure, check_answer
from ai_cost_intelligence.analyst.facts import FactId, canonical, to_model
from ai_cost_intelligence.analyst.limits import LIMITS, Budget, LimitReached, Limits
from ai_cost_intelligence.analyst.schemas import (
    ASK_CLARIFICATION,
    CONTROL_CALLS,
    check_arguments,
    schema_of,
)
from ai_cost_intelligence.analyst.tools import PAGE_SIZE, TOOLS, Analyst

__all__ = [
    "Clarification",
    "Conversation",
    "QuestionStatus",
    "RebuildError",
    "Rejection",
    "canonical",
    "json_copy",
]

LEDGER_FORMAT = 2


class QuestionStatus(StrEnum):
    OPEN = "open"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    ANSWERED = "answered"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Rejection:
    """A refused submission or response: what failed, and whether a repair is allowed."""

    failures: tuple[Failure, ...]
    repair: bool
    outcome: str | None

    def for_model(self) -> dict[str, object]:
        """The notice a repair request carries. It holds codes and positions only."""
        return {
            "status": "rejected",
            "failures": [failure.for_model() for failure in self.failures],
        }


class RebuildError(ValueError):
    """A stored conversation that cannot be reproduced from its report and its call log."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass(frozen=True)
class Clarification:
    """A question the model asked the user, with the handles it offered."""

    question: str
    options: tuple[str, ...]


@dataclass
class _Question:
    number: int
    text: str
    status: QuestionStatus = QuestionStatus.OPEN
    outcome: str | None = None
    answer: Answer | None = None
    clarifications: int = 0


class Conversation:
    """The questions, deliveries and limits of one conversation over one report input."""

    def __init__(self, analyst: Analyst, limits: Limits = LIMITS) -> None:
        if not isinstance(analyst, Analyst):
            raise TypeError("analyst must be an Analyst")
        if limits.result_rows > PAGE_SIZE:
            raise ValueError("results cannot hold more rows than a tool page")
        if analyst.page_bytes is None or analyst.page_bytes > limits.result_bytes:
            raise ValueError("the analyst's pages must fit the result size limit")
        self.analyst = analyst
        self.budget = Budget(limits)
        self.ledger: list[dict[str, Any]] = []
        self.delivered: dict[FactId, int] = {}
        self.questions: list[_Question] = []
        self.pending: Clarification | None = None

    # -- Questions ------------------------------------------------------------------------

    @property
    def question(self) -> _Question:
        if not self.questions:
            raise RuntimeError("no question has been asked")
        return self.questions[-1]

    def start_question(self, text: str) -> LimitReached | None:
        """Begin the next question, or say which limit allows none."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a question needs text")
        if self.questions and self.question.status in (
            QuestionStatus.OPEN,
            QuestionStatus.AWAITING_CLARIFICATION,
        ):
            raise RuntimeError("the current question has not ended")
        refused = self.budget.start_question()
        if refused is not None:
            return refused
        self.questions.append(_Question(self.budget.questions, text))
        return None

    def _require(self, *statuses: QuestionStatus) -> _Question:
        question = self.question
        if question.status not in statuses:
            raise RuntimeError(f"the question is {question.status}")
        return question

    def end_unverified(self, outcome: str) -> None:
        """End the question without a verified answer, for the reason given."""
        question = self._require(QuestionStatus.OPEN, QuestionStatus.AWAITING_CLARIFICATION)
        question.status, question.outcome = QuestionStatus.UNVERIFIED, outcome
        self.pending = None

    # -- Analytical calls -----------------------------------------------------------------

    def run_tool(self, name: str, arguments: object) -> dict[str, Any]:
        """Run one analytical call and return what the model receives for it.

        An unknown tool name is an invalid analytical call, so it is counted and answered.
        A control call is not analytical, and passing one here is a programming error.
        """
        question = self._require(QuestionStatus.OPEN)
        if type(name) is not str:
            raise TypeError("a tool name is a string")
        if name in CONTROL_CALLS:
            raise ValueError(f"{name} is a control call, not an analytical tool")
        executed = json_copy(arguments)
        refused = self.budget.take_tool_call()
        known = name if name in TOOLS else None
        if refused is not None:
            return {"tool": known, "status": "withheld", "reason": str(refused)}

        payload, entry = self._execute(self.budget, question.number, name, executed)
        self.ledger.append(entry)
        if not entry["delivered"]:
            return {"tool": known, "status": "withheld", "reason": entry["withheld"]}
        for fact in entry["facts"]:
            self.delivered.setdefault(FactId(fact), question.number)
        return payload

    def _execute(
        self, budget: Budget, number: int, name: str, executed: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run a counted call and charge its result: what the model may receive, and the
        call's ledger entry. A rebuild runs logged calls through here too."""
        # The analyst answers a wrong name or wrong arguments with a refusal, never an error.
        result = self.analyst.call(name, executed)
        payload = to_model(result)
        rows, sent = payload["rows"], payload["facts"]
        assert isinstance(rows, list) and isinstance(sent, list)
        if len(rows) > budget.limits.result_rows:
            raise AssertionError("a tool returned more rows than a result may hold")
        body = canonical(payload)
        refused = budget.charge_result(len(body))
        entry = {
            "question": number,
            "tool": name,
            "arguments": json_copy(executed),
            "status": payload["status"],
            "digest": sha256(body).hexdigest(),
            "bytes": len(body),
            "delivered": refused is None,
            "withheld": None if refused is None else str(refused),
            "facts": [str(fact["id"]) for fact in sent] if refused is None else [],
        }
        return payload, entry

    # -- Control calls --------------------------------------------------------------------

    def submit(self, arguments: object) -> Answer | Rejection:
        """Check a submitted answer against the facts delivered so far."""
        question = self._require(QuestionStatus.OPEN)
        self.budget.record_submission()
        checked = check_answer(arguments, self.analyst.facts.get, self.delivered)
        if isinstance(checked, Answer):
            question.status, question.answer = QuestionStatus.ANSWERED, checked
            question.outcome = "answered"
            return checked
        return self._reject(tuple(checked))

    def reject_response(self, code: str) -> Rejection:
        """Refuse a response that is no answer, such as a truncated or mixed one."""
        self._require(QuestionStatus.OPEN)
        if code not in (
            "mixed_control_call",
            "response_truncated",
            "response_malformed",
            "invalid_clarification",
        ):
            raise ValueError(f"{code!r} is not a response rejection")
        return self._reject((Failure(None, code),))

    def _reject(self, failures: tuple[Failure, ...]) -> Rejection:
        refused = self.budget.take_repair()
        if refused is None:
            return Rejection(failures, repair=True, outcome=None)
        self.end_unverified(str(refused))
        return Rejection(failures, repair=False, outcome=str(refused))

    def ask_clarification(self, arguments: object) -> Clarification | Rejection:
        """Pause the question for the user. Its budget carries over to the reply."""
        question = self._require(QuestionStatus.OPEN)
        schema = schema_of(ASK_CLARIFICATION)
        assert schema is not None
        if check_arguments(schema.parameters, arguments):
            return self.reject_response("invalid_clarification")
        assert isinstance(arguments, Mapping)
        options = tuple(arguments.get("options", ()))
        if any(self.analyst.lookup(option) is None for option in options):
            return self.reject_response("invalid_clarification")
        clarification = Clarification(arguments["question"], options)
        question.status = QuestionStatus.AWAITING_CLARIFICATION
        question.clarifications += 1
        self.pending = clarification
        return clarification

    def reply(self, text: str) -> None:
        """Continue the question with the user's reply. Nothing is reset."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a reply needs text")
        self._require(QuestionStatus.AWAITING_CLARIFICATION).status = QuestionStatus.OPEN
        self.pending = None

    # -- State ----------------------------------------------------------------------------

    @classmethod
    def rebuild(
        cls,
        analyst: Analyst,
        limits: Limits,
        state: object,
        answers: Mapping[int, object],
    ) -> "Conversation":
        """The conversation a stored `state()` describes, rebuilt on a fresh analyst.

        Every logged call is run again in order, so the analyst's registries are rebuilt
        exactly as they were, and each must reproduce its logged entry: status, digest,
        size, delivery and facts. The delivered facts and their questions, the counters,
        the questions and the pending clarification must all follow from that log.
        `answers` holds the submitted arguments of each answered question, which are
        checked again against the facts delivered up to it. Any disagreement raises
        `RebuildError`; nothing is corrected, reset or guessed. No model is involved.

        The analyst must be new, built on the same report with the same page size.
        """
        return _rebuild(analyst, limits, state, answers)

    def delivered_facts(self) -> frozenset[FactId]:
        return frozenset(self.delivered)

    def state(self) -> dict[str, Any]:
        """Everything a later resume needs to check, as plain data."""
        return {
            "ledger_format": LEDGER_FORMAT,
            "budget": self.budget.state(),
            "ledger": deepcopy(self.ledger),
            "delivered": {str(fact): number for fact, number in self.delivered.items()},
            "questions": [
                {
                    "number": q.number,
                    "text": q.text,
                    "status": str(q.status),
                    "outcome": q.outcome,
                    "clarifications": q.clarifications,
                    "statements": None
                    if q.answer is None
                    else [
                        [s.kind, [list(field) for field in s.fields]] for s in q.answer.statements
                    ],
                }
                for q in self.questions
            ],
            "pending": None
            if self.pending is None
            else {"question": self.pending.question, "options": list(self.pending.options)},
        }


_ENDED = (QuestionStatus.ANSWERED, QuestionStatus.UNVERIFIED)


def _rebuild(
    analyst: Analyst, limits: Limits, state: object, answers: Mapping[int, object]
) -> Conversation:
    if not isinstance(state, dict) or set(state) != _CONVERSATION_MEMBERS:
        raise RebuildError("conversation", "not a conversation's state")
    if state["ledger_format"] != LEDGER_FORMAT:
        raise RebuildError("ledger_format", "written in another call-log format")
    conversation = Conversation(analyst, limits)
    try:
        conversation.budget = Budget.restore(limits, state["budget"])
    except ValueError as error:
        raise RebuildError("budget", str(error)) from None

    questions = state["questions"]
    if not isinstance(questions, list) or len(questions) != conversation.budget.questions:
        raise RebuildError("questions", "the questions do not match the question count")

    # Replay every logged call in order, counted and charged per question exactly as it
    # was, and require each to give the very entry that was logged.
    ledger = state["ledger"]
    if not isinstance(ledger, list):
        raise RebuildError("ledger", "not a call log")
    replay, number = Budget(limits), 0
    for index, entry in enumerate(ledger):
        if not isinstance(entry, dict) or set(entry) != _ENTRY_MEMBERS:
            raise RebuildError("ledger", f"entry {index} is not a logged call")
        asked = entry["question"]
        if type(asked) is not int or not number <= asked <= len(questions) or asked < 1:
            raise RebuildError("ledger", f"entry {index} names no question in order")
        while number < asked:
            replay.start_question()
            number += 1
        if type(entry["tool"]) is not str or entry["tool"] in CONTROL_CALLS:
            raise RebuildError("ledger", f"entry {index} is not an analytical call")
        try:
            executed = json_copy(entry["arguments"])
        except TypeError:
            raise RebuildError("ledger", f"entry {index} holds no JSON arguments") from None
        if replay.take_tool_call() is not None:
            raise RebuildError("ledger", f"entry {index} is beyond the question's call limit")
        _, rebuilt = conversation._execute(replay, asked, entry["tool"], executed)
        if rebuilt != entry:
            raise RebuildError("ledger", f"entry {index} does not reproduce its result")
        conversation.ledger.append(rebuilt)
        if rebuilt["delivered"]:
            for fact in rebuilt["facts"]:
                conversation.delivered.setdefault(FactId(fact), asked)
    delivered = {str(fact): asked for fact, asked in conversation.delivered.items()}
    if delivered != state["delivered"]:
        raise RebuildError("delivered", "the delivered facts differ from the call log's")
    current = conversation.budget.question
    if current is not None:
        replayed = replay.question if number == current.number else None
        calls = 0 if replayed is None else replayed.tool_calls
        size = 0 if replayed is None else replayed.result_bytes
        if (current.tool_calls, current.result_bytes) != (calls, size):
            raise RebuildError("budget", "the question's calls differ from the call log's")

    for index, stored in enumerate(questions, start=1):
        conversation.questions.append(_restore_question(conversation, index, stored, answers))
    for question in conversation.questions[:-1]:
        if question.status not in _ENDED:
            raise RebuildError("questions", f"question {question.number} never ended")
    if set(answers) != {q.number for q in conversation.questions if q.answer is not None}:
        raise RebuildError("answers", "an answer was given for no answered question")

    pending = state["pending"]
    awaiting = bool(conversation.questions) and (
        conversation.question.status == QuestionStatus.AWAITING_CLARIFICATION
    )
    if awaiting != (pending is not None):
        raise RebuildError("pending", "the clarification does not match the question")
    if pending is not None:
        if not isinstance(pending, dict) or set(pending) != {"question", "options"}:
            raise RebuildError("pending", "not a clarification")
        options = pending["options"]
        if (
            type(pending["question"]) is not str
            or not isinstance(options, list)
            or any(type(o) is not str or analyst.lookup(o) is None for o in options)
        ):
            raise RebuildError("pending", "the clarification names unknown handles")
        conversation.pending = Clarification(pending["question"], tuple(options))

    if conversation.state() != state:
        raise RebuildError("conversation", "the rebuilt conversation differs from its record")
    return conversation


def _restore_question(
    conversation: Conversation, number: int, stored: object, answers: Mapping[int, object]
) -> _Question:
    if not isinstance(stored, dict) or set(stored) != _QUESTION_MEMBERS:
        raise RebuildError("questions", f"question {number} is not a question")
    text, status = stored["text"], stored["status"]
    if stored["number"] != number or type(text) is not str or not text.strip():
        raise RebuildError("questions", f"question {number} is out of order or empty")
    if status not in set(QuestionStatus):
        raise RebuildError("questions", f"question {number} has no known status")
    clarifications = stored["clarifications"]
    if type(clarifications) is not int or clarifications < 0:
        raise RebuildError("questions", f"question {number} has no clarification count")
    question = _Question(number, text, QuestionStatus(status), stored["outcome"])
    question.clarifications = clarifications
    expected = {
        QuestionStatus.ANSWERED: question.outcome == "answered",
        QuestionStatus.UNVERIFIED: type(question.outcome) is str and question.outcome != "",
    }.get(question.status, question.outcome is None)
    if not expected:
        raise RebuildError("questions", f"question {number}'s outcome does not fit its status")
    if question.status != QuestionStatus.ANSWERED:
        return question
    # An accepted answer is checked again against the facts delivered up to its question,
    # which are exactly those it was accepted with.
    if number not in answers:
        raise RebuildError("answers", f"question {number} is answered but its answer is missing")
    known = {fact: asked for fact, asked in conversation.delivered.items() if asked <= number}
    checked = check_answer(answers[number], conversation.analyst.facts.get, known)
    if not isinstance(checked, Answer):
        raise RebuildError("answers", f"question {number}'s answer is no longer accepted")
    question.answer = checked
    return question


_CONVERSATION_MEMBERS = frozenset(
    {"ledger_format", "budget", "ledger", "delivered", "questions", "pending"}
)
_ENTRY_MEMBERS = frozenset(
    {"question", "tool", "arguments", "status", "digest", "bytes", "delivered", "withheld", "facts"}
)
_QUESTION_MEMBERS = frozenset(
    {"number", "text", "status", "outcome", "clarifications", "statements"}
)


def json_copy(value: object) -> Any:
    """A copy of a JSON value with every type and member order kept, or `TypeError`.

    Anything a JSON parser can produce is accepted as it is, wrong types and shapes
    included; deciding whether a call is valid is the analyst's work, not this copy's.
    Python values that JSON cannot hold, such as tuples, sets, non-string keys, string or
    number subclasses and non-finite floats, are refused rather than converted, because a
    converted value would no longer be the call that was made.
    """
    kind = type(value)
    if value is None or kind in (str, int, bool):
        return value
    if kind is float:
        if not math.isfinite(value):  # type: ignore[arg-type]
            raise TypeError("a non-finite number is not a JSON value")
        return value
    if kind is list:
        return [json_copy(item) for item in value]  # type: ignore[attr-defined]
    if kind is dict:
        copied = {}
        for key, item in value.items():  # type: ignore[attr-defined]
            if type(key) is not str:
                raise TypeError("a JSON object's member names are strings")
            copied[key] = json_copy(item)
        return copied
    raise TypeError(f"{kind.__name__} is not a JSON value")
