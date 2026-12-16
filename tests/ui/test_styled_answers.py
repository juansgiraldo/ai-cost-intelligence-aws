"""The styled answer: each kind of statement, at narrow and normal widths.

Answers are accepted by a real conversation on example inputs, then laid out as the ask
command lays them out on a terminal. Every exact value, basis label, citation, reading
condition, status and evidence reference the plain answer gives must be shown whole, each
figure under a readable label, and the structured view must say exactly what the plain
renderer says.
"""

import io
import re
from types import SimpleNamespace
from typing import Any

import pytest
from test_answers import (
    _comparison,
    _difference,
    _fact,
    _open,
    _status,
    _submit,
    _unknown,
    _value,
)
from ui_support import dimmed, flat, plain

from ai_cost_intelligence.analyst.answer import Answer
from ai_cost_intelligence.analyst.conversation import Conversation
from ai_cost_intelligence.analyst.render import (
    StatementView,
    answer_view,
    escape,
    render_answer,
    render_clarification,
    render_unverified,
    unverified_view,
)
from ai_cost_intelligence.ui import make_console
from ai_cost_intelligence.ui.conversation import StyledConversation
from ai_cost_intelligence.ui.labels import condition_text, measure_label, reason_text

WIDTHS = [40, 60, 100]
HEADING = (
    "Question 1: answered. Each statement was checked against the facts the tools returned, "
    "and its figures are written from them."
)


def _answered(conversation: Conversation, *statements: dict, prose: str | None = None) -> Answer:
    result = _submit(conversation, *statements, prose=prose)
    assert isinstance(result, Answer), getattr(result, "failures", result)
    return result


