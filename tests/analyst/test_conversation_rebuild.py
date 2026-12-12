"""A stored conversation rebuilt on a fresh analyst from its call log, and every record that
does not follow from that log refused.

The conversation built here holds what a resume must reproduce: delivered results,
malformed calls, an unknown tool, a result too large to deliver, a question's exhausted
result budget, calls withheld at the tool limit, an accepted answer, and a clarification
waiting for its reply.
"""

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from ai_cost_intelligence.analyst.conversation import Conversation, RebuildError
from ai_cost_intelligence.analyst.facts import fact_for_model, to_model
from ai_cost_intelligence.analyst.limits import Budget, Limits
from ai_cost_intelligence.analyst.tools import Analyst

LIMITS = Limits(result_bytes=6 * 1024, question_result_bytes=10 * 1024, question_tool_calls=5)


def _fact(payload: dict[str, Any], measure: str) -> dict[str, Any]:
    return next(f for f in payload["facts"] if f["measure"] == measure)


def _answer(fact: dict[str, Any]) -> dict[str, Any]:
    statement = {"type": "value", "fact": fact["id"]}
    for name in ("subject", "measure", "qualifier", "unit", "basis", "amount_basis"):
        statement[name] = fact[name]
    return {"statements": [statement]}


def _conversation(report) -> tuple[Conversation, dict[int, object]]:
    conversation = Conversation(Analyst(report, page_bytes=LIMITS.result_bytes), LIMITS)
    conversation.start_question("What is the variance?")
    summary = conversation.run_tool("financial_summary", {})
    conversation.run_tool("find", {"text": 1.5})
    conversation.run_tool("no_such_tool", [1, {"a": None}])
    conversation.run_tool("overview", "not an object")
    submitted = _answer(_fact(summary, "variance_amount"))
    assert conversation.submit(submitted).__class__.__name__ == "Answer"

    conversation.start_question("And the review?")
    for _ in range(4):
        conversation.run_tool("overview", {})
    assert conversation.run_tool("overview", {})["reason"] == "result_budget_exhausted"
    assert conversation.run_tool("overview", {})["reason"] == "tool_limit_reached"
    asked = conversation.ask_clarification({"question": "Which bill?", "options": []})
    assert asked.__class__.__name__ == "Clarification"
    return conversation, {1: submitted}


def _registries(analyst: Analyst) -> list[Any]:
    return [
        [fact_for_model(fact) for fact in analyst.facts],
        [(str(key), evidence.describe()) for key, evidence in analyst.evidence],
        [(str(handle), kind, repr(value)) for handle, kind, value in analyst.handles.items()],
    ]


@pytest.fixture(params=["scenario", "published"])
def stored(request, inputs) -> tuple[Any, Conversation, dict[str, Any], dict[int, object]]:
    report = inputs.open("demo", request.param)
    conversation, answers = _conversation(report)
    return report, conversation, conversation.state(), answers


def _rebuild(report, state: object, answers: dict[int, object], limits: Limits = LIMITS):
    return Conversation.rebuild(
        Analyst(report, page_bytes=limits.result_bytes), limits, state, answers
    )


def test_the_call_log_rebuilds_the_same_conversation_and_registries(stored) -> None:
    report, original, state, answers = stored
    rebuilt = _rebuild(report, state, answers)
    assert rebuilt.state() == state
    assert _registries(rebuilt.analyst) == _registries(original.analyst)
    assert rebuilt.pending == original.pending and rebuilt.delivered == original.delivered
    assert rebuilt.questions[0].answer == original.questions[0].answer
    statuses = [(e["tool"], e["status"], e["withheld"]) for e in state["ledger"]]
    assert ("find", "invalid_argument", None) in statuses
    assert ("no_such_tool", "invalid_argument", None) in statuses
    assert ("overview", "ok", "result_budget_exhausted") in statuses
    # The call withheld at the tool limit never ran, so the log does not hold it.
    assert len(state["ledger"]) == 4 + 5


def test_a_rebuilt_conversation_carries_on_with_its_counters(stored) -> None:
    report, _, state, answers = stored
    rebuilt = _rebuild(report, state, answers)
    rebuilt.reply("The total")
    assert rebuilt.run_tool("overview", {})["reason"] == "tool_limit_reached"
    assert rebuilt.budget.question is not None and rebuilt.budget.question.tool_calls == 5


def _set(path: tuple[Any, ...], new: Any) -> Callable[[dict], None]:
    def change(state: dict) -> None:
        target = state
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = new

    return change


def _drop_entry(state: dict) -> None:
    # A call of the open question: its counters show the gap. An earlier question's
    # counters are not kept, so there a missing call shows only against the messages.
    del state["ledger"][-1]


def _swap_entries(state: dict) -> None:
    ledger = state["ledger"]
    ledger[4], ledger[5] = ledger[5], ledger[4]


