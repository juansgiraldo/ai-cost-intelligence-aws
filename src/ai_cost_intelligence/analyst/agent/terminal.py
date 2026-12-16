"""The ask command's conversation in a terminal: questions, replies and inspection.

A conversation runs through the agent graph and nothing else: each question, follow-up
and clarification reply goes to `Agent.ask` or `Agent.reply`, and what the user reads is
what the local renderers write from checked facts, every report-derived or model-written
text escaped. Tool activity shows each tool, the handles it named, its status and rows,
never the model's interim text or reasoning. Commands start with a colon:

- `:evidence E3 [E4 ...]` prints evidence references in full;
- `:activity` lists every tool call of the conversation;
- `:sent` lists the requests this process handed to the model, recorded at the hand-over;
- `:quit` ends the conversation, as end of input does.

Input is read a line at a time as bytes and decoded strictly, in the input's encoding,
whatever error handling the locale gave standard input. A line that is not valid text, or
that holds a lone surrogate (as a lenient decoder makes of bytes it cannot read), is never
used, replaced or normalized: the terminal says why, nothing reaches the agent or a model,
and another line may be typed. A refused clarification reply leaves the clarification
waiting.

A one-shot question is asked once and never waits for input: when the model asks for a
clarification, the command stops and says how to reply. A stop by the user ends the
command at once, without asking or sending anything more. A stored conversation is closed,
and its thread released, however the command ends.

A hosted model is used only for an input declared synthetic, and only after the terminal
has shown where requests go, what they may carry and the limits that bound them, and the
user has agreed: by typing yes, or with `--yes`, which a one-shot question requires. Only
then is the model's client created, which is when credentials are first looked up. A new
conversation is opened after that, so nothing is stored when the user declines; a stored
one is opened first, to read the input it is bound to, and then checked the same way.

With `styled`, the header, the tool activity and each question's outcome are laid out
with Rich on a stream that is an interactive terminal, when the `ui` extra is installed
(see `ai_cost_intelligence.ui`). The disclosure and consent above, the commands and every
other message keep their plain text, and a stream that is not a terminal is never styled.
"""

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage

from ai_cost_intelligence.analyst.bounded_json import surrogate_problem
from ai_cost_intelligence.analyst.limits import LIMITS, REQUEST_OUTCOME_UNKNOWN
from ai_cost_intelligence.analyst.preview import reachable
from ai_cost_intelligence.analyst.render import (
    escape,
    render_activity,
    render_clarification,
    render_evidence,
)
from ai_cost_intelligence.analyst.source import InputKind, ReportInput, reader_version

from .choice import HostedInputRefused, ModelChoice, ProviderUnavailable, ScriptedChoice
from .graph import (
    CONTEXT_WINDOW_EXCEEDED,
    RESPONSE_UNUSABLE,
    UNKNOWN_STOP_REASON,
    Agent,
    SentRequest,
    Turn,
)
from .scripted import ScriptError, load_script
from .session import forget_session, list_sessions, resume_session, start_session
from .state import calls_of
from .store import SessionError, check_outside

__all__ = [
    "ANSWERED",
    "CLARIFICATION",
    "ENDED",
    "INTERRUPTED",
    "MODEL_ERROR",
    "NO_ANSWER",
    "HostedInputRefused",
    "ProviderUnavailable",
    "ScriptError",
    "SessionError",
    "check_location",
    "converse",
    "forget",
    "list_threads",
    "load_model",
    "render_sent",
]

# How a conversation ended, for the command's exit status.
ANSWERED = "answered"
NO_ANSWER = "no_answer"
MODEL_ERROR = "model_error"
CLARIFICATION = "clarification"
ENDED = "ended"
INTERRUPTED = "interrupted"

COMMANDS = ":evidence E3, :activity, :sent, :quit"
_EVIDENCE = re.compile(r"E[1-9][0-9]{0,8}")


def load_model(path: str) -> ScriptedChoice:
    """The scripted model a script file describes. Raises ScriptError."""
    return ScriptedChoice(load_script(path), path)


def check_location(database: str, directory: str) -> None:
    """Refuse a session database inside the input directory, before the input is read."""
    check_outside(Path(os.path.abspath(database)).resolve(), directory)


