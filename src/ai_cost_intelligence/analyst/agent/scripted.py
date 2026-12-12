"""A LangChain chat model that answers from a script, for running the real graph offline.

Each step of the script is a response, an exception to raise, or a function of the
messages the model was sent that returns a response. A function lets a script read the
tool results it received, as a model would, before choosing its next call. Every request
is recorded with the messages and tools it carried, so a test can check exactly what a
model would have seen and how many requests were made.

`load_script` reads a script from a JSON file, for the command line's `scripted:FILE`
model. Such a model contacts no service and decides nothing: it plays its steps in order,
whatever it is asked. A step it cannot play, because the script has run out or the request
lacks what the step expects, fails the request as a model error, and the reason is kept in
`problem`.
"""

import os
from collections.abc import Callable, Sequence
from itertools import count
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ConfigDict, Field

from ai_cost_intelligence.analyst import bounded_json

from .graph import ModelError

__all__ = [
    "SCRIPT_FORMAT",
    "ScriptError",
    "ScriptExhausted",
    "ScriptFileModel",
    "ScriptedChatModel",
    "call",
    "load_script",
    "respond",
]

Step = AIMessage | BaseException | Callable[[list[BaseMessage]], AIMessage]
_IDS = count(1)


class ScriptExhausted(Exception):
    """The graph made a request the script has no response for."""


def call(name: str, arguments: Any = None, *, id: str | None = None) -> dict[str, Any]:
    """A tool call, with a fresh id unless one is given."""
    return {
        "name": name,
        "args": {} if arguments is None else arguments,
        "id": id or f"call_{next(_IDS)}",
        "type": "tool_call",
    }


def respond(
    *calls: dict[str, Any],
    text: str = "",
    stop: str | None = None,
    invalid: Sequence[dict[str, Any]] = (),
    usage: tuple[int, int] = (100, 20),
) -> AIMessage:
    """A response as a provider would return it: text, tool calls and a stop reason.

    `invalid` holds calls whose arguments did not parse, as LangChain reports them.
    """
    if stop is None:
        stop = "tool_use" if calls or invalid else "end_turn"
    tokens_in, tokens_out = usage
    return AIMessage(
        content=text,
        tool_calls=list(calls),
        invalid_tool_calls=[{**c, "type": "invalid_tool_call"} for c in invalid],
        response_metadata={"stopReason": stop},
        usage_metadata={
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
        },
    )


