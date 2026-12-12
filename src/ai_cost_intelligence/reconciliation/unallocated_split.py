"""Split a bill's unallocated amounts by sign without hiding amounts that offset.

Unallocated credits can make a bill's unallocated total negative, or bring it to zero while
lines still carry unallocated money. The split sums the positive and negative line amounts
apart and requires them to add up to the total the allocation reported. It never divides an
amount between the reasons that left it unallocated.

It takes the lines of one existing allocation. Without a complete bill there is no
allocation, so there is nothing to split and the amounts are unknown, not zero.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import (
    MAX_EMAX,
    MAX_PREC,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    Inexact,
    InvalidOperation,
    localcontext,
)
from re import fullmatch

UNALLOCATED_SPLIT_POLICY_ID = "unallocated-sign-split-v1"

# Wide enough that addition never rounds, and trapping if anything would, so the ambient
# Decimal context cannot change a result.
_EXACT = Context(
    prec=MAX_PREC,
    rounding=ROUND_HALF_EVEN,
    Emax=MAX_EMAX,
    Emin=MIN_EMIN,
    traps=[InvalidOperation, Inexact],
)


@dataclass(frozen=True, kw_only=True)
class UnallocatedLine:
    """The unallocated part of one billing line, which is zero when none is left."""

    billing_line_id: str
    currency: str
    unallocated_amount: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.billing_line_id, str) or not self.billing_line_id.strip():
            raise ValueError("billing_line_id must be a non-empty string")
        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")
        if (
            not isinstance(self.unallocated_amount, Decimal)
            or not self.unallocated_amount.is_finite()
        ):
            raise ValueError("unallocated_amount must be a finite Decimal")


@dataclass(frozen=True, kw_only=True)
class UnallocatedSplit:
    currency: str
    positive_total: Decimal
    negative_total: Decimal
    total: Decimal
    positive_line_ids: tuple[str, ...]
    negative_line_ids: tuple[str, ...]
    zero_line_ids: tuple[str, ...]
    policy_id: str = UNALLOCATED_SPLIT_POLICY_ID


def _sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext(_EXACT):
        return sum(values, Decimal(0))


def split_unallocated(
    lines: Iterable[UnallocatedLine],
    *,
    currency: str,
    unallocated_total: Decimal,
) -> UnallocatedSplit:
    """Sum positive and negative unallocated amounts apart, exactly.

    `unallocated_total` is the total the allocation reported. Lines that do not add up to it
    are refused, as is a line in another currency.
    """
    if not isinstance(currency, str) or not fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("currency must contain three uppercase ASCII letters")
    if not isinstance(unallocated_total, Decimal) or not unallocated_total.is_finite():
        raise ValueError("unallocated_total must be a finite Decimal")

    rows = tuple(lines)
    if any(not isinstance(row, UnallocatedLine) for row in rows):
        raise TypeError("lines must contain UnallocatedLine records")
    if any(row.currency != currency for row in rows):
        raise ValueError("every line must be in the allocation's currency")
    identifiers = [row.billing_line_id for row in rows]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("lines contain duplicate billing_line_id values")

    rows = tuple(sorted(rows, key=lambda row: row.billing_line_id))
    positive = tuple(row for row in rows if row.unallocated_amount > 0)
    negative = tuple(row for row in rows if row.unallocated_amount < 0)
    positive_total = _sum(row.unallocated_amount for row in positive)
    negative_total = _sum(row.unallocated_amount for row in negative)
    total = _sum((positive_total, negative_total))
    if total != unallocated_total:
        raise ValueError("lines do not balance to the reported unallocated total")

    return UnallocatedSplit(
        currency=currency,
        positive_total=positive_total,
        negative_total=negative_total,
        total=total,
        positive_line_ids=tuple(row.billing_line_id for row in positive),
        negative_line_ids=tuple(row.billing_line_id for row in negative),
        zero_line_ids=tuple(row.billing_line_id for row in rows if row.unallocated_amount == 0),
    )
