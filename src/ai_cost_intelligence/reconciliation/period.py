"""Reconcile canonical Bedrock evidence at account-and-billing-period grain."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import StrEnum

from ai_cost_intelligence.contracts.billing import BillingLine, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingSnapshot
from ai_cost_intelligence.contracts.pricing import (
    PricingMetric,
    RequestEstimate,
    RequestEstimateStatus,
    UsageRate,
)
from ai_cost_intelligence.contracts.reconciliation import (
    CostComparison,
    ReconciliationKey,
    ScopedCost,
)
from ai_cost_intelligence.contracts.usage import UsageObservation
from ai_cost_intelligence.normalization.billing_identity import billing_snapshot_id
from ai_cost_intelligence.reconciliation.comparison import compare_costs
from ai_cost_intelligence.reconciliation.consolidation import (
    RequestConsolidationBatch,
    consolidate_bedrock_requests,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request


class PeriodStatus(StrEnum):
    COMPARED = "compared"
    INCOMPLETE_USAGE = "incomplete_usage"
    INCOMPLETE_PRICING = "incomplete_pricing"
    UNMATCHED_USAGE = "unmatched_usage"
    UNMATCHED_BILLING = "unmatched_billing"


@dataclass(frozen=True, kw_only=True)
class PeriodReconciliation:
    key: ReconciliationKey
    snapshot_id: str
    status: PeriodStatus
    usage_complete: bool
    is_final: bool
    consolidation: RequestConsolidationBatch
    request_estimates: tuple[RequestEstimate, ...]
    usage_charge_ids: tuple[str, ...]
    other_charges: tuple[BillingLine, ...]
    actual_usage_cost: Decimal
    actual_total_cost: Decimal
    estimated_cost: Decimal | None = None
    comparison: CostComparison | None = None


def _validate_period_inputs(
    snapshot: BillingSnapshot,
    observation_rows: tuple[UsageObservation, ...],
    currency: str,
) -> None:
    scope = snapshot.scope
    if scope.provider != "aws" or scope.channel != "bedrock":
        raise ValueError("this policy requires an AWS Bedrock billing scope")

    if not snapshot.is_complete:
        raise ValueError("billing snapshot must be complete")

    if snapshot.snapshot_id != billing_snapshot_id(scope, source_version=snapshot.source_version):
        raise ValueError("billing snapshot identity is invalid")

    for observation in observation_rows:
        if (
            observation.provider != scope.provider
            or observation.channel != scope.channel
            or (
                observation.source_account_id is not None
                and observation.source_account_id != scope.source_account_id
            )
            or not (
                scope.billing_period_start <= observation.window_start < scope.billing_period_end
            )
        ):
            raise ValueError("usage observation is outside the billing scope")

    for billing_line in snapshot.lines:
        if billing_line.currency != currency:
            raise ValueError("this policy requires a single-currency snapshot")

        if billing_line.charge_type != ChargeType.VARIABLE_USAGE:
            continue

        usage_start = billing_line.usage_start
        usage_end = billing_line.usage_end
        if usage_start is None or usage_end is None:
            raise ValueError("variable usage charges require a known usage window")

        if not (
            scope.billing_period_start <= usage_start < scope.billing_period_end
            and usage_start <= usage_end <= scope.billing_period_end
        ):
            raise ValueError("variable usage charge is outside the billing period")


def reconcile_bedrock_period(
    snapshot: BillingSnapshot,
    observations: Iterable[UsageObservation],
    rates: Iterable[UsageRate],
    *,
    currency: str,
    pricing_policy_id: str,
    required_metrics: Iterable[PricingMetric],
    usage_complete: bool,
    billing_final: bool,
    contract_version: str | None = None,
    absolute_tolerance: Decimal = Decimal(0),
    relative_tolerance: Decimal = Decimal(0),
) -> PeriodReconciliation:
    """Compare variable usage costs for one account, period, and currency."""
    if not isinstance(usage_complete, bool) or not isinstance(billing_final, bool):
        raise TypeError("usage_complete and billing_final must be booleans")

    if not isinstance(pricing_policy_id, str) or not pricing_policy_id.strip():
        raise ValueError("pricing_policy_id must be a non-empty string")

    metrics = tuple(required_metrics)
    if (
        not metrics
        or any(not isinstance(metric, PricingMetric) for metric in metrics)
        or len(set(metrics)) != len(metrics)
    ):
        raise ValueError("required_metrics must contain unique PricingMetric values")

    key = ReconciliationKey(
        policy_id="bedrock-account-period-v1",
        scope=snapshot.scope,
        window_start=snapshot.scope.billing_period_start,
        window_end=snapshot.scope.billing_period_end,
        currency=currency,
    )

    observation_rows = tuple(observations)
    _validate_period_inputs(snapshot, observation_rows, currency)

    consolidation = consolidate_bedrock_requests(observation_rows)
    rate_rows = tuple(rates)
    request_estimates = tuple(
        estimate_request(
            primary,
            pricing_policy_id=pricing_policy_id,
            required_metrics=metrics,
            rates=rate_rows,
            currency=currency,
            contract_version=contract_version,
        )
        for primary in sorted(
            consolidation.primary_observations,
            key=lambda row: row.usage_observation_id,
        )
    )

    billing_rows = tuple(sorted(snapshot.lines, key=lambda row: row.billing_line_id))
    usage_charges = tuple(
        row for row in billing_rows if row.charge_type == ChargeType.VARIABLE_USAGE
    )
    other_charges = tuple(
        row for row in billing_rows if row.charge_type != ChargeType.VARIABLE_USAGE
    )

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        actual_usage = sum((row.net_amount for row in usage_charges), Decimal(0))
        actual_total = sum(
            (row.net_amount for row in billing_rows),
            Decimal(0),
        )

    result = PeriodReconciliation(
        key=key,
        snapshot_id=snapshot.snapshot_id,
        status=PeriodStatus.INCOMPLETE_USAGE,
        usage_complete=usage_complete,
        is_final=billing_final,
        consolidation=consolidation,
        request_estimates=request_estimates,
        usage_charge_ids=tuple(row.billing_line_id for row in usage_charges),
        other_charges=other_charges,
        actual_usage_cost=actual_usage,
        actual_total_cost=actual_total,
    )

    if not usage_complete or consolidation.has_unresolved:
        return result

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        expected = Decimal(0)
        for request_estimate in request_estimates:
            if (
                request_estimate.status != RequestEstimateStatus.PRICED
                or request_estimate.total_amount is None
            ):
                return replace(
                    result,
                    status=PeriodStatus.INCOMPLETE_PRICING,
                )
            expected += request_estimate.total_amount

    comparison = compare_costs(
        ScopedCost(key=key, amount=expected),
        ScopedCost(key=key, amount=actual_usage),
        absolute_tolerance=absolute_tolerance,
        relative_tolerance=relative_tolerance,
    )

    status = PeriodStatus.COMPARED
    if not request_estimates and usage_charges:
        status = PeriodStatus.UNMATCHED_BILLING
    elif request_estimates and not usage_charges:
        status = PeriodStatus.UNMATCHED_USAGE

    return replace(result, status=status, estimated_cost=expected, comparison=comparison)
