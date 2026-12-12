"""Rebuild a conversation's live objects from its last committed checkpoint, and check them.

A checkpoint holds plain copies, never the analyst or the conversation. Resuming builds a
new analyst on the same report and replays the checkpoint's call log through
`Conversation.rebuild`, which reproduces every logged result and refuses any it cannot.
On top of that this module checks what only the graph's state can show:

- the input is the very one the conversation was bound to: its kind, location, document
  digest, reader version and call-log format;
- the three registries the replay rebuilt have the counts and digests the checkpoint
  recorded;
- every analytical result the model was sent is, in order, exactly one delivered call of
  the log, so the model saw no fact the log does not account for;
- the messages divide into the questions, each opened by the user's message that carries
  its marker and its text, so every response belongs to exactly one question;
- each answered question's accepted submission is the last response of that question,
  closed by the acceptance that follows it there, and is accepted again; call ids are
  not trusted to be unique, so an acceptance never vouches for another response;
- each question's model requests are counted from what happened to them: a response
  kept in its messages, a failed or unknown request that ended it, or the one
  reservation still open. The current question's request, submission and repair
  counters must equal what its messages show, every question must be within its
  limits, and the conversation's counters must equal the questions' sum;
- the outcomes match the questions, and the step the graph will run next matches the
  conversation: an open reservation only before a model request, a pending clarification
  only at the pause, and nothing left open when the graph is idle.

No model is called. Anything that does not agree raises `ResumeRefused`; nothing is
repaired, reset or skipped.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from ai_cost_intelligence.analyst.conversation import Conversation, QuestionStatus, RebuildError
from ai_cost_intelligence.analyst.limits import REQUEST_OUTCOME_UNKNOWN, Limits
from ai_cost_intelligence.analyst.schemas import CallKind, classify_calls
from ai_cost_intelligence.analyst.source import ReportInput
from ai_cost_intelligence.analyst.tools import Analyst

from .state import (
    calls_of,
    input_identity,
    plain_problems,
    question_id,
    registry_digests,
    stop_kind,
    text_of,
)

__all__ = ["ACCEPTED", "MODEL_ERROR", "ResumeRefused", "rebuild"]

MODEL_ERROR = "model_error"
"""The outcome of a request the provider answered with an error."""

ACCEPTED = text_of({"status": "accepted"})
"""The tool message that closes an accepted submission."""

_MEMBERS = frozenset({"input", "conversation", "registry", "turn"})
_MARKER = re.compile(r"question-[0-9]+")
_OPEN = (QuestionStatus.OPEN, QuestionStatus.AWAITING_CLARIFICATION)


class ResumeRefused(Exception):
    """A checkpoint that does not describe a conversation this program can continue."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def rebuild(
    report: ReportInput, limits: Limits, values: dict[str, Any], following: Sequence[str]
) -> Conversation:
    """The live conversation a committed checkpoint describes, on a new analyst.

    `values` is the checkpoint's state and `following` the steps the graph runs next.
    """
    missing = _MEMBERS - set(values)
    if missing:
        raise ResumeRefused("state", f"the checkpoint lacks {', '.join(sorted(missing))}")
    problems = plain_problems(values)
    if problems:
        raise ResumeRefused("state", f"the checkpoint holds {problems[0]}")
    stored = values["input"]
    current = input_identity(report)
    if not isinstance(stored, dict) or stored.keys() != current.keys():
        raise ResumeRefused("input_changed", "the checkpoint names no input")
    for member, value in current.items():
        if stored[member] != value:
            raise ResumeRefused("input_changed", f"the input's {member} differs")

    messages = values.get("messages", [])
    if not isinstance(messages, list) or not all(isinstance(m, BaseMessage) for m in messages):
        raise ResumeRefused("messages", "the checkpoint holds no message list")
    following = tuple(following)
    segments = _segments(messages, values["conversation"])
    answers = _accepted_answers(segments, values["conversation"], following)
    analyst = Analyst(report, page_bytes=limits.result_bytes)
    try:
        conversation = Conversation.rebuild(analyst, limits, values["conversation"], answers)
    except RebuildError as error:
        raise ResumeRefused(error.code, str(error)) from None

    if registry_digests(analyst) != values["registry"]:
        raise ResumeRefused("registry", "the rebuilt registries differ from the checkpoint's")
    _check_results(messages, conversation.ledger)
    _check_outcomes(values.get("outcomes", []), conversation, following)
    _check_following(values, conversation, following)
    _check_accounts(values["turn"], segments, conversation, following)
    return conversation