def list_threads(database: str) -> str:
    """Every stored conversation, read without writing to the database."""
    found = list_sessions(database)
    lines = [f"Conversations stored in {escape(database)}: {len(found)}"]
    for summary in found:
        if summary.state == "unreadable":
            lines.append(f"  {summary.thread}  unreadable")
            continue
        kind = str(summary.kind).replace("_", " ")
        lines.append(
            f"  {summary.thread}  {summary.state}  {escape(kind)} {escape(summary.location)}  "
            f"{summary.questions} question(s)  last outcome {escape(summary.last_outcome or 'none')}"
        )
    return "\n".join(lines)


def forget(database: str, thread: str) -> str:
    forget_session(database, thread)
    return (
        f"Forgot conversation {thread}: its rows were deleted from {escape(database)}. "
        "This is not secure erasure: SQLite may keep the old bytes until they are overwritten."
    )


def converse(
    *,
    report: ReportInput | None,
    choice: ModelChoice,
    database: str | None,
    thread: str | None,
    question: str | None,
    confirmed: bool,
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
    continue_with: Callable[[str], str],
    styled: bool = False,
) -> str:
    """Run a conversation, or one question, and say how it ended.

    With `thread`, the stored conversation continues on the input it is bound to, and
    `report` must be None. With `database` and no thread, a new conversation is stored
    there. `continue_with(thread)` is the command that continues a stored conversation.
    `confirmed` is the user's agreement, given with --yes, to send requests to a hosted
    model. Raises SessionError when a stored conversation cannot be opened,
    HostedInputRefused when a hosted model is chosen for an input not declared synthetic,
    and ProviderUnavailable when a hosted model's client cannot be created. `styled`
    allows Rich output on standard output and standard error where each is a terminal.
    """
    gate = _Gate(choice, confirmed, question is not None, stdin, stderr if question else stdout)
    if thread is None:
        assert report is not None
        if not gate.passed(report, made=0):
            return ENDED
        if database is not None:
            agent = start_session(database, report, choice.chat)
        else:
            agent = Agent(report, choice.chat)
    else:
        assert database is not None and report is None
        agent = resume_session(database, thread, choice.chat)
    try:
        if thread is not None and not gate.passed(
            agent.report, made=agent.conversation.budget.requests
        ):
            return ENDED
        choice.opened(agent.conversation.budget.requests)
        terminal = _Terminal(
            agent,
            choice,
            database=database,
            resumed=thread is not None,
            one_shot=question is not None,
            stdout=stdout,
            stderr=stderr,
            continue_with=continue_with,
            styled=styled,
        )
        return terminal.run(question, stdin)
    finally:
        agent.close()


class InputNotText(ValueError):
    """A line of input that is not text, and why. Nothing was done with it."""


def read_line(stdin: TextIO) -> str:
    """The next line of input, or "" at its end. Raises InputNotText.

    A text stream over bytes is read through its byte buffer and decoded strictly in its
    encoding, so a line is refused, not altered, whether the locale set up standard input
    to fail on bytes it cannot decode or to turn them into lone surrogates. A stream with
    no byte buffer gives text that is checked for lone surrogates.
    """
    raw = getattr(stdin, "buffer", None)
    if raw is None:
        text = stdin.readline()
    else:
        data = raw.readline()
        encoding = getattr(stdin, "encoding", None) or "utf-8"
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError as error:
            raise InputNotText(
                f"it is not {encoding} text (byte {error.start + 1} of the line, "
                f"0x{data[error.start]:02x}, cannot be decoded)"
            ) from None
    problem = surrogate_problem(text)
    if problem is not None:
        raise InputNotText(f"it holds {problem}")
    return text


