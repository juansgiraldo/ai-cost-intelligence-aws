"""The graph's state: plain values and LangChain messages, nothing live.

The analyst, the conversation and its budget live outside the state, in the agent that
runs the graph. After every step the state holds a plain copy of the conversation's
record: its counters, its call log, the facts it delivered and its questions. It also
holds digests of the three registries and the identity of the input. Before every step the
agent checks that its live objects still equal that copy, so a checkpoint can never
describe a conversation other than the one being run.

Nothing in the state is report-derived text. The registries' digests stand for them, and
they are rebuilt from the report and the call log, never stored.
"""

import operator
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, BaseMessage
from langgraph.graph.message import add_messages

from ai_cost_intelligence.analyst.bounded_json import value_problem
from ai_cost_intelligence.analyst.conversation import LEDGER_FORMAT, Conversation
from ai_cost_intelligence.analyst.facts import canonical, fact_for_model
from ai_cost_intelligence.analyst.source import ReportInput, reader_version
from ai_cost_intelligence.analyst.tools import Analyst

__all__ = [
    "AgentState",
    "Call",
    "calls_of",
    "input_identity",
    "plain_problems",
    "question_id",
    "registry_digests",
    "response_problem",
    "snapshot",
    "stop_kind",
    "text_of",
]

# Stop reasons as Bedrock's Converse API names them, with the OpenAI-style names a later
# adapter may report. Any other reason, or none, is never taken as a finished response.
_COMPLETE = frozenset({"end_turn", "tool_use", "stop_sequence", "stop", "tool_calls"})
_TRUNCATED = frozenset({"max_tokens", "length"})
_REFUSALS = frozenset({"guardrail_intervened", "content_filtered", "content_filter", "refusal"})
_MALFORMED = frozenset({"malformed_model_output", "malformed_tool_use"})
_CONTEXT = frozenset({"model_context_window_exceeded"})

COMPLETE = "complete"
TRUNCATED = "truncated"
REFUSED = "refused"
MALFORMED = "malformed"
CONTEXT_EXCEEDED = "context_exceeded"
UNKNOWN_STOP = "unknown_stop"


class AgentState(TypedDict, total=False):
    """What a checkpoint holds for one conversation."""

    # A question waiting to be received, taken from the caller's input.
    incoming: str | None
    # The model-facing conversation, append-only. System instructions are rebuilt for
    # each request from the counters, so they are not stored.
    messages: Annotated[list[AnyMessage], add_messages]
    input: dict[str, Any]
    conversation: dict[str, Any]
    registry: dict[str, Any]
    # The current question's route: why it ended, the notice a repair carries, reminders
    # and token usage. Reset by each new question.
    turn: dict[str, Any]
    activity: Annotated[list[dict[str, Any]], operator.add]
    outcomes: Annotated[list[dict[str, Any]], operator.add]


@dataclass(frozen=True)
class Call:
    """One call in a model response."""

    name: str
    arguments: Any
    id: str


def calls_of(message: AIMessage) -> list[Call]:
    """The response's calls in order. Arguments that did not parse stay the raw text."""
    calls = [Call(c["name"], c["args"], c.get("id") or "") for c in message.tool_calls]
    calls += [
        Call(c.get("name") or "", c.get("args"), c.get("id") or "")
        for c in message.invalid_tool_calls
    ]
    return calls


def stop_kind(message: AIMessage) -> str:
    """How a response ended, from its stop reason.

    `complete` (finished, or stopped to call tools), `truncated` (the output limit cut
    it), `refused` (a filter or the model declined), `malformed` (the provider found the
    output or a tool call invalid), `context_exceeded` (the conversation no longer fits
    the model) or `unknown_stop`, for any other reason or none: a response is complete
    only when its provider says so.
    """
    metadata = message.response_metadata or {}
    reason = (
        metadata.get("stopReason") or metadata.get("stop_reason") or metadata.get("finish_reason")
    )
    if not isinstance(reason, str):
        return UNKNOWN_STOP
    for reasons, kind in (
        (_COMPLETE, COMPLETE),
        (_TRUNCATED, TRUNCATED),
        (_REFUSALS, REFUSED),
        (_MALFORMED, MALFORMED),
        (_CONTEXT, CONTEXT_EXCEEDED),
    ):
        if reason in reasons:
            return kind
    return UNKNOWN_STOP


