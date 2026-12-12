"""The two calculations the analyst makes itself: count differences and orderings.

Neither touches money. A count difference subtracts two whole numbers that two usage
sources state for one request. An ordering says which of two known values is greater, and a
variance label says whether a variance is zero, nonzero within tolerance, or outside it.
Both are exact: integers are subtracted as integers, and Decimals are compared, never
rounded, so a variance of 0.0000000003 is never labelled zero.

Two amounts that rest on bills are ordered only when their bills' amount bases are
established and equal, the rule the bill difference applies to two bills.
"""

from decimal import Decimal
from enum import StrEnum

from ai_cost_intelligence.reconciliation.revision_difference import (
    AmountBasis,
    NotComparableReason,
)

__all__ = [
    "FACT_RELATION_POLICY_ID",
    "TOKEN_DIFFERENCE_POLICY_ID",
    "Relation",
    "VarianceLabel",
    "amount_basis_conflict",
    "relate",
    "source_difference",
    "variance_label",
]

TOKEN_DIFFERENCE_POLICY_ID = "token-difference-v1"
FACT_RELATION_POLICY_ID = "fact-relation-v1"


class Relation(StrEnum):
    GREATER = "greater"
    LESS = "less"
    EQUAL = "equal"


class VarianceLabel(StrEnum):
    ZERO = "zero"
    NONZERO_WITHIN_TOLERANCE = "nonzero_within_tolerance"
    OUTSIDE_TOLERANCE = "outside_tolerance"


def _whole(value: object, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise TypeError(f"{name} must be an integer or None")
    return value


def source_difference(gateway: int | None, provider: int | None) -> int | None:
    """The gateway's count minus the provider's, or None when either side is unknown."""
    after, before = _whole(gateway, "gateway"), _whole(provider, "provider")
    if after is None or before is None:
        return None
    return after - before


def relate(left: Decimal | int, right: Decimal | int) -> Relation:
    """How the left value compares with the right one, exactly."""
    for name, value in (("left", left), ("right", right)):
        if isinstance(value, bool) or not isinstance(value, Decimal | int):
            raise TypeError(f"{name} must be a Decimal or an integer")
        if isinstance(value, Decimal) and not value.is_finite():
            raise ValueError(f"{name} must be finite")
    if left > right:
        return Relation.GREATER
    if left < right:
        return Relation.LESS
    return Relation.EQUAL


_NOT_ESTABLISHED = NotComparableReason.BASIS_NOT_ESTABLISHED
_DIFFERS = NotComparableReason.BASIS_DIFFERS


def amount_basis_conflict(left: str | None, right: str | None) -> NotComparableReason | None:
    """Why two amounts' bases keep them from being ordered, or None when nothing does.

    Each side is an amount's basis: None for an amount that rests on no bill, otherwise an
    `AmountBasis` value, `basis_not_established` or `basis_differs`. Two amounts that rest on
    no bill have no conflict. Otherwise both bases must be established and equal: a basis
    that is not established establishes nothing, even when the other one is not either.
    """
    for value in (left, right):
        if value is not None and value not in (*AmountBasis, _NOT_ESTABLISHED, _DIFFERS):
            raise ValueError(f"{value!r} is not an amount basis")
    if left is None and right is None:
        return None
    if _DIFFERS in (left, right):
        return _DIFFERS
    if left is None or right is None or _NOT_ESTABLISHED in (left, right):
        return _NOT_ESTABLISHED
    return None if left == right else _DIFFERS


def variance_label(amount: Decimal | None, status: str | None) -> VarianceLabel | None:
    """The label of a period variance, from its exact amount and the engine's status.

    `status` is the comparison status the engine stored, `matched` or `variance`. A variance
    is zero only when its amount is exactly zero. None means that there is no comparison.
    """
    if amount is None or status is None:
        return None
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise ValueError("amount must be a finite Decimal")
    if amount == 0:
        return VarianceLabel.ZERO
    if status == "matched":
        return VarianceLabel.NONZERO_WITHIN_TOLERANCE
    if status == "variance":
        return VarianceLabel.OUTSIDE_TOLERANCE
    raise ValueError(f"{status!r} is not a comparison status")