class _Gate:
    """Where a hosted model's requests are agreed to, before its client exists."""

    def __init__(
        self, choice: ModelChoice, confirmed: bool, one_shot: bool, stdin: TextIO, out: TextIO
    ) -> None:
        self.choice = choice
        self.confirmed = confirmed
        self.one_shot = one_shot
        self.stdin = stdin
        self.out = out

    def passed(self, report: ReportInput, *, made: int) -> bool:
        """Whether requests may go to the model. A hosted model is connected here."""
        choice = self.choice
        if not choice.hosted:
            return True
        if not report.document["scenario"]["synthetic"]:
            raise HostedInputRefused(
                f"{choice.provider} is used only for inputs declared synthetic, and this "
                "input is not. Nothing was sent. --tool and --preview-data show what the "
                "tools return without any model."
            )
        self._say("\n".join(self._disclosure(report, made)))
        if self.confirmed:
            self._say("Sending was agreed to with --yes.")
        else:
            # A one-shot question never waits for input: the command line requires --yes.
            assert not self.one_shot, "a one-shot question to a hosted model needs --yes"
            self.out.write(f"Send requests to {choice.provider}? Type yes to agree: ")
            self.out.flush()
            try:
                agreed = read_line(self.stdin).strip().lower() in ("yes", "y")
            except InputNotText as error:
                self._say(f"That answer was not read, because {error}.")
                agreed = False
            if not agreed:
                self._say("Not agreed. Nothing was sent.")
                return False
        choice.connect()
        return True

    def _disclosure(self, report: ReportInput, made: int) -> list[str]:
        choice, found = self.choice, reachable(report)
        limits = LIMITS
        left = max(limits.conversation_requests - made, 0)
        return [
            f"Hosted model: {choice.label}",
            (
                "Each request sends the fixed instructions and tool definitions, your questions "
                "and replies as typed, the model's own earlier turns, and the tool results it asks "
                "for. Tool results hold amounts, counts, codes, dates, fact ids and handles; report "
                "text such as account ids, ARNs, names, file names, descriptions and tags is never "
                "sent."
            ),
            (
                f"From this input, at most {len(found.facts)} distinct facts and "
                f"{len(found.rows)} rows could be sent; ask --preview-data shows every one."
            ),
            (
                f"Limits: {limits.question_requests} requests per question and "
                f"{limits.conversation_requests} per conversation ({left} left), "
                f"{limits.question_tool_calls} tool calls per question."
            ),
            *choice.details(),
        ]

    def _say(self, text: str) -> None:
        print(text, file=self.out, flush=True)


