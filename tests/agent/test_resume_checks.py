"""The checks a resume makes on a checkpoint beyond its call log, run directly on the state
of in-memory conversations: outcomes, the step that runs next, what each needs, which
response each acceptance belongs to, and what each question's counters must show.
"""

import copy
from typing import Any

import pytest
from agent_scripts import find_fact, submit, value
from langchain_core.messages import AIMessage, ToolMessage

from ai_cost_intelligence.analyst.agent.graph import Agent
from ai_cost_intelligence.analyst.agent.resume import ACCEPTED, ResumeRefused, rebuild
from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel, call, respond
from ai_cost_intelligence.analyst.agent.state import calls_of
from ai_cost_intelligence.analyst.limits import LIMITS


def _variance(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount")))


def _wrong(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount"), unit="tokens"))


@pytest.fixture
def ended(inputs) -> tuple[Agent, dict[str, Any]]:
    """One answered question, then one that ended unverified at its repair limit."""
    model = ScriptedChatModel(
        steps=[respond(call("financial_summary")), _variance, _wrong, _wrong, _wrong]
    )
    agent = Agent(inputs.open("demo", "scenario"), model)
    assert agent.ask("What is the variance?").status == "answered"
    assert agent.ask("Is it in tokens?").reason == "repair_limit_reached"
    return agent, agent.values()


def _refused(agent: Agent, values: dict[str, Any], following: tuple[str, ...] = ()) -> str:
    with pytest.raises(ResumeRefused) as refused:
        rebuild(agent.report, LIMITS, values, following)
    return refused.value.code


def test_the_untouched_state_rebuilds(ended) -> None:
    agent, values = ended
    assert rebuild(agent.report, LIMITS, values, ()).state() == values["conversation"]


@pytest.mark.parametrize(
    ("index", "member", "changed"),
    [
        (0, "reason", "refused"),
        (1, "reason", "request_limit_reached"),
        (1, "question", 1),
        (1, "question", 3),
        (0, "status", None),
    ],
)
def test_an_outcome_that_differs_from_its_question_is_refused(
    ended, index: int, member: str, changed: Any
) -> None:
    agent, values = ended
    altered = copy.deepcopy(values)
    if member == "status":
        del altered["outcomes"][index]["status"]
    else:
        altered["outcomes"][index][member] = changed
    assert _refused(agent, altered) == "outcomes"


def test_a_question_that_ended_without_an_outcome_is_refused(ended) -> None:
    agent, values = ended
    altered = copy.deepcopy(values)
    altered["outcomes"].pop()
    assert _refused(agent, altered) == "outcomes"


@pytest.mark.parametrize("following", [("call_model",), ("clarify",), ("finish",)])
def test_the_next_step_must_fit_the_conversation(ended, following: tuple[str, ...]) -> None:
    agent, values = ended
    assert _refused(agent, values, following) in ("state", "answers", "outcomes")


def test_an_idle_graph_with_a_question_still_open_is_refused(inputs) -> None:
    model = ScriptedChatModel(steps=[KeyboardInterrupt()])
    agent = Agent(inputs.open("demo", "scenario"), model)
    with pytest.raises(KeyboardInterrupt):
        agent.ask("What is the variance?")
    values = agent.values()
    assert rebuild(agent.report, LIMITS, values, ("call_model",)).budget.reservation == 1
    assert _refused(agent, values, ()) == "state"


def test_a_checkpoint_holding_live_objects_is_refused(ended) -> None:
    agent, values = ended
    altered = {**values, "turn": {**values["turn"], "usage": [object()]}}
    assert _refused(agent, altered) == "state"


# --- Which response an acceptance belongs to ------------------------------------------------


def _same_id(answer: Any) -> Any:
    """A submission whose call reuses one id, as providers may across responses."""

    def respond_with(messages: list) -> Any:
        response = answer(messages)
        response.tool_calls[0]["id"] = "same"
        return response

    return respond_with


@pytest.fixture
def reused(inputs) -> tuple[Agent, dict[str, Any]]:
    """Every submission shares one call id: question 1 is rejected then accepted, question
    2 accepted at once, and question 3 rejected until its repair limit ends it."""
    wrong, right = _same_id(_wrong), _same_id(_variance)
    model = ScriptedChatModel(
        steps=[respond(call("financial_summary", id="same")), wrong, right, right] + [wrong] * 3
    )
    agent = Agent(inputs.open("demo", "scenario"), model)
    assert agent.ask("What is the variance?").status == "answered"
    assert agent.ask("And again?").status == "answered"
    assert agent.ask("Is it in tokens?").reason == "repair_limit_reached"
    return agent, agent.values()


def _submissions(values: dict[str, Any]) -> list[int]:
    return [
        index
        for index, message in enumerate(values["messages"])
        if isinstance(message, AIMessage)
        and [c.name for c in calls_of(message)] == ["submit_answer"]
    ]


def test_submissions_that_reuse_a_call_id_rebuild_with_their_own_answers(reused) -> None:
    agent, values = reused
    ids = {c.id for i in _submissions(values) for c in calls_of(values["messages"][i])}
    assert ids == {"same"} and len(_submissions(values)) == 6
    rebuilt = rebuild(agent.report, LIMITS, values, ())
    assert rebuilt.state() == values["conversation"]
    pairs = zip(rebuilt.questions, agent.conversation.questions, strict=True)
    assert all(q.answer == o.answer for q, o in pairs)
    assert rebuilt.questions[0].answer is not None and rebuilt.questions[2].answer is None


def test_an_acceptance_vouches_only_for_the_response_it_closes(reused) -> None:
    agent, values = reused
    # Question 1's rejected and accepted submissions share an id. Swapped, the acceptance
    # closes the wrong one, which is checked again and refused.
    altered = copy.deepcopy(values)
    first, second = _submissions(altered)[:2]
    messages = altered["messages"]
    messages[first], messages[second] = messages[second], messages[first]
    assert _refused(agent, altered) == "answers"


def test_an_answer_cannot_borrow_another_questions_acceptance(reused) -> None:
    agent, values = reused
    # Question 3 marked answered: its last submission has the id question 2's acceptance
    # closes, but nothing in question 3 accepts it.
    altered = copy.deepcopy(values)
    third = altered["conversation"]["questions"][2]
    second = altered["conversation"]["questions"][1]
    third.update(status="answered", outcome="answered", statements=second["statements"])
    altered["outcomes"][2].update(status="answered", reason="answered")
    assert _refused(agent, altered) == "answers"


def test_an_acceptance_in_a_question_that_was_not_answered_is_refused(reused) -> None:
    agent, values = reused
    altered = copy.deepcopy(values)
    messages = altered["messages"]
    last = _submissions(altered)[-1]
    assert isinstance(messages[last + 1], ToolMessage)
    messages[last + 1] = ToolMessage(ACCEPTED, tool_call_id="same")
    assert _refused(agent, altered) == "answers"


# --- What each question's counters must show ----------------------------------------------


ASK = respond(call("ask_clarification", {"question": "Which bill?", "options": []}))


def _steps() -> list[Any]:
    """A question that runs a tool, is rejected and repaired, is reminded, pauses for a
    clarification and is then answered: every step the graph has but a failed request."""
    return [respond(call("financial_summary")), _wrong, respond(text="Thinking."), ASK, _variance]


def _run(agent: Agent) -> Any:
    try:
        turn = agent.ask("What is the variance?")
    except KeyboardInterrupt:
        turn = agent.resume()
    if turn.status == "awaiting_clarification":
        try:
            turn = agent.reply("The total bill")
        except KeyboardInterrupt:
            turn = agent.resume()
    return turn


@pytest.mark.parametrize(
    "node",
    [
        "receive_question",
        "reserve_request",
        "run_tools",
        "validate_answer",
        "repair",
        "remind",
        "clarify",
        "finish",
    ],
)
def test_a_run_stopped_before_any_step_resumes_with_every_count_accounted_for(
    inputs, monkeypatch, node: str
) -> None:
    original, stopped = getattr(Agent, node), []

    def once(self: Agent, state: Any) -> Any:
        if not stopped:
            stopped.append(node)
            raise KeyboardInterrupt
        return original(self, state)

    monkeypatch.setattr(Agent, node, once)
    model = ScriptedChatModel(steps=_steps())
    agent = Agent(inputs.open("demo", "scenario"), model)
    turn = _run(agent)
    assert stopped and turn.status == "answered"
    reference = Agent(inputs.open("demo", "scenario"), ScriptedChatModel(steps=_steps()))
    assert _run(reference).status == "answered"
    assert agent.conversation.state() == reference.conversation.state()
    question = agent.conversation.budget.question
    assert question is not None
    assert (question.requests, question.submissions, question.repairs) == (5, 2, 1)
    assert len(model.requests) == 5


def test_counters_that_differ_from_the_messages_are_refused(inputs) -> None:
    model = ScriptedChatModel(steps=_steps()[:4])
    agent = Agent(inputs.open("demo", "scenario"), model)
    assert agent.ask("What is the variance?").status == "awaiting_clarification"
    values = agent.values()
    assert rebuild(agent.report, LIMITS, values, ("clarify",)).state() == values["conversation"]
    changes = [("requests", 0), ("requests", 3), ("submissions", 0), ("repairs", 0), ("repairs", 2)]
    for member, changed in changes:
        altered = copy.deepcopy(values)
        altered["conversation"]["budget"]["question"][member] = changed
        with pytest.raises(ResumeRefused) as refused:
            rebuild(agent.report, LIMITS, altered, ("clarify",))
        assert refused.value.code == "budget", (member, changed)
