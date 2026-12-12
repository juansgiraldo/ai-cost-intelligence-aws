"""Exercise canonical evidence through account-period financial reconciliation."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ai_cost_intelligence.contracts.billing import (
    BillingLine,
    BillingStatus,
    ChargeType,
)
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.pricing import PricingMetric, UsageRate
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.billing_identity import (
    bedrock_billing_line_id,
    billing_snapshot_id,
)
from ai_cost_intelligence.normalization.identity import bedrock_usage_id, litellm_usage_id
from ai_cost_intelligence.reconciliation.allocation import (
    AllocationWeight,
    allocate_billing_line,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import apply_billing_snapshot
from ai_cost_intelligence.reconciliation.consolidation import ConsolidationStatus
from ai_cost_intelligence.reconciliation.explanations import build_cost_bridge
from ai_cost_intelligence.reconciliation.period import PeriodStatus, reconcile_bedrock_period


@dataclass(frozen=True)
class PeriodCase:
    snapshot: BillingSnapshot
    observation: UsageObservation
    rates: tuple[UsageRate, ...]


@pytest.fixture
def case():
    scope = BillingScope(
        provider="aws",
        channel="bedrock",
        payer_account_id="999999999999",
        source_account_id="111111111111",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
    )
    event = datetime(2026, 10, 15, 12, tzinfo=UTC)
    received = scope.billing_period_end + timedelta(days=1)

    observation = UsageObservation(
        usage_observation_id=bedrock_usage_id(
            account_id=scope.source_account_id,
            region="us-east-1",
            request_id="request-001",
        ),
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=event,
        window_end=event,
        provider="aws",
        channel="bedrock",
        source_account_id=scope.source_account_id,
        source_region="us-east-1",
        provider_request_id="request-001",
        canonical_model_id="example-text-model",
        request_count=1,
        input_tokens=100000,
        output_tokens=20000,
        lineage=RawLineage(
            raw_batch_id="usage-batch",
            raw_object_uri="file:///fixtures/invocations.jsonl",
            ingested_at=received,
        ),
        normalized_at=received,
    )

    input_rate = UsageRate(
        rate_card_id="synthetic-input-rate",
        provider="aws",
        channel="bedrock",
        canonical_model_id="example-text-model",
        pricing_metric=PricingMetric.INPUT_TOKENS,
        unit_quantity=Decimal(1000000),
        unit_price=Decimal(3),
        currency="USD",
        effective_from=scope.billing_period_start,
    )
    output_rate = replace(
        input_rate,
        rate_card_id="synthetic-output-rate",
        pricing_metric=PricingMetric.OUTPUT_TOKENS,
        unit_price=Decimal(15),
    )

    snapshot_id = billing_snapshot_id(scope, source_version="export-v1")

    def charge(usage_type, quantity):
        return BillingLine(
            billing_line_id=bedrock_billing_line_id(
                scope,
                line_item_type="Usage",
                currency="USD",
                usage_start=event,
                usage_end=event + timedelta(hours=1),
                native_dimensions={
                    "usage_type": usage_type,
                    "provider_sku": "synthetic_sku",
                    "source_region": "us-east-1",
                    "usage_unit": "tokens",
                },
            ),
            export_snapshot_id=snapshot_id,
            billing_period_start=scope.billing_period_start,
            billing_period_end=scope.billing_period_end,
            usage_start=event,
            usage_end=event + timedelta(hours=1),
            provider="aws",
            channel="bedrock",
            source_account_id=scope.source_account_id,
            source_region="us-east-1",
            provider_sku="synthetic-sku",
            line_item_type="Usage",
            usage_type=usage_type,
            usage_quantity=Decimal(quantity),
            usage_unit="tokens",
            charge_type=ChargeType.VARIABLE_USAGE,
            net_amount=Decimal("0.315"),
            currency="USD",
            billing_status=BillingStatus.FINAL,
            lineage=RawLineage(
                raw_batch_id="billing-batch",
                raw_object_uri="file:///fixtures/cur-v1.csv",
                raw_record_locator=usage_type,
                ingested_at=received,
            ),
            normalized_at=received,
        )

    snapshot = BillingSnapshot(
        snapshot_id=snapshot_id,
        source_version="export-v1",
        scope=scope,
        is_complete=True,
        lines=(
            charge("synthetic-input-tokens", "100000"),
            charge("synthetic-output-tokens", "20000"),
        ),
    )

    return PeriodCase(
        snapshot=snapshot,
        observation=observation,
        rates=(input_rate, output_rate),
    )


def _run(
    case,
    *,
    rows=None,
    rates=None,
    snapshot=None,
    usage_complete=True,
    billing_final=True,
):
    return reconcile_bedrock_period(
        case.snapshot if snapshot is None else snapshot,
        (case.observation,) if rows is None else rows,
        case.rates if rates is None else rates,
        currency="USD",
        pricing_policy_id="synthetic-text-policy-v1",
        required_metrics=(
            PricingMetric.INPUT_TOKENS,
            PricingMetric.OUTPUT_TOKENS,
        ),
        usage_complete=usage_complete,
        billing_final=billing_final,
    )


def _revision(snapshot, lines, source_version="export-v2"):
    snapshot_id = billing_snapshot_id(
        snapshot.scope,
        source_version=source_version,
    )
    return replace(
        snapshot,
        snapshot_id=snapshot_id,
        source_version=source_version,
        lines=tuple(
            replace(
                line,
                export_snapshot_id=snapshot_id,
                lineage=replace(
                    line.lineage,
                    raw_batch_id=source_version,
                    raw_object_uri=f"file:///fixtures/{source_version}.csv",
                ),
            )
            for line in lines
        ),
    )


def _component(case, name, kind, amount):
    native_type = {
        ChargeType.FEE: "Fee",
        ChargeType.CREDIT: "Credit",
        ChargeType.OTHER: "UnmappedCharge",
    }[kind]

    original = case.snapshot.lines[0]
    return replace(
        original,
        billing_line_id=bedrock_billing_line_id(
            case.snapshot.scope,
            line_item_type=native_type,
            currency="USD",
            usage_start=None,
            usage_end=None,
            native_dimensions={"usage_type": name},
        ),
        line_item_type=native_type,
        usage_type=name,
        charge_type=kind,
        net_amount=Decimal(amount),
        credit_amount=Decimal(amount) if kind == ChargeType.CREDIT else None,
        usage_quantity=None,
        usage_unit=None,
        usage_start=None,
        usage_end=None,
        provider_sku=None,
        source_region=None,
        lineage=replace(original.lineage, raw_record_locator=f"component:{name}"),
    )


def _bridge_period(
    case,
    components=(),
    *,
    per_usage_line="0.315",
    usage_complete=True,
    absolute_tolerance=Decimal(0),
):
    usage_lines = tuple(
        replace(line, net_amount=Decimal(per_usage_line)) for line in case.snapshot.lines
    )
    snapshot = _revision(
        case.snapshot, (*usage_lines, *components), source_version="bridge-export-v2"
    )
    return reconcile_bedrock_period(
        snapshot,
        (case.observation,),
        case.rates,
        currency="USD",
        pricing_policy_id="synthetic-text-policy-v1",
        required_metrics=(
            PricingMetric.INPUT_TOKENS,
            PricingMetric.OUTPUT_TOKENS,
        ),
        usage_complete=usage_complete,
        billing_final=True,
        absolute_tolerance=absolute_tolerance,
    )


def _allocate_snapshot(snapshot, weights):
    supplied_weights = tuple(weights)

    return tuple(
        allocate_billing_line(
            line,
            allocation_policy_id="synthetic-ownership-v1",
            weights=supplied_weights,
            monetary_unit=Decimal("0.001"),
        )
        for line in sorted(snapshot.lines, key=lambda row: row.billing_line_id)
    )


def _owner_total(allocations, owner_id):
    return sum(
        (
            share.amount
            for allocation in allocations
            for share in allocation.shares
            if share.owner_id == owner_id
        ),
        Decimal(0),
    )


def test_replays_and_gateway_evidence_do_not_inflate_estimated_cost(case):
    gateway = replace(
        case.observation,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway-001",
            gateway_event_id="event-001",
        ),
        observation_source=ObservationSource.GATEWAY,
    )

    result = _run(case, rows=(case.observation, gateway, case.observation))

    assert result.status == PeriodStatus.COMPARED
    assert result.estimated_cost == Decimal("0.60")
    assert result.actual_usage_cost == Decimal("0.63")
    assert result.actual_total_cost == Decimal("0.63")
    assert len(result.request_estimates) == 1
    assert len(result.consolidation.deduplication.replays) == 1
    assert result.comparison is not None
    assert result.comparison.variance_amount == Decimal("0.03")
    assert result.comparison.variance_percent == Decimal(5)


def test_incomplete_usage_does_not_produce_a_period_estimate(case):
    result = _run(case, usage_complete=False)

    assert result.status == PeriodStatus.INCOMPLETE_USAGE
    assert result.estimated_cost is None
    assert result.comparison is None
    assert result.actual_usage_cost == Decimal("0.63")
    assert len(result.request_estimates) == 1


def test_missing_output_rate_keeps_the_period_estimate_incomplete(case):
    result = _run(case, rates=case.rates[:1])

    assert result.status == PeriodStatus.INCOMPLETE_PRICING
    assert result.estimated_cost is None
    assert result.comparison is None
    assert result.actual_total_cost == Decimal("0.63")


def test_source_conflict_blocks_a_complete_estimate(case):
    conflicting = replace(case.observation, input_tokens=100001)

    result = _run(case, rows=(case.observation, conflicting))

    assert result.status == PeriodStatus.INCOMPLETE_USAGE
    assert len(result.consolidation.deduplication.conflicts) == 1
    assert result.estimated_cost is None
    assert result.comparison is None


def test_fee_remains_separate_from_usage_variance(case):
    fee = replace(
        case.snapshot.lines[0],
        billing_line_id=bedrock_billing_line_id(
            case.snapshot.scope,
            line_item_type="Fee",
            currency="USD",
            usage_start=None,
            usage_end=None,
            native_dimensions={"usage_type": "synthetic-fee"},
        ),
        line_item_type="Fee",
        usage_type="synthetic-fee",
        charge_type=ChargeType.FEE,
        net_amount=Decimal(10),
        usage_quantity=None,
        usage_start=None,
        usage_end=None,
    )
    snapshot = _revision(
        case.snapshot,
        (*case.snapshot.lines, fee),
    )

    result = _run(case, snapshot=snapshot)

    assert result.actual_usage_cost == Decimal("0.63")
    assert result.actual_total_cost == Decimal("10.63")
    assert len(result.other_charges) == 1
    assert result.other_charges[0].net_amount == Decimal(10)
    assert result.comparison is not None
    assert result.comparison.variance_amount == Decimal("0.03")


def test_corrected_snapshot_updates_the_comparison_without_adding_old_charges(case):
    incoming = _revision(
        case.snapshot,
        tuple(
            replace(
                line,
                net_amount=Decimal("0.30"),
                billing_status=BillingStatus.ADJUSTED,
            )
            for line in case.snapshot.lines
        ),
    )
    replacement = apply_billing_snapshot(
        case.snapshot,
        incoming,
        expected_current_snapshot_id=case.snapshot.snapshot_id,
    )

    result = _run(case, snapshot=replacement.active_snapshot)

    assert result.snapshot_id == incoming.snapshot_id
    assert result.estimated_cost == Decimal("0.60")
    assert result.actual_total_cost == Decimal("0.60")
    assert result.comparison is not None
    assert result.comparison.status == ComparisonStatus.MATCHED
    assert result.comparison.variance_amount == Decimal(0)
    assert case.snapshot.lines[0].net_amount == Decimal("0.315")


@pytest.mark.parametrize("complete", [False, True])
def test_empty_usage_is_distinguished_from_unknown_coverage(case, complete):
    result = _run(case, rows=(), usage_complete=complete)

    if complete:
        assert result.status == PeriodStatus.UNMATCHED_BILLING
        assert result.estimated_cost == Decimal(0)
        assert result.comparison is not None
    else:
        assert result.status == PeriodStatus.INCOMPLETE_USAGE
        assert result.estimated_cost is None
        assert result.comparison is None


def test_complete_empty_bill_leaves_usage_unmatched(case):
    empty = _revision(case.snapshot, ())

    result = _run(case, snapshot=empty)

    assert result.status == PeriodStatus.UNMATCHED_USAGE
    assert result.estimated_cost == Decimal("0.60")
    assert result.actual_total_cost == Decimal(0)


def test_usage_from_another_period_is_rejected(case):
    outside = replace(
        case.observation,
        window_start=case.snapshot.scope.billing_period_end,
        window_end=case.snapshot.scope.billing_period_end,
    )

    with pytest.raises(ValueError, match="scope"):
        _run(case, rows=(outside,))


def test_partial_billing_export_cannot_be_used_for_comparison(case):
    partial = replace(case.snapshot, is_complete=False)

    with pytest.raises(ValueError, match="complete"):
        _run(case, snapshot=partial)


def test_a_comparison_can_remain_financially_provisional(case):
    result = _run(case, billing_final=False)

    assert result.status == PeriodStatus.COMPARED
    assert not result.is_final
    assert result.comparison is not None


def test_bridge_identifies_fee_and_credit_without_erasing_usage_variance(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")
    credit = _component(case, "provider-credit", ChargeType.CREDIT, "-0.02")

    bridge = build_cost_bridge(_bridge_period(case, (fee, credit)))

    assert bridge.period.actual_total_cost == Decimal("10.61")
    assert bridge.total_difference == Decimal("10.01")
    assert bridge.identified_amount == Decimal("9.98")
    assert bridge.unclassified_amount == Decimal(0)
    assert bridge.usage_difference == Decimal("0.03")
    assert bridge.residual_amount == Decimal("0.03")
    assert bridge.requires_review


def test_matching_usage_and_identified_fee_balance_without_residual(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")

    bridge = build_cost_bridge(_bridge_period(case, (fee,), per_usage_line="0.30"))

    assert bridge.total_difference == Decimal(10)
    assert bridge.identified_amount == Decimal(10)
    assert bridge.residual_amount == Decimal(0)
    assert bridge.usage_within_tolerance
    assert not bridge.requires_review


def test_unknown_charge_remains_unclassified(case):
    unknown = _component(case, "unknown-charge", ChargeType.OTHER, "10")

    bridge = build_cost_bridge(_bridge_period(case, (unknown,), per_usage_line="0.30"))

    assert bridge.identified_amount == Decimal(0)
    assert bridge.unclassified_amount == Decimal(10)
    assert bridge.residual_amount == Decimal(10)
    assert bridge.requires_review


def test_missing_native_label_prevents_automatic_identification(case):
    fee = replace(
        _component(case, "service-fee", ChargeType.FEE, "10"),
        line_item_type=None,
    )

    bridge = build_cost_bridge(_bridge_period(case, (fee,), per_usage_line="0.30"))

    assert bridge.identified_charges == ()
    assert bridge.unclassified_amount == Decimal(10)
    assert bridge.requires_review


def test_credit_offset_does_not_hide_usage_discrepancy(case):
    credit = _component(case, "offset-credit", ChargeType.CREDIT, "-0.03")

    bridge = build_cost_bridge(_bridge_period(case, (credit,)))

    assert bridge.total_difference == Decimal(0)
    assert bridge.identified_amount == Decimal("-0.03")
    assert bridge.usage_difference == Decimal("0.03")
    assert bridge.residual_amount == Decimal("0.03")
    assert bridge.requires_review


def test_offsetting_unknown_charges_still_require_review(case):
    positive = _component(case, "unknown-positive", ChargeType.OTHER, "0.03")
    negative = _component(case, "unknown-negative", ChargeType.OTHER, "-0.03")

    bridge = build_cost_bridge(_bridge_period(case, (positive, negative), per_usage_line="0.30"))

    assert bridge.total_difference == Decimal(0)
    assert bridge.unclassified_amount == Decimal(0)
    assert bridge.residual_amount == Decimal(0)
    assert len(bridge.unclassified_charges) == 2
    assert bridge.requires_review


def test_incomplete_usage_retains_identified_charges_without_claiming_a_residual(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")

    bridge = build_cost_bridge(_bridge_period(case, (fee,), usage_complete=False))

    assert bridge.identified_amount == Decimal(10)
    assert bridge.total_difference is None
    assert bridge.residual_amount is None
    assert bridge.requires_review


def test_selected_net_amount_is_not_added_to_gross_or_discount_again(case):
    fee = replace(
        _component(case, "discounted-fee", ChargeType.FEE, "8"),
        gross_amount=Decimal(10),
        discount_amount=Decimal(-2),
    )

    bridge = build_cost_bridge(_bridge_period(case, (fee,), per_usage_line="0.30"))

    assert bridge.period.actual_total_cost == Decimal("8.60")
    assert bridge.identified_amount == Decimal(8)
    assert bridge.residual_amount == Decimal(0)


def test_tolerated_residual_remains_visible(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")

    bridge = build_cost_bridge(
        _bridge_period(
            case,
            (fee,),
            per_usage_line="0.305",
            absolute_tolerance=Decimal("0.02"),
        )
    )

    assert bridge.residual_amount == Decimal("0.01")
    assert bridge.usage_within_tolerance
    assert not bridge.requires_review


def test_duplicate_charge_evidence_is_rejected(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")
    period = _bridge_period(case, (fee,), per_usage_line="0.30")
    duplicate = replace(
        period,
        other_charges=period.other_charges * 2,
    )

    with pytest.raises(ValueError, match="duplicate"):
        build_cost_bridge(duplicate)


def test_charge_evidence_from_another_account_is_rejected(case):
    fee = _component(case, "service-fee", ChargeType.FEE, "10")
    period = _bridge_period(case, (fee,), per_usage_line="0.30")
    outside = replace(
        period,
        other_charges=(replace(period.other_charges[0], source_account_id="222222222222"),),
    )

    with pytest.raises(ValueError, match="scope"):
        build_cost_bridge(outside)


def test_bill_total_must_balance_to_its_components(case):
    period = _bridge_period(case)
    inconsistent = replace(
        period,
        actual_total_cost=period.actual_total_cost + Decimal(1),
    )

    with pytest.raises(ValueError, match="balance"):
        build_cost_bridge(inconsistent)


def test_reconciliation_and_allocation_preserve_the_same_bill(case):
    fee = _component(case, "platform-fee", ChargeType.FEE, "10")
    credit = _component(case, "service-credit", ChargeType.CREDIT, "-0.02")
    snapshot = _revision(
        case.snapshot,
        (*case.snapshot.lines, fee, credit),
        source_version="allocated-export-v2",
    )
    weights = (
        AllocationWeight(owner_id="app-a", weight=Decimal(60)),
        AllocationWeight(owner_id="app-b", weight=Decimal(30)),
        AllocationWeight(owner_id=None, weight=Decimal(10)),
    )

    period = _run(case, snapshot=snapshot)
    bridge = build_cost_bridge(period)
    allocations = _allocate_snapshot(snapshot, weights)

    assert period.estimated_cost == Decimal("0.60")
    assert period.actual_usage_cost == Decimal("0.63")
    assert period.actual_total_cost == Decimal("10.61")

    assert bridge.identified_amount == Decimal("9.98")
    assert bridge.residual_amount == Decimal("0.03")
    assert bridge.requires_review is True

    assert _owner_total(allocations, "app-a") == Decimal("6.366")
    assert _owner_total(allocations, "app-b") == Decimal("3.184")

    unallocated = sum((allocation.unallocated_amount for allocation in allocations), Decimal(0))
    assert unallocated == Decimal("1.060")

    allocated = sum(
        (share.amount for allocation in allocations for share in allocation.shares),
        Decimal(0),
    )
    assert allocated + unallocated == period.actual_total_cost

    assert {allocation.source_billing_line_id for allocation in allocations} == {
        line.billing_line_id for line in snapshot.lines
    }
    assert all(allocation.source_snapshot_id == period.snapshot_id for allocation in allocations)

    reordered_snapshot = replace(
        snapshot,
        lines=tuple(reversed(snapshot.lines)),
    )
    assert _allocate_snapshot(reordered_snapshot, iter(reversed(weights))) == allocations


def test_missing_ownership_preserves_bill_as_unallocated(case):
    period = _run(case)
    allocations = _allocate_snapshot(case.snapshot, ())

    assert period.actual_total_cost == Decimal("0.63")
    assert all(allocation.shares == () for allocation in allocations)
    assert (
        sum(
            (allocation.unallocated_amount for allocation in allocations),
            Decimal(0),
        )
        == period.actual_total_cost
    )


def test_billing_revision_rebuilds_allocations_from_active_snapshot(case):
    weights = (AllocationWeight(owner_id="app-a", weight=Decimal(1)),)
    original_allocations = _allocate_snapshot(case.snapshot, weights)

    revised_lines = tuple(replace(line, net_amount=Decimal("0.30")) for line in case.snapshot.lines)
    incoming = _revision(
        case.snapshot,
        revised_lines,
        source_version="allocated-export-v2",
    )
    replacement = apply_billing_snapshot(
        case.snapshot,
        incoming,
        expected_current_snapshot_id=case.snapshot.snapshot_id,
    )

    active = replacement.active_snapshot
    period = _run(case, snapshot=active)
    bridge = build_cost_bridge(period)
    revised_allocations = _allocate_snapshot(active, weights)

    assert _owner_total(original_allocations, "app-a") == Decimal("0.63")
    assert _owner_total(revised_allocations, "app-a") == Decimal("0.60")
    assert period.actual_total_cost == Decimal("0.60")
    assert bridge.residual_amount == Decimal(0)
    assert bridge.requires_review is False

    assert {allocation.source_billing_line_id for allocation in original_allocations} == {
        allocation.source_billing_line_id for allocation in revised_allocations
    }
    assert all(
        allocation.source_snapshot_id == active.snapshot_id for allocation in revised_allocations
    )
    assert all(
        allocation.source_snapshot_id == case.snapshot.snapshot_id
        for allocation in original_allocations
    )
    assert active.snapshot_id != case.snapshot.snapshot_id


def test_source_disagreement_requires_review_even_when_bill_matches(case):
    snapshot = _revision(
        case.snapshot,
        tuple(replace(line, net_amount=Decimal("0.30")) for line in case.snapshot.lines),
    )
    gateway = replace(
        case.observation,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway-001",
            gateway_event_id="event-001",
        ),
        observation_source=ObservationSource.GATEWAY,
        input_tokens=200000,
    )

    period = _run(case, snapshot=snapshot, rows=(case.observation, gateway))
    bridge = build_cost_bridge(period)

    assert period.estimated_cost == Decimal("0.60")
    assert any(
        group.status == ConsolidationStatus.DISCREPANCY for group in period.consolidation.groups
    )
    assert bridge.usage_within_tolerance is True
    assert bridge.residual_amount == Decimal(0)
    assert bridge.requires_review is True


@pytest.mark.parametrize("incomplete", ["usage", "pricing"])
def test_incomplete_period_still_requires_balanced_billing(case, incomplete):
    if incomplete == "usage":
        period = _run(case, usage_complete=False)
    else:
        period = _run(case, rates=case.rates[:1])

    inconsistent = replace(
        period,
        actual_total_cost=period.actual_total_cost + Decimal(1),
    )

    with pytest.raises(ValueError, match="balance"):
        build_cost_bridge(inconsistent)