class _Terminal:
    def __init__(
        self,
        agent: Agent,
        choice: ModelChoice,
        *,
        database: str | None,
        resumed: bool,
        one_shot: bool,
        stdout: TextIO,
        stderr: TextIO,
        continue_with: Callable[[str], str],
        styled: bool = False,
    ) -> None:
        self.agent = agent
        self.choice = choice
        self.database = database
        self.resumed = resumed
        self.one_shot = one_shot
        self.out = stdout
        # A one-shot question keeps standard output for its result.
        self.info = stderr if one_shot else stdout
        self.continue_with = continue_with
        self.shown = len(self._activity())
        self.styled_out: Any = None
        self.styled_info: Any = None
        if styled:
            self._style(stdout, stderr)

    def _style(self, stdout: TextIO, stderr: TextIO) -> None:
        """Lay out what goes to a terminal with Rich, when the `ui` extra is installed."""
        from ai_cost_intelligence.ui import terminal_console

        out = terminal_console(stdout)
        info = terminal_console(stderr) if self.one_shot else out
        if out is None and info is None:
            return
        from ai_cost_intelligence.ui.conversation import StyledConversation

        analyst = self.agent.analyst
        self.styled_out = None if out is None else StyledConversation(out, analyst)
        if info is out:
            self.styled_info = self.styled_out
        else:
            self.styled_info = None if info is None else StyledConversation(info, analyst)

    # -- Output ---------------------------------------------------------------------------

    def _say(self, text: str, stream: TextIO | None = None) -> None:
        print(text, file=stream or self.out, flush=True)

    def _note(self, text: str) -> None:
        self._say(text, self.info)

    def _activity(self) -> list[dict[str, Any]]:
        return list(self.agent.values().get("activity", []))

    def _stored(self) -> str:
        assert self.database is not None
        return (
            f"The conversation is stored as {self.agent.thread} in {escape(self.database)}. "
            f"Continue it with:\n  {escape(self.continue_with(self.agent.thread))}"
        )

    def banner(self) -> None:
        report, conversation = self.agent.report, self.agent.conversation
        kind = "scenario" if report.kind == InputKind.SCENARIO else "published run"
        is_synthetic = bool(report.document["scenario"]["synthetic"])
        synthetic = " (declared synthetic)" if is_synthetic else ""
        published = report.implementation_version
        version_line = None
        if published is not None and published != reader_version():
            version_line = (
                f"It was published by version {escape(published)}; this is "
                f"{escape(reader_version())}."
            )
        if self.database is None:
            session_line = "not stored. Nothing is written; the conversation ends here."
        else:
            session_line = (
                f"kept as {self.agent.thread} in {escape(self.database)} from the "
                "first question on. It holds your questions as typed and the amounts, counts, "
                "codes and handles the tools returned, so treat it as private."
            )
        limits = self.agent.limits
        resumed_line = None
        if self.resumed:
            budget = conversation.budget
            resumed_line = (
                f"{len(conversation.questions)} question(s) asked and "
                f"{budget.requests} model request(s) made so far, "
                f"{budget.unknown_requests} with an unknown outcome."
            )
        commands_line = None if self.one_shot else f"Type a question. Commands: {COMMANDS}."
        if self.styled_info is not None:
            self.styled_info.banner(
                kind=kind,
                location=escape(report.location),
                synthetic=is_synthetic,
                note=report.note,
                version_line=version_line,
                choice=self.choice,
                session_line=session_line,
                stored=self.database is not None,
                thread=self.agent.thread,
                database=None if self.database is None else escape(self.database),
                limits=limits,
                resumed_line=resumed_line,
                commands_line=commands_line,
            )
            return
        lines = [f"Conversation about the {kind} {escape(report.location)}{synthetic}"]
        lines.append(f"  {escape(report.note)}")
        if version_line is not None:
            lines.append(f"  {version_line}")
        lines.append(f"Model: {self.choice.label}")
        lines.append(f"Session: {session_line}")
        lines.append(
            f"Limits: {limits.question_requests} model requests and "
            f"{limits.question_tool_calls} tool calls per question; "
            f"{limits.conversation_requests} requests and {limits.conversation_questions} "
            "questions per conversation."
        )
        if resumed_line is not None:
            lines.append(f"Resumed: {resumed_line}")
        if commands_line is not None:
            lines.append(commands_line)
        self._note("\n".join(lines))

    def show(self, turn: Turn) -> None:
        entries = self._activity()
        if len(entries) > self.shown:
            if self.styled_info is not None:
                self.styled_info.activity(entries[self.shown :])
            else:
                shown = render_activity(self.agent.analyst, entries[self.shown :])
                self._note("Tool activity:\n" + _indent(shown))
            self.shown = len(entries)
        problem = self.choice.take_problem()
        if problem is not None:
            self._note(problem)
        if self.styled_out is not None:
            self.styled_out.turn(turn, _heading(turn))
        else:
            self._say(f"\n{_heading(turn)}\n{turn.text}\n")

    # -- Running --------------------------------------------------------------------------

    def run(self, question: str | None, stdin: TextIO) -> str:
        try:
            self.banner()
            turn = None
            if self.agent.stopped():
                number = self.agent.conversation.question.number
                self._note(
                    f"Question {number} stopped part way in an earlier run, so it continues "
                    "now. A model request that was out when it stopped stays counted, is "
                    f"reported as {REQUEST_OUTCOME_UNKNOWN} and is not sent again."
                )
                turn = self.agent.resume()
                self.show(turn)
            if question is None:
                asked = turn is not None and turn.status == "awaiting_clarification"
                return self._converse(stdin, announced=asked)
            return self._ask_once(question)
        except KeyboardInterrupt:
            self._say("", self.info)
            lines = ["Stopped. Nothing more is asked or sent."]
            if self.database is not None and self.agent.values():
                lines.append(self._stored())
                lines.append(
                    "A model request that was out when you stopped stays counted, is reported "
                    f"as {REQUEST_OUTCOME_UNKNOWN} when the conversation continues, and is "
                    "not sent again."
                )
            else:
                lines.append("Nothing was stored.")
            self._note("\n".join(lines))
            return INTERRUPTED

    def _ask_once(self, question: str) -> str:
        pending = self.agent.conversation.pending
        if pending is not None:
            self._note(
                "The model asked for a clarification, so --question is sent as the reply:\n"
                + _indent(render_clarification(self.agent.analyst, pending))
            )
            turn = self.agent.reply(question)
        else:
            turn = self.agent.ask(question)
        self.show(turn)
        if turn.status == "awaiting_clarification":
            if self.database is None:
                self._note(
                    "The question waits for a clarification, and nothing was stored, so it "
                    "cannot be continued. To reply, ask it in a conversation (without "
                    "--question), or with --session-db PATH so that it can be resumed."
                )
            else:
                agree = " and --yes" if self.choice.hosted else ""
                self._note(
                    f"The question waits for a clarification. {self._stored()}\n"
                    f"Add --question with your reply{agree} to send it, or type it in the "
                    "conversation."
                )
            return CLARIFICATION
        if self.database is not None:
            self._note(self._stored())
        return _ending(turn)

    def _converse(self, stdin: TextIO, *, announced: bool) -> str:
        pending = self.agent.conversation.pending
        if pending is not None and not announced:
            self._say(render_clarification(self.agent.analyst, pending))
        while True:
            waiting = self.agent.conversation.pending is not None
            self.out.write("reply> " if waiting else "> ")
            self.out.flush()
            try:
                line = read_line(stdin)
            except InputNotText as error:
                still = " The clarification still waits for a reply." if waiting else ""
                self._say(
                    f"That line was not used, because {error}. Nothing was sent.{still} "
                    "Type it again."
                )
                continue
            if line == "":
                self._say("")
                if self.agent.conversation.pending is not None:
                    hint = self._stored() if self.database else "Nothing was stored."
                    self._say(f"The clarification still waits for a reply. {hint}")
                return ENDED
            text = line.strip()
            if not text:
                continue
            if text.startswith(":"):
                if self._command(text):
                    return ENDED
                continue
            if waiting:
                turn = self.agent.reply(text)
            else:
                turn = self.agent.ask(text)
            self.show(turn)

    def _command(self, text: str) -> bool:
        """Run one command. True means the conversation ends."""
        name, *arguments = text.split()
        if name == ":quit" and not arguments:
            return True
        if name == ":activity" and not arguments:
            entries = self._activity()
            if entries:
                self._say(render_activity(self.agent.analyst, entries))
            else:
                self._say("No tool has run in this conversation.")
        elif name == ":sent" and not arguments:
            self._say(render_sent(self.agent))
        elif name == ":evidence" and arguments and all(_EVIDENCE.fullmatch(a) for a in arguments):
            self._say(render_evidence(self.agent.analyst, arguments))
        elif name == ":evidence":
            self._say("Usage: :evidence E3 [E4 ...], with evidence ids from an answer.")
        else:
            self._say(f"Unknown command {escape(text)}. Commands: {COMMANDS}. Nothing was sent.")
        return False


