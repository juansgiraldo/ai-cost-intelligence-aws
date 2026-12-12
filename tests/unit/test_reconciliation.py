"""Protect comparison scope, signed variance, and tolerance semantics."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext

import pytest

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.contracts.reconciliation import (
    ComparisonStatus,
    ReconciliationKey,
    ScopedCost,
)
from ai_cost_intelligence.reconciliation.comparison import compare_costs


@pytest.fixture
def key():
    scope = BillingScope(
        provider="aws",
        channel="bedrock",
        payer_account_id="999999999999",
        source_account_id="111111111111",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
    )
    return ReconciliationKey(
        policy_id="account-period-v1",
        scope=scope,
        window_start=scope.billing_period_start,
        window_end=scope.billing_period_end,
        currency="USD",
    )


@pytest.fixture
def estimated(key):
    return ScopedCost(key=key, amount=Decimal("0.60"))


@pytest.fixture
def billed(key):
    return ScopedCost(key=key, amount=Decimal("0.63"))


def test_calculates_signed_variance(estimated, billed):
    result = compare_costs(estimated, billed)

    assert result.status == ComparisonStatus.VARIANCE
    assert result.estimated_cost == Decimal("0.60")
    assert result.actual_billed_cost == Decimal("0.63")
    assert result.variance_amount == Decimal("0.03")
    assert result.variance_percent == Decimal(5)


def test_lower_bill_produces_negative_variance(estimated, billed):
    result = compare_costs(estimated, replace(billed, amount=Decimal("0.57")))

    assert result.variance_amount == Decimal("-0.03")
    assert result.variance_percent == Decimal(-5)


@pytest.mark.parametrize(
    ("tolerances", "expected_status"),
    [
        ({"absolute_tolerance": Decimal("0.03")}, ComparisonStatus.MATCHED),
        ({"relative_tolerance": Decimal("0.05")}, ComparisonStatus.MATCHED),
        ({"absolute_tolerance": Decimal("0.029")}, ComparisonStatus.VARIANCE),
        ({"relative_tolerance": Decimal("0.049")}, ComparisonStatus.VARIANCE),
    ],
)
def test_tolerance_boundaries_preserve_actual_difference(
    estimated, billed, tolerances, expected_status
):
    result = compare_costs(estimated, billed, **tolerances)

    assert result.status == expected_status
    assert result.variance_amount == Decimal("0.03")


@pytest.mark.parametrize(
    ("actual", "expected_status"),
    [
        (Decimal(0), ComparisonStatus.MATCHED),
        (Decimal(1), ComparisonStatus.VARIANCE),
    ],
)
def test_zero_estimate_has_no_percentage(estimated, billed, actual, expected_status):
    result = compare_costs(
        replace(estimated, amount=Decimal(0)),
        replace(billed, amount=actual),
    )

    assert result.status == expected_status
    assert result.variance_percent is None
    assert result.variance_amount == actual


@pytest.mark.parametrize(
    "changes",
    [
        {"currency": "EUR"},
        {"policy_id": "another-policy"},
        {"window_end": datetime(2026, 10, 2, tzinfo=UTC)},
        {"dimensions": (("canonical_model_id", "another-model"),)},
    ],
)
def test_different_keys_cannot_be_compared(estimated, billed, changes):
    other = replace(billed, key=replace(billed.key, **changes))

    with pytest.raises(ValueError, match="key"):
        compare_costs(estimated, other)


def test_different_accounts_cannot_be_compared(estimated, billed):
    other_scope = replace(billed.key.scope, source_account_id="222222222222")

    other = replace(billed, key=replace(billed.key, scope=other_scope))

    with pytest.raises(ValueError, match="key"):
        compare_costs(estimated, other)


def test_dimension_order_does_not_change_key(key):
    first = replace(key, dimensions=(("model", "example"), ("region", "us-east-1")))
    second = replace(key, dimensions=(("region", "us-east-1"), ("model", "example")))

    assert first == second


def test_unknown_dimension_is_not_a_matchable_value(key):
    with pytest.raises(ValueError, match="dimension"):
        replace(key, dimensions=(("model", None),))


def test_duplicate_dimension_names_are_rejected(key):
    with pytest.raises(ValueError, match="duplicated"):
        replace(key, dimensions=(("model", "a"), ("model", "b")))


@pytest.mark.parametrize("value", [0.6, None, Decimal("NaN"), Decimal("Infinity")])
def test_cost_requires_a_known_finite_decimal(estimated, value):
    with pytest.raises(ValueError, match="amount"):
        replace(estimated, amount=value)


@pytest.mark.parametrize("name", ["absolute_tolerance", "relative_tolerance"])
@pytest.mark.parametrize("value", [Decimal(-1), Decimal("NaN"), 0.01])
def test_invalid_tolerance_is_rejected(estimated, billed, name, value):
    with pytest.raises(ValueError, match=name):
        compare_costs(estimated, billed, **{name: value})


def test_ambient_decimal_precision_does_not_change_comparison(estimated, billed):
    precise_estimate = replace(estimated, amount=Decimal("0.123456789"))
    precise_bill = replace(billed, amount=Decimal("0.123456799"))
    expected = compare_costs(precise_estimate, precise_bill)

    with localcontext() as context:
        context.prec = 2
        actual = compare_costs(precise_estimate, precise_bill)

    assert actual == expected
    assert actual.variance_amount == Decimal("0.000000010")
