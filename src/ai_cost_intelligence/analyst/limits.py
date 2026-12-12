"""The limits on one conversation and on each question in it, and their counters.

A conversation allows a number of questions and of model requests. Each question allows a
number of model requests, analytical tool calls, repairs and bytes of tool results, and each
result a number of rows and bytes. Every model request is counted when it is reserved, before
it is sent, whatever it is for: a tool turn, a repair, a reminder, a clarification turn or the
final answer. A reservation that never receives its response stays counted and is closed as
`request_outcome_unknown`; it is never sent again.

A clarification and its reply belong to the question that asked for it, so they never reset
its counters. When a limit is reached, the counter answers with the limit's code instead of
raising, so every exhausted limit has an explicit outcome.
"""

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

__all__ = ["LIMITS", "REQUEST_OUTCOME_UNKNOWN", "Budget", "LimitReached", "Limits"]

REQUEST_OUTCOME_UNKNOWN = "request_outcome_unknown"
"""The outcome of a reserved request whose response never arrived. It stays counted."""


class LimitReached(StrEnum):
    """Why something the conversation asked for was not allowed."""

    QUESTION_LIMIT = "question_limit_reached"
    CONVERSATION_REQUEST_LIMIT = "conversation_request_limit_reached"
    REQUEST_LIMIT = "request_limit_reached"
    TOOL_LIMIT = "tool_limit_reached"
    REPAIR_LIMIT = "repair_limit_reached"
    RESULT_TOO_LARGE = "result_too_large"
    RESULT_BUDGET_EXHAUSTED = "result_budget_exhausted"


