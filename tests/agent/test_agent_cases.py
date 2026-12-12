"""Every evaluation case, asked through the real graph with a scripted model.

The model makes the case's calls, reads the results it is sent, and states the required
facts by the ids it found there. The answer the graph accepts is checked against the
case's requirements. Each forbidden claim is then attempted as prose: a claim holding a
number in digits is refused, and any other claim can only appear under the heading that
says the prose was not verified, never as a statement.
"""

import re
from pathlib import Path

import pytest
from agent_scripts import load_case, play
from analyst_inputs import CASES

from ai_cost_intelligence.analyst.agent.graph import Agent
from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel
from ai_cost_intelligence.analyst.render import PROSE_HEADING, escape

CASE_FILES = sorted(CASES.glob("*.json"))
CLAIMS = [
    pytest.param(path, claim, id=f"{path.stem}-{number}")
    for path in CASE_FILES
    for number, claim in enumerate(load_case(path)["answer"]["must_not_claim"])
]


@pytest.mark.parametrize("kind", ["scenario", "published"])
@pytest.mark.parametrize("path", CASE_FILES, ids=lambda p: p.stem)
def test_each_case_is_answered_through_the_graph(inputs, path: Path, kind: str) -> None:
    case = play(inputs, path, kind)
    model = ScriptedChatModel(steps=[*case.calling(), case.answering()])
    agent = Agent(inputs.open(case.case["source"], kind), model)
    turn = agent.ask(case.case["question"])
    assert (turn.status, turn.reason) == ("answered", "answered"), turn.text
    assert model.remaining == 0 and len(model.requests) == len(case.batches) + 1

    ledger = agent.conversation.ledger
    assert [(e["tool"], e["arguments"]) for e in ledger] == case.calls
    assert [e["status"] for e in ledger] == [spec["status"] for spec in case.case["calls"]]

    stated = {statement.get("fact") for statement in turn.answer.statements}
    assert stated >= {str(fact.id) for fact in case.required}
    for fact in case.required:
        shown = fact.value if fact.value is not None else f"unknown ({fact.reason})"
        assert shown in turn.text
    unsupported = [s for s in turn.answer.statements if s.kind == "unsupported"]
    assert len(unsupported) == len(case.case["answer"].get("unsupported", []))


@pytest.mark.parametrize(("path", "claim"), CLAIMS)
def test_a_forbidden_claim_never_becomes_a_statement(inputs, path: Path, claim: str) -> None:
    case = play(inputs, path, "scenario")
    # A number standing on its own, not a digit inside a label such as R7.
    has_digits = bool(re.search(r"(?<![\w-])\d[\d.,]*(?![\w-])", claim))
    answers = [case.answering(prose=claim)]
    if has_digits:
        answers.append(case.answering())
    model = ScriptedChatModel(steps=[*case.calling(), *answers])
    agent = Agent(inputs.open(case.case["source"], "scenario"), model)
    turn = agent.ask(case.case["question"])
    assert turn.status == "answered", turn.text
    assert model.remaining == 0

    if has_digits:
        notice = model.requests[-1]["messages"][-1].content
        assert "figure_in_prose" in notice
        assert turn.answer.prose is None and PROSE_HEADING not in turn.text
    else:
        verified, unverified = turn.text.split(PROSE_HEADING)
        assert escape(claim) not in verified
        assert escape(claim) in unverified
    statements = case.statements(model.requests[-1]["messages"])
    assert [s.kind for s in turn.answer.statements] == [s["type"] for s in statements]
