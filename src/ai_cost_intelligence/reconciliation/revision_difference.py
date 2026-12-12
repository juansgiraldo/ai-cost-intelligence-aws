"""Calculate the exact difference between two complete bills of one billing scope.

Only complete bills have totals. In a complete bill a charge group without lines is known
to be absent, so it is not present and its total is exactly zero. A bill that is missing or
incomplete has unknown totals, and nothing is compared with it.

Charges are grouped by charge type and by charge key, and line identities are never matched
between bills. A key found in one bill only means that the other bill holds no line of that
grain. It is not evidence that a charge was cancelled or newly incurred, because a bill can
split, group or re-date its rows.
"""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, fields
from datetime import UTC, datetime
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
from enum import StrEnum
from re import fullmatch
from typing import TypeVar

from ai_cost_intelligence.contracts.billing import ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.scenario.declarations import CUR_BEDROCK_PROFILE, CUR_DELIVERY_PROFILE

REVISION_DIFFERENCE_POLICY_ID = "billing-revision-difference-v1"

K = TypeVar("K", bound=Hashable)

# Wide enough that addition never rounds, and trapping if anything would, so the ambient
# Decimal context cannot change a result.
_EXACT = Context(
    prec=MAX_PREC,
    rounding=ROUND_HALF_EVEN,
    Emax=MAX_EMAX,
    Emin=MIN_EMIN,
    traps=[InvalidOperation, Inexact],
)


class AmountBasis(StrEnum):
    """Which source cost a bill's amounts are."""

    NET_UNBLENDED_COST = "net_unblended_cost"
    UNBLENDED_COST = "unblended_cost"
    NET_ELSE_UNBLENDED_PER_ROW = "net_else_unblended_per_row"


class NotComparableReason(StrEnum):
    """Why two bills have no difference."""

    EARLIER_BILL_MISSING = "earlier_bill_missing"
    LATER_BILL_MISSING = "later_bill_missing"
    EARLIER_BILL_INCOMPLETE = "earlier_bill_incomplete"
    LATER_BILL_INCOMPLETE = "later_bill_incomplete"
    CURRENCY_DIFFERS = "currency_differs"
    BASIS_NOT_ESTABLISHED = "basis_not_established"
    BASIS_DIFFERS = "basis_differs"


class ChargePresence(StrEnum):
    """Which bill holds lines of a charge group. It says nothing about why."""

    IN_BOTH = "in_both"
    ONLY_IN_EARLIER = "only_in_earlier"
    ONLY_IN_LATER = "only_in_later"


def amount_basis(profile: str, stated_basis: str | None) -> AmountBasis | None:
    """The basis that a billing profile and a revision's stated cost basis establish.

    A delivered revision states its basis. The synthetic profile fixes one rule for every
    row, its net cost when stated and otherwise its unblended cost, so the profile itself
    establishes the basis. None means that no basis is established.
    """
    if profile == CUR_BEDROCK_PROFILE:
        if stated_basis is not None:
            raise ValueError(f"profile {profile!r} fixes its own basis and states none")
        return AmountBasis.NET_ELSE_UNBLENDED_PER_ROW
    if profile == CUR_DELIVERY_PROFILE and stated_basis is not None:
        basis = AmountBasis(stated_basis)
        if basis == AmountBasis.NET_ELSE_UNBLENDED_PER_ROW:
            raise ValueError(f"{stated_basis!r} is not a basis of profile {profile!r}")
        return basis
    return None