@dataclass(frozen=True, kw_only=True)
class Limits:
    """The agreed limits. Repairs are corrected submissions after the first one."""

    conversation_requests: int = 80
    conversation_questions: int = 50
    question_requests: int = 8
    question_tool_calls: int = 16
    question_repairs: int = 2
    result_rows: int = 50
    result_bytes: int = 24 * 1024
    question_result_bytes: int = 200 * 1024
    output_tokens: int = 4096

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("conversation_requests", "conversation_questions", "question_requests"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.question_requests > self.conversation_requests:
            raise ValueError("a question cannot allow more requests than its conversation")
        if self.result_bytes > self.question_result_bytes:
            raise ValueError("one result cannot allow more bytes than its question")


LIMITS = Limits()


@dataclass
class _Question:
    number: int
    requests: int = 0
    tool_calls: int = 0
    submissions: int = 0
    repairs: int = 0
    result_bytes: int = 0


class Budget:
    """The counters of one conversation and of its current question."""

    def __init__(self, limits: Limits = LIMITS) -> None:
        if not isinstance(limits, Limits):
            raise TypeError("limits must be Limits")
        self.limits = limits
        self.requests = 0
        self.questions = 0
        self.unknown_requests = 0
        self.reservation: int | None = None
        self.question: _Question | None = None

    # -- Questions ------------------------------------------------------------------------

    def start_question(self) -> LimitReached | None:
        """Open the next question, or say why the conversation allows no more."""
        self._no_open_reservation()
        if self.questions >= self.limits.conversation_questions:
            return LimitReached.QUESTION_LIMIT
        if self.requests >= self.limits.conversation_requests:
            return LimitReached.CONVERSATION_REQUEST_LIMIT
        self.questions += 1
        self.question = _Question(self.questions)
        return None

    def _current(self) -> _Question:
        if self.question is None:
            raise RuntimeError("no question is open")
        return self.question

    # -- Model requests -------------------------------------------------------------------

    @property
    def requests_remaining(self) -> int:
        """Requests the current question may still make, within the conversation's."""
        question = self._current()
        return max(
            0,
            min(
                self.limits.question_requests - question.requests,
                self.limits.conversation_requests - self.requests,
            ),
        )

    @property
    def final_request(self) -> bool:
        """Whether the next request is the last one, so it must ask for the answer."""
        return self.requests_remaining == 1

    def reserve_request(self) -> int | LimitReached:
        """Count the next request before it is sent, and return its number in the question."""
        question = self._current()
        self._no_open_reservation()
        if self.requests_remaining == 0:
            if self.requests >= self.limits.conversation_requests:
                return LimitReached.CONVERSATION_REQUEST_LIMIT
            return LimitReached.REQUEST_LIMIT
        self.requests += 1
        question.requests += 1
        self.reservation = question.requests
        return question.requests

    def settle_request(self, number: int) -> None:
        """Close a reservation whose response arrived."""
        if self.reservation is None or number != self.reservation:
            raise RuntimeError("no such reservation is open")
        self.reservation = None

    def request_outcome_unknown(self) -> str:
        """Close a reservation whose response never arrived. It stays counted."""
        if self.reservation is None:
            raise RuntimeError("no reservation is open")
        self.reservation = None
        self.unknown_requests += 1
        return REQUEST_OUTCOME_UNKNOWN

    def _no_open_reservation(self) -> None:
        if self.reservation is not None:
            raise RuntimeError("a reserved request is unresolved")

    # -- Tool calls, results and repairs --------------------------------------------------

    def take_tool_call(self) -> LimitReached | None:
        question = self._current()
        if question.tool_calls >= self.limits.question_tool_calls:
            return LimitReached.TOOL_LIMIT
        question.tool_calls += 1
        return None

    def charge_result(self, size: int) -> LimitReached | None:
        """Count a result's bytes if it may be delivered, or say why it may not."""
        question = self._current()
        if type(size) is not int or size < 0:
            raise ValueError("size must be a non-negative integer")
        if size > self.limits.result_bytes:
            return LimitReached.RESULT_TOO_LARGE
        if question.result_bytes + size > self.limits.question_result_bytes:
            return LimitReached.RESULT_BUDGET_EXHAUSTED
        question.result_bytes += size
        return None

    def record_submission(self) -> None:
        self._current().submissions += 1

    def take_repair(self) -> LimitReached | None:
        """Allow one more corrected attempt, if a repair and a request both remain."""
        question = self._current()
        if question.repairs >= self.limits.question_repairs:
            return LimitReached.REPAIR_LIMIT
        if self.requests_remaining == 0:
            if self.requests >= self.limits.conversation_requests:
                return LimitReached.CONVERSATION_REQUEST_LIMIT
            return LimitReached.REQUEST_LIMIT
        question.repairs += 1
        return None

    # -- State ----------------------------------------------------------------------------

    @classmethod
    def restore(cls, limits: Limits, state: object) -> "Budget":
        """The budget a stored `state()` describes, or `ValueError` saying what is wrong.

        Nothing is reset or corrected: counters that the limits could never have produced,
        or that disagree with each other, are refused. An open reservation stays open.
        """
        if not isinstance(state, dict) or set(state) != _STATE_MEMBERS:
            raise ValueError("budget: not a budget's state")
        if state["limits"] != asdict(limits):
            raise ValueError("budget: made under other limits")
        budget = cls(limits)
        budget.requests = _count(state, "requests", limits.conversation_requests)
        budget.questions = _count(state, "questions", limits.conversation_questions)
        budget.unknown_requests = _count(state, "unknown_requests", budget.requests)
        stored = state["question"]
        if stored is None:
            if budget.questions or budget.requests or state["reservation"] is not None:
                raise ValueError("budget: counters without a question")
            return budget
        if not isinstance(stored, dict) or set(stored) != _QUESTION_MEMBERS:
            raise ValueError("budget: not a question's counters")
        question = _Question(
            number=_count(stored, "number", budget.questions),
            requests=_count(stored, "requests", min(limits.question_requests, budget.requests)),
            tool_calls=_count(stored, "tool_calls", limits.question_tool_calls),
            submissions=_count(stored, "submissions", limits.question_requests),
            repairs=_count(stored, "repairs", limits.question_repairs),
            result_bytes=_count(stored, "result_bytes", limits.question_result_bytes),
        )
        if question.number != budget.questions or question.number < 1:
            raise ValueError("budget: the open question is not the last one")
        reservation = state["reservation"]
        if reservation is not None and (
            type(reservation) is not int or reservation < 1 or reservation != question.requests
        ):
            raise ValueError("budget: a reservation that is not the question's last request")
        budget.question, budget.reservation = question, reservation
        return budget

    def state(self) -> dict[str, Any]:
        """The counters as plain data."""
        return {
            "limits": asdict(self.limits),
            "requests": self.requests,
            "questions": self.questions,
            "unknown_requests": self.unknown_requests,
            "reservation": self.reservation,
            "question": None if self.question is None else asdict(self.question),
        }


_STATE_MEMBERS = frozenset(
    {"limits", "requests", "questions", "unknown_requests", "reservation", "question"}
)
_QUESTION_MEMBERS = frozenset(
    {"number", "requests", "tool_calls", "submissions", "repairs", "result_bytes"}
)


def _count(state: dict[str, Any], name: str, most: int) -> int:
    value = state[name]
    if type(value) is not int or not 0 <= value <= most:
        raise ValueError(f"budget: {name} is not a count from 0 to {most}")
    return value
