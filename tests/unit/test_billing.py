"""Protect billing precision, signed amounts, and temporal semantics."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.lineage import RawLineage


@pytest.fixture
def billing_line():
    received_at = datetime(2026, 11, 14, 12, tzinfo=UTC)

    return BillingLine(
        billing_line_id="test-billing-001",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
        provider="aws",
        channel="bedrock",
        charge_type=ChargeType.VARIABLE_USAGE,
        net_amount=Decimal("1.23456789"),
        currency="USD",
        billing_status=BillingStatus.FINAL,
        lineage=RawLineage(
            raw_batch_id="test-cur-001",
            raw_object_uri="file:///fixtures/cur/billing.csv",
            ingested_at=received_at,
        ),
        normalized_at=received_at,
    )


def test_preserves_subcent_precision(billing_line):
    assert billing_line.net_amount == Decimal("1.23456789")


def test_preserves_signed_credit(billing_line):
    result = replace(billing_line, charge_type=ChargeType.CREDIT, net_amount=Decimal("-2.50"))

    assert result.net_amount == Decimal("-2.50")


def test_components_do_not_change_net_amount(billing_line):
    result = replace(
        billing_line,
        gross_amount=Decimal("10.00"),
        discount_amount=Decimal("-2.00"),
        net_amount=Decimal("8.00"),
    )

    assert result.net_amount == Decimal("8.00")


def test_preserves_unknown_components(billing_line):
    assert billing_line.discount_amount is None
    assert billing_line.tax_amount is None
    assert billing_line.usage_quantity is None


@pytest.mark.parametrize(
    "value", [1, 1.25, "1.25", True, None, Decimal("NaN"), Decimal("Infinity")]
)
def test_rejects_invalid_net_amount(billing_line, value):
    with pytest.raises(ValueError, match="net_amount"):
        replace(billing_line, net_amount=value)


@pytest.mark.parametrize(
    "field",
    [
        "gross_amount",
        "discount_amount",
        "credit_amount",
        "tax_amount",
        "unblended_cost",
        "net_unblended_cost",
        "usage_quantity",
    ],
)
def test_rejects_nonfinite_optional_amounts(billing_line, field):
    with pytest.raises(ValueError, match=field):
        replace(billing_line, **{field: Decimal("NaN")})


@pytest.mark.parametrize("value", ["usd", "", "US", "USDD", "12X"])
def test_rejects_invalid_currency_format(billing_line, value):
    with pytest.raises(ValueError, match="currency"):
        replace(billing_line, currency=value)


@pytest.mark.parametrize("days", [0, -1])
def test_rejects_invalid_billing_period(billing_line, days):
    with pytest.raises(ValueError, match="billing_period_end"):
        replace(
            billing_line,
            billing_period_end=billing_line.billing_period_start + timedelta(days=days),
        )


@pytest.mark.parametrize(
    "field",
    ["billing_period_start", "billing_period_end", "normalized_at", "usage_start", "usage_end"],
)
def test_rejects_timestamp_without_timezone(billing_line, field):
    with pytest.raises(ValueError, match=field):
        replace(billing_line, **{field: datetime(2026, 10, 1)})


def test_rejects_reversed_usage_window(billing_line):
    with pytest.raises(ValueError, match="usage_end"):
        replace(
            billing_line,
            usage_start=datetime(2026, 10, 2, tzinfo=UTC),
            usage_end=datetime(2026, 10, 1, tzinfo=UTC),
        )


def test_accepts_adjustment_for_prior_period_usage(billing_line):
    result = replace(
        billing_line,
        charge_type=ChargeType.ADJUSTMENT,
        billing_status=BillingStatus.ADJUSTED,
        net_amount=Decimal("-0.50"),
        usage_start=datetime(2026, 9, 1, tzinfo=UTC),
        usage_end=datetime(2026, 10, 1, tzinfo=UTC),
    )

    assert result.usage_start < result.billing_period_start
    assert result.net_amount == Decimal("-0.50")
