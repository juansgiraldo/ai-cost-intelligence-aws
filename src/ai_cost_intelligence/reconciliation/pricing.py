"""Estimate one declared usage metric using an applicable commercial rate."""

from collections.abc import Iterable
from dataclasses import replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from re import fullmatch

from ai_cost_intelligence.contracts.pricing import (
    RATE_DIMENSIONS,
    EstimateStatus,
    MetricEstimate,
    PricingMetric,
    RequestEstimate,
    RequestEstimateStatus,
    UsageRate,
)
from ai_cost_intelligence.contracts.usage import ObservationGrain, UsageObservation


def estimate_request_metric(
    observation: UsageObservation,
    *,
    metric: PricingMetric,
    rates: Iterable[UsageRate],
    currency: str,
    contract_version: str | None = None,
) -> MetricEstimate:
    """Price a primary request observation at its event time."""
    if observation.observation_grain != ObservationGrain.REQUEST:
        raise ValueError("this pricing policy requires request-level usage")

    if not isinstance(metric, PricingMetric):
        raise TypeError("metric must be a PricingMetric")

    if not isinstance(currency, str) or not fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("currency must contain three uppercase ASCII letters")

    if contract_version is not None and (
        not isinstance(contract_version, str) or not contract_version.strip()
    ):
        raise ValueError("contract_version must be a non-empty string or None")

    field = "request_count" if metric == PricingMetric.REQUESTS else metric.value
    quantity = getattr(observation, field)

    estimate = MetricEstimate(
        usage_observation_id=observation.usage_observation_id,
        pricing_metric=metric,
        currency=currency,
        contract_version=contract_version,
        quantity=quantity,
        status=(
            EstimateStatus.MISSING_QUANTITY if quantity is None else EstimateStatus.MISSING_RATE
        ),
    )

    if quantity is None:
        return estimate

    event_time = observation.window_start
    candidates = [
        rate
        for rate in rates
        if rate.is_active
        and rate.provider == observation.provider
        and rate.channel == observation.channel
        and rate.canonical_model_id == observation.canonical_model_id
        and rate.pricing_metric == metric
        and rate.currency == currency
        and rate.contract_version == contract_version
        and rate.effective_from <= event_time
        and (rate.effective_to is None or event_time < rate.effective_to)
        and all(
            getattr(rate, name) is None or getattr(rate, name) == getattr(observation, name)
            for name in RATE_DIMENSIONS
        )
    ]

    if not candidates:
        return estimate

    candidate_ids = tuple(sorted(rate.rate_card_id for rate in candidates))
    if len(candidates) > 1:
        return replace(
            estimate,
            status=EstimateStatus.AMBIGUOUS_RATE,
            candidate_rate_ids=candidate_ids,
        )

    rate = candidates[0]
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        amount = Decimal(quantity) * rate.unit_price / rate.unit_quantity

    return replace(
        estimate,
        status=EstimateStatus.PRICED,
        amount=amount,
        rate_card_id=rate.rate_card_id,
        candidate_rate_ids=candidate_ids,
    )


def estimate_request(
    observation: UsageObservation,
    *,
    pricing_policy_id: str,
    required_metrics: Iterable[PricingMetric],
    rates: Iterable[UsageRate],
    currency: str,
    contract_version: str | None = None,
) -> RequestEstimate:
    """Price every required component and expose incomplete totals."""
    if not isinstance(pricing_policy_id, str) or not pricing_policy_id.strip():
        raise ValueError("pricing_policy_id must be a non-empty string")

    metrics = tuple(required_metrics)
    if not metrics or any(not isinstance(metric, PricingMetric) for metric in metrics):
        raise ValueError("required_metrics must contain PricingMetric values")

    if len(set(metrics)) != len(metrics):
        raise ValueError("required_metrics must not contain duplicates")

    metrics = tuple(sorted(metrics, key=lambda metric: metric.value))
    rate_rows = tuple(rates)

    components = tuple(
        estimate_request_metric(
            observation,
            metric=metric,
            rates=rate_rows,
            currency=currency,
            contract_version=contract_version,
        )
        for metric in metrics
    )

    result = RequestEstimate(
        usage_observation_id=observation.usage_observation_id,
        pricing_policy_id=pricing_policy_id,
        required_metrics=metrics,
        currency=currency,
        contract_version=contract_version,
        components=components,
        status=RequestEstimateStatus.INCOMPLETE,
    )

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        total = Decimal(0)
        for component in components:
            if component.status != EstimateStatus.PRICED or component.amount is None:
                return result
            total += component.amount

    return replace(
        result,
        status=RequestEstimateStatus.PRICED,
        total_amount=total,
    )