def response_problem(message: AIMessage) -> str | None:
    """What keeps a response from being stored and replayed safely, or None.

    Every part a checkpoint keeps must be plain, bounded data (see `bounded_json`): its
    content, each call's name, id and arguments, which must be an object unless they did
    not parse, its usage and its metadata. All of its text must be Unicode text, so it is
    stored exactly as it was used: a lone surrogate is refused, never replaced. The check does not recurse, so a response nested
    too deeply to copy or store is refused here, before anything else touches it.
    """
    for call in message.tool_calls:
        if not isinstance(call.get("args"), dict):
            return "a tool call's arguments are not an object"
    for call in message.invalid_tool_calls:
        if not isinstance(call.get("args"), str | None):
            return "a tool call's unparsed arguments are not text"
    calls = [*message.tool_calls, *message.invalid_tool_calls]
    for call in calls:
        if not isinstance(call.get("name") or "", str) or not isinstance(call.get("id") or "", str):
            return "a tool call's name or id is not text"
    parts: list[object] = [
        message.content,
        message.additional_kwargs,
        message.response_metadata,
        dict(message.usage_metadata or {}),
        *(call.get("args") for call in message.tool_calls),
        *(call.get("args") or "" for call in message.invalid_tool_calls),
        *(call.get(key) or "" for call in calls for key in ("name", "id")),
    ]
    for part in parts:
        problem = value_problem(part)
        if problem is not None:
            return f"the response holds {problem}"
    return None


def question_id(number: int) -> str:
    """The id of the user's message that opens question `number`.

    It marks where each question's messages begin, so a resume can tell which responses,
    submissions and repairs belong to which question. Providers are not sent message ids.
    """
    return f"question-{number}"


def text_of(value: object) -> str:
    """The canonical JSON text a tool message carries."""
    return canonical(value).decode("utf-8")


def _digest(value: object) -> str:
    return sha256(canonical(value)).hexdigest()


def input_identity(report: ReportInput) -> dict[str, Any]:
    """Which input a conversation is bound to, without any of its text."""
    return {
        "kind": str(report.kind),
        "location": report.location,
        "document_sha256": _digest(report.document),
        "reader_version": reader_version(),
        "ledger_format": LEDGER_FORMAT,
    }


def _identifier(value: object) -> object:
    """A plain, stable form of a report identifier behind a handle, for its digest."""
    if value is None or type(value) in (int, bool):
        return value
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, str | Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [_identifier(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        members = {f.name: _identifier(getattr(value, f.name)) for f in fields(value)}
        return [type(value).__name__, members]
    raise TypeError(f"a {type(value).__name__} has no stable form for a digest")


def registry_digests(analyst: Analyst) -> dict[str, Any]:
    """The count and digest of each registry. The registries' text is never stored."""
    facts = [fact_for_model(fact) for fact in analyst.facts]
    evidence = [[str(key), value.describe()] for key, value in analyst.evidence]
    handles = [
        [str(handle), kind, _identifier(value)] for handle, kind, value in analyst.handles.items()
    ]
    return {
        "facts": [len(facts), _digest(facts)],
        "evidence": [len(evidence), _digest(evidence)],
        "handles": [len(handles), _digest(handles)],
    }


def snapshot(conversation: Conversation) -> dict[str, Any]:
    """The state members that copy the live conversation."""
    return {
        "conversation": conversation.state(),
        "registry": registry_digests(conversation.analyst),
    }


def plain_problems(value: object, at: str = "") -> list[str]:
    """Where a state value holds something other than plain data or a message."""
    if value is None or type(value) in (str, int, float, bool):
        return []
    if isinstance(value, BaseMessage):
        return []
    if type(value) is list:
        return [p for i, item in enumerate(value) for p in plain_problems(item, f"{at}/{i}")]
    if type(value) is dict:
        problems = [f"{at}: key {key!r}" for key in value if type(key) is not str]
        for key, item in value.items():
            problems += plain_problems(item, f"{at}/{key}")
        return problems
    return [f"{at}: {type(value).__name__}"]
