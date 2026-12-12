"""Amount bases and long lists, on real tool results from a scenario and its published run.

The figures are the hand-derived lines Q21 to Q28 of `tests/expected/analyst-cases.md`.
`delivered-cur-export:mixed-basis` is the delivered export whose provisional chunk and
manifest omit the net cost column, and `demo:many-fees` is the demo whose final bill has 57
charges that are not usage.
"""

from decimal import Decimal
from typing import Any

import pytest
from analyst_inputs import SOURCES, every_call

from ai_cost_intelligence.analyst.facts import (
    Code,
    Fact,
    FactId,
    ValueKind,
    resolve_evidence,
    to_model,
)
from ai_cost_intelligence.analyst.tools import PAGE_SIZE, TOOLS, Analyst, ToolResult
from ai_cost_intelligence.reconciliation.revision_difference import AmountBasis

KINDS = ("scenario", "published")
MIXED = "delivered-cur-export:mixed-basis"
PROVISIONAL, FINAL = "cur-2026-10-provisional", "cur-2026-10-final"


def _by_revision(analyst: Analyst, facts: tuple[Fact, ...], measure: str) -> dict[str, Fact]:
    found = {}
    for fact in facts:
        if fact.measure == measure:
            found[analyst.lookup(fact.subject)[1]] = fact
    return found


def _compare(analyst: Analyst, left: Fact, right: Fact) -> ToolResult:
    return analyst.call("compare_facts", {"left": left.id, "right": right.id})


# --- Amount bases ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_bills_on_different_bases_have_no_difference_and_no_order(inputs, kind: str) -> None:
    analyst = Analyst(inputs.open(MIXED, kind))
    result = analyst.call("revision_difference")
    # Q22: the bill difference refuses, and both totals are kept.
    assert (result.status, result.reason) == ("ok", "basis_differs")
    totals = _by_revision(analyst, result.facts, "bill_total")
    assert Decimal(totals[PROVISIONAL].value) == Decimal("0.56")
    assert Decimal(totals[FINAL].value) == Decimal("0.6000000003")
    assert totals[PROVISIONAL].amount_basis == "unblended_cost"
    assert totals[FINAL].amount_basis == "net_unblended_cost"
    (difference,) = [f for f in result.facts if f.measure == "bill_difference"]
    assert (difference.value, difference.reason) == (None, "basis_differs")
    assert difference.amount_basis == "basis_differs"

    # Q22: ordering the totals is refused, and the totals stay in the result.
    refused = _compare(analyst, totals[FINAL], totals[PROVISIONAL])
    assert (refused.status, refused.reason) == ("invalid_argument", "basis_differs")
    assert refused.facts == (totals[FINAL], totals[PROVISIONAL])
    assert [f.value for f in refused.facts] == [totals[FINAL].value, totals[PROVISIONAL].value]

    # Q22: so is ordering one charge key's two totals.
    keys = [row for row in result.rows if row["group"] == "charge_key"]
    assert len(keys) == 2 and all(row["presence"] == "in_both" for row in keys)
    facts = {f.id: f for f in result.facts}
    pairs = [(facts[row["earlier_total"]], facts[row["later_total"]]) for row in keys]
    assert sorted(Decimal(e.value) for e, _ in pairs) == [Decimal("0.28")] * 2
    assert sorted(Decimal(later.value) for _, later in pairs) == [
        Decimal("0.3000000000"),
        Decimal("0.3000000003"),
    ]
    for earlier, later in pairs:
        refused = _compare(analyst, later, earlier)
        assert (refused.status, refused.reason) == ("invalid_argument", "basis_differs")
        change = facts[next(r["change"] for r in keys if r["later_total"] == later.id)]
        assert (change.value, change.reason) == (None, "basis_differs")


@pytest.mark.parametrize("kind", KINDS)
def test_amounts_of_one_bill_share_its_basis_and_are_ordered(inputs, kind: str) -> None:
    analyst = Analyst(inputs.open(MIXED, kind))
    lines = [f for f in analyst.call("allocation").facts if f.measure == "line_amount"]
    # Q23: the final bill's two lines, both on its net basis.
    assert {f.amount_basis for f in lines} == {"net_unblended_cost"}
    small, large = sorted(lines, key=lambda f: Decimal(f.value))
    assert (Decimal(small.value), Decimal(large.value)) == (
        Decimal("0.3000000000"),
        Decimal("0.3000000003"),
    )
    result = _compare(analyst, large, small)
    assert (result.status, result.facts[0].value) == ("ok", "greater")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("source", "basis", "earlier", "later", "relation"),
    [
        # Q24: both delivered bills on their net basis.
        ("delivered-cur-export", "net_unblended_cost", "0.56", "0.6000000003", "greater"),
        # Q24: both demo bills on the basis the synthetic profile fixes.
        ("demo", "net_else_unblended_per_row", "4.870015", "3.870015", "less"),
    ],
)
def test_bills_on_one_basis_are_ordered(
    inputs, kind: str, source: str, basis: str, earlier: str, later: str, relation: str
) -> None:
    analyst = Analyst(inputs.open(source, kind))
    result = analyst.call("revision_difference")
    assert (result.status, result.reason) == ("ok", None)
    totals = _by_revision(analyst, result.facts, "bill_total")
    assert {f.amount_basis for f in totals.values()} == {basis}
    assert Decimal(totals[PROVISIONAL].value) == Decimal(earlier)
    assert Decimal(totals[FINAL].value) == Decimal(later)
    (difference,) = [f for f in result.facts if f.measure == "bill_difference"]
    assert Decimal(difference.value) == Decimal(later) - Decimal(earlier)
    assert difference.amount_basis == basis
    ordered = _compare(analyst, totals[FINAL], totals[PROVISIONAL])
    assert (ordered.status, ordered.facts[0].value) == ("ok", relation)