TAMPERING: dict[str, tuple[Callable[[dict], None], str]] = {
    "format": (_set(("ledger_format",), 1), "ledger_format"),
    "arguments": (_set(("ledger", 0, "arguments"), {"page": 2}), "ledger"),
    "malformed_arguments": (_set(("ledger", 1, "arguments"), {"text": "1.5"}), "ledger"),
    "tool": (_set(("ledger", 2, "tool"), "overview"), "ledger"),
    "control_call": (_set(("ledger", 2, "tool"), "submit_answer"), "ledger"),
    "digest": (_set(("ledger", 0, "digest"), "0" * 64), "ledger"),
    "size": (_set(("ledger", 0, "bytes"), 1), "ledger"),
    "facts": (_set(("ledger", 0, "facts"), []), "ledger"),
    "delivery": (_set(("ledger", 8, "withheld"), None), "ledger"),
    "question": (_set(("ledger", 0, "question"), 2), "ledger"),
    "missing_entry": (_drop_entry, "budget"),
    "order": (_swap_entries, "ledger"),
    "delivered_extra": (lambda s: s["delivered"].update(F999=1), "delivered"),
    "delivered_question": (
        lambda s: s["delivered"].update({next(iter(s["delivered"])): 2}),
        "delivered",
    ),
    "delivered_missing": (lambda s: s["delivered"].pop(next(iter(s["delivered"]))), "delivered"),
    "limits": (_set(("budget", "limits", "question_repairs"), 5), "budget"),
    "tool_calls": (_set(("budget", "question", "tool_calls"), 4), "budget"),
    "result_bytes": (_set(("budget", "question", "result_bytes"), 0), "budget"),
    "question_count": (_set(("budget", "questions"), 3), "budget"),
    "reservation": (_set(("budget", "reservation"), 9), "budget"),
    "negative": (_set(("budget", "requests"), -1), "budget"),
    "status": (_set(("questions", 0, "status"), "open"), "questions"),
    "answer_statement": (_set(("questions", 0, "statements", 0, 0), "status"), "conversation"),
    "pending": (_set(("pending",), None), "pending"),
    "pending_option": (_set(("pending", "options"), ["R999"]), "pending"),
    "outcome": (_set(("questions", 0, "outcome"), "refused"), "questions"),
    "open_outcome": (_set(("questions", 1, "outcome"), "answered"), "questions"),
}


@pytest.mark.parametrize("change", TAMPERING)
def test_a_record_that_does_not_follow_from_the_log_is_refused(stored, change: str) -> None:
    report, _, state, answers = stored
    edit, code = TAMPERING[change]
    altered = copy.deepcopy(state)
    edit(altered)
    with pytest.raises(RebuildError) as refused:
        _rebuild(report, altered, answers)
    assert refused.value.code == code, str(refused.value)


def test_an_answer_that_is_missing_or_not_accepted_is_refused(stored) -> None:
    report, _, state, answers = stored
    for given in ({}, {1: {"statements": []}}, {**answers, 2: answers[1]}):
        with pytest.raises(RebuildError) as refused:
            _rebuild(report, state, given)
        assert refused.value.code == "answers"


def test_a_conversation_made_under_other_limits_is_refused(stored) -> None:
    report, _, state, answers = stored
    with pytest.raises(RebuildError, match="other limits"):
        _rebuild(report, state, answers, replace(LIMITS, question_repairs=1))


def test_a_report_with_other_figures_is_refused(stored, inputs) -> None:
    # A report that differs only in text behind handles gives the same results: the
    # input's document digest and the handle registry digest refuse that one.
    _, _, state, answers = stored
    with pytest.raises(RebuildError, match="ledger"):
        _rebuild(inputs.open("missing-price", "scenario"), state, answers)


def test_a_budget_is_restored_only_from_counts_its_limits_allow() -> None:
    budget = Budget(LIMITS)
    budget.start_question()
    budget.reserve_request()
    state = budget.state()
    restored = Budget.restore(LIMITS, copy.deepcopy(state))
    assert restored.state() == state and restored.reservation == 1
    for broken in (
        None,
        {**state, "extra": 1},
        {**state, "requests": True},
        {**state, "requests": LIMITS.conversation_requests + 1},
        {**state, "unknown_requests": 2},
        {**state, "question": None},
        {**state, "question": {**state["question"], "number": 2}},
        {**state, "question": {**state["question"], "repairs": LIMITS.question_repairs + 1}},
        {**state, "reservation": 2},
    ):
        with pytest.raises(ValueError, match="budget"):
            Budget.restore(LIMITS, broken)


def test_results_rebuilt_are_the_results_once_delivered(stored) -> None:
    report, original, state, answers = stored
    rebuilt = _rebuild(report, state, answers)
    analyst = Analyst(report, page_bytes=LIMITS.result_bytes)
    for entry in state["ledger"]:
        payload = to_model(analyst.call(entry["tool"], entry["arguments"]))
        assert entry["status"] == payload["status"]
    assert rebuilt.ledger == original.ledger