def _segments(messages: list[BaseMessage], state: object) -> list[list[BaseMessage]]:
    """The messages of each question, from the message that opens it to the next one's."""
    if not isinstance(state, dict) or not isinstance(state.get("questions"), list):
        raise ResumeRefused("conversation", "the checkpoint holds no questions")
    questions = state["questions"]
    starts: list[int] = []
    for index, message in enumerate(messages):
        if not (isinstance(message.id, str) and _MARKER.fullmatch(message.id)):
            continue
        number = len(starts) + 1
        stored = questions[number - 1] if number <= len(questions) else None
        if (
            not isinstance(message, HumanMessage)
            or message.id != question_id(number)
            or not isinstance(stored, dict)
            or message.content != stored.get("text")
        ):
            raise ResumeRefused("messages", f"message {index} does not open question {number}")
        starts.append(index)
    if len(starts) != len(questions):
        raise ResumeRefused("messages", "a question is missing from the messages")
    if messages and starts[:1] != [0]:
        raise ResumeRefused("messages", "messages come before the first question")
    return [messages[start:end] for start, end in zip(starts, [*starts[1:], len(messages)])]


def _responses(segment: list[BaseMessage]) -> list[int]:
    return [index for index, message in enumerate(segment) if isinstance(message, AIMessage)]


def _submission(message: BaseMessage) -> bool:
    """Whether a response went to be checked as an answer, as the graph routes it."""
    return (
        isinstance(message, AIMessage)
        and stop_kind(message) == "complete"
        and classify_calls([call.name for call in calls_of(message)]) == CallKind.SUBMIT_ANSWER
    )


def _accepted_answers(
    segments: list[list[BaseMessage]], state: dict[str, Any], following: tuple[str, ...]
) -> dict[int, object]:
    """The submitted arguments of each answered question, from that question's messages.

    An answer is accepted by the response that ends its question: its only call is the
    submission, and the acceptance that closes that call follows it as the question's
    last message. A run stopped after accepting the answer and before closing the
    question has no acceptance yet, and then only the last question may be answered.
    """
    answers: dict[int, object] = {}
    last = len(segments)
    for number, (stored, segment) in enumerate(zip(state["questions"], segments), start=1):
        accepted = [
            index
            for index, message in enumerate(segment)
            if isinstance(message, ToolMessage) and message.content == ACCEPTED
        ]
        answered = isinstance(stored, dict) and stored.get("status") == str(QuestionStatus.ANSWERED)
        if not answered:
            if accepted:
                raise ResumeRefused("answers", f"question {number} has an acceptance")
            continue
        responses = _responses(segment)
        response = segment[responses[-1]] if responses else None
        if response is None or not _submission(response):
            raise ResumeRefused("answers", f"question {number}'s last response is no answer")
        (call,) = calls_of(response)  # type: ignore[arg-type]
        if accepted:
            closing = segment[accepted[0]]
            if (
                accepted != [responses[-1] + 1]
                or accepted[0] != len(segment) - 1
                or not isinstance(closing, ToolMessage)
                or closing.tool_call_id != call.id
            ):
                raise ResumeRefused(
                    "answers", f"question {number}'s acceptance is not its answer's"
                )
        elif not (
            number == last and following == ("finish",) and responses[-1] == len(segment) - 1
        ):
            raise ResumeRefused("answers", f"question {number}'s answer was never accepted")
        answers[number] = call.arguments
    return answers


def _check_results(messages: list[BaseMessage], ledger: list[dict[str, Any]]) -> None:
    """Every result the model received is the next delivered call of the log."""
    delivered = [entry["digest"] for entry in ledger if entry["delivered"]]
    sent = []
    for message in messages:
        if not isinstance(message, ToolMessage) or not isinstance(message.content, str):
            continue
        try:
            body = json.loads(message.content)
        except ValueError:
            continue
        if isinstance(body, dict) and "facts" in body:
            sent.append(sha256(message.content.encode("utf-8")).hexdigest())
    if sent != delivered:
        raise ResumeRefused("messages", "the results sent differ from the delivered calls")


