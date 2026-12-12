"""Build source-backed financial breakdowns without hiding residual differences."""

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from ai_cost_intelligence.contracts.billing import BillingLine, ChargeType
from ai_cost_intelligence.contracts.reconciliation import (
    ComparisonStatus,
    ScopedCost,
)
from ai_cost_intelligence.reconciliation.comparison import compare_costs
from ai_cost_intelligence.reconciliation.consolidation import ConsolidationStatus
from ai_cost_intelligence.reconciliation.period import PeriodReconciliation, PeriodStatus

_IDENTIFIED_TYPES = frozenset(
    {
        ChargeType.PROVISIONED_CAPACITY,
        ChargeType.FEE,
        ChargeType.TAX,
        ChargeType.CREDIT,
        ChargeType.DISCOUNT,
        ChargeType.ADJUSTMENT,
    }
)


@dataclass(frozen=True, kw_only=True)
class CostBridge:
    period: PeriodReconciliation
    identified_charges: tuple[BillingLine, ...]
    unclassified_charges: tuple[BillingLine, ...]
    identified_amount: Decimal
    unclassified_amount: Decimal
    usage_difference: Decimal | None = None
    total_difference: Decimal | None = None
    residual_amount: Decimal | None = None
    usage_within_tolerance: bool | None = None
    requires_review: bool = True
    policy_id: str = "provider-charge-bridge-v1"


def _source_identified(line: BillingLine) -> bool:
    native_type = line.line_item_type
    return (
        line.charge_type in _IDENTIFIED_TYPES
        and isinstance(native_type, str)
        and bool(native_type.strip())
    )


def _validated_other_charges(
    period: PeriodReconciliation,
) -> tuple[BillingLine, ...]:
    scope = period.key.scope
    if (
        period.key.dimensions
        or period.key.window_start != scope.billing_period_start
        or period.key.window_end != scope.billing_period_end
    ):
        raise ValueError("this bridge requires account-period grain")

    rows = tuple(sorted(period.other_charges, key=lambda row: row.billing_line_id))
    identifiers = tuple(row.billing_line_id for row in rows)

    if len(set(identifiers)) != len(identifiers):
        raise ValueError("other charges contain duplicate billing line IDs")

    if set(identifiers).intersection(period.usage_charge_ids):
        raise ValueError("a billing line cannot be both usage and another charge")

    expected_scope = (
        scope.provider,
        scope.channel,
        scope.source_account_id,
        scope.billing_period_start,
        scope.billing_period_end,
    )
    for line in rows:
        actual_scope = (
            line.provider,
            line.channel,
            line.source_account_id,
            line.billing_period_start,
            line.billing_period_end,
        )
        if actual_scope != expected_scope:
            raise ValueError("charge evidence does not match the financial scope")

        if (
            line.export_snapshot_id != period.snapshot_id
            or line.currency != period.key.currency
            or line.charge_type == ChargeType.VARIABLE_USAGE
        ):
            raise ValueError("other charge evidence has inconsistent membership")

    return rows


def build_cost_bridge(period: PeriodReconciliation) -> CostBridge:
    """Bridge estimated usage to the bill without hiding unresolved components."""
    rows = _validated_other_charges(period)
    identified = tuple(row for row in rows if _source_identified(row))
    unclassified = tuple(row for row in rows if not _source_identified(row))

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        identified_amount = sum(
            (row.net_amount for row in identified),
            Decimal(0),
        )
        unclassified_amount = sum(
            (row.net_amount for row in unclassified),
            Decimal(0),
        )

        if (
            period.actual_usage_cost + identified_amount + unclassified_amount
            != period.actual_total_cost
        ):
            raise ValueError("billing components do not balance to the total bill")

    result = CostBridge(
        period=period,
        identified_charges=identified,
        unclassified_charges=unclassified,
        identified_amount=identified_amount,
        unclassified_amount=unclassified_amount,
    )

    expected = period.estimated_cost
    original_comparison = period.comparison
    if (
        expected is None
        or original_comparison is None
        or not period.usage_complete
        or period.consolidation.has_unresolved
        or period.status
        in (
            PeriodStatus.INCOMPLETE_USAGE,
            PeriodStatus.INCOMPLETE_PRICING,
        )
    ):
        return result

    verified = compare_costs(
        ScopedCost(key=period.key, amount=expected),
        ScopedCost(key=period.key, amount=period.actual_usage_cost),
        absolute_tolerance=original_comparison.absolute_tolerance,
        relative_tolerance=original_comparison.relative_tolerance,
    )
    if verified != original_comparison:
        raise ValueError("period comparison is inconsistent with its amounts or key")

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        usage_difference = verified.variance_amount
        total_difference = period.actual_total_cost - expected
        residual = total_difference - identified_amount

        if total_difference != (identified_amount + unclassified_amount + usage_difference):
            raise ValueError("variance bridge does not balance")

    usage_matched = verified.status == ComparisonStatus.MATCHED
    return replace(
        result,
        usage_difference=usage_difference,
        total_difference=total_difference,
        residual_amount=residual,
        usage_within_tolerance=usage_matched,
        requires_review=(
            period.status != PeriodStatus.COMPARED
            or not usage_matched
            or any(row.net_amount != 0 for row in unclassified)
            or any(
                group.status == ConsolidationStatus.DISCREPANCY
                for group in period.consolidation.groups
            )
        ),
    )