class ScriptedChatModel(BaseChatModel):
    """Answers each request with the next step of its script, and records the request."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    steps: list[Any] = Field(default_factory=list)
    max_tokens: int = 4096
    requests: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    @property
    def remaining(self) -> int:
        return len(self.steps) - len(self.requests)

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: str | None = None, **kwargs: Any):
        formatted = [convert_to_openai_tool(tool) for tool in tools]
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        return self.bind(tools=formatted, **kwargs)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        number = len(self.requests)
        self.requests.append({"messages": list(messages), **kwargs})
        if number >= len(self.steps):
            raise ScriptExhausted(f"no scripted response for request {number + 1}")
        step = self.steps[number]
        if isinstance(step, BaseException):
            raise step
        message = step(list(messages)) if callable(step) else step
        if not isinstance(message, AIMessage):
            raise TypeError("a scripted step must give an AIMessage")
        # Each response is a message of its own, as a provider's is, even when a script
        # repeats a step; a shared message would be merged with itself by its id.
        fresh = message.model_copy(deep=True, update={"id": None})
        return ChatResult(generations=[ChatGeneration(message=fresh)])


# --- Scripts read from a file --------------------------------------------------------------

SCRIPT_FORMAT = "ai-cost-intelligence-scripted-model/v1"
"""The `format` a script file must declare."""

MAX_SCRIPT_BYTES = 1024 * 1024
MAX_STEPS = 1000
_STEP_MEMBERS = frozenset({"expect", "text", "reasoning", "calls", "stop", "usage"})
_FAILURES = frozenset({"error", "interrupt"})
_ERRORS = ("model_error", "unknown")


class ScriptError(ValueError):
    """A script file that cannot be read or played."""


class UnknownOutcome(Exception):
    """A scripted failure that leaves the request's outcome unknown, as a lost connection
    would."""


class ScriptFileModel(ScriptedChatModel):
    """A scripted model read from a file. A request it cannot answer is a model error.

    Step n answers the conversation's n-th model request. `offset` holds the requests a
    stored conversation made before this process, so a script describes the whole
    conversation however many runs continue it.
    """

    source: str = ""
    offset: int = 0
    problem: str | None = None

    @property
    def _llm_type(self) -> str:
        return "scripted-file"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        number = self.offset + len(self.requests)
        self.requests.append({"messages": list(messages), **kwargs})
        if number >= len(self.steps):
            self.problem = (
                f"the script has {len(self.steps)} step(s) and no response for the "
                f"conversation's request {number + 1}"
            )
            raise ModelError(self.problem)
        message = self.steps[number](list(messages))
        fresh = message.model_copy(deep=True, update={"id": None})
        return ChatResult(generations=[ChatGeneration(message=fresh)])


def load_script(path: str | os.PathLike[str]) -> ScriptFileModel:
    """A scripted model playing the script in the JSON file at `path`. Raises ScriptError.

    The file is an object: `format` is `SCRIPT_FORMAT` and `steps` is a list of steps. A
    step is an object that either fails the request, with `error` (`model_error`: the
    provider reports a failure; `unknown`: the outcome cannot be known) or with `interrupt`
    true (the user stops the run while the request is out), or responds with any of:

    - `text`: the model's visible text;
    - `reasoning`: a reasoning block, which a provider may return and which is never shown;
    - `calls`: a list of `{"name", "arguments", "id"}`, where arguments given as a string
      are a call whose arguments did not parse, and `id` is optional;
    - `stop`: the provider's stop reason, by default `tool_use` with calls and `end_turn`
      without;
    - `usage`: input and output token counts.

    Any step may hold `expect`, a list of texts that must each appear in the messages
    added since the model's previous response; when one does not, the request fails as a
    model error.

    Numbers must be finite, integers must fit in 64 signed bits, objects and lists nest at
    most 32 deep, and strings and member names hold no lone surrogate (see `bounded_json`).
    All are checked while the file is read, before anything else is done with it.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_SCRIPT_BYTES + 1)
    except OSError as error:
        raise ScriptError(f"cannot read the script: {error.strerror or error}") from None
    if len(data) > MAX_SCRIPT_BYTES:
        raise ScriptError(f"the script is larger than {MAX_SCRIPT_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ScriptError("the script is not UTF-8 text") from None
    try:
        document = bounded_json.loads(text, subject="the script", holder="a script")
    except bounded_json.BoundsError as error:
        raise ScriptError(str(error)) from None
    if not isinstance(document, dict) or set(document) != {"format", "steps"}:
        raise ScriptError('the script must be an object with exactly "format" and "steps"')
    if document["format"] != SCRIPT_FORMAT:
        raise ScriptError(f'the script\'s "format" must be "{SCRIPT_FORMAT}"')
    raw = document["steps"]
    if not isinstance(raw, list) or not raw or len(raw) > MAX_STEPS:
        raise ScriptError(f'"steps" must be a list of 1 to {MAX_STEPS} steps')
    model = ScriptFileModel(source=str(path))
    model.steps = [_step(model, number, step) for number, step in enumerate(raw, start=1)]
    return model


def _text(value: object, at: str) -> str:
    if not isinstance(value, str):
        raise ScriptError(f"{at} must be a string")
    return value


def _step(model: ScriptFileModel, number: int, step: object) -> Step:
    at = f"step {number}"
    if not isinstance(step, dict):
        raise ScriptError(f"{at} must be an object")
    unknown = set(step) - _STEP_MEMBERS - _FAILURES
    if unknown:
        raise ScriptError(f"{at} has unknown member(s): {', '.join(sorted(unknown))}")
    expect = step.get("expect", [])
    if not isinstance(expect, list) or not all(isinstance(e, str) and e for e in expect):
        raise ScriptError(f'{at}: "expect" must be a list of non-empty strings')

    failure = _FAILURES & set(step)
    if failure:
        if set(step) - failure - {"expect"} or len(failure) > 1:
            raise ScriptError(f'{at}: "error" or "interrupt" stands alone, with "expect" only')
        if "error" in step and step["error"] not in _ERRORS:
            raise ScriptError(f'{at}: "error" must be "model_error" or "unknown"')
        if "interrupt" in step and step["interrupt"] is not True:
            raise ScriptError(f'{at}: "interrupt" must be true')
        response = None
    else:
        response = _response(at, step)

    def play(messages: list[BaseMessage]) -> AIMessage:
        missing = [e for e in expect if e not in _since_last_response(messages)]
        if missing:
            model.problem = f"{at} expected {missing[0]!r}, which the request did not hold"
            raise ModelError(model.problem)
        if response is not None:
            return response
        if step.get("interrupt"):
            raise KeyboardInterrupt
        if step["error"] == "model_error":
            model.problem = f"{at} is a scripted model error"
            raise ModelError(model.problem)
        model.problem = f"{at} is a scripted failure whose outcome is unknown"
        raise UnknownOutcome(model.problem)

    return play


def _response(at: str, step: dict[str, Any]) -> AIMessage:
    text = _text(step.get("text", ""), f'{at}: "text"')
    calls, invalid = [], []
    raw_calls = step.get("calls", [])
    if not isinstance(raw_calls, list):
        raise ScriptError(f'{at}: "calls" must be a list')
    for index, raw in enumerate(raw_calls, start=1):
        where = f"{at}, call {index}"
        if not isinstance(raw, dict) or not {"name"} <= set(raw) <= {"name", "arguments", "id"}:
            raise ScriptError(f'{where} must be an object with "name", "arguments" and "id"')
        name = _text(raw["name"], f'{where}: "name"')
        arguments = raw.get("arguments", {})
        identifier = raw.get("id")
        if identifier is not None and (not isinstance(identifier, str) or not identifier):
            raise ScriptError(f'{where}: "id" must be a non-empty string')
        made = call(name, None, id=identifier)
        if isinstance(arguments, str):
            invalid.append({**made, "args": arguments, "error": "arguments did not parse"})
        elif isinstance(arguments, dict):
            calls.append({**made, "args": arguments})
        else:
            raise ScriptError(f'{where}: "arguments" must be an object or a string')
    stop = step.get("stop")
    if stop is not None:
        _text(stop, f'{at}: "stop"')
    usage = step.get("usage", [100, 20])
    if (
        not isinstance(usage, list)
        or len(usage) != 2
        or not all(type(n) is int and n >= 0 for n in usage)
    ):
        raise ScriptError(f'{at}: "usage" must be two non-negative integers')
    message = respond(*calls, text=text, stop=stop, invalid=invalid, usage=(usage[0], usage[1]))
    if "reasoning" in step:
        reasoning = _text(step["reasoning"], f'{at}: "reasoning"')
        blocks: list[Any] = [{"type": "reasoning", "reasoning": reasoning}]
        if text:
            blocks.append({"type": "text", "text": text})
        message = message.model_copy(update={"content": blocks})
    return message


def _since_last_response(messages: list[BaseMessage]) -> str:
    """The text of the messages added since the model's last response, instructions aside."""
    start = 0
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage):
            start = index + 1
    return "\n".join(str(m.content) for m in messages[start:] if not isinstance(m, SystemMessage))