def _indent(text: str) -> str:
    return "\n".join(f"  {line}" for line in text.split("\n"))


def _heading(turn: Turn) -> str:
    number = turn.question
    if turn.status == "answered":
        return (
            f"Question {number}: answered. Each statement was checked against the facts the "
            "tools returned, and its figures are written from them."
        )
    if turn.status == "awaiting_clarification":
        return f"Question {number}: the analyst asks for a clarification before answering."
    if turn.status == "refused":
        return f"Question {number}: the model refused to answer, so there is no answer."
    if turn.status == "model_error":
        if turn.reason == REQUEST_OUTCOME_UNKNOWN:
            return (
                f"Question {number}: the outcome of a model request is unknown. It stays "
                "counted and is never sent again, so the question ended."
            )
        if turn.error == RESPONSE_UNUSABLE:
            return (
                f"Question {number}: a model response could not be stored safely, so it was "
                "not kept and the question ended."
            )
        return f"Question {number}: a model request failed, so the question ended."
    if turn.status == "not_started":
        return f"The question was not asked ({escape(turn.reason)})."
    if turn.reason == CONTEXT_WINDOW_EXCEEDED:
        return (
            f"Question {number}: the conversation no longer fits the model's context window, "
            f"so there is no answer ({CONTEXT_WINDOW_EXCEEDED}). Start a new conversation."
        )
    if turn.reason == UNKNOWN_STOP_REASON:
        return (
            f"Question {number}: the model stopped for a reason this program does not know, "
            f"so its response was not used and there is no answer ({UNKNOWN_STOP_REASON})."
        )
    return f"Question {number}: no verified answer ({escape(turn.reason)})."


def _ending(turn: Turn) -> str:
    if turn.status == "answered":
        return ANSWERED
    if turn.status == "model_error":
        return MODEL_ERROR
    return NO_ANSWER


# --- What was sent ---------------------------------------------------------------------------

_OUTCOMES = {
    "response": "a response came back",
    "response_unusable": "a response came back that could not be stored safely, so it was not kept",
    "model_error": "the provider reported an error, so no response came",
    "unknown": (
        "outcome unknown: it failed in a way that does not show whether it reached the "
        "provider. It stays counted and is never sent again"
    ),
    "pending": (
        "outcome unknown: the run stopped while it was out. It stays counted and is never "
        "sent again"
    ),
}


