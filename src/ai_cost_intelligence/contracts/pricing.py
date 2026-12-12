"""Commercial rates used to estimate usage economics."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from re import fullmatch


class PricingMetric(StrEnum):
    INPUT_TOKENS = "input_tokens"
    OUTPUT_TOKENS = "output_tokens"
    CACHE_READ_TOKENS = "cache_read_tokens"
    CACHE_WRITE_TOKENS = "cache_write_tokens"
    REQUESTS = "requests"


RATE_DIMENSIONS = {
    "model_channel_id",
    "source_region",
    "operation",
    "usage_type",
    "service_tier",
    "routing_type",
    "pricing_dimension",
}


@dataclass(frozen=True, kw_only=True)
class UsageRate:
    """An effective-dated, model-specific usage or request rate."""

    rate_card_id: str
    provider: str
    channel: str
    canonical_model_id: str
    pricing_metric: PricingMetric
    unit_quantity: Decimal
    unit_price: Decimal
    currency: str
    effective_from: datetime

    effective_to: datetime | None = None
    is_active: bool = True

    model_channel_id: str | None = None
    source_region: str | None = None
    operation: str | None = None
    usage_type: str | None = None
    service_tier: str | None = None
    routing_type: str | None = None
    pricing_dimension: str | None = None

    pricing_source: str | None = None
    contract_version: str | None = None

    def __post_init__(self) -> None:
        for name in ("rate_card_id", "provider", "channel", "canonical_model_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        if not isinstance(self.pricing_metric, PricingMetric):
            raise TypeError("pricing metric must be a PricingMetric")

        if (
            not isinstance(self.unit_quantity, Decimal)
            or not self.unit_quantity.is_finite()
            or self.unit_quantity <= 0
        ):
            raise ValueError("unit_quantity must be a positive finite Decimal")

        if (
            not isinstance(self.unit_price, Decimal)
            or not self.unit_price.is_finite()
            or self.unit_price < 0
        ):
            raise ValueError("unit_price must be a non-negative finite Decimal")

        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")

        if not isinstance(self.is_active, bool):
            raise TypeError("is_active must be a boolean")

        for name in ("effective_from", "effective_to"):
            value = getattr(self, name)
            if value is None and name == "effective_to":
                continue
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware datetime")

        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must follow effective_from")

        for name in RATE_DIMENSIONS:
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} must be a non-empty string or None")


class EstimateStatus(StrEnum):
    PRICED = "priced"
    MISSING_QUANTITY = "missing_quantity"
    MISSING_RATE = "missing_rate"
    AMBIGUOUS_RATE = "ambiguous_rate"


@dataclass(frozen=True, kw_only=True)
class MetricEstimate:
    usage_observation_id: str
    pricing_metric: PricingMetric
    currency: str
    contract_version: str | None
    quantity: int | None
    status: EstimateStatus
    amount: Decimal | None = None
    rate_card_id: str | None = None
    candidate_rate_ids: tuple[str, ...] = ()
    arithmetic_policy: str = "decimal50-half-even-v1"


class RequestEstimateStatus(StrEnum):
    PRICED = "priced"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, kw_only=True)
class RequestEstimate:
    usage_observation_id: str
    pricing_policy_id: str
    required_metrics: tuple[PricingMetric, ...]
    currency: str
    contract_version: str | None
    components: tuple[MetricEstimate, ...]
    status: RequestEstimateStatus
    total_amount: Decimal | None = None
    arithmetic_policy: str = "decimal50-half-even-v1"