def _check_outcomes(
    outcomes: object, conversation: Conversation, following: tuple[str, ...]
) -> None:
    if not isinstance(outcomes, list):
        raise ResumeRefused("outcomes", "the checkpoint holds no outcomes")
    questions = conversation.questions
    seen: set[int] = set()
    for outcome in outcomes:
        if not isinstance(outcome, dict) or set(outcome) != {
            "question",
            "status",
            "reason",
            "error",
        }:
            raise ResumeRefused("outcomes", "an outcome is not an outcome")
        number = outcome["question"]
        if number is None:
            continue
        if type(number) is not int or not 1 <= number <= len(questions) or number in seen:
            raise ResumeRefused("outcomes", "an outcome names no question, or one twice")
        seen.add(number)
        question = questions[number - 1]
        if question.status == QuestionStatus.ANSWERED:
            if outcome["reason"] != "answered":
                raise ResumeRefused("outcomes", f"question {number}'s outcome is not its answer")
        elif question.status != QuestionStatus.UNVERIFIED or question.outcome != outcome["reason"]:
            raise ResumeRefused("outcomes", f"question {number}'s outcome differs")
    ended = {
        q.number
        for q in questions
        if q.status in (QuestionStatus.ANSWERED, QuestionStatus.UNVERIFIED)
    }
    unrecorded = ended - seen
    if unrecorded and not (unrecorded == {len(questions)} and following == ("finish",)):
        raise ResumeRefused("outcomes", "a question ended without an outcome")


def _check_following(
    values: dict[str, Any], conversation: Conversation, following: tuple[str, ...]
) -> None:
    budget = conversation.budget
    if (budget.reservation is not None) != (following == ("call_model",)):
        raise ResumeRefused("state", "a reservation is open only before a model request")
    if (conversation.pending is not None) != (following == ("clarify",)):
        raise ResumeRefused("state", "a clarification is pending only at the pause")
    if following == ("finish",):
        turn = values["turn"]
        number = turn.get("question") if isinstance(turn, dict) else None
        recorded = {o.get("question") for o in values.get("outcomes", []) if isinstance(o, dict)}
        if number is not None and number in recorded:
            raise ResumeRefused("outcomes", "the question about to end already has an outcome")
    if not following:
        open_question = bool(conversation.questions) and conversation.question.status in (
            QuestionStatus.OPEN,
            QuestionStatus.AWAITING_CLARIFICATION,
        )
        if open_question or values.get("incoming") is not None:
            raise ResumeRefused("state", "the graph is idle with a question still open")


@dataclass(frozen=True)
class _Account:
    """What one question's messages show it spent."""

    responses: int
    submissions: int
    repairs: int


def _account(segment: list[BaseMessage]) -> _Account:
    """Count a question's responses, the submissions among them and the repairs sent.

    A repair answers one response: an error result for each of its calls, or one user
    message carrying the rejection when it made no call.
    """
    responses = submissions = repairs = 0
    repaired = True  # nothing before the first response is a repair
    for message in segment:
        if isinstance(message, AIMessage):
            responses += 1
            submissions += _submission(message)
            repaired = False
        elif not repaired and _rejection(message):
            repairs += 1
            repaired = True
    return _Account(responses, submissions, repairs)


def _rejection(message: BaseMessage) -> bool:
    if isinstance(message, ToolMessage):
        return message.status == "error"
    if not isinstance(message, HumanMessage) or not isinstance(message.content, str):
        return False
    try:
        body = json.loads(message.content)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "rejected"


def _check_accounts(
    turn: object,
    segments: list[list[BaseMessage]],
    conversation: Conversation,
    following: tuple[str, ...],
) -> None:
    """Every request, submission and repair counted is one the messages show was made."""
    budget = conversation.budget
    limits = budget.limits
    requests = unknown = 0
    for number, segment in enumerate(segments, start=1):
        question = conversation.questions[number - 1]
        current = number == len(segments)
        reason = question.outcome if question.status == QuestionStatus.UNVERIFIED else None
        if current and following == ("finish",) and question.status in _OPEN:
            # Stopped after the question's outcome was decided and before it was closed.
            if not isinstance(turn, dict) or turn.get("question") != number:
                raise ResumeRefused("state", f"question {number} ends with no outcome")
            reason = turn.get("outcome")
        account = _account(segment)
        lost = reason in (MODEL_ERROR, REQUEST_OUTCOME_UNKNOWN)
        reserved = current and budget.reservation is not None
        made = account.responses + lost + reserved
        if made > limits.question_requests or account.repairs > limits.question_repairs:
            raise ResumeRefused("budget", f"question {number} made more than its limits allow")
        requests += made
        unknown += reason == REQUEST_OUTCOME_UNKNOWN
        if current:
            counters = budget.question
            assert counters is not None and counters.number == number
            submissions = account.submissions - (following == ("validate_answer",))
            repairs = account.repairs + (following == ("repair",))
            if (counters.requests, counters.submissions, counters.repairs) != (
                made,
                submissions,
                repairs,
            ):
                raise ResumeRefused(
                    "budget", f"question {number}'s counters differ from its messages"
                )
    if (budget.requests, budget.unknown_requests) != (requests, unknown):
        raise ResumeRefused("budget", "the request count differs from the requests made")