def render_sent(agent: Agent) -> str:
    """The requests this process handed to the model, as recorded at the hand-over.

    Requests a stored conversation made before this process opened it were not recorded,
    so they are counted from the conversation's own counters and not shown, and nothing
    is reconstructed for them.
    """
    budget = agent.conversation.budget
    earlier = budget.requests - len(agent.sent)
    earlier_unknown = budget.unknown_requests - sum(
        record.outcome in ("unknown", "pending") for record in agent.sent
    )
    names = ", ".join(d["function"]["name"] for d in agent.tool_definitions)
    lines = [f"Requests this process handed to the model: {len(agent.sent)}."]
    if earlier:
        lines.append(
            f"Not shown: {earlier} request(s) made before this process opened the "
            f"conversation, {earlier_unknown} of them with an unknown outcome. They were not "
            "recorded. The messages they carried that the conversation kept appear below only "
            "inside the requests that carried them again."
        )
    lines += [
        (
            "Each request is shown as recorded when it was handed to the model client: the "
            "instructions, then the conversation's messages. This is the content the model is "
            "given, not the provider's wire format, which the client builds from it. Each request "
            f"also carried the same {len(agent.tool_definitions)} fixed tool definitions: {names}. "
            "Reasoning blocks are never shown. Text is escaped: a line break shows as \\n, "
            "and in JSON any character beyond printable ASCII shows as a \\u escape."
        ),
    ]
    for index, record in enumerate(agent.sent, start=1):
        lines += ["", _sent_heading(index, record)]
        lines += [f"  {_message(message)}" for message in record.messages]
    return "\n".join(lines)


def _sent_heading(index: int, record: SentRequest) -> str:
    return (
        f"Request {index} (question {record.question}, its request {record.request}): "
        f"{_OUTCOMES.get(record.outcome, escape(record.outcome))}"
    )


def _visible(content: object, calls: frozenset[str] = frozenset()) -> tuple[str, int]:
    """A message's text blocks, and how many other blocks, such as reasoning, it holds.

    Some providers repeat each tool call as a content block. A block for a call in
    `calls`, which are shown on their own, is neither text nor hidden.
    """
    if isinstance(content, str):
        return content, 0
    texts, hidden = [], 0
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            texts.append(str(block.get("text", "")))
        elif (
            isinstance(block, dict)
            and block.get("type") in ("tool_use", "tool_call")
            and block.get("id") in calls
        ):
            continue
        else:
            hidden += 1
    return "".join(texts), hidden


def _arguments(value: object) -> str:
    if isinstance(value, str):
        return f"{escape(value)} (arguments that did not parse)"
    return _json(value)


def _json(value: object) -> str:
    """JSON on one line, every character beyond printable ASCII written as an escape."""
    return json.dumps(value, ensure_ascii=True)


def _content(text: str) -> str:
    """A message's text: JSON shown as JSON, anything else escaped."""
    try:
        return _json(json.loads(text))
    except ValueError:
        return escape(text)


def _message(message: AnyMessage) -> str:
    shown = frozenset(c.id for c in calls_of(message)) if isinstance(message, AIMessage) else None
    text, hidden = _visible(message.content, shown or frozenset())
    if isinstance(message, SystemMessage):
        return f"instructions: {escape(text)}"
    if isinstance(message, HumanMessage):
        identifier = message.id or ""
        if identifier.startswith("question-"):
            number = escape(identifier.removeprefix("question-"))
            return f"question {number}, as typed: {escape(text)}"
        return f"program: {_content(text)}"
    if isinstance(message, AIMessage):
        parts = [f"text: {escape(text)}"] if text else []
        parts += [
            f"call {escape(c.name)} {_arguments(c.arguments)} [{escape(c.id)}]"
            for c in calls_of(message)
        ]
        if hidden:
            parts.append(f"{hidden} reasoning or other non-text block(s), not shown")
        return "model: " + ("; ".join(parts) or "(empty)")
    if isinstance(message, ToolMessage):
        error = " (error)" if message.status == "error" else ""
        return f"result for [{escape(message.tool_call_id)}]{error}: {_content(text)}"
    return f"{escape(type(message).__name__)}: {escape(text)}"
