"""Unallocated splits, checked against `tests/expected/billing-differences.md`."""

import random
from decimal import ROUND_UP, Context, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reconciliation.unallocated_split import (
    UnallocatedLine,
    split_unallocated,
)

SCENARIOS = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
BIG = "1" + "0" * 60
DEMO = {
    "small-input": "0.039600",
    "small-output": "0.043400",
    "large-input": "0.081000",
    "large-output": "0.042001",
    "fee": "0.000000",
    "credit": "-1.000000",
}


def line(line_id, amount, currency="USD"):
    return UnallocatedLine(
        billing_line_id=line_id, currency=currency, unallocated_amount=Decimal(amount)
    )


def split(amounts, total):
    rows = [line(line_id, amount) for line_id, amount in amounts.items()]
    return split_unallocated(rows, currency="USD", unallocated_total=Decimal(total))


def test_the_demo_splits_into_unowned_usage_and_a_credit():
    """W26."""
    result = split(DEMO, "-0.793999")

    assert result.positive_total == Decimal("0.206001")
    assert result.negative_total == Decimal("-1.00")
    assert result.total == Decimal("-0.793999")
    assert result.positive_line_ids == (
        "large-input",
        "large-output",
        "small-input",
        "small-output",
    )
    assert result.negative_line_ids == ("credit",)
    assert result.zero_line_ids == ("fee",)


@pytest.mark.parametrize(
    ("scenario", "positive", "negative", "counts"),
    [
        ("demo", "0.206001", "-1.00", (4, 1, 1)),
        ("unclassified-charge", "0.11", "0", (2, 0, 2)),
    ],
)
def test_allocated_bills_give_the_worksheet_split(scenario, positive, negative, counts):
    """W26 and W27, on the scenarios' own allocations."""
    allocation = run_scenario(
        demo_scenario_directory() if scenario == "demo" else SCENARIOS / scenario
    ).allocation

    result = split_unallocated(
        (
            UnallocatedLine(
                billing_line_id=row.billing_line_id,
                currency=row.allocation.currency,
                unallocated_amount=row.unallocated_amount,
            )
            for row in allocation.lines
        ),
        currency=allocation.currency,
        unallocated_total=allocation.unallocated_total,
    )

    assert (result.positive_total, result.negative_total) == (Decimal(positive), Decimal(negative))
    ids = (result.positive_line_ids, result.negative_line_ids, result.zero_line_ids)
    assert tuple(len(rows) for rows in ids) == counts


@pytest.mark.parametrize(
    ("amounts", "positive", "negative", "total"),
    [
        ({"a": "0.40", "b": "-0.40"}, "0.40", "-0.40", "0"),
        ({}, "0", "0", "0"),
        ({"a": "-0.25", "b": "-0.50"}, "0", "-0.75", "-0.75"),
        ({"a": "0.0000000001", "b": "-1.00"}, "0.0000000001", "-1.00", "-0.9999999999"),
        ({"a": BIG, "b": "0.0000000001"}, BIG + ".0000000001", "0", BIG + ".0000000001"),
    ],
)
def test_signs_are_summed_apart_and_exactly(amounts, positive, negative, total):
    """W28 to W32: offsetting, empty, only credits, tiny, large with tiny."""
    result = split(amounts, total)

    assert result.positive_total == Decimal(positive)
    assert result.negative_total == Decimal(negative)
    assert result.total == Decimal(total)


def test_every_line_is_in_exactly_one_group():
    result = split(DEMO, "-0.793999")
    ids = (*result.positive_line_ids, *result.negative_line_ids, *result.zero_line_ids)

    assert sorted(ids) == sorted(DEMO)


def test_the_order_of_lines_changes_nothing():
    baseline = split(DEMO, "-0.793999")
    shuffler = random.Random(7)

    for _ in range(10):
        mixed = dict(shuffler.sample(list(DEMO.items()), len(DEMO)))
        assert split(mixed, "-0.793999") == baseline


@pytest.mark.parametrize(
    "context",
    [
        Context(prec=1, rounding=ROUND_UP),
        Context(prec=2, rounding=ROUND_UP, traps=[Inexact, Rounded]),
        Context(prec=3, Emax=1, Emin=-1),
    ],
)
def test_the_ambient_decimal_context_changes_nothing(context):
    large = {"a": BIG, "b": "0.0000000001"}
    cases = [(DEMO, "-0.793999"), (large, BIG + ".0000000001")]
    baseline = [repr(split(*case)) for case in cases]

    with localcontext(context) as active:
        hostile = [repr(split(*case)) for case in cases]
        assert not active.flags[Inexact]

    assert hostile == baseline


def test_lines_that_contradict_the_reported_total_are_refused():
    """W33."""
    with pytest.raises(ValueError, match="balance"):
        split({"a": "0.40", "b": "-0.15"}, "0.26")
    with pytest.raises(ValueError, match="balance"):
        split({}, "0.0000000001")


def test_a_second_currency_is_refused():
    with pytest.raises(ValueError, match="currency"):
        split_unallocated(
            [line("a", "0.40"), line("b", "0.10", "EUR")],
            currency="USD",
            unallocated_total=Decimal("0.50"),
        )


def test_a_repeated_line_id_is_refused():
    with pytest.raises(ValueError, match="duplicate"):
        split_unallocated(
            [line("a", "0.40"), line("a", "0.40")],
            currency="USD",
            unallocated_total=Decimal("0.80"),
        )


@pytest.mark.parametrize("amount", [0.1, 1, "0.10", None, Decimal("NaN"), Decimal("-Infinity")])
def test_an_amount_that_is_not_a_finite_decimal_is_refused(amount):
    with pytest.raises(ValueError, match="unallocated_amount"):
        UnallocatedLine(billing_line_id="a", currency="USD", unallocated_amount=amount)
    with pytest.raises(ValueError, match="unallocated_total"):
        split_unallocated([], currency="USD", unallocated_total=amount)