def _variance(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo")
    summary = conversation.run_tool("financial_summary", {})
    statements = [
        _value(_fact(summary, "variance_amount")),
        _value(_fact(summary, "variance_label")),
    ]
    return conversation, _answered(
        conversation, *statements, prose="The estimate and the bill differ by [S1]."
    )


def _tiny(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "delivered-cur-export")
    variance = _fact(conversation.run_tool("financial_summary", {}), "variance_amount")
    assert variance["value"] == "0.0000000003"
    return conversation, _answered(conversation, _value(variance))


def _negative(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo")
    allocation = conversation.run_tool("allocation", {})
    statements = [
        _value(_fact(allocation, "unallocated_total")),
        _value(_fact(allocation, "unallocated_negative_total")),
    ]
    return conversation, _answered(conversation, *statements)


def _unknown_bill(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo:no-bill")
    actual = _fact(conversation.run_tool("financial_summary", {}), "actual_usage_cost")
    assert actual["value"] is None
    return conversation, _answered(conversation, _unknown(actual))


def _bill_difference(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "delivered-cur-export")
    difference = _fact(conversation.run_tool("revision_difference", {}), "bill_difference")
    later, earlier = difference["operands"]
    return conversation, _answered(conversation, _difference(difference, later, earlier))


def _owner_comparison(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo")
    totals = [
        f for f in conversation.run_tool("allocation", {})["facts"] if f["measure"] == "owner_total"
    ]
    big, small = sorted(totals, key=lambda f: float(f["value"]), reverse=True)
    compared = conversation.run_tool("compare_facts", {"left": big["id"], "right": small["id"]})
    relation = _fact(compared, "relation")
    return conversation, _answered(
        conversation, _comparison(relation, big["id"], "greater", small["id"])
    )


def _statuses(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo")
    overview = conversation.run_tool("overview", {})
    return conversation, _answered(
        conversation,
        _status(_fact(overview, "financial_review"), "financial_review"),
        _status(_fact(overview, "every_request_attributed"), "ownership"),
        _status(_fact(overview, "allocation_available"), "allocation"),
    )


def _unsupported(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo")
    summary = conversation.run_tool("financial_summary", {})
    closest = _fact(summary, "actual_total_cost")
    return conversation, _answered(
        conversation, {"type": "unsupported", "request": "forecast", "closest": [closest["id"]]}
    )


def _bill_total(source: str):
    def make(inputs) -> tuple[Conversation, Answer]:
        conversation = _open(inputs, source)
        total = _fact(conversation.run_tool("financial_summary", {}), "actual_total_cost")
        return conversation, _answered(conversation, _value(total))

    return make


def _injected(inputs) -> tuple[Conversation, Answer]:
    conversation = _open(inputs, "demo:injected")
    totals = [
        f for f in conversation.run_tool("allocation", {})["facts"] if f["measure"] == "owner_total"
    ]
    return conversation, _answered(conversation, *(_value(total) for total in totals))


CASES = {
    "variance": _variance,
    "tiny": _tiny,
    "negative": _negative,
    "unknown": _unknown_bill,
    "difference": _bill_difference,
    "comparison": _owner_comparison,
    "statuses": _statuses,
    "unsupported": _unsupported,
    "provisional": _bill_total("provisional-only"),
    "adjusted": _bill_total("correction-after-final"),
    "stale": _bill_total("demo:stale"),
    "unblended": _bill_total("delivered-cur-export:mixed-basis"),
    "injected": _injected,
}


def _render(conversation: Conversation, turn: Any, width: int) -> str:
    stream = io.StringIO()
    console = make_console(stream, width=width, force_terminal=True, color_system="truecolor")
    StyledConversation(console, conversation.analyst).turn(turn, HEADING)
    return stream.getvalue()


def _turn(conversation: Conversation, answer: Answer) -> SimpleNamespace:
    """An answered turn as the agent builds it: its text is the plain rendering."""
    text = render_answer(conversation.analyst, answer)
    return SimpleNamespace(
        status="answered", reason="answered", question=1, answer=answer, text=text
    )


def _named_facts(statement: StatementView) -> list:
    """The facts a statement names by label: a comparison names its two sides, and a
    difference its result, whose operands it gives by value, as the plain sentence does."""
    if statement.kind == "comparison":
        return list(statement.operands)
    return [f for f in (statement.fact, *statement.closest) if f]


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("case", sorted(CASES))
def test_every_answer_is_shown_whole_with_readable_labels(inputs, case, width) -> None:
    conversation, answer = CASES[case](inputs)
    view = answer_view(conversation.analyst, answer)
    shown = _render(conversation, _turn(conversation, answer), width)
    text, whole = plain(shown), flat(shown)
    assert "…" not in text
    assert "\x1b" not in text, "only colour and style sequences may reach the terminal"

    for statement in view.statements:
        assert f"S{statement.number}" in text
        if statement.citations:
            assert flat("[" + ", ".join(statement.citations) + "]") in whole
        for operand in statement.operands:
            assert flat(operand.value) in whole
        for fact in _named_facts(statement):
            assert flat(measure_label(fact.measure)) in whole
            if fact.known:
                assert flat(fact.value) in whole
                for label in fact.labels if statement.kind != "unsupported" else ():
                    assert flat(label) in whole
            else:
                assert "unknown" in text and flat(fact.reason or "") in whole
        if statement.kind == "unsupported":
            assert "Not supported" in text and flat(statement.request or "") in whole

    if view.conditions:
        assert "Reading conditions" in text
        for code in view.conditions:
            assert flat(code) in whole and flat(condition_text(code) or code) in whole
    else:
        assert "Reading conditions  none" in text

    review = view.statuses["financial_review"]
    assert ("REQUIRED" if review["required"] else "not required") in text
    for code in review["reasons"]:
        assert flat(code) in whole and flat(reason_text(code) or code) in whole
    ownership = view.statuses["ownership"]
    assert flat(f"{ownership['attributed']} of {ownership['requests']} attributed") in whole
    for reference in view.references:
        assert flat(f"{reference.id}{reference.kind}:{reference.detail}") in whole
    if view.prose:
        assert flat("Model explanation — meaning not verified") in whole
        assert flat(escape(view.prose)) in whole


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_view_says_exactly_what_the_plain_answer_says(inputs, case) -> None:
    conversation, answer = CASES[case](inputs)
    view = answer_view(conversation.analyst, answer)
    lines = render_answer(conversation.analyst, answer).split("\n")
    for statement in view.statements:
        assert f"S{statement.number}  {statement.sentence}" in lines
    references = [f"{r.id}  {r.kind}: {r.detail}" for r in view.references]
    assert lines[-len(references) :] == references


def test_readable_labels_name_the_report_figures(inputs) -> None:
    conversation, answer = _variance(inputs)
    text = plain(_render(conversation, _turn(conversation, answer), 100))
    assert "S1  Usage variance" in text and "S2  Usage variance label" in text
    assert "variance amount of period" not in text
    assert measure_label("actual_total_cost") == "Total bill"
    assert measure_label("owner_total") == "Owner total"


def test_provisional_and_adjusted_bills_are_explained(inputs) -> None:
    for case, code in (("provisional", "provisional_billing"), ("adjusted", "adjusted_billing")):
        conversation, answer = CASES[case](inputs)
        assert code in answer_view(conversation.analyst, answer).conditions
        whole = flat(_render(conversation, _turn(conversation, answer), 100))
        assert flat(condition_text(code) or "") in whole and code in whole


def test_an_unverified_ending_lists_the_facts_gathered(inputs) -> None:
    conversation = _open(inputs, "demo")
    conversation.run_tool("financial_summary", {})
    delivered = tuple(conversation.delivered)
    view = unverified_view(conversation.analyst, delivered, "repair_limit_reached")
    plain_text = render_unverified(conversation.analyst, delivered, "repair_limit_reached")
    turn = SimpleNamespace(
        status="unverified",
        reason="repair_limit_reached",
        question=1,
        delivered=delivered,
        text=plain_text,
    )
    for width in WIDTHS:
        shown = _render(conversation, turn, width)
        text, whole = plain(shown), flat(shown)
        assert "…" not in text
        assert flat("No verified answer was produced (repair_limit_reached).") in whole
        for fact in view.facts:
            assert flat(f"{fact.id}") in whole and flat(fact.value) in whole
        for reference in view.references:
            assert f"{reference.id}  {reference.kind}: {reference.detail}" in plain_text
            assert flat(f"{reference.id}{reference.kind}:{reference.detail}") in whole


def test_a_clarification_shows_the_models_words_as_unverified(inputs) -> None:
    conversation = _open(inputs, "demo")
    conversation.run_tool("billing_history", {})
    revision = conversation.analyst.handles.find("revision", "cur-2026-10-final")
    asked = conversation.ask_clarification(
        {"question": "Which bill? [bold]final[/bold] \x1b[2J", "options": [str(revision)]}
    )
    turn = SimpleNamespace(
        status="awaiting_clarification",
        question=1,
        clarification=asked,
        text=render_clarification(conversation.analyst, asked),
    )
    text = plain(_render(conversation, turn, 60))
    assert "The analyst asks (the model's words, not verified):" in text
    assert "[bold]final[/bold]" in text and "\\u001b[2J" in text and "\x1b" not in text
    assert flat("cur-2026-10-final") in flat(text)


def test_model_prose_is_escaped_and_never_read_as_markup(inputs) -> None:
    conversation = _open(inputs, "demo")
    summary = conversation.run_tool("financial_summary", {})
    answer = _answered(
        conversation,
        _value(_fact(summary, "variance_amount")),
        prose="See [S1]. [bold red]loud[/bold red] :smile:\nsecond line",
    )
    text = plain(_render(conversation, _turn(conversation, answer), 100))
    assert "[bold red]loud[/bold red] :smile:" in text and "😄" not in text
    assert "second line" in text


_ANSWER_WORDING = ("Each statement was checked", "Model explanation", "answered")


def test_an_unverified_ending_shows_only_the_facts_delivered_for_its_question(inputs) -> None:
    conversation = _open(inputs, "demo")
    conversation.run_tool("financial_summary", {})
    gathered = tuple(conversation.delivered)
    delivered = gathered[: len(gathered) // 2]
    assert delivered and len(delivered) < len(gathered)
    outcome = "repair_limit_reached"
    every = {f.id for f in unverified_view(conversation.analyst, gathered, outcome).facts}
    shown_ids = {f.id for f in unverified_view(conversation.analyst, delivered, outcome).facts}
    turn = SimpleNamespace(
        status="unverified",
        reason=outcome,
        question=1,
        delivered=delivered,
        text=render_unverified(conversation.analyst, delivered, outcome),
    )
    heading = f"Question 1: no verified answer ({outcome})."
    for width in WIDTHS:
        stream = io.StringIO()
        console = make_console(stream, width=width, force_terminal=True)
        StyledConversation(console, conversation.analyst).turn(turn, heading)
        text = plain(stream.getvalue())
        found = set(re.findall(r"\bF\d+\b", text))
        assert found == shown_ids and not (every - shown_ids) & found
        for wording in _ANSWER_WORDING:
            assert wording not in text


def test_a_turn_its_plain_text_does_not_match_is_printed_plain(inputs) -> None:
    conversation, answer = _variance(inputs)
    gathered = tuple(conversation.delivered)
    cases = [
        # An answer whose text was not rendered from it.
        (
            SimpleNamespace(status="answered", question=1, answer=answer, text="Plain text."),
            HEADING,
        ),
        # Delivered facts that are not the ones the text lists.
        (
            SimpleNamespace(
                status="unverified",
                reason="refused",
                question=1,
                delivered=gathered,
                text=render_unverified(conversation.analyst, gathered[:1], "refused"),
            ),
            "Question 1: no verified answer (refused).",
        ),
    ]
    for turn, heading in cases:
        stream = io.StringIO()
        console = make_console(stream, width=100, force_terminal=True)
        StyledConversation(console, conversation.analyst).turn(turn, heading)
        assert flat(stream.getvalue()) == flat(f"{heading}\n{turn.text}")
        if turn.status != "answered":
            assert "Model explanation" not in stream.getvalue()


def test_an_answer_on_a_turn_that_did_not_end_answered_is_never_shown(inputs) -> None:
    conversation, answer = _variance(inputs)
    turn = SimpleNamespace(
        status="unverified",
        reason="refused",
        question=1,
        answer=answer,
        delivered=(),
        text=render_unverified(conversation.analyst, (), "refused"),
    )
    stream = io.StringIO()
    console = make_console(stream, width=100, force_terminal=True)
    StyledConversation(console, conversation.analyst).turn(
        turn, "Question 1: no verified answer (refused)."
    )
    text = plain(stream.getvalue())
    assert "No verified answer was produced (refused)." in text
    assert "Usage variance" not in text and "0.1200150000" not in text
    for wording in _ANSWER_WORDING:
        assert wording not in text


def test_cost_bases_are_never_dimmed_and_codes_are(inputs) -> None:
    conversation, answer = CASES["variance"](inputs)
    view = answer_view(conversation.analyst, answer)
    shown = _render(conversation, _turn(conversation, answer), 160)
    labels = [label for s in view.statements if s.fact for label in s.fact.labels]
    assert labels
    for label in labels:
        assert not dimmed(shown, label), label
    assert not dimmed(shown, "Usage variance")
    for code in view.statuses["financial_review"]["reasons"]:
        assert dimmed(shown, code)
