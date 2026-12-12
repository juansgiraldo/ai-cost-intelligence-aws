"""The limits on a conversation and its questions, counted without any model or graph."""

import json

import pytest

from ai_cost_intelligence.analyst.limits import (
    LIMITS,
    REQUEST_OUTCOME_UNKNOWN,
    Budget,
    LimitReached,
    Limits,
)


def _spend(budget: Budget, requests: int) -> None:
    for _ in range(requests):
        number = budget.reserve_request()
        assert isinstance(number, int)
        budget.settle_request(number)


def test_the_agreed_limits() -> None:
    assert (LIMITS.conversation_requests, LIMITS.conversation_questions) == (80, 50)
    assert (LIMITS.question_requests, LIMITS.question_tool_calls, LIMITS.question_repairs) == (
        8,
        16,
        2,
    )
    assert (LIMITS.result_rows, LIMITS.result_bytes, LIMITS.question_result_bytes) == (
        50,
        24 * 1024,
        200 * 1024,
    )
    assert LIMITS.output_tokens == 4096


def test_a_question_makes_eight_requests_and_the_last_one_is_final() -> None:
    budget = Budget()
    assert budget.start_question() is None
    for number in range(1, 9):
        assert budget.final_request == (number == 8)
        assert budget.reserve_request() == number
        budget.settle_request(number)
    assert budget.requests_remaining == 0
    assert budget.reserve_request() == LimitReached.REQUEST_LIMIT
    assert budget.requests == 8


def test_the_conversation_allows_eighty_requests_across_its_questions() -> None:
    budget = Budget()
    for _ in range(10):
        assert budget.start_question() is None
        _spend(budget, 8)
    assert budget.requests == 80
    assert budget.start_question() == LimitReached.CONVERSATION_REQUEST_LIMIT


def test_the_conversation_cap_can_end_a_question_early() -> None:
    budget = Budget(Limits(conversation_requests=10))
    budget.start_question()
    _spend(budget, 8)
    budget.start_question()
    assert budget.requests_remaining == 2
    _spend(budget, 2)
    assert budget.reserve_request() == LimitReached.CONVERSATION_REQUEST_LIMIT


def test_the_conversation_allows_fifty_questions() -> None:
    budget = Budget()
    for _ in range(50):
        assert budget.start_question() is None
    assert budget.start_question() == LimitReached.QUESTION_LIMIT
    assert budget.questions == 50


def test_a_request_without_a_response_stays_counted_and_is_not_resent() -> None:
    budget = Budget()
    budget.start_question()
    number = budget.reserve_request()
    assert number == 1
    with pytest.raises(RuntimeError, match="unresolved"):
        budget.reserve_request()
    with pytest.raises(RuntimeError, match="unresolved"):
        budget.start_question()
    assert budget.request_outcome_unknown() == REQUEST_OUTCOME_UNKNOWN
    assert (budget.requests, budget.unknown_requests, budget.reservation) == (1, 1, None)
    assert budget.reserve_request() == 2
    with pytest.raises(RuntimeError):
        budget.settle_request(1)


def test_sixteen_tool_calls() -> None:
    budget = Budget()
    budget.start_question()
    assert all(budget.take_tool_call() is None for _ in range(16))
    assert budget.take_tool_call() == LimitReached.TOOL_LIMIT


def test_result_sizes_are_limited_per_result_and_per_question() -> None:
    budget = Budget()
    budget.start_question()
    assert budget.charge_result(24 * 1024) is None
    assert budget.charge_result(24 * 1024 + 1) == LimitReached.RESULT_TOO_LARGE
    for _ in range(7):
        assert budget.charge_result(24 * 1024) is None
    # 8 x 24 KiB = 192 KiB is charged; a refused result charged nothing.
    assert budget.question.result_bytes == 192 * 1024
    assert budget.charge_result(8 * 1024 + 1) == LimitReached.RESULT_BUDGET_EXHAUSTED
    assert budget.charge_result(8 * 1024) is None


def test_two_repairs_while_a_request_remains() -> None:
    budget = Budget()
    budget.start_question()
    assert budget.take_repair() is None
    assert budget.take_repair() is None
    assert budget.take_repair() == LimitReached.REPAIR_LIMIT

    budget = Budget()
    budget.start_question()
    _spend(budget, 8)
    assert budget.take_repair() == LimitReached.REQUEST_LIMIT


def test_a_new_question_resets_only_its_own_counters() -> None:
    budget = Budget()
    budget.start_question()
    _spend(budget, 3)
    budget.take_tool_call()
    budget.take_repair()
    budget.start_question()
    assert budget.question.requests == budget.question.tool_calls == 0
    assert budget.question.repairs == 0 and budget.requests == 3


@pytest.mark.parametrize(
    "values",
    [
        {"question_requests": 0},
        {"conversation_requests": 5},
        {"result_bytes": -1},
        {"result_bytes": 300 * 1024},
        {"question_repairs": 1.5},
    ],
)
def test_inconsistent_limits_are_refused(values: dict) -> None:
    with pytest.raises(ValueError):
        Limits(**values)


def test_the_counters_are_plain_data() -> None:
    budget = Budget()
    budget.start_question()
    budget.reserve_request()
    state = json.loads(json.dumps(budget.state()))
    assert state["reservation"] == 1 and state["question"]["requests"] == 1
    assert state["limits"]["conversation_requests"] == 80
