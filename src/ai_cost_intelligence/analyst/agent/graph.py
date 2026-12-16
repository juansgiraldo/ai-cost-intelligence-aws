"""The conversation graph: the model chooses each call, and the program checks everything.

The graph is built by hand from LangGraph's `StateGraph`. Each question enters through
`receive_question`. Every model request passes through `reserve_request`, which counts it
before `call_model` sends it, whether it is a tool turn, a repair, a reminder, the turn
after a clarification or the last request. `call_model` sorts the response:

- analytical calls only go to `run_tools`, which runs them in order through the
  conversation, so each is counted, size-checked, logged and, if delivered, recorded;
- `submit_answer` alone goes to `validate_answer`, and `ask_clarification` alone, once its
  form and handles are checked, goes to `clarify`, which pauses the graph for the user;
- a control call mixed with any other call, a truncated response, one the provider calls
  malformed, a refused answer or a malformed clarification goes to `repair` while a repair
  and a request remain;
- text alone goes to `remind` while a request remains;
- a refusal, a model error, an unknown request outcome, a response that cannot be stored
  safely, a conversation too long for the model, a stop for a reason the program does not
  know, or an exhausted limit goes to `finish`, which records why the question ended.

A response is finished only when its stop reason says so: an unknown or missing reason is
never taken as completion.

Nothing here validates answers, tracks deliveries or counts limits itself: the plain
conversation does, and the graph only routes on what it says. An exception from a tool is
a defect and leaves the graph; its text never becomes a tool result. Model requests are
never retried, and a request whose outcome is unknown is never sent again.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self
from uuid import uuid4

import langsmith
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ai_cost_intelligence.analyst.answer import Answer
from ai_cost_intelligence.analyst.bounded_json import surrogate_problem
from ai_cost_intelligence.analyst.conversation import (
    Clarification,
    Conversation,
    QuestionStatus,
    Rejection,
)
from ai_cost_intelligence.analyst.facts import FactId
from ai_cost_intelligence.analyst.limits import (
    LIMITS,
    REQUEST_OUTCOME_UNKNOWN,
    LimitReached,
    Limits,
)
from ai_cost_intelligence.analyst.render import (
    escape,
    render_answer,
    render_clarification,
    render_unverified,
)
from ai_cost_intelligence.analyst.schemas import CallKind, classify_calls, tool_schemas
from ai_cost_intelligence.analyst.source import ReportInput
from ai_cost_intelligence.analyst.tools import Analyst

from .instructions import REMINDER, instructions
from .resume import MODEL_ERROR, ResumeRefused, rebuild
from .state import (
    CONTEXT_EXCEEDED,
    MALFORMED,
    TRUNCATED,
    UNKNOWN_STOP,
    AgentState,
    Call,
    calls_of,
    input_identity,
    question_id,
    registry_digests,
    response_problem,
    snapshot,
    stop_kind,
    text_of,
)

__all__ = [
    "CONTEXT_WINDOW_EXCEEDED",
    "RESPONSE_UNUSABLE",
    "UNKNOWN_STOP_REASON",
    "Agent",
    "ModelError",
    "SentRequest",
    "Turn",
    "build_graph",
    "stop_kind",
]

ANSWERED = "answered"
REFUSED = "refused"
CONTEXT_WINDOW_EXCEEDED = "context_window_exceeded"
UNKNOWN_STOP_REASON = "unknown_stop_reason"
RESPONSE_UNUSABLE = "response_unusable"


class ModelError(Exception):
    """The provider answered a request with an error, so no response will come for it.

    A provider adapter raises this when it knows the request failed. Any other exception
    from a model leaves the request's outcome unknown.
    """


def _last_response(messages: list[AnyMessage]) -> AIMessage:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return message
    raise RuntimeError("no model response to act on")


def _unanswered(messages: list[AnyMessage]) -> list[Call]:
    """The calls of the last response that no tool message has answered yet."""
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], AIMessage):
            answered = {m.tool_call_id for m in messages[index + 1 :] if isinstance(m, ToolMessage)}
            return [c for c in calls_of(messages[index]) if c.id not in answered]  # type: ignore[arg-type]
    return []


def _status(reason: str, started: bool) -> str:
    if not started:
        return "not_started"
    if reason == ANSWERED:
        return ANSWERED
    if reason == REFUSED:
        return REFUSED
    if reason in (MODEL_ERROR, REQUEST_OUTCOME_UNKNOWN):
        return MODEL_ERROR
    return "unverified"


def _named(analyst: Analyst, arguments: object) -> list[str]:
    """The handles and fact ids a call named, for display. Nothing else the model wrote."""
    if not isinstance(arguments, dict):
        return []
    return [
        value
        for value in arguments.values()
        if isinstance(value, str)
        and (analyst.lookup(value) is not None or analyst.facts.get(value) is not None)
    ]


@dataclass
class SentRequest:
    """One request this process handed to the model, recorded as it was handed over.

    `messages` are exactly the messages passed to the model, system instructions first.
    `outcome` is `pending` until the model returns, then `response`, `response_unusable`
    (a response came back that could not be stored safely, so it was not kept),
    `model_error` (the provider said the request failed) or `unknown` (it failed in a way
    that does not show whether it reached the provider). A request still `pending` when the run stopped
    has an unknown outcome too. Requests made by an earlier process are not recorded.
    """

    question: int
    request: int
    messages: tuple[AnyMessage, ...]
    outcome: str = "pending"


@dataclass(frozen=True)
class Turn:
    """How a question, or its part up to a clarification, ended, rendered locally.

    `status` is answered, unverified, refused, model_error, not_started or
    awaiting_clarification, `reason` is the code behind it, and `error` says more about a
    failed request: `response_unusable`, or the kind of failure that left it unknown.
    `delivered` lists, for a question that ended without an answer, the facts its tools
    delivered, which `text` lists too.
    """

    status: str
    reason: str
    question: int | None
    text: str
    answer: Answer | None = None
    clarification: Clarification | None = None
    error: str | None = None
    delivered: tuple[FactId, ...] = ()


def _check_text(text: str, what: str) -> None:
    """Refuse text that is not Unicode before it reaches the state, the counters or a
    checkpoint, which could only store it altered. The terminal refuses such input first;
    this guards every other caller."""
    problem = surrogate_problem(text)
    if problem is not None:
        raise ValueError(f"{what} must be Unicode text, and this one holds {problem}")


class Agent:
    """One conversation about one report input, run through the graph.

    The analyst, the conversation and its budget live here and never in the graph's state.
    The state holds their plain copy, and every node checks the two still agree.

    Checkpoints go to `checkpointer`, LangGraph's in-memory saver unless another is given.
    With `restore`, the agent continues the conversation stored under `thread`: it builds
    its live objects from the last committed checkpoint and checks them (see `resume`),
    and calls no model until asked to. `on_close` runs once when the agent is closed.
    """

    def __init__(
        self,
        report: ReportInput,
        model: BaseChatModel,
        limits: Limits = LIMITS,
        *,
        thread: str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        restore: bool = False,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        if getattr(model, "max_tokens", None) != limits.output_tokens:
            raise ValueError(f"the model must allow at most {limits.output_tokens} output tokens")
        self.report = report
        self.limits = limits
        self.analyst = Analyst(report, page_bytes=limits.result_bytes)
        self.conversation = Conversation(self.analyst, limits)
        tools = [{"type": "function", "function": s.as_dict()} for s in tool_schemas()]
        self.tool_definitions = tuple(tools)
        self.model = model.bind_tools(tools)
        # Every request this process hands to the model, recorded at the hand-over.
        self.sent: list[SentRequest] = []
        self.thread = thread or uuid4().hex
        self.config: dict[str, Any] = {
            "configurable": {"thread_id": self.thread},
            # A backstop only: the request cap ends every question long before this.
            "recursion_limit": 4 * limits.question_requests + 8,
        }
        self.checkpointer = checkpointer if checkpointer is not None else InMemorySaver()
        self.graph = build_graph(self).compile(checkpointer=self.checkpointer)
        # The last request handed to the model, as (question, request). It is never
        # cleared: a request is numbered once, so re-entering `call_model` with this key
        # can only be a run resumed after it was dispatched, and must not send it again.
        self._dispatched: tuple[int, int] | None = None
        self._started = False
        self._on_close = on_close
        self._closed = False
        if restore:
            self._restore()
        elif self.graph.get_state(self.config).values:
            raise ValueError("the thread already holds a conversation: restore it instead")

    # -- Use ------------------------------------------------------------------------------

    def ask(self, question: str) -> Turn:
        """Ask a question and run the graph until it is answered, ends or pauses."""
        if not isinstance(question, str) or not question.strip():
            raise ValueError("a question needs text")
        _check_text(question, "a question")
        if self.conversation.pending is not None:
            raise RuntimeError("a clarification is waiting for a reply")
        if self.stopped():
            raise RuntimeError("the last run stopped part way: resume it first")
        update: dict[str, Any] = {"incoming": question}
        if not self._started:
            update |= {"input": input_identity(self.report), "turn": {}, **self._copy()}
            self._started = True
        return self._run(update)

    def reply(self, text: str) -> Turn:
        """Answer the clarification the model asked for, within the same question."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a reply needs text")
        _check_text(text, "a reply")
        if self.conversation.pending is None:
            raise RuntimeError("no clarification is waiting for a reply")
        return self._run(Command(resume=text))

    def resume(self) -> Turn:
        """Continue a run that stopped part way, such as one interrupted by the user.

        The live analyst and conversation are first rebuilt from the last committed
        checkpoint and checked, never trusted: a stop inside a step may have changed them
        without the checkpoint. A step that only reads the report then runs again from
        that checkpoint, so its calls are counted once. A model request that was reserved
        and not settled is reported as `request_outcome_unknown`, stays counted and is
        never sent again, since whether it was sent cannot be known.
        """
        self._restore()
        return self._run(None)

    def values(self) -> dict[str, Any]:
        """The current checkpoint's state."""
        return dict(self.graph.get_state(self.config).values)

    def close(self) -> None:
        """Stop using the agent, and release what it holds, such as a session's lock."""
        if not self._closed:
            self._closed = True
            if self._on_close is not None:
                self._on_close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stopped(self) -> bool:
        """Whether a run stopped part way, rather than ending or pausing for a reply."""
        stored = self.graph.get_state(self.config)
        return bool(stored.next) and not stored.interrupts

    def _restore(self) -> None:
        stored = self.graph.get_state(self.config)
        if not stored.values:
            raise ResumeRefused("unknown_thread", "no conversation is stored under the thread")
        conversation = rebuild(self.report, self.limits, dict(stored.values), stored.next)
        self.analyst, self.conversation = conversation.analyst, conversation
        self._started = True
        reservation = conversation.budget.reservation
        if reservation is not None:
            # Whether this request was sent cannot be known, so it is treated as sent.
            self._dispatched = (conversation.question.number, reservation)

    def _run(self, given: Any) -> Turn:
        if self._closed:
            raise RuntimeError("the agent is closed")
        # Tracing is off whatever the environment says, so nothing leaves the machine.
        with langsmith.tracing_context(enabled=False):
            self.graph.invoke(given, self.config, durability="sync")
        return self._turn()

    def _turn(self) -> Turn:
        conversation = self.conversation
        pending = conversation.pending
        if pending is not None:
            return Turn(
                "awaiting_clarification",
                "clarification",
                conversation.question.number,
                render_clarification(self.analyst, pending),
                clarification=pending,
            )
        outcome = self.values()["outcomes"][-1]
        reason, number = outcome["reason"], outcome["question"]
        if outcome["status"] == ANSWERED:
            answer = conversation.questions[number - 1].answer
            assert answer is not None
            return Turn(ANSWERED, reason, number, render_answer(self.analyst, answer), answer)
        if number is None:
            return Turn(
                outcome["status"], reason, None, f"The question was not started ({escape(reason)})."
            )
        delivered = [fact for fact, asked in conversation.delivered.items() if asked == number]
        text = render_unverified(self.analyst, delivered, reason)
        return Turn(
            outcome["status"],
            reason,
            number,
            text,
            error=outcome.get("error"),
            delivered=tuple(delivered),
        )

    # -- State ----------------------------------------------------------------------------

    def _copy(self) -> dict[str, Any]:
        return snapshot(self.conversation)

    def _check(self, state: AgentState) -> None:
        """Refuse to run a node when the checkpoint and the live objects differ."""
        if state.get("conversation") != self.conversation.state() or state.get(
            "registry"
        ) != registry_digests(self.analyst):
            raise RuntimeError("the checkpoint and the live conversation differ")

    def _finish(self, turn: dict[str, Any], reason: str, **update: Any) -> Command:
        return Command(goto="finish", update={**update, "turn": {**turn, "outcome": reason}})

    def _rejected(self, turn: dict[str, Any], rejection: Rejection, **update: Any) -> Command:
        if rejection.repair:
            turn = {**turn, "rejection": rejection.for_model()}
            return Command(goto="repair", update={**update, "turn": turn, **self._copy()})
        assert rejection.outcome is not None
        return self._finish(turn, rejection.outcome, **update, **self._copy())

    def _limit(self) -> str:
        budget = self.conversation.budget
        if budget.requests >= self.limits.conversation_requests:
            return str(LimitReached.CONVERSATION_REQUEST_LIMIT)
        return str(LimitReached.REQUEST_LIMIT)

    # -- Nodes ----------------------------------------------------------------------------

    def receive_question(self, state: AgentState) -> Command:
        self._check(state)
        text = state.get("incoming")
        assert isinstance(text, str)
        turn = {"question": None, "outcome": None, "rejection": None, "reminders": 0, "usage": []}
        refused = self.conversation.start_question(text)
        if refused is not None:
            return self._finish(turn, str(refused), incoming=None)
        turn["question"] = self.conversation.question.number
        return Command(
            goto="reserve_request",
            update={
                "incoming": None,
                "messages": [HumanMessage(text, id=question_id(turn["question"]))],
                "turn": turn,
                **self._copy(),
            },
        )

    def reserve_request(self, state: AgentState) -> Command:
        self._check(state)
        reserved = self.conversation.budget.reserve_request()
        if isinstance(reserved, LimitReached):
            return self._finish(state["turn"], str(reserved))
        return Command(goto="call_model", update=self._copy())

    def call_model(self, state: AgentState) -> Command:
        self._check(state)
        budget, turn = self.conversation.budget, dict(state["turn"])
        number = budget.reservation
        if number is None:
            raise RuntimeError("a model request needs a reservation")
        key = (self.conversation.question.number, number)
        if self._dispatched == key:
            # A run that stopped part way may already have sent this request, and whatever
            # came back was not kept. It stays counted and is never sent again.
            return self._finish(turn, budget.request_outcome_unknown(), **self._copy())

        sent = [SystemMessage(instructions(budget.requests_remaining)), *state["messages"]]
        record = SentRequest(key[0], number, tuple(sent))
        self.sent.append(record)
        self._dispatched = key
        try:
            response = self.model.invoke(sent)
        except ModelError:
            record.outcome = MODEL_ERROR
            budget.settle_request(number)
            return self._finish(turn, MODEL_ERROR, **self._copy())
        except Exception as error:  # noqa: BLE001 - any other failure leaves it unknown
            record.outcome = "unknown"
            outcome = budget.request_outcome_unknown()
            return self._finish({**turn, "error": type(error).__name__}, outcome, **self._copy())
        record.outcome = "response"
        budget.settle_request(number)
        if not isinstance(response, AIMessage):
            raise TypeError("a model must respond with an AIMessage")
        if response_problem(response) is not None:
            # A response that cannot be copied, digested or stored is never kept: the
            # question ends as if the request had failed, and its count stands.
            record.outcome = RESPONSE_UNUSABLE
            unusable = {**turn, "error": RESPONSE_UNUSABLE}
            return self._finish(unusable, MODEL_ERROR, **self._copy())

        turn["usage"] = [*turn["usage"], dict(response.usage_metadata or {})]
        update: dict[str, Any] = {"messages": [response], **self._copy()}
        kind = stop_kind(response)
        if kind == REFUSED:
            return self._finish(turn, REFUSED, **update)
        if kind == CONTEXT_EXCEEDED:
            return self._finish(turn, CONTEXT_WINDOW_EXCEEDED, **update)
        if kind == UNKNOWN_STOP:
            return self._finish(turn, UNKNOWN_STOP_REASON, **update)
        if kind in (TRUNCATED, MALFORMED):
            code = "response_truncated" if kind == TRUNCATED else "response_malformed"
            rejection = self.conversation.reject_response(code)
            return self._rejected(turn, rejection, messages=[response])

        calls = calls_of(response)
        route = classify_calls([c.name for c in calls])
        if route == CallKind.MIXED_CONTROL_CALL:
            rejection = self.conversation.reject_response("mixed_control_call")
            return self._rejected(turn, rejection, messages=[response])
        if route == CallKind.SUBMIT_ANSWER:
            return Command(goto="validate_answer", update={**update, "turn": turn})
        if budget.requests_remaining == 0:
            # No request is left to read a result, a reminder or the user's reply with, so
            # nothing is run and the user is not asked a question whose reply is unusable.
            return self._finish(turn, self._limit(), **update)
        if route == CallKind.ASK_CLARIFICATION:
            asked = self.conversation.ask_clarification(calls[0].arguments)
            if isinstance(asked, Rejection):
                return self._rejected(turn, asked, messages=[response])
            return Command(goto="clarify", update={**update, "turn": turn, **self._copy()})
        if route == CallKind.ANALYTICAL:
            return Command(goto="run_tools", update={**update, "turn": turn})
        return Command(goto="remind", update={**update, "turn": turn})

    def run_tools(self, state: AgentState) -> Command:
        self._check(state)
        number = self.conversation.question.number
        results, activity = [], []
        for call in calls_of(_last_response(state["messages"])):
            payload = self.conversation.run_tool(call.name, call.arguments)
            results.append(ToolMessage(text_of(payload), tool_call_id=call.id))
            rows = payload.get("rows")
            activity.append(
                {
                    "question": number,
                    "tool": payload["tool"],
                    "handles": _named(self.analyst, call.arguments),
                    "status": payload["status"],
                    "reason": payload.get("reason"),
                    "rows": len(rows) if isinstance(rows, list) else 0,
                    "next": payload.get("next"),
                }
            )
        return Command(
            goto="reserve_request",
            update={"messages": results, "activity": activity, **self._copy()},
        )

    def validate_answer(self, state: AgentState) -> Command:
        self._check(state)
        (call,) = calls_of(_last_response(state["messages"]))
        checked = self.conversation.submit(call.arguments)
        if isinstance(checked, Answer):
            return self._finish(state["turn"], ANSWERED, **self._copy())
        return self._rejected(dict(state["turn"]), checked)

    def repair(self, state: AgentState) -> Command:
        self._check(state)
        turn = dict(state["turn"])
        notice = text_of(turn.pop("rejection"))
        calls = calls_of(_last_response(state["messages"]))
        if calls:
            sent: list[AnyMessage] = [
                ToolMessage(notice, tool_call_id=call.id, status="error") for call in calls
            ]
        else:
            sent = [HumanMessage(notice)]
        return Command(
            goto="reserve_request", update={"messages": sent, "turn": {**turn, "rejection": None}}
        )

    def remind(self, state: AgentState) -> Command:
        self._check(state)
        turn = {**state["turn"], "reminders": state["turn"]["reminders"] + 1}
        return Command(
            goto="reserve_request", update={"messages": [HumanMessage(REMINDER)], "turn": turn}
        )

    def clarify(self, state: AgentState) -> Command:
        self._check(state)
        pending = self.conversation.pending
        assert pending is not None
        # The graph pauses here. A reply resumes it, and this node runs again from the top.
        reply = interrupt({"question": pending.question, "options": list(pending.options)})
        self.conversation.reply(reply)
        (call,) = calls_of(_last_response(state["messages"]))
        answer = ToolMessage(text_of({"status": "answered", "reply": reply}), tool_call_id=call.id)
        return Command(goto="reserve_request", update={"messages": [answer], **self._copy()})

    def finish(self, state: AgentState) -> dict[str, Any]:
        self._check(state)
        turn = state["turn"]
        reason, number = turn["outcome"], turn["question"]
        if number is not None and self.conversation.question.status in (
            QuestionStatus.OPEN,
            QuestionStatus.AWAITING_CLARIFICATION,
        ):
            self.conversation.end_unverified(reason)
        closing = []
        for call in _unanswered(state["messages"]):
            if reason == ANSWERED:
                content = {"status": "accepted"}
            else:
                content = {"status": "withheld", "reason": reason}
            closing.append(ToolMessage(text_of(content), tool_call_id=call.id))
        outcome = {
            "question": number,
            "status": _status(reason, number is not None),
            "reason": reason,
            "error": turn.get("error"),
        }
        return {"messages": closing, "outcomes": [outcome], **self._copy()}


def build_graph(agent: Agent) -> StateGraph:
    """The conversation graph, with the agent's methods as its nodes."""
    graph = StateGraph(AgentState)
    routes: dict[str, tuple[Callable[..., Any], tuple[str, ...]]] = {
        "receive_question": (agent.receive_question, ("reserve_request", "finish")),
        "reserve_request": (agent.reserve_request, ("call_model", "finish")),
        "call_model": (
            agent.call_model,
            ("run_tools", "validate_answer", "clarify", "repair", "remind", "finish"),
        ),
        "run_tools": (agent.run_tools, ("reserve_request",)),
        "validate_answer": (agent.validate_answer, ("repair", "finish")),
        "repair": (agent.repair, ("reserve_request",)),
        "remind": (agent.remind, ("reserve_request",)),
        "clarify": (agent.clarify, ("reserve_request",)),
    }
    for name, (node, destinations) in routes.items():
        graph.add_node(name, node, destinations=destinations)
    graph.add_node("finish", agent.finish)
    graph.add_edge(START, "receive_question")
    graph.add_edge("finish", END)
    return graph