@dataclass(frozen=True, kw_only=True)
class ChargeKey:
    """The structured grain that groups charges. It is not unique within a bill."""

    line_item_type: str | None
    currency: str
    usage_start: datetime | None
    usage_end: datetime | None
    usage_type: str | None
    operation: str | None
    resource_id: str | None
    source_region: str | None
    usage_unit: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")

        for name in ("usage_start", "usage_end"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware datetime or None")
            object.__setattr__(self, name, value.astimezone(UTC))

        for name in (
            "line_item_type",
            "usage_type",
            "operation",
            "resource_id",
            "source_region",
            "usage_unit",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or None")


@dataclass(frozen=True, kw_only=True)
class BilledCharge:
    """One billing line, reduced to what a difference needs."""

    billing_line_id: str
    charge_type: ChargeType
    key: ChargeKey
    net_amount: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.billing_line_id, str) or not self.billing_line_id.strip():
            raise ValueError("billing_line_id must be a non-empty string")
        if not isinstance(self.charge_type, ChargeType):
            raise TypeError("charge_type must be a ChargeType")
        if not isinstance(self.key, ChargeKey):
            raise TypeError("key must be a ChargeKey")
        if not isinstance(self.net_amount, Decimal) or not self.net_amount.is_finite():
            raise ValueError("net_amount must be a finite Decimal")


@dataclass(frozen=True, kw_only=True)
class Bill:
    """One billing revision's charges. The charges of an incomplete bill are never totalled."""

    revision_id: str
    scope: BillingScope
    currency: str
    basis: AmountBasis | None
    is_complete: bool
    charges: tuple[BilledCharge, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or not self.revision_id.strip():
            raise ValueError("revision_id must be a non-empty string")
        if not isinstance(self.scope, BillingScope):
            raise TypeError("scope must be a BillingScope")
        if not isinstance(self.currency, str) or not fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("currency must contain three uppercase ASCII letters")
        if self.basis is not None and not isinstance(self.basis, AmountBasis):
            raise TypeError("basis must be an AmountBasis or None")
        if not isinstance(self.is_complete, bool):
            raise TypeError("is_complete must be a boolean")
        if not isinstance(self.charges, tuple) or any(
            not isinstance(row, BilledCharge) for row in self.charges
        ):
            raise TypeError("charges must be a tuple of BilledCharge records")
        if any(row.key.currency != self.currency for row in self.charges):
            raise ValueError("every charge must be in the bill's currency")
        identifiers = [row.billing_line_id for row in self.charges]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("bill contains duplicate billing_line_id values")


@dataclass(frozen=True, kw_only=True)
class GroupSide:
    """One complete bill's part of a charge group. An absent group totals exactly zero."""

    present: bool
    total: Decimal
    billing_line_ids: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class _Group:
    earlier: GroupSide
    later: GroupSide
    difference: Decimal | None

    @property
    def presence(self) -> ChargePresence:
        if self.earlier.present and self.later.present:
            return ChargePresence.IN_BOTH
        if self.earlier.present:
            return ChargePresence.ONLY_IN_EARLIER
        return ChargePresence.ONLY_IN_LATER


@dataclass(frozen=True, kw_only=True)
class ChargeTypeDifference(_Group):
    charge_type: ChargeType


@dataclass(frozen=True, kw_only=True)
class ChargeKeyDifference(_Group):
    key: ChargeKey


@dataclass(frozen=True, kw_only=True)
class RevisionDifference:
    """The later bill minus the earlier one, or why there is no difference.

    A total is None when its bill is missing or incomplete, and the groups are then empty.
    When both bills are complete but not comparable, the totals and groups are kept and
    every difference is None.
    """

    earlier_revision_id: str | None
    later_revision_id: str | None
    earlier_currency: str | None
    later_currency: str | None
    earlier_basis: AmountBasis | None
    later_basis: AmountBasis | None
    earlier_total: Decimal | None
    later_total: Decimal | None
    difference: Decimal | None
    not_comparable_reasons: tuple[NotComparableReason, ...]
    by_charge_type: tuple[ChargeTypeDifference, ...]
    by_charge_key: tuple[ChargeKeyDifference, ...]
    policy_id: str = REVISION_DIFFERENCE_POLICY_ID

    @property
    def comparable(self) -> bool:
        return not self.not_comparable_reasons


def _sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext(_EXACT):
        return sum(values, Decimal(0))


def _subtract(later: Decimal, earlier: Decimal) -> Decimal:
    with localcontext(_EXACT):
        return later - earlier


def _reasons(earlier: Bill | None, later: Bill | None) -> tuple[NotComparableReason, ...]:
    reasons: list[NotComparableReason] = []
    if earlier is None:
        reasons.append(NotComparableReason.EARLIER_BILL_MISSING)
    elif not earlier.is_complete:
        reasons.append(NotComparableReason.EARLIER_BILL_INCOMPLETE)
    if later is None:
        reasons.append(NotComparableReason.LATER_BILL_MISSING)
    elif not later.is_complete:
        reasons.append(NotComparableReason.LATER_BILL_INCOMPLETE)

    if earlier is not None and later is not None:
        if earlier.currency != later.currency:
            reasons.append(NotComparableReason.CURRENCY_DIFFERS)
        if earlier.basis is None or later.basis is None:
            reasons.append(NotComparableReason.BASIS_NOT_ESTABLISHED)
        elif earlier.basis != later.basis:
            reasons.append(NotComparableReason.BASIS_DIFFERS)
    return tuple(reasons)


def _side(charges: Iterable[BilledCharge]) -> GroupSide:
    rows = tuple(charges)
    return GroupSide(
        present=bool(rows),
        total=_sum(row.net_amount for row in rows),
        billing_line_ids=tuple(sorted(row.billing_line_id for row in rows)),
    )


def _grouped(
    charges: Iterable[BilledCharge], of: Callable[[BilledCharge], K]
) -> dict[K, list[BilledCharge]]:
    groups: dict[K, list[BilledCharge]] = {}
    for row in charges:
        groups.setdefault(of(row), []).append(row)
    return groups


def _sides(
    earlier: Bill, later: Bill, of: Callable[[BilledCharge], K]
) -> dict[K, tuple[GroupSide, GroupSide]]:
    before, after = _grouped(earlier.charges, of), _grouped(later.charges, of)
    return {
        value: (_side(before.get(value, ())), _side(after.get(value, ())))
        for value in {*before, *after}
    }


def _key_order(key: ChargeKey) -> tuple[tuple[bool, str], ...]:
    values = [getattr(key, field.name) for field in fields(key)]
    return tuple(
        (value is None, value.isoformat() if isinstance(value, datetime) else value or "")
        for value in values
    )


def _check_conservation(result: RevisionDifference) -> None:
    """Require both groupings to account for both totals and for the whole difference."""
    for groups in (result.by_charge_type, result.by_charge_key):
        if (
            _sum(row.earlier.total for row in groups) != result.earlier_total
            or _sum(row.later.total for row in groups) != result.later_total
        ):
            raise ValueError("charge groups do not balance to the bill totals")
        if result.difference is not None and (
            _sum(row.difference for row in groups if row.difference is not None)
            != result.difference
        ):
            raise ValueError("charge group differences do not balance to the difference")


def compare_bills(earlier: Bill | None, later: Bill | None) -> RevisionDifference:
    """Compare two bills of one scope, where None means that the bill is missing."""
    for name, bill in (("earlier", earlier), ("later", later)):
        if bill is not None and not isinstance(bill, Bill):
            raise TypeError(f"{name} must be a Bill or None")
    if earlier is not None and later is not None and earlier.scope != later.scope:
        raise ValueError("both bills must have the same billing scope")

    reasons = _reasons(earlier, later)
    comparable = not reasons

    def difference(before: Decimal, after: Decimal) -> Decimal | None:
        return _subtract(after, before) if comparable else None

    def total(bill: Bill | None) -> Decimal | None:
        if bill is None or not bill.is_complete:
            return None
        return _sum(row.net_amount for row in bill.charges)

    earlier_total, later_total = total(earlier), total(later)

    by_type: tuple[ChargeTypeDifference, ...] = ()
    by_key: tuple[ChargeKeyDifference, ...] = ()
    if earlier_total is not None and later_total is not None:
        assert earlier is not None and later is not None
        types = _sides(earlier, later, lambda row: row.charge_type)
        by_type = tuple(
            ChargeTypeDifference(
                charge_type=value,
                earlier=before,
                later=after,
                difference=difference(before.total, after.total),
            )
            for value, (before, after) in sorted(types.items(), key=lambda item: item[0].value)
        )
        keys = _sides(earlier, later, lambda row: row.key)
        by_key = tuple(
            ChargeKeyDifference(
                key=value,
                earlier=before,
                later=after,
                difference=difference(before.total, after.total),
            )
            for value, (before, after) in sorted(keys.items(), key=lambda item: _key_order(item[0]))
        )

    result = RevisionDifference(
        earlier_revision_id=None if earlier is None else earlier.revision_id,
        later_revision_id=None if later is None else later.revision_id,
        earlier_currency=None if earlier is None else earlier.currency,
        later_currency=None if later is None else later.currency,
        earlier_basis=None if earlier is None else earlier.basis,
        later_basis=None if later is None else later.basis,
        earlier_total=earlier_total,
        later_total=later_total,
        difference=(
            None
            if earlier_total is None or later_total is None
            else difference(earlier_total, later_total)
        ),
        not_comparable_reasons=reasons,
        by_charge_type=by_type,
        by_charge_key=by_key,
    )
    if earlier_total is not None and later_total is not None:
        _check_conservation(result)
    return result
