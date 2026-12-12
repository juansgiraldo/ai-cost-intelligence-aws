"""Compare known costs only when their reconciliation keys agree."""

from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from ai_cost_intelligence.contracts.reconciliation import (
    ComparisonStatus,
    CostComparison,
    ScopedCost,
)


def compare_costs(
    estimated: ScopedCost,
    billed: ScopedCost,
    *,
    absolute_tolerance: Decimal = Decimal(0),
    relative_tolerance: Decimal = Decimal(0),
) -> CostComparison:
    """Calculate signed variance without changing either evidence amount."""
    if estimated.key != billed.key:
        raise ValueError("costs must have the same reconciliation key")

    if estimated.amount < 0:
        raise ValueError("estimated cost must be non-negative")

    for tolerance_name, tolerance_value in (
        ("absolute_tolerance", absolute_tolerance),
        ("relative_tolerance", relative_tolerance),
    ):
        if (
            not isinstance(tolerance_value, Decimal)
            or not tolerance_value.is_finite()
            or tolerance_value < 0
        ):
            raise ValueError(f"{tolerance_name} must be a non-negative finite Decimal")

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        variance = billed.amount - estimated.amount
        magnitude = abs(variance)

        within_tolerance = magnitude <= absolute_tolerance or (
            estimated.amount > 0 and magnitude <= estimated.amount * relative_tolerance
        )
        percent = None if estimated.amount == 0 else variance * Decimal(100) / estimated.amount

    return CostComparison(
        key=estimated.key,
        estimated_cost=estimated.amount,
        actual_billed_cost=billed.amount,
        variance_amount=variance,
        variance_percent=percent,
        absolute_tolerance=absolute_tolerance,
        relative_tolerance=relative_tolerance,
        status=(ComparisonStatus.MATCHED if within_tolerance else ComparisonStatus.VARIANCE),
    )
