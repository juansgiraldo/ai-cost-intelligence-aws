"""The call log keeps each call exactly as it was made, so replaying it gives the same results.

A model's call arrives as parsed JSON, and a malformed one is still a call: it is counted,
refused by the analyst, and logged. These tests log malformed calls, send the conversation's
state through JSON, replay the log against a fresh analyst, and compare everything a resume
would check: digests, statuses, reasons, delivered facts and the registries.
"""

import json
from typing import Any

import pytest

from ai_cost_intelligence.analyst.conversation import Conversation, json_copy
from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.tools import TOOLS, Analyst

KINDS = ("scenario", "published")

MALFORMED: list[tuple[str, Any]] = [
    ("find", {"text": 1.5}),
    ("find", {"text": ["support"]}),
    ("financial_summary", ["bad"]),
    ("find", {"text": 1}),
    ("find", {"text": 1.0}),
    ("find", {"text": True}),
    ("find", {"text": 10**30}),
    ("find", {"text": -0.0}),
    ("find", {"text": {"nested": [1, 2.0, None, False, {"deep": ["x", [[]]]}]}}),
    ("financial_summary", {"after": ["rows:1", {"page": 2}]}),
    ("request_detail", {"request": {"id": "R1"}}),
    ("overview", {"extra": [1, {"a": None}]}),
    ("overview", {"b": 1, "a": 2}),
    ("financial_summary", []),
    ("financial_summary", ""),
    ("financial_summary", 0),
    ("financial_summary", False),
    ("financial_summary", None),
    ("financial_summary", [[None, {"x": [0.5]}]]),
    ("no_such_tool", {"x": [1.0, -0.0]}),
    ("no_such_tool", "text"),
]

VALID: list[tuple[str, Any]] = [
    ("overview", {}),
    ("financial_summary", {}),
    ("allocation", {}),
]


def _typed(value: Any) -> Any:
    """A value with its JSON types spelled out, since 1 == 1.0 == True in Python."""
    if isinstance(value, dict):
        return ("object", [(key, _typed(item)) for key, item in value.items()])
    if isinstance(value, list):
        return ("array", [_typed(item) for item in value])
    return (type(value).__name__, repr(value))


def _conversation(inputs, kind: str) -> Conversation:
    conversation = Conversation(Analyst(inputs.open("demo", kind), page_bytes=LIMITS.result_bytes))
    assert conversation.start_question("Question") is None
    return conversation


def _registries(analyst: Analyst) -> tuple[list, list, list]:
    return (list(analyst.facts), list(analyst.handles.items()), list(analyst.evidence))


def _run(conversation: Conversation, question: int, tool: str, arguments: Any) -> dict:
    """Run a call in the given question, starting the next question when it changes."""
    if question != conversation.question.number:
        conversation.end_unverified("request_limit_reached")
        assert conversation.start_question(f"Question {question}") is None
    return conversation.run_tool(tool, arguments)


@pytest.mark.parametrize("kind", KINDS)
def test_a_replayed_log_of_malformed_calls_gives_the_same_results(inputs, kind: str) -> None:
    # Sixteen calls fit in a question, so the calls span two questions.
    calls = [
        (1 + index // LIMITS.question_tool_calls, tool, arguments)
        for index, (tool, arguments) in enumerate(MALFORMED + VALID)
    ]
    original = _conversation(inputs, kind)
    payloads = [_run(original, *call) for call in calls]
    statuses = [payload["status"] for payload in payloads]
    assert statuses == ["invalid_argument"] * len(MALFORMED) + ["ok"] * len(VALID)

    state = json.loads(json.dumps(original.state(), allow_nan=False))
    for entry, (question, tool, arguments) in zip(state["ledger"], calls, strict=True):
        assert (entry["question"], entry["tool"]) == (question, tool)
        assert _typed(entry["arguments"]) == _typed(arguments)

    replay = _conversation(inputs, kind)
    replayed = [_run(replay, e["question"], e["tool"], e["arguments"]) for e in state["ledger"]]
    assert replayed == payloads
    assert [(p["status"], p.get("reason")) for p in replayed] == [
        (p["status"], p.get("reason")) for p in payloads
    ]
    assert [e["digest"] for e in replay.ledger] == [e["digest"] for e in state["ledger"]]
    assert replay.state()["ledger"] == state["ledger"]
    assert replay.state()["delivered"] == state["delivered"] != {}
    assert _registries(replay.analyst) == _registries(original.analyst)


def test_the_log_is_a_copy_of_the_call(inputs) -> None:
    conversation = _conversation(inputs, "scenario")
    arguments = {"text": ["support", {"deep": [1]}]}
    conversation.run_tool("find", arguments)
    arguments["text"][1]["deep"].append(2)
    assert conversation.ledger[-1]["arguments"] == {"text": ["support", {"deep": [1]}]}
    state = conversation.state()
    state["ledger"][-1]["arguments"]["text"].clear()
    assert conversation.ledger[-1]["arguments"]["text"] == ["support", {"deep": [1]}]


@pytest.mark.parametrize("arguments", [[], "", 0, False, None, [[]]])
def test_an_empty_or_false_value_is_not_read_as_no_arguments(inputs, arguments: Any) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    refused = analyst.call("financial_summary", arguments)
    assert (refused.status, refused.reason) == ("invalid_argument", "invalid_value")
    assert analyst.call("financial_summary").status == "ok"
    assert analyst.call("financial_summary", {}).status == "ok"


class _Text(str):
    pass


@pytest.mark.parametrize(
    "arguments",
    [
        ("support",),
        {"text": ("support",)},
        {"text": {"support"}},
        {1: "support"},
        {"text": float("nan")},
        {"text": [float("inf")]},
        {"text": _Text("support")},
        {"text": b"support"},
    ],
)
def test_a_value_json_cannot_hold_is_refused_before_it_is_counted(inputs, arguments) -> None:
    with pytest.raises(TypeError):
        json_copy(arguments)
    conversation = _conversation(inputs, "scenario")
    with pytest.raises(TypeError):
        conversation.run_tool("find", arguments)
    assert conversation.budget.question.tool_calls == 0
    assert conversation.ledger == []


def test_a_tool_name_must_be_text(inputs) -> None:
    conversation = _conversation(inputs, "scenario")
    with pytest.raises(TypeError):
        conversation.run_tool(None, {})  # type: ignore[arg-type]
    assert conversation.budget.question.tool_calls == 0


def test_an_unknown_tool_name_is_logged_as_given(inputs) -> None:
    conversation = _conversation(inputs, "scenario")
    payload = conversation.run_tool("forecast_next_month", {})
    assert "forecast_next_month" not in TOOLS
    assert (payload["tool"], payload["reason"]) == (None, "unknown_tool")
    assert conversation.ledger[-1]["tool"] == "forecast_next_month"
