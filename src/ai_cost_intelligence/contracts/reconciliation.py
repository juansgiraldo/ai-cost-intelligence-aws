"""Shared financial groups and deterministic cost-comparison results."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from re import fullmatch

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope


@dataclass(frozen=True, kw_only=True)
class ReconciliationKey:
    policy_id: str
    scope: BillingScope
    window_start: datetime
    window_end: datetime
    currency: str
    dimensions: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.policy_id, str) or not self.policy_id.strip():
            raise ValueError("policy_id must be a non-empty string")

        if not isinstance(self.scope, BillingScope):
            raise TypeError("scope must be a BillingScope")

        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")

        for timestamp_name, timestamp in (
            ("window_start", self.window_start),
            ("window_end", self.window_end),
        ):
            if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
                raise ValueError(f"{timestamp_name} must be a timezone-aware datetime")

        if self.window_end <= self.window_start:
            raise ValueError("window_end must follow window_start")

        if not isinstance(self.dimensions, tuple):
            raise TypeError("dimensions must be a tuple of name/value pairs")

        names: list[str] = []
        for pair in self.dimensions:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("dimensions must contain name/value tuples")

            dimension_name, dimension_value = pair
            if any(
                not isinstance(part, str) or not part.strip()
                for part in (dimension_name, dimension_value)
            ):
                raise ValueError("dimension names and values must be non-empty strings")
            names.append(dimension_name)

        if len(set(names)) != len(names):
            raise ValueError("dimension names must not be duplicated")

        object.__setattr__(self, "dimensions", tuple(sorted(self.dimensions)))


@dataclass(frozen=True, kw_only=True)
class ScopedCost:
    key: ReconciliationKey
    amount: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.key, ReconciliationKey):
            raise TypeError("key must be a ReconciliationKey")
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise ValueError("amount must be a finite Decimal")


class ComparisonStatus(StrEnum):
    MATCHED = "matched"
    VARIANCE = "variance"


@dataclass(frozen=True, kw_only=True)
class CostComparison:
    key: ReconciliationKey
    estimated_cost: Decimal
    actual_billed_cost: Decimal
    variance_amount: Decimal
    variance_percent: Decimal | None
    absolute_tolerance: Decimal
    relative_tolerance: Decimal
    status: ComparisonStatus
    arithmetic_policy: str = "decimal50-half-even-v1"