@pytest.mark.parametrize("kind", KINDS)
def test_an_amount_without_a_bill_has_no_established_basis(inputs, kind: str) -> None:
    analyst = Analyst(inputs.open("demo:no-bill", kind))
    summary = {f.measure: f for f in analyst.call("financial_summary").facts}
    actual = summary["actual_usage_cost"]
    # Q25: unknown, and resting on no bill, so its basis is not established.
    assert (actual.value, actual.amount_basis) == (None, "basis_not_established")
    result = _compare(analyst, actual, actual)
    assert (result.status, result.reason) == ("unavailable", "basis_not_established")
    assert result.facts == (actual,)
    # An estimate rests on no bill at all, so it has no amount basis.
    assert summary["estimated_usage_cost"].amount_basis is None


@pytest.mark.parametrize("source", ["demo", MIXED, "delivered-cur-export"])
@pytest.mark.parametrize("kind", KINDS)
def test_billing_history_names_each_bills_amount_basis(inputs, source: str, kind: str) -> None:
    analyst = Analyst(inputs.open(source, kind))
    rows = {analyst.lookup(row["revision"])[1]: row for row in analyst.call("billing_history").rows}
    expected = {
        "demo": ("net_else_unblended_per_row", "net_else_unblended_per_row"),
        MIXED: ("unblended_cost", "net_unblended_cost"),
        "delivered-cur-export": ("net_unblended_cost", "net_unblended_cost"),
    }[source]
    assert (rows[PROVISIONAL]["amount_basis"], rows[FINAL]["amount_basis"]) == expected


@pytest.mark.parametrize("source", SOURCES)
def test_every_amount_that_rests_on_a_bill_names_its_basis(inputs, source: str) -> None:
    analyst = Analyst(inputs.open(source, "scenario"))
    for tool, arguments in every_call(analyst):
        analyst.call(tool, arguments)
    established = set(AmountBasis)
    for fact in analyst.facts:
        if fact.kind != ValueKind.AMOUNT or fact.basis in ("estimated_cost", "declared"):
            assert fact.amount_basis is None, fact
        elif fact.basis in ("billed_charge", "calculated_difference") or (
            fact.basis == "policy_allocation" and not fact.measure.endswith("weight")
        ):
            assert fact.amount_basis is not None, fact
            if fact.value is not None:
                # A known amount rests on a bill whose basis is established.
                assert fact.amount_basis in established, fact
        sent = to_model(ToolResult(tool=None, status=Code("ok"), facts=(fact,)))
        assert sent["facts"][0]["amount_basis"] == fact.amount_basis


# --- Long lists --------------------------------------------------------------------------


def _pages(analyst: Analyst, tool: str, arguments: dict[str, str]) -> list[ToolResult]:
    pages, after = [], None
    while True:
        result = analyst.call(tool, {**arguments, **({"after": after} if after else {})})
        assert result.status != "invalid_argument" or result.reason != "invalid_token", (
            tool,
            arguments,
            after,
        )
        pages.append(result)
        if result.next is None:
            return pages
        after = str(result.next)


