"""Validate rate selection and deterministic estimated economics."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest

from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.pricing import (
    EstimateStatus,
    PricingMetric,
    RequestEstimateStatus,
    UsageRate,
)
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request, estimate_request_metric


@pytest.fixture
def observation():
    event_time = datetime(2026, 11, 15, tzinfo=UTC)

    return UsageObservation(
        usage_observation_id="pricing-observation-001",
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=event_time,
        window_end=event_time,
        provider="aws",
        channel="bedrock",
        canonical_model_id="example-text-model",
        source_region="us-east-1",
        request_count=1,
        input_tokens=100,
        output_tokens=20,
        lineage=RawLineage(
            raw_batch_id="pricing-batch",
            raw_object_uri="file:///fixtures/pricing.jsonl",
            ingested_at=event_time,
        ),
        normalized_at=event_time,
    )


@pytest.fixture
def rate():
    return UsageRate(
        rate_card_id="synthetic-input-rate-v1",
        provider="aws",
        channel="bedrock",
        canonical_model_id="example-text-model",
        pricing_metric=PricingMetric.INPUT_TOKENS,
        unit_quantity=Decimal(1000000),
        unit_price=Decimal(3),
        currency="USD",
        effective_from=datetime(2026, 11, 1, tzinfo=UTC),
    )


def _price(observation, rates, **kwargs):
    return estimate_request_metric(
        observation, metric=PricingMetric.INPUT_TOKENS, rates=rates, currency="USD", **kwargs
    )


def test_calculates_estimate_and_retains_rate_identity(observation, rate):
    result = _price(observation, [rate])

    assert result.status == EstimateStatus.PRICED
    assert result.quantity == 100
    assert result.amount == Decimal("0.0003")
    assert result.rate_card_id == rate.rate_card_id
    assert result.candidate_rate_ids == (rate.rate_card_id,)


def test_unknown_quantity_remains_unknown(observation, rate):
    result = _price(replace(observation, input_tokens=None), [rate])

    assert result.status == EstimateStatus.MISSING_QUANTITY
    assert result.amount is None


def test_measured_zero_can_be_priced(observation, rate):
    result = _price(replace(observation, input_tokens=0), [rate])

    assert result.status == EstimateStatus.PRICED
    assert result.amount == Decimal(0)


@pytest.mark.parametrize("quantity", [0, 100])
def test_missing_rate_never_invents_an_estimate(observation, quantity):
    result = _price(replace(observation, input_tokens=quantity), [])

    assert result.status == EstimateStatus.MISSING_RATE
    assert result.amount is None


def test_overlapping_rates_remain_ambiguous(observation, rate):
    another = replace(rate, rate_card_id="another-rate", unit_price=Decimal(6))

    result = _price(observation, [rate, another])

    assert result.status == EstimateStatus.AMBIGUOUS_RATE
    assert result.amount is None
    assert result.rate_card_id is None
    assert result.candidate_rate_ids == tuple(sorted([rate.rate_card_id, another.rate_card_id]))


def test_effective_end_is_exclusive_and_start_is_inclusive(observation, rate):
    old = replace(rate, effective_to=observation.window_start)
    new = replace(
        rate,
        rate_card_id="new-rate",
        effective_from=observation.window_start,
        unit_price=Decimal(6),
    )

    result = _price(observation, [old, new])

    assert result.status == EstimateStatus.PRICED
    assert result.rate_card_id == "new-rate"
    assert result.amount == Decimal("0.0006")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "another-provider"),
        ("channel", "another-channel"),
        ("canonical_model_id", "another-model"),
        ("currency", "EUR"),
        ("source_region", "eu-west-1"),
        ("model_channel_id", "another-model-channel"),
        ("operation", "another-operation"),
        ("usage_type", "another-usage-type"),
        ("service_tier", "another-tier"),
        ("routing_type", "another-route"),
        ("pricing_dimension", "another-dimension"),
        ("is_active", False),
    ],
)
def test_inapplicable_rate_is_not_used(observation, rate, field, value):
    result = _price(observation, [replace(rate, **{field: value})])

    assert result.status == EstimateStatus.MISSING_RATE
    assert result.amount is None


def test_contract_selection_has_no_implicit_fallback(observation, rate):
    negotiated = replace(
        rate,
        rate_card_id="negotiated-rate",
        contract_version="contract-a",
        unit_price=Decimal("1.5"),
    )

    selected = _price(observation, [rate, negotiated], contract_version="contract-a")
    missing = _price(
        observation,
        [rate, negotiated],
        contract_version="contract-b",
    )

    assert selected.amount == Decimal("0.00015")
    assert selected.rate_card_id == "negotiated-rate"
    assert missing.status == EstimateStatus.MISSING_RATE
    assert missing.amount is None


def test_ambient_decimal_precision_does_not_change_estimate(observation, rate):
    precise_rate = replace(rate, unit_price=Decimal("3.14159265"))

    with localcontext() as context:
        context.prec = 2
        result = _price(observation, [precise_rate])

    assert result.amount == Decimal("0.000314159265")


def test_request_metric_uses_request_count(observation, rate):
    request_rate = replace(
        rate,
        pricing_metric=PricingMetric.REQUESTS,
        unit_quantity=Decimal(1),
        unit_price=Decimal("0.002"),
    )

    result = estimate_request_metric(
        observation, metric=PricingMetric.REQUESTS, rates=[request_rate], currency="USD"
    )

    assert result.quantity == 1
    assert result.amount == Decimal("0.002")


def test_rejects_aggregate_usage_under_request_pricing_policy(observation, rate):
    aggregate = replace(
        observation,
        observation_grain=ObservationGrain.HOUR,
        window_end=observation.window_start + timedelta(hours=1),
    )

    with pytest.raises(ValueError, match="request-level"):
        _price(aggregate, [rate])


@pytest.fixture
def text_rates(rate):
    output_rate = replace(
        rate,
        rate_card_id="synthetic-output-rate-v1",
        pricing_metric=PricingMetric.OUTPUT_TOKENS,
        unit_price=Decimal(15),
    )
    return rate, output_rate


def _request_price(
    observation,
    rates,
    required_metrics=(PricingMetric.INPUT_TOKENS, PricingMetric.OUTPUT_TOKENS),
    **kwargs,
):
    return estimate_request(
        observation,
        pricing_policy_id="synthetic-text-policy-v1",
        required_metrics=required_metrics,
        rates=rates,
        currency="USD",
        **kwargs,
    )


def test_request_estimate_combines_required_components(observation, text_rates):
    result = _request_price(observation, text_rates)

    assert result.status == RequestEstimateStatus.PRICED
    assert result.total_amount == Decimal("0.0006")
    assert result.pricing_policy_id == "synthetic-text-policy-v1"
    assert len(result.components) == 2
    assert all(component.status == EstimateStatus.PRICED for component in result.components)


def test_request_total_remains_unknown_when_quantity_is_missing(observation, text_rates):
    result = _request_price(
        replace(observation, output_tokens=None),
        text_rates,
    )
    components = {component.pricing_metric: component for component in result.components}

    assert result.status == RequestEstimateStatus.INCOMPLETE
    assert result.total_amount is None
    assert components[PricingMetric.INPUT_TOKENS].amount == Decimal("0.0003")
    assert components[PricingMetric.OUTPUT_TOKENS].status == EstimateStatus.MISSING_QUANTITY


def test_request_total_remains_unknown_when_rate_is_missing(observation, rate):
    result = _request_price(observation, [rate])

    assert result.status == RequestEstimateStatus.INCOMPLETE
    assert result.total_amount is None
    assert any(component.status == EstimateStatus.MISSING_RATE for component in result.components)


def test_request_total_remains_unknown_when_rate_is_ambiguous(observation, text_rates):
    another_output_rate = replace(
        text_rates[1],
        rate_card_id="another-output-rate",
    )

    result = _request_price(
        observation,
        [*text_rates, another_output_rate],
    )

    assert result.status == RequestEstimateStatus.INCOMPLETE
    assert result.total_amount is None
    assert any(component.status == EstimateStatus.AMBIGUOUS_RATE for component in result.components)


def test_required_unknown_cache_quantity_keeps_total_incomplete(observation, text_rates):
    cache_rate = replace(
        text_rates[0],
        rate_card_id="synthetic-cache-rate",
        pricing_metric=PricingMetric.CACHE_READ_TOKENS,
        unit_price=Decimal("0.3"),
    )

    result = _request_price(
        observation,
        [*text_rates, cache_rate],
        required_metrics=(
            PricingMetric.INPUT_TOKENS,
            PricingMetric.OUTPUT_TOKENS,
            PricingMetric.CACHE_READ_TOKENS,
        ),
    )

    assert result.status == RequestEstimateStatus.INCOMPLETE
    assert result.total_amount is None


def test_known_zero_components_produce_zero_total(observation, text_rates):
    result = _request_price(replace(observation, input_tokens=0, output_tokens=0), text_rates)

    assert result.status == RequestEstimateStatus.PRICED
    assert result.total_amount == Decimal(0)


@pytest.mark.parametrize(
    "metrics",
    [
        (),
        (PricingMetric.INPUT_TOKENS, PricingMetric.INPUT_TOKENS),
        ("input_tokens",),
    ],
    ids=["empty", "duplicate", "untyped"],
)
def test_rejects_invalid_required_metrics(observation, text_rates, metrics):
    with pytest.raises(ValueError, match="required_metrics"):
        _request_price(observation, text_rates, required_metrics=metrics)


def test_rate_generator_is_available_to_every_component(observation, text_rates):
    result = _request_price(observation, iter(text_rates))

    assert result.status == RequestEstimateStatus.PRICED
    assert result.total_amount == Decimal("0.0006")


def test_component_and_rate_order_do_not_change_request_estimate(observation, text_rates):
    first = _request_price(observation, text_rates)
    second = _request_price(
        observation,
        reversed(text_rates),
        required_metrics=(PricingMetric.OUTPUT_TOKENS, PricingMetric.INPUT_TOKENS),
    )

    assert first == second


def test_request_sum_uses_declared_decimal_precision(observation, text_rates):
    precise_rates = (
        replace(text_rates[0], unit_price=Decimal("3.14159265")),
        replace(text_rates[1], unit_price=Decimal("15.12345678")),
    )

    with localcontext() as context:
        context.prec = 2
        result = _request_price(observation, precise_rates)

    assert result.status == RequestEstimateStatus.PRICED
    assert result.total_amount == Decimal("0.0006166284006")


def test_request_estimate_preserves_contract_context(observation, text_rates):
    negotiated_rates = tuple(replace(rate, contract_version="contract-a") for rate in text_rates)

    result = _request_price(
        observation,
        negotiated_rates,
        contract_version="contract-a",
    )

    assert result.status == RequestEstimateStatus.PRICED
    assert result.contract_version == "contract-a"
    assert result.total_amount == Decimal("0.0006")
    assert all(component.contract_version == "contract-a" for component in result.components)
