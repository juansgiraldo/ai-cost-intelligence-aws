"""Protect policy allocation: weights from complete evidence only, explicit reasons, exact money.

Every expected amount below is worked out in the test from the weights it states, using
the allocation core's documented largest-remainder rule, never by running the code.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Context, Decimal, localcontext

import pytest

from ai_cost_intelligence.attribution import (
    AllocationKind,
    AllocationMethod,
    AllocationPolicy,
    AllocationRule,
    EvidenceClass,
    OwnershipMapping,
    OwnershipReason,
    OwnershipStatus,
    PolicyAllocation,
    UnallocatedReason,
    allocate_bill,
    resolve_ownership,
)
from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.pricing import (
    PricingMetric,
    RequestEstimate,
    RequestEstimateStatus,
)
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import bedrock_usage_id, litellm_usage_id
from ai_cost_intelligence.reconciliation.allocation import AllocationWeight, allocate_billing_line
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    RequestConsolidationBatch,
    consolidate_bedrock_requests,
)

ACCOUNT = "123456789012"
OCT = datetime(2026, 10, 1, tzinfo=UTC)
NOV = datetime(2026, 11, 1, tzinfo=UTC)
EVENT = datetime(2026, 10, 15, 12, tzinfo=UTC)
SNAPSHOT = "snapshot-v1"
REVISION = "revision-v1"
SCOPE = BillingScope(
    provider="aws",
    channel="bedrock",
    payer_account_id="210987654321",
    source_account_id=ACCOUNT,
    billing_period_start=OCT,
    billing_period_end=NOV,
)

USAGE = ChargeType.VARIABLE_USAGE
COST_SHARE = AllocationMethod.POOLED_ESTIMATED_COST_SHARE
REQUEST_SHARE = AllocationMethod.POOLED_REQUEST_SHARE
DIRECT = AllocationMethod.DIRECT_BY_TAG
UNALLOCATED = AllocationMethod.UNALLOCATED


# --- Builders ----------------------------------------------------------------------------


def _user(name: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:user/{name}"


def _mapping(mapping_id, evidence_class, key, application, *, end=None) -> OwnershipMapping:
    return OwnershipMapping(
        mapping_id=mapping_id,
        evidence_class=evidence_class,
        evidence_key=key,
        application_id=application,
        product_id=None,
        team_id=None,
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        effective_to=end,
    )


CALLER = EvidenceClass.CALLER_IDENTITY
TAG = EvidenceClass.TAG
MAPPINGS = (
    _mapping("own-a", CALLER, _user("app-a"), "app-a"),
    _mapping("own-b", CALLER, _user("app-b"), "app-b"),
    _mapping("own-c", CALLER, _user("app-c"), "app-c"),
    _mapping("own-shared-a", CALLER, _user("shared"), "app-a"),
    _mapping("own-shared-b", CALLER, _user("shared"), "app-b"),
    _mapping("own-tag-a", TAG, "team=app-a", "app-a"),
    _mapping("own-tag-both-a", TAG, "team=both", "app-a"),
    _mapping("own-tag-both-b", TAG, "team=both", "app-b"),
    _mapping("own-tag-old", TAG, "team=old", "app-c", end=datetime(2026, 9, 1, tzinfo=UTC)),
)


def _provider(request_id: str, caller: str | None) -> UsageObservation:
    return UsageObservation(
        usage_observation_id=bedrock_usage_id(
            account_id=ACCOUNT, region="us-east-1", request_id=request_id
        ),
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=EVENT,
        window_end=EVENT,
        provider="aws",
        channel="bedrock",
        source_account_id=ACCOUNT,
        source_region="us-east-1",
        provider_request_id=request_id,
        request_count=1,
        input_tokens=100,
        output_tokens=10,
        caller_identity_arn=caller,
        lineage=RawLineage(
            raw_batch_id="provider", raw_object_uri="provider.jsonl", ingested_at=NOV
        ),
        normalized_at=NOV,
    )


def _gateway(provider: UsageObservation, event_id: str) -> UsageObservation:
    return replace(
        provider,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway", gateway_event_id=event_id
        ),
        observation_source=ObservationSource.GATEWAY,
        caller_identity_arn=None,
        lineage=replace(provider.lineage, raw_batch_id="gateway", raw_object_uri="gateway.jsonl"),
    )


def _estimate(observation: UsageObservation, total: str | None) -> RequestEstimate:
    return RequestEstimate(
        usage_observation_id=observation.usage_observation_id,
        pricing_policy_id="pricing-v1",
        required_metrics=(PricingMetric.INPUT_TOKENS,),
        currency="USD",
        contract_version=None,
        components=(),
        status=RequestEstimateStatus.PRICED
        if total is not None
        else RequestEstimateStatus.INCOMPLETE,
        total_amount=None if total is None else Decimal(total),
    )


class Evidence:
    """A consolidation, its ownership results and one estimate per primary request."""

    def __init__(self, *requests: tuple[str, str | None, str | None], extra=()) -> None:
        totals = {request_id: total for request_id, _, total in requests}
        observations = [_provider(request_id, caller) for request_id, caller, _ in requests]
        self.consolidation: RequestConsolidationBatch = consolidate_bedrock_requests(
            [*observations, *extra]
        )
        self.ownership = resolve_ownership(self.consolidation.groups, MAPPINGS)
        self.estimates = tuple(
            _estimate(primary, totals[primary.provider_request_id])
            for primary in self.consolidation.primary_observations
        )


def _standard() -> Evidence:
    """Two app-a requests, one app-b, one in conflict and one unattributed.

    Estimated cost: app-a 0.60 + 0.40 = 1.00, app-b 0.50, conflict 0.30, unattributed
    0.20, total 2.00. Requests: app-a 2, app-b 1, conflict 1, unattributed 1, total 5.
    """
    return Evidence(
        ("r1", _user("app-a"), "0.60"),
        ("r2", _user("app-a"), "0.40"),
        ("r3", _user("app-b"), "0.50"),
        ("r4", _user("shared"), "0.30"),
        ("r5", _user("nobody"), "0.20"),
    )


def _line(
    name: str,
    amount: str,
    charge_type: ChargeType = USAGE,
    *,
    tags: dict[str, str] | None = None,
    usage_start: datetime | None = OCT,
    currency: str = "USD",
) -> BillingLine:
    return BillingLine(
        billing_line_id=name,
        export_snapshot_id=SNAPSHOT,
        billing_period_start=OCT,
        billing_period_end=NOV,
        provider="aws",
        channel="bedrock",
        source_account_id=ACCOUNT,
        charge_type=charge_type,
        net_amount=Decimal(amount),
        currency=currency,
        billing_status=BillingStatus.FINAL,
        lineage=RawLineage(
            raw_batch_id=REVISION,
            raw_object_uri="bill.csv",
            raw_record_locator=f"row:{name}",
            ingested_at=NOV,
        ),
        normalized_at=NOV,
        usage_start=usage_start,
        usage_end=None if usage_start is None else NOV,
        cost_allocation_tags_json=(
            None if tags is None else json.dumps(tags, sort_keys=True, separators=(",", ":"))
        ),
    )


def _snapshot(*lines: BillingLine, complete: bool = True) -> BillingSnapshot:
    return BillingSnapshot(
        snapshot_id=SNAPSHOT, source_version="v1", scope=SCOPE, is_complete=complete, lines=lines
    )


def _rule(charge_type: ChargeType, method: AllocationMethod, *tag_keys: str) -> AllocationRule:
    return AllocationRule(charge_type=charge_type, method=method, tag_keys=tag_keys)


def _policy(*rules: AllocationRule, default=UNALLOCATED, unit: str = "0.01") -> AllocationPolicy:
    return AllocationPolicy(
        profile="synthetic-allocation-policy/v1",
        allocation_policy_id="policy-v1",
        synthetic=True,
        monetary_unit=Decimal(unit),
        default_method=default,
        rules=rules,
    )


def _allocate(
    snapshot: BillingSnapshot,
    policy: AllocationPolicy,
    evidence: Evidence | None = None,
    *,
    usage_complete: bool = True,
    stale_because: tuple[str, ...] = (),
    mappings=MAPPINGS,
) -> PolicyAllocation:
    evidence = evidence or _standard()
    return allocate_bill(
        snapshot,
        revision_id=REVISION,
        stale_because=stale_because,
        policy=policy,
        mappings=mappings,
        ownership=evidence.ownership,
        request_estimates=evidence.estimates,
        consolidation=evidence.consolidation,
        usage_complete=usage_complete,
        currency="USD",
    )


def _only(allocation: PolicyAllocation):
    (line,) = allocation.lines
    return line


def _shares(line) -> dict[str, Decimal]:
    return {share.owner_id: share.amount for share in line.shares}


def _weights(basis) -> dict[str | None, Decimal]:
    return {row.owner_id: row.weight for row in basis.weights}


def _conserves(allocation: PolicyAllocation) -> bool:
    return all(
        sum((s.amount for s in row.shares), Decimal(0)) + row.unallocated_amount
        == row.line.net_amount
        for row in allocation.lines
    ) and (allocation.allocated_total + allocation.unallocated_total == allocation.total_amount)


# --- Pooled estimated-cost share ---------------------------------------------------------


def test_estimated_cost_share_weights_owners_by_their_whole_period_estimates():
    allocation = _allocate(_snapshot(_line("usage", "10.00")), _policy(_rule(USAGE, COST_SHARE)))
    line = _only(allocation)
    basis = line.basis

    assert basis.method == COST_SHARE
    assert basis.weight_unit == "USD"
    assert basis.weighting_policy_id == "account-period-pooled-v1"
    # Unattributed 0.20 and conflict 0.30 form the one ownerless weight of 0.50.
    assert _weights(basis) == {
        "app-a": Decimal("1.00"),
        "app-b": Decimal("0.50"),
        None: Decimal("0.50"),
    }
    assert basis.owned_weight == Decimal("1.50")
    assert basis.unattributed_weight == Decimal("0.20")
    assert basis.conflict_weight == Decimal("0.30")
    assert basis.total_weight == Decimal("2.00")

    # 1,000 cents × 1.00 / 2.00 = 500; × 0.50 / 2.00 = 250 each for app-b and ownerless.
    assert line.kind == AllocationKind.USAGE_WEIGHTED
    assert line.policy_method == COST_SHARE
    assert line.from_default is False
    assert _shares(line) == {"app-a": Decimal("5.00"), "app-b": Decimal("2.50")}
    assert line.unallocated_amount == Decimal("2.50")
    assert line.unallocated_reasons == (
        UnallocatedReason.OWNERSHIP_CONFLICT,
        UnallocatedReason.UNATTRIBUTED_USAGE,
    )
    assert _conserves(allocation)


def test_one_pooled_basis_applies_to_every_line_its_rule_covers():
    allocation = _allocate(
        _snapshot(_line("large", "3.00"), _line("small", "1.00")),
        _policy(_rule(USAGE, COST_SHARE)),
    )
    large, small = allocation.lines
    assert large.basis is small.basis is allocation.basis(COST_SHARE)
    assert allocation.bases == (large.basis,)
    # The same 1.00 : 0.50 : 0.50 weights split both lines, whatever model each bills.
    assert _shares(large) == {"app-a": Decimal("1.50"), "app-b": Decimal("0.75")}
    assert _shares(small) == {"app-a": Decimal("0.50"), "app-b": Decimal("0.25")}
    assert "not a measurement" in large.explanation


def test_unknown_and_conflicting_owners_stay_distinct_in_the_basis():
    basis = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, COST_SHARE)))
    ).basis
    by_request = {row.provider_request_id: row for row in basis.requests}

    assert by_request["r4"].ownership_status == OwnershipStatus.CONFLICT
    assert by_request["r4"].conflicting_owner_ids == ("app-a", "app-b")
    assert by_request["r4"].owner_id is None
    assert by_request["r5"].ownership_status == OwnershipStatus.UNATTRIBUTED
    assert by_request["r5"].ownership_reason == OwnershipReason.NO_MAPPING_IN_FORCE
    assert by_request["r1"].owner_id == "app-a"
    assert by_request["r1"].weight == Decimal("0.60")
    assert all(row.estimate_status == RequestEstimateStatus.PRICED for row in basis.requests)


def test_only_unattributed_usage_leaves_the_whole_line_unallocated_with_its_reason():
    evidence = Evidence(("r5", _user("nobody"), "0.20"))
    line = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, COST_SHARE)), evidence)
    )
    assert line.basis.usable is True
    assert _weights(line.basis) == {None: Decimal("0.20")}
    assert line.shares == ()
    assert line.unallocated_amount == Decimal("1.00")
    assert line.unallocated_reasons == (UnallocatedReason.UNATTRIBUTED_USAGE,)


# --- Pooled request share ----------------------------------------------------------------


def test_request_share_counts_consolidated_requests_by_owner():
    line = _only(
        _allocate(_snapshot(_line("usage", "10.00")), _policy(_rule(USAGE, REQUEST_SHARE)))
    )
    basis = line.basis
    assert basis.weight_unit == "requests"
    assert _weights(basis) == {"app-a": Decimal(2), "app-b": Decimal(1), None: Decimal(2)}
    assert basis.unattributed_weight == Decimal(1)
    assert basis.conflict_weight == Decimal(1)
    # 1,000 cents × 2/5 = 400, × 1/5 = 200, ownerless × 2/5 = 400.
    assert _shares(line) == {"app-a": Decimal("4.00"), "app-b": Decimal("2.00")}
    assert line.unallocated_amount == Decimal("4.00")
    assert line.unallocated_reasons == (
        UnallocatedReason.OWNERSHIP_CONFLICT,
        UnallocatedReason.UNATTRIBUTED_USAGE,
    )


def test_request_share_counts_each_request_once_not_each_record():
    first = _provider("r1", _user("app-a"))
    gateway_copy = _gateway(first, "evt-1")
    redelivered = replace(first, lineage=replace(first.lineage, raw_object_uri="again.jsonl"))
    evidence = Evidence(
        ("r1", _user("app-a"), "0.10"),
        ("r2", _user("app-b"), "0.10"),
        extra=(gateway_copy, redelivered),
    )
    assert len(evidence.consolidation.deduplication.replays) == 1
    statuses = {group.status for group in evidence.consolidation.groups}
    assert statuses == {ConsolidationStatus.CORRELATED, ConsolidationStatus.SINGLE_SOURCE}

    line = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, REQUEST_SHARE)), evidence)
    )
    # Four records, two requests: one each.
    assert _weights(line.basis) == {"app-a": Decimal(1), "app-b": Decimal(1)}
    assert _shares(line) == {"app-a": Decimal("0.50"), "app-b": Decimal("0.50")}
    assert line.unallocated_reasons == ()


def test_request_share_survives_missing_prices_but_estimated_cost_share_does_not():
    evidence = Evidence(
        ("r1", _user("app-a"), "0.60"),
        ("r2", _user("app-b"), None),
    )
    policy = _policy(_rule(USAGE, REQUEST_SHARE), _rule(ChargeType.FEE, COST_SHARE))
    allocation = _allocate(
        _snapshot(_line("usage", "1.00"), _line("fee", "1.00", ChargeType.FEE)), policy, evidence
    )
    fee, usage = allocation.lines

    assert usage.basis.method == REQUEST_SHARE
    assert _shares(usage) == {"app-a": Decimal("0.50"), "app-b": Decimal("0.50")}

    # The unpriced estimate stays unknown, never zero, and blocks the whole cost basis.
    cost = fee.basis
    assert cost.method == COST_SHARE
    assert cost.usable is False
    assert cost.weights == ()
    assert cost.blocking_reasons == (UnallocatedReason.INCOMPLETE_ESTIMATES,)
    assert cost.owned_weight is None and cost.total_weight is None
    unpriced = next(row for row in cost.requests if row.provider_request_id == "r2")
    assert unpriced.weight is None
    assert unpriced.estimate_status == RequestEstimateStatus.INCOMPLETE
    assert fee.shares == ()
    assert fee.unallocated_amount == Decimal("1.00")
    assert fee.unallocated_reasons == (UnallocatedReason.INCOMPLETE_ESTIMATES,)
    assert fee.kind == AllocationKind.USAGE_WEIGHTED
    assert "partial evidence" in fee.explanation
    assert [basis.method for basis in allocation.bases] == [COST_SHARE, REQUEST_SHARE]


# --- Incomplete evidence -----------------------------------------------------------------


@pytest.mark.parametrize("method", [COST_SHARE, REQUEST_SHARE])
def test_incomplete_usage_blocks_pooled_weights(method):
    line = _only(
        _allocate(
            _snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, method)), usage_complete=False
        )
    )
    assert line.basis.weights == ()
    assert line.basis.blocking_reasons == (UnallocatedReason.INCOMPLETE_USAGE,)
    assert line.basis.total_weight is None
    assert line.shares == ()
    assert line.unallocated_amount == Decimal("1.00")
    assert line.unallocated_reasons == (UnallocatedReason.INCOMPLETE_USAGE,)
    # The surviving requests are still listed, so the explanation can name them.
    assert len(line.basis.requests) == 5


@pytest.mark.parametrize("method", [COST_SHARE, REQUEST_SHARE])
def test_unresolved_consolidation_blocks_pooled_weights(method):
    # A gateway event whose provider record never arrived does not establish a request.
    orphan = _gateway(_provider("r9", None), "evt-9")
    evidence = Evidence(("r1", _user("app-a"), "0.60"), extra=(orphan,))
    assert evidence.consolidation.has_unresolved is True

    line = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, method)), evidence)
    )
    assert line.basis.weights == ()
    assert line.basis.blocking_reasons == (UnallocatedReason.UNRESOLVED_CONSOLIDATION,)
    assert line.unallocated_amount == Decimal("1.00")
    unresolved = next(row for row in line.basis.requests if row.primary_observation_id is None)
    assert unresolved.consolidation_status == ConsolidationStatus.UNRESOLVED
    assert unresolved.ownership_reason == OwnershipReason.REQUEST_NOT_CONSOLIDATED
    assert unresolved.weight is None


def test_conflicting_replay_blocks_pooled_weights():
    first = _provider("r1", _user("app-a"))
    disagreeing = replace(
        first, output_tokens=11, lineage=replace(first.lineage, raw_object_uri="again.jsonl")
    )
    evidence = Evidence(("r2", _user("app-b"), "0.10"), extra=(first, disagreeing))
    assert evidence.consolidation.deduplication.conflicts

    line = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, REQUEST_SHARE)), evidence)
    )
    assert line.unallocated_reasons == (UnallocatedReason.UNRESOLVED_CONSOLIDATION,)
    assert line.shares == ()


def test_every_blocking_reason_is_reported():
    evidence = Evidence(("r1", _user("app-a"), None))
    line = _only(
        _allocate(
            _snapshot(_line("usage", "1.00")),
            _policy(_rule(USAGE, COST_SHARE)),
            evidence,
            usage_complete=False,
        )
    )
    assert line.unallocated_reasons == (
        UnallocatedReason.INCOMPLETE_ESTIMATES,
        UnallocatedReason.INCOMPLETE_USAGE,
    )


@pytest.mark.parametrize("method", [COST_SHARE, REQUEST_SHARE])
def test_no_requests_leaves_pooled_lines_unallocated(method):
    line = _only(
        _allocate(_snapshot(_line("usage", "1.00")), _policy(_rule(USAGE, method)), Evidence())
    )
    assert line.basis.requests == ()
    assert line.basis.weights == ()
    assert line.basis.blocking_reasons == (UnallocatedReason.NO_USAGE_BASIS,)
    assert line.basis.total_weight == Decimal(0)
    assert line.unallocated_amount == Decimal("1.00")
    assert line.unallocated_reasons == (UnallocatedReason.NO_USAGE_BASIS,)


def test_zero_estimates_give_no_cost_basis_but_still_count_as_requests():
    evidence = Evidence(("r1", _user("app-a"), "0"), ("r2", _user("app-b"), "0.00"))
    policy = _policy(_rule(USAGE, COST_SHARE), _rule(ChargeType.FEE, REQUEST_SHARE))
    fee, usage = _allocate(
        _snapshot(_line("usage", "1.00"), _line("fee", "1.00", ChargeType.FEE)), policy, evidence
    ).lines

    assert usage.unallocated_reasons == (UnallocatedReason.NO_USAGE_BASIS,)
    assert usage.unallocated_amount == Decimal("1.00")
    assert _shares(fee) == {"app-a": Decimal("0.50"), "app-b": Decimal("0.50")}


# --- Direct by tag -----------------------------------------------------------------------


FEE = ChargeType.FEE
TAG_POLICY = _policy(_rule(FEE, DIRECT, "team"))


def test_direct_by_tag_gives_the_whole_amount_to_the_single_owner():
    line = _only(
        _allocate(_snapshot(_line("fee", "0.75", FEE, tags={"team": "app-a"})), TAG_POLICY)
    )
    assert line.kind == AllocationKind.DIRECT
    assert line.tag_keys == ("team",)
    assert line.basis is None
    assert line.tag_ownership.status == OwnershipStatus.ATTRIBUTED
    assert line.mapping_ids == ("own-tag-a",)
    assert line.allocation.weights == (AllocationWeight(owner_id="app-a", weight=Decimal(1)),)
    assert _shares(line) == {"app-a": Decimal("0.75")}
    assert line.unallocated_amount == Decimal(0)
    assert line.unallocated_reasons == ()


def test_direct_by_tag_keeps_a_negative_amount_negative():
    line = _only(
        _allocate(
            _snapshot(_line("credit", "-0.50", ChargeType.CREDIT, tags={"team": "app-a"})),
            _policy(_rule(ChargeType.CREDIT, DIRECT, "team")),
        )
    )
    assert _shares(line) == {"app-a": Decimal("-0.50")}


@pytest.mark.parametrize(
    ("tags", "ownership_reason"),
    [
        (None, OwnershipReason.NO_OWNERSHIP_EVIDENCE),
        ({"other": "app-a"}, OwnershipReason.NO_OWNERSHIP_EVIDENCE),
        ({"team": "unknown"}, OwnershipReason.NO_MAPPING_IN_FORCE),
        ({"team": "old"}, OwnershipReason.NO_MAPPING_IN_FORCE),
    ],
    ids=["no-tags", "unlisted-key", "unmapped-value", "expired-mapping"],
)
def test_missing_or_unmapped_tag_leaves_the_line_unallocated(tags, ownership_reason):
    line = _only(_allocate(_snapshot(_line("fee", "0.75", FEE, tags=tags)), TAG_POLICY))
    assert line.shares == ()
    assert line.unallocated_amount == Decimal("0.75")
    assert line.unallocated_reasons == (UnallocatedReason.UNTAGGED,)
    assert line.tag_ownership.reason == ownership_reason
    assert line.mapping_ids == ()


def test_expired_tag_mapping_is_kept_as_evidence_that_did_not_apply():
    line = _only(_allocate(_snapshot(_line("fee", "0.75", FEE, tags={"team": "old"})), TAG_POLICY))
    (match,) = line.tag_ownership.matches
    assert match.mapping.mapping_id == "own-tag-old"
    assert match.in_force is False
    assert "own-tag-old" in line.explanation


def test_conflicting_tag_owners_leave_the_line_unallocated():
    line = _only(_allocate(_snapshot(_line("fee", "0.75", FEE, tags={"team": "both"})), TAG_POLICY))
    assert line.unallocated_reasons == (UnallocatedReason.TAG_CONFLICT,)
    assert line.tag_ownership.conflicting_application_ids == ("app-a", "app-b")
    assert line.shares == ()
    assert line.unallocated_amount == Decimal("0.75")


def test_tag_without_a_usage_start_is_not_evaluated_at_an_invented_time():
    line = _only(
        _allocate(
            _snapshot(_line("fee", "0.75", FEE, tags={"team": "app-a"}, usage_start=None)),
            TAG_POLICY,
        )
    )
    assert line.unallocated_reasons == (UnallocatedReason.NO_EVALUATION_TIME,)
    assert line.tag_ownership.reason == OwnershipReason.NO_EVALUATION_TIME
    assert line.tag_ownership.evaluated_at is None
    assert line.unallocated_amount == Decimal("0.75")


def test_direct_by_tag_does_not_depend_on_usage_evidence():
    orphan = _gateway(_provider("r9", None), "evt-9")
    evidence = Evidence(("r1", _user("app-a"), None), extra=(orphan,))
    line = _only(
        _allocate(
            _snapshot(_line("fee", "0.75", FEE, tags={"team": "app-a"})),
            TAG_POLICY,
            evidence,
            usage_complete=False,
        )
    )
    assert _shares(line) == {"app-a": Decimal("0.75")}


def test_only_tag_class_mappings_decide_a_billing_line():
    # The tag value equals a caller identity key, which must not match a line's tag.
    line = _only(
        _allocate(_snapshot(_line("fee", "0.75", FEE, tags={"team": _user("app-a")})), TAG_POLICY)
    )
    assert line.unallocated_reasons == (UnallocatedReason.UNTAGGED,)


# --- Policy rules and defaults -----------------------------------------------------------


def test_a_charge_type_without_a_rule_uses_the_default_method():
    allocation = _allocate(
        _snapshot(_line("usage", "1.00"), _line("credit", "-1.00", ChargeType.CREDIT)),
        _policy(_rule(USAGE, COST_SHARE)),
    )
    credit, _ = allocation.lines
    assert credit.policy_method == UNALLOCATED
    assert credit.from_default is True
    assert credit.kind == AllocationKind.UNALLOCATED
    assert credit.allocation.weights == ()
    assert credit.unallocated_amount == Decimal("-1.00")
    assert credit.unallocated_reasons == (UnallocatedReason.POLICY_UNALLOCATED,)


def test_an_explicit_unallocated_rule_is_not_the_default():
    line = _only(
        _allocate(
            _snapshot(_line("usage", "1.00")),
            _policy(_rule(USAGE, UNALLOCATED), default=COST_SHARE),
        )
    )
    assert line.from_default is False
    assert line.unallocated_reasons == (UnallocatedReason.POLICY_UNALLOCATED,)
    assert line.basis is None


def test_an_allocating_default_applies_to_fees_taxes_and_credits_alike():
    allocation = _allocate(
        _snapshot(
            _line("tax", "2.00", ChargeType.TAX),
            _line("credit", "-2.00", ChargeType.CREDIT),
        ),
        _policy(default=REQUEST_SHARE),
    )
    credit, tax = allocation.lines
    # Weights 2 : 1 : 2 (ownerless) of 200 cents give 80, 40 and 80.
    assert credit.from_default is True and tax.from_default is True
    assert _shares(tax) == {"app-a": Decimal("0.80"), "app-b": Decimal("0.40")}
    assert tax.unallocated_amount == Decimal("0.80")
    assert _shares(credit) == {"app-a": Decimal("-0.80"), "app-b": Decimal("-0.40")}
    assert credit.unallocated_amount == Decimal("-0.80")


def test_bases_are_built_only_for_methods_some_line_uses():
    allocation = _allocate(
        _snapshot(_line("fee", "0.75", FEE, tags={"team": "app-a"})),
        _policy(_rule(USAGE, COST_SHARE), _rule(FEE, DIRECT, "team")),
    )
    assert allocation.bases == ()


# --- Money -------------------------------------------------------------------------------


def test_negative_amounts_use_the_cores_remainder_rule():
    evidence = Evidence(
        ("r1", _user("app-a"), "0.10"),
        ("r2", _user("app-b"), "0.10"),
        ("r3", _user("app-c"), "0.10"),
    )
    line = _only(
        _allocate(
            _snapshot(_line("credit", "-1.00", ChargeType.CREDIT)),
            _policy(_rule(ChargeType.CREDIT, REQUEST_SHARE)),
            evidence,
        )
    )
    # 100 cents / 3 = 33 each with 1 left over; the tie goes to the first owner, app-a.
    assert _shares(line) == {
        "app-a": Decimal("-0.34"),
        "app-b": Decimal("-0.33"),
        "app-c": Decimal("-0.33"),
    }
    assert line.unallocated_amount == Decimal(0)


def test_a_negative_unallocated_total_is_kept():
    allocation = _allocate(
        _snapshot(_line("usage", "1.00"), _line("credit", "-3.00", ChargeType.CREDIT)),
        _policy(_rule(USAGE, COST_SHARE)),
    )
    # Usage: 100 cents × 0.50 / 2.00 = 25 ownerless; the credit adds -300.
    assert allocation.unallocated_total == Decimal("-2.75")
    assert allocation.allocated_total == Decimal("0.75")
    assert allocation.total_amount == Decimal("-2.00")
    assert _conserves(allocation)


def test_every_line_is_divided_by_the_allocation_core():
    policy = _policy(_rule(USAGE, COST_SHARE), _rule(FEE, DIRECT, "team"))
    allocation = _allocate(
        _snapshot(
            _line("usage", "0.840015"),
            _line("fee", "0.75", FEE, tags={"team": "app-a"}),
            _line("credit", "-1.00", ChargeType.CREDIT),
        ),
        replace(policy, monetary_unit=Decimal("0.000001")),
    )
    for row in allocation.lines:
        assert row.allocation == allocate_billing_line(
            row.line,
            allocation_policy_id="policy-v1",
            weights=row.allocation.weights,
            monetary_unit=Decimal("0.000001"),
        )
        assert row.allocation.monetary_unit == Decimal("0.000001")
        assert row.allocation.currency == "USD"
    usage = next(row for row in allocation.lines if row.billing_line_id == "usage")
    assert usage.allocation.weights == usage.basis.weights
    # 840,015 units × 1.00/2.00 = 420,007.5; × 0.50/2.00 = 210,003.75 for app-b and
    # ownerless. Floors leave 2 units; the remainders 0.75, 0.75 and 0.5 give one each to
    # app-b and the ownerless share, which ties after the named owner.
    assert _shares(usage) == {"app-a": Decimal("0.420007"), "app-b": Decimal("0.210004")}
    assert usage.unallocated_amount == Decimal("0.210004")
    assert _conserves(allocation)


def test_owner_totals_separate_direct_and_usage_weighted_amounts():
    allocation = _allocate(
        _snapshot(_line("usage", "10.00"), _line("fee", "0.75", FEE, tags={"team": "app-a"})),
        _policy(_rule(USAGE, COST_SHARE), _rule(FEE, DIRECT, "team")),
    )
    owners = {row.owner_id: row for row in allocation.by_owner}
    assert list(owners) == ["app-a", "app-b"]
    assert (owners["app-a"].direct, owners["app-a"].usage_weighted) == (
        Decimal("0.75"),
        Decimal("5.00"),
    )
    assert owners["app-a"].total == Decimal("5.75")
    assert (owners["app-b"].direct, owners["app-b"].total) == (Decimal(0), Decimal("2.50"))


# --- Identity of the bill ----------------------------------------------------------------


def test_the_allocation_names_the_bill_it_divides_and_its_staleness():
    allocation = _allocate(
        _snapshot(_line("usage", "1.00")),
        _policy(_rule(USAGE, COST_SHARE)),
        stale_because=("revision-v2",),
    )
    assert allocation.revision_id == REVISION
    assert allocation.snapshot_id == SNAPSHOT
    assert allocation.stale is True
    assert allocation.stale_because == ("revision-v2",)
    assert allocation.allocation_policy_id == "policy-v1"
    (line,) = allocation.lines
    assert (line.revision_id, line.snapshot_id) == (REVISION, SNAPSHOT)
    assert line.allocation.allocation_policy_id == "policy-v1"


def test_an_incomplete_snapshot_is_refused():
    with pytest.raises(ValueError, match="complete billing snapshot"):
        _allocate(_snapshot(_line("usage", "1.00"), complete=False), _policy())


def test_results_that_describe_different_requests_are_refused():
    evidence = _standard()
    with pytest.raises(ValueError, match="one estimate per provider-primary record"):
        allocate_bill(
            _snapshot(_line("usage", "1.00")),
            revision_id=REVISION,
            policy=_policy(_rule(USAGE, COST_SHARE)),
            mappings=MAPPINGS,
            ownership=evidence.ownership,
            request_estimates=evidence.estimates[1:],
            consolidation=evidence.consolidation,
            usage_complete=True,
            currency="USD",
        )


def test_a_line_in_another_currency_is_refused():
    with pytest.raises(ValueError, match="scenario currency"):
        _allocate(_snapshot(_line("usage", "1.00", currency="EUR")), _policy())


# --- Determinism -------------------------------------------------------------------------


def _mixed_policy() -> AllocationPolicy:
    return _policy(
        _rule(USAGE, COST_SHARE),
        _rule(ChargeType.TAX, REQUEST_SHARE),
        _rule(FEE, DIRECT, "team"),
        unit="0.000001",
    )


def _mixed_lines() -> tuple[BillingLine, ...]:
    return (
        _line("a-usage", "0.792"),
        _line("b-usage", "0.840015"),
        _line("c-fee", "0.75", FEE, tags={"team": "app-a"}),
        _line("d-tax", "0.333333", ChargeType.TAX),
        _line("e-credit", "-1.00", ChargeType.CREDIT),
    )


def test_input_order_changes_nothing():
    evidence = _standard()
    baseline = _allocate(_snapshot(*_mixed_lines()), _mixed_policy(), evidence)

    reordered = allocate_bill(
        _snapshot(*reversed(_mixed_lines())),
        revision_id=REVISION,
        policy=_mixed_policy(),
        mappings=tuple(reversed(MAPPINGS)),
        ownership=tuple(reversed(evidence.ownership)),
        request_estimates=tuple(reversed(evidence.estimates)),
        consolidation=evidence.consolidation,
        usage_complete=True,
        currency="USD",
    )
    assert reordered == baseline
    assert [row.billing_line_id for row in baseline.lines] == sorted(
        line.billing_line_id for line in _mixed_lines()
    )


def test_the_ambient_decimal_context_changes_nothing():
    evidence = Evidence(
        ("r1", _user("app-a"), "0.123456789"),
        ("r2", _user("app-b"), "0.987654321"),
        ("r3", _user("nobody"), "0.111111111"),
    )
    baseline = _allocate(_snapshot(*_mixed_lines()), _mixed_policy(), evidence)

    with localcontext(Context(prec=2, rounding=ROUND_DOWN)):
        hostile = _allocate(_snapshot(*_mixed_lines()), _mixed_policy(), evidence)

    assert hostile == baseline
    assert baseline.basis(COST_SHARE).owned_weight == Decimal("1.111111110")
    assert baseline.basis(COST_SHARE).total_weight == Decimal("1.222222221")
    assert _conserves(baseline)
