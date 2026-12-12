"""Allocate billing charges under explicit ownership weights."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from ai_cost_intelligence.contracts.billing import BillingLine


@dataclass(frozen=True, kw_only=True)
class AllocationWeight:
    owner_id: str | None
    weight: Decimal

    def __post_init__(self) -> None:
        if self.owner_id is not None and (
            not isinstance(self.owner_id, str) or not self.owner_id.strip()
        ):
            raise ValueError("owner_id must be a non-empty string or None")

        if not isinstance(self.weight, Decimal) or not self.weight.is_finite() or self.weight < 0:
            raise ValueError("weight must be a finite nonnegative Decimal")


@dataclass(frozen=True, kw_only=True)
class AllocatedShare:
    owner_id: str
    amount: Decimal


@dataclass(frozen=True, kw_only=True)
class BillingAllocation:
    source_billing_line_id: str
    source_snapshot_id: str
    allocation_policy_id: str
    currency: str
    original_amount: Decimal
    monetary_unit: Decimal
    weights: tuple[AllocationWeight, ...]
    shares: tuple[AllocatedShare, ...]
    unallocated_amount: Decimal
    rounding_policy_id: str = "largest-remainder-owner-order-v1"


def _owner_order(row: AllocationWeight) -> tuple[bool, str]:
    return row.owner_id is None, row.owner_id or ""


def _units_to_decimal(unit_count: int, monetary_unit: Decimal) -> Decimal:
    """Construct an exact amount without using ambient Decimal precision."""
    parts = monetary_unit.as_tuple()
    exponent = parts.exponent
    assert isinstance(exponent, int)

    coefficient = int("".join(str(digit) for digit in parts.digits))
    scaled = unit_count * coefficient
    digits = tuple(int(digit) for digit in str(abs(scaled)))

    return Decimal((int(scaled < 0), digits, exponent))


def allocate_billing_line(
    line: BillingLine,
    *,
    allocation_policy_id: str,
    weights: Iterable[AllocationWeight],
    monetary_unit: Decimal,
) -> BillingAllocation:
    """Distribute a signed billing amount while preserving its exact total."""
    if not isinstance(line, BillingLine):
        raise TypeError("line must be a BillingLine")

    snapshot_id = line.export_snapshot_id
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise ValueError("allocation requires an export_snapshot_id")

    if not isinstance(allocation_policy_id, str) or not allocation_policy_id.strip():
        raise ValueError("allocation_policy_id must be a non-empty string")

    if (
        not isinstance(monetary_unit, Decimal)
        or not monetary_unit.is_finite()
        or monetary_unit <= 0
    ):
        raise ValueError("monetary_unit must be a finite positive Decimal")

    supplied = tuple(weights)
    if any(not isinstance(row, AllocationWeight) for row in supplied):
        raise TypeError("weights must contain AllocationWeight records")

    rows = tuple(sorted(supplied, key=_owner_order))
    owner_ids = tuple(row.owner_id for row in rows)
    if len(set(owner_ids)) != len(owner_ids):
        raise ValueError("weights must not contain duplicate owners")

    amount_in_units = Fraction(line.net_amount) / Fraction(monetary_unit)
    if amount_in_units.denominator != 1:
        raise ValueError("net_amount must be an exact multiple of monetary_unit")

    signed_units = amount_in_units.numerator
    total_weight = sum((Fraction(row.weight) for row in rows), Fraction(0))

    allocated_units = [0] * len(rows)
    unallocated_units = signed_units

    if total_weight > 0:
        quotas = tuple(abs(signed_units) * Fraction(row.weight) / total_weight for row in rows)
        allocated_units = [quota.numerator // quota.denominator for quota in quotas]
        remainders = tuple(
            quota - units for quota, units in zip(quotas, allocated_units, strict=True)
        )
        remaining_units = abs(signed_units) - sum(allocated_units)

        priority = sorted(
            range(len(rows)),
            key=lambda index: (-remainders[index], _owner_order(rows[index])),
        )
        for index in priority[:remaining_units]:
            allocated_units[index] += 1

        sign = -1 if signed_units < 0 else 1
        allocated_units = [sign * units for units in allocated_units]

        unallocated_units = sum(
            units for row, units in zip(rows, allocated_units, strict=True) if row.owner_id is None
        )

    shares = tuple(
        AllocatedShare(
            owner_id=row.owner_id,
            amount=_units_to_decimal(units, monetary_unit),
        )
        for row, units in zip(rows, allocated_units, strict=True)
        if row.owner_id is not None
    )

    return BillingAllocation(
        source_billing_line_id=line.billing_line_id,
        source_snapshot_id=snapshot_id,
        allocation_policy_id=allocation_policy_id,
        currency=line.currency,
        original_amount=line.net_amount,
        monetary_unit=monetary_unit,
        weights=rows,
        shares=shares,
        unallocated_amount=_units_to_decimal(unallocated_units, monetary_unit),
    )
