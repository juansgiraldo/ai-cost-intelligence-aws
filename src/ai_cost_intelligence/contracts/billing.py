"""Provider billing evidence with explicit financial semantics."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from re import fullmatch

from ai_cost_intelligence.contracts.lineage import RawLineage


class ChargeType(StrEnum):
    VARIABLE_USAGE = "variable_usage"
    PROVISIONED_CAPACITY = "provisioned_capacity"
    FEE = "fee"
    TAX = "tax"
    CREDIT = "credit"
    DISCOUNT = "discount"
    ADJUSTMENT = "adjustment"
    OTHER = "other"


class BillingStatus(StrEnum):
    PROVISIONAL = "provisional"
    FINAL = "final"
    ADJUSTED = "adjusted"


@dataclass(frozen=True, kw_only=True)
class BillingLine:
    """One canonical billing line preserving the provider's grain."""

    billing_line_id: str
    billing_period_start: datetime
    billing_period_end: datetime
    provider: str
    charge_type: ChargeType
    net_amount: Decimal
    currency: str
    billing_status: BillingStatus
    lineage: RawLineage
    normalized_at: datetime

    export_snapshot_id: str | None = None
    usage_start: datetime | None = None
    usage_end: datetime | None = None

    channel: str | None = None
    source_account_id: str | None = None
    source_project_id: str | None = None
    source_region: str | None = None
    resource_id: str | None = None
    operation: str | None = None
    usage_type: str | None = None
    line_item_type: str | None = None
    service_tier: str | None = None
    routing_type: str | None = None

    invoice_id: str | None = None
    provider_line_item_id: str | None = None
    provider_sku: str | None = None
    provider_model_id: str | None = None
    canonical_model_id: str | None = None
    model_channel_id: str | None = None

    usage_quantity: Decimal | None = None
    usage_unit: str | None = None
    unblended_cost: Decimal | None = None
    net_unblended_cost: Decimal | None = None
    cost_allocation_tags_json: str | None = None

    gross_amount: Decimal | None = None
    discount_amount: Decimal | None = None
    credit_amount: Decimal | None = None
    tax_amount: Decimal | None = None

    source_record_id: str | None = None
    source_lineage_ref: str | None = None

    def __post_init__(self) -> None:
        for name in ("billing_line_id", "provider"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise TypeError(f"{name} must be a non-empty string")

        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")

        if not isinstance(self.charge_type, ChargeType):
            raise TypeError("charge_type must be a ChargeType")

        if not isinstance(self.billing_status, BillingStatus):
            raise TypeError("billing_status must be a BillingStatus")

        if not isinstance(self.lineage, RawLineage):
            raise TypeError("lineage must be a RawLineage")

        for name in ("billing_period_start", "billing_period_end", "normalized_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware datetime")

        for name in ("usage_start", "usage_end"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, datetime) or value.utcoffset() is None):
                raise ValueError(f"{name} must be a timezone-aware datetime")

        if self.billing_period_end <= self.billing_period_start:
            raise ValueError("billing_period_end must follow billing_period_start")

        if (
            self.usage_start is not None
            and self.usage_end is not None
            and self.usage_end < self.usage_start
        ):
            raise ValueError("usage_end must not precede usage_start")

        for name in (
            "net_amount",
            "gross_amount",
            "discount_amount",
            "credit_amount",
            "tax_amount",
            "unblended_cost",
            "net_unblended_cost",
            "usage_quantity",
        ):
            value = getattr(self, name)
            if value is None and name != "net_amount":
                continue
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ValueError(f"{name} must be a finite Decimal")
