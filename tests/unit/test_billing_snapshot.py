"""Protect financial scope boundaries and export membership."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ai_cost_intelligence.contracts.billing import (
    BillingLine,
    BillingStatus,
    ChargeType,
)
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.normalization.billing_identity import (
    bedrock_billing_line_id,
    billing_scope_id,
    billing_snapshot_id,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import (
    SnapshotApplyStatus,
    SnapshotContentConflictError,
    SnapshotHeadChangedError,
    apply_billing_snapshot,
)


@pytest.fixture
def scope():
    return BillingScope(
        provider="aws",
        channel="bedrock",
        payer_account_id="999999999999",
        source_account_id="111111111111",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
    )


@pytest.fixture
def billing_line(scope):
    received_at = datetime(2026, 11, 2, tzinfo=UTC)

    return BillingLine(
        billing_line_id="billing-line-001",
        export_snapshot_id=billing_snapshot_id(
            scope,
            source_version="export-v1",
        ),
        billing_period_start=scope.billing_period_start,
        billing_period_end=scope.billing_period_end,
        provider=scope.provider,
        channel=scope.channel,
        source_account_id=scope.source_account_id,
        charge_type=ChargeType.VARIABLE_USAGE,
        net_amount=Decimal(10),
        currency="USD",
        billing_status=BillingStatus.FINAL,
        lineage=RawLineage(
            raw_batch_id="billing-batch",
            raw_object_uri="file:///fixtures/billing.csv",
            ingested_at=received_at,
        ),
        normalized_at=received_at,
    )


@pytest.fixture
def snapshot(scope, billing_line):
    return BillingSnapshot(
        snapshot_id=billing_snapshot_id(scope, source_version="export-v1"),
        source_version="export-v1",
        scope=scope,
        is_complete=True,
        lines=(billing_line,),
    )


@pytest.fixture
def usage_line(billing_line):
    return replace(
        billing_line,
        line_item_type="Usage",
        usage_type="synthetic-input-tokens",
        source_region="us-east-1",
        provider_sku="synthetic-sku",
        usage_unit="tokens",
        usage_start=billing_line.billing_period_start,
        usage_end=billing_line.billing_period_end,
        net_amount=Decimal("0.66"),
    )


@pytest.fixture
def active_snapshot(snapshot, usage_line):
    return replace(snapshot, lines=(usage_line,))


def test_export_revision_changes_snapshot_identity(scope):
    first = billing_snapshot_id(scope, source_version="export-v1")
    second = billing_snapshot_id(scope, source_version="export-v2")

    assert first != second


def test_scope_identity_normalizes_timezone_representation(scope):
    offset = timezone(timedelta(hours=-5))
    equivalent = replace(
        scope,
        billing_period_start=scope.billing_period_start.astimezone(offset),
        billing_period_end=scope.billing_period_end.astimezone(offset),
    )

    assert billing_scope_id(scope) == billing_scope_id(equivalent)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "another-provider"),
        ("channel", "another-channel"),
        ("payer_account_id", "888888888888"),
        ("source_account_id", "222222222222"),
    ],
)
def test_scope_identity_preserves_account_and_channel_boundaries(scope, field, value):
    assert billing_scope_id(scope) != billing_scope_id(replace(scope, **{field: value}))


def test_period_is_part_of_scope_identity(scope):
    changed = replace(
        scope,
        billing_period_end=scope.billing_period_end + timedelta(days=1),
    )

    assert billing_scope_id(scope) != billing_scope_id(changed)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "another-provider"),
        ("channel", "another-channel"),
        ("source_account_id", "222222222222"),
        ("billing_period_end", datetime(2026, 12, 1, tzinfo=UTC)),
    ],
)
def test_rejects_billing_lines_outside_scope(snapshot, billing_line, field, value):
    outside = replace(billing_line, **{field: value})

    with pytest.raises(ValueError, match="scope"):
        replace(snapshot, lines=(outside,))


def test_rejects_rows_from_another_export(snapshot, billing_line):
    outside = replace(billing_line, export_snapshot_id="another-snapshot")

    with pytest.raises(ValueError, match="snapshot_id"):
        replace(snapshot, lines=(outside,))


def test_rejects_duplicate_canonical_billing_ids(snapshot, billing_line):
    with pytest.raises(ValueError, match="duplicate billing_line_id"):
        replace(snapshot, lines=(billing_line, billing_line))


def test_complete_snapshot_can_be_empty(snapshot):
    empty = replace(snapshot, lines=())

    assert empty.is_complete
    assert empty.lines == ()


def test_partial_snapshot_can_be_represented_for_staging(snapshot):
    partial = replace(snapshot, is_complete=False)

    assert not partial.is_complete
    assert partial.lines == snapshot.lines


@pytest.mark.parametrize("field", ["billing_period_start", "billing_period_end"])
def test_scope_rejects_timestamp_without_timezone(scope, field):
    with pytest.raises(ValueError, match=field):
        replace(scope, **{field: datetime(2026, 10, 11)})


def test_scope_rejects_empty_billing_period(scope):
    with pytest.raises(ValueError, match="billing_period_end"):
        replace(scope, billing_period_end=scope.billing_period_start)


def _canonical_line_id(scope, line):
    assert line.line_item_type is not None

    return bedrock_billing_line_id(
        scope,
        line_item_type=line.line_item_type,
        currency=line.currency,
        usage_start=line.usage_start,
        usage_end=line.usage_end,
        native_dimensions={
            "usage_type": line.usage_type,
            "operation": line.operation,
            "source_region": line.source_region,
            "resource_id": line.resource_id,
            "provider_sku": line.provider_sku,
            "provider_model_id": line.provider_model_id,
            "service_tier": line.service_tier,
            "routing_type": line.routing_type,
            "usage_unit": line.usage_unit,
        },
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("net_amount", Decimal("0.63")),
        ("usage_quantity", Decimal(900)),
        ("provider_line_item_id", "another-physical-row"),
        ("export_snapshot_id", "another-export"),
        ("billing_status", BillingStatus.ADJUSTED),
        ("invoice_id", "assigned-later"),
        ("canonical_model_id", "resolved-later"),
        ("model_channel_id", "mapped-later"),
    ],
)
def test_corrections_and_metadata_do_not_change_charge_identity(scope, usage_line, field, value):
    changed = replace(usage_line, **{field: value})

    assert _canonical_line_id(scope, usage_line) == _canonical_line_id(scope, changed)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("usage_type", "synthetic-output-tokens"),
        ("provider_sku", "another-sku"),
        ("source_region", "eu-west-1"),
        ("currency", "EUR"),
        ("line_item_type", "Credit"),
        ("usage_unit", "requests"),
    ],
)
def test_different_billing_grain_changes_charge_identity(scope, usage_line, field, value):
    changed = replace(usage_line, **{field: value})

    assert _canonical_line_id(scope, usage_line) != _canonical_line_id(scope, changed)


def test_usage_timestamp_timezone_representation_does_not_change_identity(scope, usage_line):
    assert usage_line.usage_start is not None
    assert usage_line.usage_end is not None
    offset = timezone(timedelta(hours=-5))

    equivalent = replace(
        usage_line,
        usage_start=usage_line.usage_start.astimezone(offset),
        usage_end=usage_line.usage_end.astimezone(offset),
    )

    assert _canonical_line_id(scope, usage_line) == _canonical_line_id(scope, equivalent)


def test_native_dimension_order_does_not_change_identity(scope):
    arguments = {
        "line_item_type": "Usage",
        "currency": "USD",
        "usage_start": scope.billing_period_start,
        "usage_end": scope.billing_period_end,
    }

    first = bedrock_billing_line_id(
        scope,
        **arguments,
        native_dimensions={
            "usage_type": "synthetic-input",
            "source_region": "us-east-1",
        },
    )
    second = bedrock_billing_line_id(
        scope,
        **arguments,
        native_dimensions={
            "source_region": "us-east-1",
            "usage_type": "synthetic-input",
        },
    )

    assert first == second


@pytest.mark.parametrize(
    "field",
    [
        "net_amount",
        "usage_quantity",
        "identity_line_item_id",
        "raw_object_uri",
    ],
)
def test_rejects_measure_and_delivery_fields_as_dimensions(scope, field):
    with pytest.raises(ValueError, match="native_dimensions"):
        bedrock_billing_line_id(
            scope,
            line_item_type="Usage",
            currency="USD",
            usage_start=None,
            usage_end=None,
            native_dimensions={field: "example_value"},
        )


def _export_revision(current, lines, source_version="export-v2"):
    snapshot_id = billing_snapshot_id(
        current.scope,
        source_version=source_version,
    )

    return BillingSnapshot(
        snapshot_id=snapshot_id,
        source_version=source_version,
        scope=current.scope,
        is_complete=True,
        lines=tuple(replace(line, export_snapshot_id=snapshot_id) for line in lines),
    )


def test_initial_complete_snapshot_can_be_applied(active_snapshot):
    result = apply_billing_snapshot(
        None,
        active_snapshot,
        expected_current_snapshot_id=None,
    )

    assert result.status == SnapshotApplyStatus.APPLIED
    assert result.active_snapshot == active_snapshot
    assert result.previous_snapshot_id is None
    assert result.removed_line_ids == ()


def test_corrected_amount_replaces_previous_amount(active_snapshot):
    corrected = replace(
        active_snapshot.lines[0],
        net_amount=Decimal("0.63"),
    )
    incoming = _export_revision(active_snapshot, [corrected])

    result = apply_billing_snapshot(
        active_snapshot,
        incoming,
        expected_current_snapshot_id=active_snapshot.snapshot_id,
    )

    assert result.status == SnapshotApplyStatus.APPLIED
    assert len(result.active_snapshot.lines) == 1
    assert result.active_snapshot.lines[0].net_amount == Decimal("0.63")
    assert active_snapshot.lines[0].net_amount == Decimal("0.66")
    assert result.removed_line_ids == ()


def test_absent_charge_is_removed_from_active_snapshot(active_snapshot):
    second_line = replace(
        active_snapshot.lines[0],
        billing_line_id="billing-line-002",
        usage_type="synthetic-output-tokens",
        net_amount=Decimal("0.10"),
    )
    current = replace(active_snapshot, lines=(*active_snapshot.lines, second_line))
    incoming = _export_revision(current, [current.lines[0]])

    result = apply_billing_snapshot(
        current, incoming, expected_current_snapshot_id=current.snapshot_id
    )

    assert len(result.active_snapshot.lines) == 1


def test_complete_empty_snapshot_removes_all_previous_charges(active_snapshot):
    incoming = _export_revision(active_snapshot, [])

    result = apply_billing_snapshot(
        active_snapshot, incoming, expected_current_snapshot_id=active_snapshot.snapshot_id
    )

    assert result.active_snapshot.lines == ()
    assert result.removed_line_ids == (active_snapshot.lines[0].billing_line_id,)


def test_partial_snapshot_cannot_replace_active_billing(active_snapshot):
    incoming = replace(
        _export_revision(active_snapshot, []),
        is_complete=False,
    )

    with pytest.raises(ValueError, match="complete"):
        apply_billing_snapshot(
            active_snapshot,
            incoming,
            expected_current_snapshot_id=active_snapshot.snapshot_id,
        )


def test_changed_active_head_rejects_replacement(active_snapshot):
    incoming = _export_revision(active_snapshot, active_snapshot.lines)

    with pytest.raises(SnapshotHeadChangedError):
        apply_billing_snapshot(
            active_snapshot, incoming, expected_current_snapshot_id="an-outdated-head"
        )


def test_wrong_billing_scope_cannot_be_replaced(active_snapshot):
    another_scope = replace(
        active_snapshot.scope,
        source_account_id="222222222222",
    )
    incoming = BillingSnapshot(
        snapshot_id=billing_snapshot_id(
            another_scope,
            source_version="export-v2",
        ),
        source_version="export-v2",
        scope=another_scope,
        is_complete=True,
        lines=(),
    )

    with pytest.raises(ValueError, match="scope"):
        apply_billing_snapshot(
            active_snapshot, incoming, expected_current_snapshot_id=active_snapshot.snapshot_id
        )


def test_replay_preserves_active_state_despite_new_delivery_metadata(
    active_snapshot,
):
    replay = replace(
        active_snapshot,
        lines=tuple(
            replace(
                line,
                normalized_at=line.normalized_at + timedelta(days=1),
                lineage=replace(
                    line.lineage,
                    raw_object_uri="file:///fixtures/replated-copy.csv",
                ),
            )
            for line in active_snapshot.lines
        ),
    )

    result = apply_billing_snapshot(
        active_snapshot,
        replay,
        expected_current_snapshot_id=None,
    )

    assert result.status == SnapshotApplyStatus.REPLAYED
    assert result.active_snapshot is active_snapshot
    assert result.removed_line_ids == ()


def test_same_snapshot_identity_cannot_hide_changed_financial_contents(active_snapshot):
    conflicting = replace(
        active_snapshot,
        lines=(replace(active_snapshot.lines[0], net_amount=Decimal(999)),),
    )

    with pytest.raises(SnapshotContentConflictError):
        apply_billing_snapshot(
            active_snapshot, conflicting, expected_current_snapshot_id=active_snapshot.snapshot_id
        )


def test_snapshot_identity_must_match_declared_source_version(active_snapshot):
    incorrectly_identified = replace(
        active_snapshot,
        source_version="different-export-version",
    )

    with pytest.raises(ValueError, match="identity"):
        apply_billing_snapshot(None, incorrectly_identified, expected_current_snapshot_id=None)
