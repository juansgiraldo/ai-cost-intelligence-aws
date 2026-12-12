from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext

import pytest

from ai_cost_intelligence.contracts.billing import (
    BillingLine,
    BillingStatus,
    ChargeType,
)
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.reconciliation.allocation import (
    AllocationWeight,
    allocate_billing_line,
)


@pytest.fixture
def billing_line():
    received = datetime(2026, 11, 2, tzinfo=UTC)

    return BillingLine(
        billing_line_id="billing-line-001",
        export_snapshot_id="snapshot-v1",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
        provider="aws",
        channel="bedrock",
        source_account_id="111111111111",
        charge_type=ChargeType.VARIABLE_USAGE,
        net_amount=Decimal("0.63"),
        currency="USD",
        billing_status=BillingStatus.FINAL,
        lineage=RawLineage(
            raw_batch_id="billing-batch",
            raw_object_uri="file:///fixtures/billing.csv",
            raw_record_locator="line:1",
            ingested_at=received,
        ),
        normalized_at=received,
    )


def _allocate(line, weights, monetary_unit=Decimal("0.01")):
    return allocate_billing_line(
        line,
        allocation_policy_id="synthetic-ownership-v1",
        weights=weights,
        monetary_unit=monetary_unit,
    )


def _amounts(result):
    return {share.owner_id: share.amount for share in result.shares}


def _weights(*pairs):
    return tuple(
        AllocationWeight(owner_id=owner, weight=Decimal(weight)) for owner, weight in pairs
    )


def test_allocates_known_owners_and_preserves_unknown_share(billing_line):
    result = _allocate(billing_line, _weights(("app-a", "60"), ("app-b", "30"), (None, "10")))

    assert _amounts(result) == {
        "app-a": Decimal("0.38"),
        "app-b": Decimal("0.19"),
    }
    assert result.unallocated_amount == Decimal("0.06")
    assert (
        sum((share.amount for share in result.shares), Decimal(0)) + result.unallocated_amount
        == billing_line.net_amount
    )


def test_preserves_source_revision_and_policy(billing_line):
    result = _allocate(billing_line, _weights(("app-a", "1")))

    assert result.source_billing_line_id == billing_line.billing_line_id
    assert result.source_snapshot_id == "snapshot-v1"
    assert result.allocation_policy_id == "synthetic-ownership-v1"
    assert result.currency == "USD"
    assert result.original_amount == Decimal("0.63")


def test_rounding_ties_and_input_order_are_deterministic(billing_line):
    line = replace(billing_line, net_amount=Decimal("0.01"))
    weights = _weights(("app-z", "1"), ("app-a", "1"))

    first = _allocate(line, weights)
    second = _allocate(line, iter(reversed(weights)))

    assert first == second
    assert _amounts(first) == {
        "app-a": Decimal("0.01"),
        "app-z": Decimal("0.00"),
    }


def test_negative_credit_preserves_sign_and_total(billing_line):
    line = replace(
        billing_line,
        charge_type=ChargeType.CREDIT,
        net_amount=Decimal("-0.63"),
    )

    result = _allocate(
        line,
        _weights(("app-a", "60"), ("app-b", "30"), (None, "10")),
    )

    assert _amounts(result) == {
        "app-a": Decimal("-0.38"),
        "app-b": Decimal("-0.19"),
    }
    assert result.unallocated_amount == Decimal("-0.06")


@pytest.mark.parametrize(
    "weights",
    [
        (),
        _weights(("app-a", "0"), ("app-b", "0")),
    ],
)
def test_missing_or_zero_weights_leave_entire_amount_unallocated(billing_line, weights):
    result = _allocate(billing_line, weights)

    assert all(share.amount == 0 for share in result.shares)
    assert result.unallocated_amount == Decimal("0.63")


def test_unknown_owner_is_not_redistributed_to_known_owner(billing_line):
    result = _allocate(
        billing_line,
        _weights(("app-a", "0"), (None, "1")),
    )

    assert _amounts(result) == {"app-a": Decimal("0.00")}
    assert result.unallocated_amount == Decimal("0.63")


def test_supports_explicit_five_cent_units(billing_line):
    line = replace(billing_line, net_amount=Decimal("0.65"))

    result = _allocate(
        line, _weights(("app-a", "1"), ("app-b", "1")), monetary_unit=Decimal("0.05")
    )

    assert _amounts(result) == {
        "app-a": Decimal("0.35"),
        "app-b": Decimal("0.30"),
    }


def test_rejects_amount_that_cannot_fit_declared_unit(billing_line):
    with pytest.raises(ValueError, match="exact multiple"):
        _allocate(billing_line, _weights(("app-a", "1")), monetary_unit=Decimal("0.05"))


@pytest.mark.parametrize("owner", ["app-a", None])
def test_rejects_duplicate_owners(billing_line, owner):
    with pytest.raises(ValueError, match="duplicate"):
        _allocate(
            billing_line,
            _weights((owner, "1"), (owner, "2")),
        )


@pytest.mark.parametrize("weight", ["-1", "NaN", "Infinity"])
def test_rejects_invalid_weights(weight):
    with pytest.raises(ValueError, match="weight"):
        AllocationWeight(owner_id="app-a", weight=Decimal(weight))


@pytest.mark.parametrize("unit", ["0", "-0.01", "NaN", "Infinity"])
def test_rejects_invalid_monetary_units(billing_line, unit):
    with pytest.raises(ValueError, match="monetary_unit"):
        _allocate(billing_line, _weights(("app-a", "1")), monetary_unit=Decimal(unit))


def test_requires_source_snapshot_reference(billing_line):
    line = replace(billing_line, export_snapshot_id=None)

    with pytest.raises(ValueError, match="export_snapshot_id"):
        _allocate(line, _weights(("app-a", "1")))


def test_zero_charge_produces_zero_allocations(billing_line):
    line = replace(billing_line, net_amount=Decimal(0))

    result = _allocate(
        line,
        _weights(("app-a", "1"), (None, "1")),
    )

    assert _amounts(result) == {"app-a": Decimal("0.00")}
    assert result.unallocated_amount == 0


def test_allocation_is_independent_of_ambient_decimal_precision(billing_line):
    weights = _weights(("app-a", "60"), ("app-b", "30"), (None, "10"))
    expected = _allocate(billing_line, weights)

    with localcontext() as context:
        context.prec = 2
        actual = _allocate(billing_line, weights)

    assert actual == expected
