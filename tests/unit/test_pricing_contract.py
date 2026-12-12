"""Protect rate units, precision, scope, and effective dates."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ai_cost_intelligence.contracts.pricing import PricingMetric, UsageRate


@pytest.fixture
def rate():
    return UsageRate(
        rate_card_id="synthetic-inoput-rate-v1",
        provider="aws",
        channel="bedrock",
        canonical_model_id="example-text-model",
        pricing_metric=PricingMetric.INPUT_TOKENS,
        unit_quantity=Decimal(1000000),
        unit_price=Decimal(3),
        currency="USD",
        effective_from=datetime(2026, 11, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "value",
    [Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity"), 1.0],
)
def test_rejects_invalid_unit_quantity(rate, value):
    with pytest.raises(ValueError, match="unit_quantity"):
        replace(rate, unit_quantity=value)


@pytest.mark.parametrize(
    "value",
    [Decimal(-1), Decimal("NaN"), Decimal("Infinity"), 3.0],
)
def test_rejects_invalid_unit_price(rate, value):
    with pytest.raises(ValueError, match="unit_price"):
        replace(rate, unit_price=value)

    def test_accepts_explicit_zero_price(rate):
        result = replace(rate, unit_price=Decimal(0))

        assert result.unit_price == Decimal(0)


@pytest.mark.parametrize("days", [0, -1])
def test_rejects_empty_or_reversed_effective_interval(rate, days):
    with pytest.raises(ValueError, match="effective_to"):
        replace(rate, effective_to=rate.effective_from + timedelta(days=days))


@pytest.mark.parametrize("field", ["effective_from", "effective_to"])
def test_rejects_timestamp_without_timezone(rate, field):
    with pytest.raises(ValueError, match=field):
        replace(rate, **{field: datetime(2026, 11, 1)})


def test_requires_resolved_model_identity(rate):
    with pytest.raises(ValueError, match="canonical_model_id"):
        replace(rate, canonical_model_id=None)


@pytest.mark.parametrize("value", ["usd", "US", "12X"])
def test_rejects_invalid_currency_format(rate, value):
    with pytest.raises(ValueError, match="currency"):
        replace(rate, currency=value)


@pytest.mark.parametrize(
    "field",
    [
        "model_channel_id",
        "source_region",
        "operation",
        "usage_type",
        "service_tier",
        "routing_type",
        "pricing_dimension",
    ],
)
def test_rejects_blank_rate_scope(rate, field):
    with pytest.raises(ValueError, match=field):
        replace(rate, **{field: ""})