@pytest.mark.parametrize("kind", KINDS)
def test_a_long_charge_list_is_read_page_by_page(inputs, kind: str) -> None:
    analyst = Analyst(inputs.open("demo:many-fees", kind))
    first, second = _pages(analyst, "financial_summary", {})
    # Q28: 57 charges, 50 then 7.
    assert (len(first.rows), str(first.next), first.row_count) == (50, "rows:50", 57)
    assert (len(second.rows), second.next, second.row_count) == (7, None, 57)

    lines = [row["line"] for page in (first, second) for row in page.rows]
    assert len(lines) == len(set(lines)) == 57
    assert {str(row["classification"]) for page in (first, second) for row in page.rows} == {
        "identified"
    }

    amounts = []
    for page in (first, second):
        facts = {f.id: f for f in page.facts}
        for row in page.rows:
            amount = facts[row["amount"]]
            assert amount.subject == row["line"] and amount.measure == "line_amount"
            amounts.append(Decimal(amount.value))
        # A page holds its own rows' amounts and none of the other page's.
        shown = {row["amount"] for row in page.rows}
        assert {f.id for f in page.facts if f.measure == "line_amount"} == shown
        for fact in page.facts:
            for evidence in fact.evidence:
                resolve_evidence(analyst.input.document, analyst.evidence_reference(evidence))

    # Q26, Q27: the summary is the same on both pages.
    summaries = [
        {f.measure: f for f in page.facts if f.measure != "line_amount"} for page in (first, second)
    ]
    assert summaries[0] == summaries[1]
    summary = summaries[0]
    for measure, value in {
        "identified_amount": "0.30",
        "unclassified_amount": "0",
        "actual_usage_cost": "4.120015",
        "actual_total_cost": "4.420015",
        "estimated_usage_cost": "4.00",
        "variance_amount": "0.120015",
        "total_difference": "0.420015",
        "residual_amount": "0.120015",
    }.items():
        assert Decimal(summary[measure].value) == Decimal(value), measure
    assert sum(amounts, Decimal(0)) == Decimal("0.30")


def test_a_long_charge_list_is_the_same_from_both_inputs(inputs) -> None:
    pages = {
        kind: [
            to_model(page)
            for page in _pages(
                Analyst(inputs.open("demo:many-fees", kind)), "financial_summary", {}
            )
        ]
        for kind in KINDS
    }
    assert pages["scenario"] == pages["published"]


@pytest.mark.parametrize(
    ("source", "after", "reason"),
    [
        ("demo:many-fees", "rows:57", "invalid_token"),
        ("demo:many-fees", "rows:58", "invalid_token"),
        ("demo:many-fees", "rows:0", "invalid_token"),
        ("demo:many-fees", "rows:-1", "invalid_token"),
        ("demo:many-fees", "rows:5x", "invalid_token"),
        ("demo:many-fees", "50", "invalid_token"),
        ("demo:many-fees", "page:2", "invalid_token"),
        ("demo:many-fees", 50, "invalid_value"),
        ("demo", "rows:2", "invalid_token"),
        ("demo:no-bill", "rows:1", "invalid_token"),
    ],
)
def test_a_wrong_continuation_is_refused(inputs, source: str, after: Any, reason: str) -> None:
    analyst = Analyst(inputs.open(source, "scenario"))
    result = analyst.call("financial_summary", {"after": after})
    assert (result.status, result.reason) == ("invalid_argument", reason)
    assert not result.facts and not result.rows and result.next is None


def _fact_key(fact: Fact) -> tuple[object, ...]:
    return (fact.measure, fact.subject, fact.qualifier, fact.origin, fact.value, fact.reason)


@pytest.mark.parametrize("source", SOURCES)
def test_every_token_is_accepted_and_reaches_each_row_once(inputs, source: str) -> None:
    whole = Analyst(inputs.open(source, "scenario"))
    paged = Analyst(inputs.open(source, "scenario"), page_size=2)
    for tool, arguments in every_call(whole):
        full = whole.call(tool, arguments)
        pages = _pages(paged, tool, arguments)
        assert all(len(page.rows) <= 2 for page in pages)
        assert all(page.row_count == full.row_count for page in pages)
        assert {(p.status, p.reason) for p in pages} == {(full.status, full.reason)}
        rows = [row for page in pages for row in to_model(page)["rows"]]
        if full.next is None:
            assert len(rows) == full.row_count
            # Fact ids differ between the two analysts, so rows are compared without them.
            assert _without_ids(rows) == _without_ids(to_model(full)["rows"])
            assert {_fact_key(f) for p in pages for f in p.facts} == {
                _fact_key(f) for f in full.facts
            }


def _without_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_ids(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_ids(v) for v in value]
    if isinstance(value, str) and value[:1] in ("F", "E") and value[1:].isdigit():
        return value[0]
    return value


def test_every_tool_that_returns_rows_accepts_a_token() -> None:
    from ai_cost_intelligence.analyst.tools import _PARAMETERS

    assert {tool for tool in TOOLS if "after" not in _PARAMETERS[tool]} == {"compare_facts"}


def test_the_page_size_never_exceeds_the_maximum(inputs) -> None:
    source = inputs.open("demo", "scenario")
    assert PAGE_SIZE == 50
    for wrong in (0, -1, PAGE_SIZE + 1, 1000, True, 2.0):
        with pytest.raises(ValueError):
            Analyst(source, page_size=wrong)  # type: ignore[arg-type]
    assert Analyst(source, page_size=PAGE_SIZE)


def test_a_token_is_a_position_and_holds_no_report_text(inputs) -> None:
    analyst = Analyst(inputs.open("demo:many-fees", "scenario"))
    first = analyst.call("financial_summary")
    assert to_model(first)["next"] == "rows:50"
    assert isinstance(first.rows[0]["amount"], FactId)
