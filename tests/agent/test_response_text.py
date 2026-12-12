"""Response text that is not Unicode, from any model, is refused before anything keeps it.

A Python string can hold a lone UTF-16 surrogate, which a provider's JSON can spell as an
escape such as \\ud800. No UTF-8 encoder accepts one, so a session store would have to drop
or replace it, and the tool call it stored would no longer be the one that ran. The graph
checks every response, whatever model sent it, before running a tool or storing anything:
such a response ends the question as a failed request, stays counted and is not kept. Valid
text outside ASCII, emoji included, is used and stored exactly.
"""

from typing import Any

import pytest
from agent_scripts import find_fact, submit, value
from langchain_core.messages import AIMessage, BaseMessage

from ai_cost_intelligence.analyst.agent.graph import RESPONSE_UNUSABLE, Agent
from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel, call, respond
from ai_cost_intelligence.analyst.agent.session import resume_session, start_session

QUESTION = "What is the variance?"


def _answer(messages: list[BaseMessage]) -> AIMessage:
    return submit(value(find_fact(messages, "variance_amount")))


_RESPONSES = {
    "argument-value": respond(call("find", {"text": "a\ud800b"})),
    "argument-name": respond(call("find", {"te\udc00xt": "a"})),
    "argument-in-a-list": respond(call("compare_facts", {"facts": ["F1", "\udfff"]})),
    "text": respond(text="before \udc00 after"),
    "pair-in-the-wrong-order": respond(text="\ude00\ud83d"),
    "tool-name": respond(call("fi\ud800nd", {})),
    "tool-id": respond(call("find", {"text": "a"}, id="call_\ud800")),
    "unparsed-arguments": respond(
        invalid=[{"name": "find", "args": '{"text": "\ud800"}', "id": "c1", "error": None}]
    ),
    "metadata": AIMessage(
        content="x", response_metadata={"stopReason": "end_turn", "note": "\ud800"}
    ),
    "content-block": AIMessage(
        content=[{"type": "text", "text": "\udbff"}], response_metadata={"stopReason": "end_turn"}
    ),
}


@pytest.mark.parametrize("response", _RESPONSES.values(), ids=_RESPONSES)
def test_a_lone_surrogate_ends_the_question_and_the_session_resumes(
    inputs, tmp_path, response: AIMessage
) -> None:
    report = inputs.open("demo", "scenario")
    database = str(tmp_path / "analyst.db")
    model = ScriptedChatModel(steps=[response])
    with start_session(database, report, model) as agent:
        turn = agent.ask(QUESTION)
        thread = agent.thread
        assert (turn.status, turn.reason, turn.error) == (
            "model_error",
            "model_error",
            RESPONSE_UNUSABLE,
        )
        assert [request.outcome for request in agent.sent] == [RESPONSE_UNUSABLE]
        assert agent.values()["activity"] == []
        assert [m.type for m in agent.values()["messages"]] == ["human"]
        assert agent.conversation.budget.requests == 1
        assert agent.conversation.budget.unknown_requests == 0
    assert len(model.requests) == 1

    later = ScriptedChatModel(steps=[respond(call("financial_summary")), _answer])
    with resume_session(database, thread, later) as agent:
        assert not agent.stopped()
        assert agent.conversation.budget.requests == 1
        assert agent.ask("Next?").status == "answered"
    # The refused response was never kept, so it is in no later request.
    assert all(
        not any(isinstance(m, AIMessage) for m in request["messages"][:2])
        for request in later.requests
    )


def test_valid_unicode_in_a_response_is_used_and_stored_exactly(inputs, tmp_path) -> None:
    words = "📈 café 日本 \U0001f600"
    report = inputs.open("demo", "scenario")
    database = str(tmp_path / "analyst.db")
    steps: list[Any] = [
        respond(call("find", {"text": words}), text=f"Looking for {words}."),
        respond(call("financial_summary")),
        _answer,
    ]
    with start_session(database, report, ScriptedChatModel(steps=steps)) as agent:
        assert agent.ask(QUESTION).status == "answered"
        thread = agent.thread
        assert agent.values()["activity"][0]["status"] == "ok"
    with resume_session(database, thread, ScriptedChatModel(steps=[_answer])) as agent:
        (searched, *_) = [m for m in agent.values()["messages"] if isinstance(m, AIMessage)]
        assert searched.tool_calls[0]["args"] == {"text": words}
        assert searched.content == f"Looking for {words}."
        assert agent.ask("And again?").status == "answered"


def test_an_agent_without_a_session_refuses_the_same_way(inputs) -> None:
    model = ScriptedChatModel(
        steps=[
            respond(call("find", {"text": "\ud800"})),
            respond(call("financial_summary")),
            _answer,
        ]
    )
    agent = Agent(inputs.open("demo", "scenario"), model)
    turn = agent.ask(QUESTION)
    assert (turn.reason, turn.error) == ("model_error", RESPONSE_UNUSABLE)
    assert agent.values()["activity"] == []
    assert agent.ask("Next?").status == "answered"
