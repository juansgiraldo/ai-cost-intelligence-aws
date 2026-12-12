"""Divide the active bill between applications under the scenario's declared policy.

This is policy-based allocation, not a measurement of what each application consumed.
The policy names one method per charge type, and every line of the active bill is
divided by that method, or by the policy's default when its charge type has no rule.
This module builds the weights each method calls for and hands every line, with its
weights, to the allocation core, which alone splits money. It never splits an amount
itself, so signs, the monetary unit and exact conservation are the core's guarantees.

The two pooled methods build one set of weights from the whole billing period's
consolidated requests, across every model, and apply it to every line their rule covers.
An owner's pooled share of a line is therefore an accounting outcome, not evidence that
the owner used that model or caused that line. Requests whose owner is unknown and
requests whose owner is in conflict both contribute to a single weight without an owner,
so their share stays unallocated, and the basis keeps the two apart for the explanation.

Incomplete evidence never yields complete-looking weights. Pooled weights are built only
from usage that is complete and fully consolidated, and estimated-cost weights only when
every request is priced. Otherwise the lines that would use them stay unallocated with
the reasons why. A missing estimate stays unknown and is never counted as zero.

Results are independent of the order of the lines, requests, estimates and mappings, and
of the ambient Decimal context.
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
from enum import StrEnum

from ai_cost_intelligence.attribution.ownership import (
    OwnershipMapping,
    OwnershipReason,
    OwnershipResolution,
    OwnershipStatus,
    RequestOwnership,
    resolve_billing_line_tags,
)
from ai_cost_intelligence.contracts.billing import BillingLine, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingSnapshot
from ai_cost_intelligence.contracts.pricing import RequestEstimate, RequestEstimateStatus
from ai_cost_intelligence.reconciliation.allocation import (
    AllocatedShare,
    AllocationWeight,
    BillingAllocation,
    allocate_billing_line,
)
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    RequestConsolidationBatch,
)

__all__ = [
    "POOLED_WEIGHTING_POLICY_ID",
    "REQUEST_WEIGHT_UNIT",
    "AllocationKind",
    "AllocationMethod",
    "AllocationPolicy",
    "AllocationRule",
    "LineAllocation",
    "OwnerAllocation",
    "PolicyAllocation",
    "PooledBasis",
    "RequestWeight",
    "UnallocatedReason",
    "allocate_bill",
    "pooled_basis",
]

POOLED_WEIGHTING_POLICY_ID = "account-period-pooled-v1"
"""One set of weights from the whole period's requests, across every model, per method."""

REQUEST_WEIGHT_UNIT = "requests"
"""The unit of request-share weights. Estimated-cost weights are in the scenario currency."""


# --- Policy ------------------------------------------------------------------------------


class AllocationMethod(StrEnum):
    """How a policy rule divides a billing line."""

    POOLED_ESTIMATED_COST_SHARE = "pooled_estimated_cost_share"
    POOLED_REQUEST_SHARE = "pooled_request_share"
    DIRECT_BY_TAG = "direct_by_tag"
    UNALLOCATED = "unallocated"


_POOLED = (AllocationMethod.POOLED_ESTIMATED_COST_SHARE, AllocationMethod.POOLED_REQUEST_SHARE)


@dataclass(frozen=True, kw_only=True)
class AllocationRule:
    charge_type: ChargeType
    method: AllocationMethod
    tag_keys: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class AllocationPolicy:
    profile: str
    allocation_policy_id: str
    synthetic: bool
    monetary_unit: Decimal
    default_method: AllocationMethod
    rules: tuple[AllocationRule, ...]

    def rule_for(self, charge_type: ChargeType) -> AllocationRule:
        """The declared rule for a charge type, or the default method when none is declared."""
        for rule in self.rules:
            if rule.charge_type == charge_type:
                return rule
        return AllocationRule(charge_type=charge_type, method=self.default_method)

    def has_rule_for(self, charge_type: ChargeType) -> bool:
        return any(rule.charge_type == charge_type for rule in self.rules)


# --- Result vocabulary -------------------------------------------------------------------


class AllocationKind(StrEnum):
    """What the policy instructed for a line: the method family it records.

    The kind follows the rule, not the outcome. A usage-weighted line whose weights could
    not be built is still usage-weighted, with its whole amount unallocated and a reason.
    """

    DIRECT = "direct"
    USAGE_WEIGHTED = "usage_weighted"
    UNALLOCATED = "unallocated"


_KIND = {
    AllocationMethod.POOLED_ESTIMATED_COST_SHARE: AllocationKind.USAGE_WEIGHTED,
    AllocationMethod.POOLED_REQUEST_SHARE: AllocationKind.USAGE_WEIGHTED,
    AllocationMethod.DIRECT_BY_TAG: AllocationKind.DIRECT,
    AllocationMethod.UNALLOCATED: AllocationKind.UNALLOCATED,
}


class UnallocatedReason(StrEnum):
    """Why some or all of a line's amount is not allocated to an owner."""

    # Part of a pooled line: the share of the weight that has no owner.
    UNATTRIBUTED_USAGE = "unattributed_usage"
    OWNERSHIP_CONFLICT = "ownership_conflict"
    # A whole pooled line: no usable weights.
    INCOMPLETE_USAGE = "incomplete_usage"
    UNRESOLVED_CONSOLIDATION = "unresolved_consolidation"
    INCOMPLETE_ESTIMATES = "incomplete_estimates"
    NO_USAGE_BASIS = "no_usage_basis"
    # A whole direct line.
    UNTAGGED = "untagged"
    TAG_CONFLICT = "tag_conflict"
    NO_EVALUATION_TIME = "no_evaluation_time"
    # A whole line the policy leaves unallocated.
    POLICY_UNALLOCATED = "policy_unallocated"


def _reasons(found: Iterable[UnallocatedReason]) -> tuple[UnallocatedReason, ...]:
    return tuple(sorted(set(found), key=lambda reason: reason.value))


# --- Exact arithmetic --------------------------------------------------------------------

# Weights and totals are sums of exact decimals. This context is wide enough that addition
# never rounds, and it traps if anything would, so the ambient context cannot change them.
_EXACT = Context(
    prec=MAX_PREC,
    rounding=ROUND_HALF_EVEN,
    Emax=MAX_EMAX,
    Emin=MIN_EMIN,
    traps=[InvalidOperation, Inexact],
)


def _exact_sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext(_EXACT):
        return sum(values, Decimal(0))


# --- Pooled bases ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RequestWeight:
    """One consolidated request and what it contributes to a pooled basis.

    `group_key` is the sorted identities of every observation in the consolidation group,
    the same order ownership results use. `weight` is the request's estimate total for the
    estimated-cost share, or 1 for the request share. It is None when the contribution is
    unknown: an estimate that is not priced, or a group without a provider-primary record.
    """

    group_key: tuple[str, ...]
    primary_observation_id: str | None
    provider_request_id: str | None
    consolidation_status: ConsolidationStatus
    ownership_status: OwnershipStatus
    ownership_reason: OwnershipReason | None
    owner_id: str | None
    conflicting_owner_ids: tuple[str, ...]
    estimate_status: RequestEstimateStatus | None
    weight: Decimal | None


@dataclass(frozen=True, kw_only=True)
class PooledBasis:
    """The period-wide weights of one pooled method, or why there are none.

    `weights` is exactly what the allocation core receives for every line under this
    method: one row per owner, plus one row without an owner for the unattributed and
    conflicting requests together. It is empty when the basis is blocked or has no
    positive weight, and every line using it then stays unallocated with
    `blocking_reasons`. The ownerless row is split into `unattributed_weight` and
    `conflict_weight` here, so unknown and conflicting ownership stay distinguishable.
    The weight totals are None when the basis is blocked, because they would understate
    weights that are not known.

    The weights are pooled over the whole billing period and every model. A share
    allocated with them is a declared accounting policy, not a measurement of an owner's
    use of a particular model or line.
    """

    method: AllocationMethod
    weight_unit: str
    requests: tuple[RequestWeight, ...]
    blocking_reasons: tuple[UnallocatedReason, ...]
    weights: tuple[AllocationWeight, ...]
    owned_weight: Decimal | None
    unattributed_weight: Decimal | None
    conflict_weight: Decimal | None
    weighting_policy_id: str = POOLED_WEIGHTING_POLICY_ID

    @property
    def usable(self) -> bool:
        return bool(self.weights)

    @property
    def total_weight(self) -> Decimal | None:
        parts = (self.owned_weight, self.unattributed_weight, self.conflict_weight)
        if any(part is None for part in parts):
            return None
        return _exact_sum(part for part in parts if part is not None)

    @property
    def owner_weights(self) -> tuple[AllocationWeight, ...]:
        """The weights of named owners, without the ownerless row."""
        return tuple(row for row in self.weights if row.owner_id is not None)

    @property
    def ownerless_reasons(self) -> tuple[UnallocatedReason, ...]:
        """The reasons for the ownerless share, when the basis is usable."""
        if not self.usable:
            return ()
        found = []
        if self.unattributed_weight:
            found.append(UnallocatedReason.UNATTRIBUTED_USAGE)
        if self.conflict_weight:
            found.append(UnallocatedReason.OWNERSHIP_CONFLICT)
        return _reasons(found)


def pooled_basis(
    method: AllocationMethod,
    *,
    ownership: Iterable[RequestOwnership],
    request_estimates: Iterable[RequestEstimate],
    consolidation: RequestConsolidationBatch,
    usage_complete: bool,
    currency: str,
) -> PooledBasis:
    """Build the period-wide weights of a pooled method from the run's own results.

    `ownership` must hold one result per consolidation group, and `request_estimates` one
    estimate per provider-primary record, as the runner produces them.
    """
    if method not in _POOLED:
        raise ValueError(f"{method} is not a pooled method")
    if not isinstance(usage_complete, bool):
        raise TypeError("usage_complete must be a boolean")

    rows = tuple(sorted(ownership, key=lambda row: _group_key(row)))
    estimates = _estimates_by_primary(request_estimates, currency)
    _check_correspondence(rows, estimates, consolidation)

    by_cost = method == AllocationMethod.POOLED_ESTIMATED_COST_SHARE
    requests = tuple(_request_weight(row, estimates, by_cost=by_cost) for row in rows)

    blocking: list[UnallocatedReason] = []
    if not usage_complete:
        blocking.append(UnallocatedReason.INCOMPLETE_USAGE)
    if consolidation.has_unresolved or any(row.primary_observation_id is None for row in requests):
        blocking.append(UnallocatedReason.UNRESOLVED_CONSOLIDATION)
    # A group without a provider-primary record has no estimate at all; it is reported as
    # unresolved consolidation, not as an incomplete estimate.
    if by_cost and any(
        row.primary_observation_id is not None and row.weight is None for row in requests
    ):
        blocking.append(UnallocatedReason.INCOMPLETE_ESTIMATES)

    weight_unit = currency if by_cost else REQUEST_WEIGHT_UNIT
    if blocking:
        return PooledBasis(
            method=method,
            weight_unit=weight_unit,
            requests=requests,
            blocking_reasons=_reasons(blocking),
            weights=(),
            owned_weight=None,
            unattributed_weight=None,
            conflict_weight=None,
        )

    owners: dict[str, list[Decimal]] = {}
    unattributed: list[Decimal] = []
    conflicting: list[Decimal] = []
    for row in requests:
        # Not blocked, so every contribution is known.
        assert row.weight is not None
        if row.ownership_status == OwnershipStatus.ATTRIBUTED:
            assert row.owner_id is not None
            owners.setdefault(row.owner_id, []).append(row.weight)
        elif row.ownership_status == OwnershipStatus.CONFLICT:
            conflicting.append(row.weight)
        else:
            unattributed.append(row.weight)

    owner_totals = {owner: _exact_sum(values) for owner, values in owners.items()}
    unattributed_weight = _exact_sum(unattributed)
    conflict_weight = _exact_sum(conflicting)
    ownerless = _exact_sum((unattributed_weight, conflict_weight))
    owned_weight = _exact_sum(owner_totals.values())

    weights: tuple[AllocationWeight, ...] = ()
    if _exact_sum((owned_weight, ownerless)) > 0:
        weights = tuple(
            AllocationWeight(owner_id=owner, weight=owner_totals[owner])
            for owner in sorted(owner_totals)
        )
        if unattributed or conflicting:
            weights += (AllocationWeight(owner_id=None, weight=ownerless),)

    return PooledBasis(
        method=method,
        weight_unit=weight_unit,
        requests=requests,
        blocking_reasons=() if weights else (UnallocatedReason.NO_USAGE_BASIS,),
        weights=weights,
        owned_weight=owned_weight,
        unattributed_weight=unattributed_weight,
        conflict_weight=conflict_weight,
    )


def _group_key(row: RequestOwnership) -> tuple[str, ...]:
    return tuple(sorted(o.usage_observation_id for o in row.consolidation.evidence))


def _estimates_by_primary(
    request_estimates: Iterable[RequestEstimate], currency: str
) -> dict[str, RequestEstimate]:
    found: dict[str, RequestEstimate] = {}
    for estimate in request_estimates:
        if not isinstance(estimate, RequestEstimate):
            raise TypeError("request_estimates must contain RequestEstimate records")
        if estimate.usage_observation_id in found:
            raise ValueError("request_estimates must hold one estimate per request")
        if estimate.currency != currency:
            raise ValueError("request estimates must be in the scenario currency")
        found[estimate.usage_observation_id] = estimate
    return found


def _check_correspondence(
    rows: tuple[RequestOwnership, ...],
    estimates: dict[str, RequestEstimate],
    consolidation: RequestConsolidationBatch,
) -> None:
    """Refuse results that do not describe the same requests, rather than guess."""
    owned_groups = sorted(_group_key(row) for row in rows)
    groups = sorted(
        tuple(sorted(o.usage_observation_id for o in group.evidence))
        for group in consolidation.groups
    )
    if owned_groups != groups:
        raise ValueError("ownership must hold one result per consolidation group")
    primaries = {o.usage_observation_id for o in consolidation.primary_observations}
    if set(estimates) != primaries:
        raise ValueError("request_estimates must hold one estimate per provider-primary record")


def _request_weight(
    row: RequestOwnership, estimates: dict[str, RequestEstimate], *, by_cost: bool
) -> RequestWeight:
    primary = row.consolidation.primary
    resolution = row.resolution
    estimate = None if primary is None else estimates[primary.usage_observation_id]

    weight: Decimal | None = None
    if primary is not None:
        if not by_cost:
            weight = Decimal(1)
        elif estimate is not None and estimate.status == RequestEstimateStatus.PRICED:
            weight = estimate.total_amount

    return RequestWeight(
        group_key=_group_key(row),
        primary_observation_id=None if primary is None else primary.usage_observation_id,
        provider_request_id=None if primary is None else primary.provider_request_id,
        consolidation_status=row.consolidation.status,
        ownership_status=resolution.status,
        ownership_reason=resolution.reason,
        owner_id=resolution.application_id,
        conflicting_owner_ids=resolution.conflicting_application_ids,
        estimate_status=None if estimate is None else estimate.status,
        weight=weight,
    )


# --- Line and bill results ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LineAllocation:
    """How one billing line of the active bill was divided, and why.

    `allocation` is the core's result, which holds the line and snapshot identities, the
    policy identifier, the weights it received, the shares and the unallocated amount.
    `policy_method` is the method of the rule that applied, and `from_default` says
    whether that rule was the policy's default rather than a rule for the charge type.
    `basis` is the pooled basis for a usage-weighted line, and `tag_ownership` the tag
    resolution for a direct line. `unallocated_reasons` explains any unallocated amount.
    """

    line: BillingLine
    revision_id: str
    policy_method: AllocationMethod
    from_default: bool
    kind: AllocationKind
    tag_keys: tuple[str, ...]
    basis: PooledBasis | None
    tag_ownership: OwnershipResolution | None
    allocation: BillingAllocation
    unallocated_reasons: tuple[UnallocatedReason, ...]
    explanation: str

    @property
    def billing_line_id(self) -> str:
        return self.allocation.source_billing_line_id

    @property
    def snapshot_id(self) -> str:
        return self.allocation.source_snapshot_id

    @property
    def shares(self) -> tuple[AllocatedShare, ...]:
        return self.allocation.shares

    @property
    def unallocated_amount(self) -> Decimal:
        return self.allocation.unallocated_amount

    @property
    def mapping_ids(self) -> tuple[str, ...]:
        """The ownership mappings behind a direct allocation, when it allocated anything."""
        if self.tag_ownership is None or self.tag_ownership.status != OwnershipStatus.ATTRIBUTED:
            return ()
        return self.tag_ownership.mapping_ids


@dataclass(frozen=True, kw_only=True)
class OwnerAllocation:
    """One owner's allocated amounts across the bill, by kind."""

    owner_id: str
    direct: Decimal
    usage_weighted: Decimal
    total: Decimal


@dataclass(frozen=True, kw_only=True)
class PolicyAllocation:
    """The active bill divided under the declared policy.

    It names the revision and snapshot it divides. When that bill is stale,
    `stale_because` names the later, incomplete revisions it may be out of date against,
    and the allocation is of the older bill, never of the newer one. `lines` are in
    billing line identity order, and `bases` holds one pooled basis per pooled method
    that some line used.
    """

    allocation_policy_id: str
    monetary_unit: Decimal
    currency: str
    revision_id: str
    snapshot_id: str
    stale_because: tuple[str, ...]
    bases: tuple[PooledBasis, ...]
    lines: tuple[LineAllocation, ...]

    @property
    def stale(self) -> bool:
        return bool(self.stale_because)

    @property
    def total_amount(self) -> Decimal:
        return _exact_sum(row.allocation.original_amount for row in self.lines)

    @property
    def allocated_total(self) -> Decimal:
        return _exact_sum(share.amount for row in self.lines for share in row.shares)

    @property
    def unallocated_total(self) -> Decimal:
        return _exact_sum(row.unallocated_amount for row in self.lines)

    @property
    def unallocated_reasons(self) -> tuple[UnallocatedReason, ...]:
        return _reasons(reason for row in self.lines for reason in row.unallocated_reasons)

    def basis(self, method: AllocationMethod) -> PooledBasis | None:
        return next((row for row in self.bases if row.method == method), None)

    @property
    def by_owner(self) -> tuple[OwnerAllocation, ...]:
        """Each owner with any share, in owner order. Kinds other than these two hold none."""
        amounts: dict[str, dict[AllocationKind, list[Decimal]]] = {}
        for row in self.lines:
            for share in row.shares:
                kinds = amounts.setdefault(share.owner_id, {})
                kinds.setdefault(row.kind, []).append(share.amount)
        result = []
        for owner in sorted(amounts):
            direct = _exact_sum(amounts[owner].get(AllocationKind.DIRECT, ()))
            weighted = _exact_sum(amounts[owner].get(AllocationKind.USAGE_WEIGHTED, ()))
            result.append(
                OwnerAllocation(
                    owner_id=owner,
                    direct=direct,
                    usage_weighted=weighted,
                    total=_exact_sum((direct, weighted)),
                )
            )
        return tuple(result)


# --- Allocating --------------------------------------------------------------------------


def allocate_bill(
    snapshot: BillingSnapshot,
    *,
    revision_id: str,
    stale_because: Iterable[str] = (),
    policy: AllocationPolicy,
    mappings: Iterable[OwnershipMapping],
    ownership: Iterable[RequestOwnership],
    request_estimates: Iterable[RequestEstimate],
    consolidation: RequestConsolidationBatch,
    usage_complete: bool,
    currency: str,
) -> PolicyAllocation:
    """Divide every line of a complete billing snapshot under the policy.

    The pooled bases are built once, from the given ownership, estimates and
    consolidation, and shared by every line their method covers. Direct lines are
    resolved through the `tag` mappings at their usage start.
    """
    if not isinstance(snapshot, BillingSnapshot):
        raise TypeError("snapshot must be a BillingSnapshot")
    if not snapshot.is_complete:
        raise ValueError("only a complete billing snapshot can be allocated")
    if not isinstance(revision_id, str) or not revision_id.strip():
        raise ValueError("revision_id must be a non-empty string")
    if any(line.currency != currency for line in snapshot.lines):
        raise ValueError("every billing line must be in the scenario currency")

    mapping_rows = tuple(mappings)
    ownership_rows = tuple(ownership)
    estimate_rows = tuple(request_estimates)
    lines = tuple(sorted(snapshot.lines, key=lambda line: line.billing_line_id))

    bases: dict[AllocationMethod, PooledBasis] = {}
    for line in lines:
        method = policy.rule_for(line.charge_type).method
        if method in _POOLED and method not in bases:
            bases[method] = pooled_basis(
                method,
                ownership=ownership_rows,
                request_estimates=estimate_rows,
                consolidation=consolidation,
                usage_complete=usage_complete,
                currency=currency,
            )

    allocations = tuple(
        _allocate_line(
            line, revision_id=revision_id, policy=policy, mappings=mapping_rows, bases=bases
        )
        for line in lines
    )

    return PolicyAllocation(
        allocation_policy_id=policy.allocation_policy_id,
        monetary_unit=policy.monetary_unit,
        currency=currency,
        revision_id=revision_id,
        snapshot_id=snapshot.snapshot_id,
        stale_because=tuple(stale_because),
        bases=tuple(bases[method] for method in sorted(bases, key=lambda m: m.value)),
        lines=allocations,
    )


def _allocate_line(
    line: BillingLine,
    *,
    revision_id: str,
    policy: AllocationPolicy,
    mappings: tuple[OwnershipMapping, ...],
    bases: dict[AllocationMethod, PooledBasis],
) -> LineAllocation:
    rule = policy.rule_for(line.charge_type)
    from_default = not policy.has_rule_for(line.charge_type)
    method = rule.method

    basis: PooledBasis | None = None
    tag_ownership: OwnershipResolution | None = None
    weights: tuple[AllocationWeight, ...] = ()

    if method in _POOLED:
        basis = bases[method]
        weights = basis.weights
        reasons = basis.ownerless_reasons if basis.usable else basis.blocking_reasons
        explanation = _pooled_explanation(basis)
    elif method == AllocationMethod.DIRECT_BY_TAG:
        tag_ownership = resolve_billing_line_tags(line, rule.tag_keys, mappings)
        if tag_ownership.status == OwnershipStatus.ATTRIBUTED:
            assert tag_ownership.application_id is not None
            weights = (AllocationWeight(owner_id=tag_ownership.application_id, weight=Decimal(1)),)
            reasons = ()
        else:
            reasons = (_tag_reason(tag_ownership),)
        explanation = _direct_explanation(rule.tag_keys, tag_ownership)
    else:
        reasons = (UnallocatedReason.POLICY_UNALLOCATED,)
        explanation = (
            f"The policy leaves {line.charge_type.value} charges unallocated"
            f"{' by default' if from_default else ''}, so the whole amount stays unallocated."
        )

    allocation = allocate_billing_line(
        line,
        allocation_policy_id=policy.allocation_policy_id,
        weights=weights,
        monetary_unit=policy.monetary_unit,
    )
    if (
        _exact_sum((*(share.amount for share in allocation.shares), allocation.unallocated_amount))
        != line.net_amount
    ):
        raise RuntimeError("the allocation core did not conserve the line amount")

    return LineAllocation(
        line=line,
        revision_id=revision_id,
        policy_method=method,
        from_default=from_default,
        kind=_KIND[method],
        tag_keys=rule.tag_keys,
        basis=basis,
        tag_ownership=tag_ownership,
        allocation=allocation,
        unallocated_reasons=reasons,
        explanation=explanation,
    )


def _tag_reason(resolution: OwnershipResolution) -> UnallocatedReason:
    if resolution.status == OwnershipStatus.CONFLICT:
        return UnallocatedReason.TAG_CONFLICT
    if resolution.reason == OwnershipReason.NO_EVALUATION_TIME:
        return UnallocatedReason.NO_EVALUATION_TIME
    # No listed tag, a tag no mapping knows, or a mapping that is not in force at the
    # line's usage start. The resolution's own reason and matches tell these apart.
    return UnallocatedReason.UNTAGGED


_METHOD_TEXT = {
    AllocationMethod.POOLED_ESTIMATED_COST_SHARE: "Pooled estimated-cost share",
    AllocationMethod.POOLED_REQUEST_SHARE: "Pooled request share",
}

_BLOCKING_TEXT = {
    UnallocatedReason.INCOMPLETE_USAGE: "usage for the period is incomplete",
    UnallocatedReason.UNRESOLVED_CONSOLIDATION: (
        "some usage evidence is not consolidated into single requests"
    ),
    UnallocatedReason.INCOMPLETE_ESTIMATES: "at least one request estimate is not priced",
    UnallocatedReason.NO_USAGE_BASIS: "there is no positive weight to share it by",
}


def _pooled_explanation(basis: PooledBasis) -> str:
    label = _METHOD_TEXT[basis.method]
    if not basis.usable:
        causes = "; ".join(_BLOCKING_TEXT[reason] for reason in basis.blocking_reasons)
        return (
            f"{label}: no weights were built, because {causes}. "
            "The whole amount stays unallocated rather than being shared from partial evidence."
        )
    owners = "; ".join(f"{row.owner_id} {row.weight}" for row in basis.owner_weights) or "none"
    text = (
        f"{label}: one set of weights in {basis.weight_unit}, from the whole period's "
        f"{len(basis.requests)} consolidated requests across every model, divides this line. "
        f"Owners: {owners}."
    )
    if basis.unattributed_weight:
        count = sum(
            1 for row in basis.requests if row.ownership_status == OwnershipStatus.UNATTRIBUTED
        )
        text += f" Unattributed requests ({count}) weigh {basis.unattributed_weight}."
    if basis.conflict_weight:
        count = sum(1 for row in basis.requests if row.ownership_status == OwnershipStatus.CONFLICT)
        text += f" Requests in ownership conflict ({count}) weigh {basis.conflict_weight}."
    if basis.unattributed_weight or basis.conflict_weight:
        text += " Their share stays unallocated."
    return text + (
        " This is a declared accounting policy, not a measurement of each owner's use of this line."
    )


def _direct_explanation(tag_keys: tuple[str, ...], resolution: OwnershipResolution) -> str:
    keys = ", ".join(tag_keys)
    if resolution.status == OwnershipStatus.ATTRIBUTED:
        return (
            f"Direct by tag ({keys}): {resolution.explanation} "
            f"{resolution.application_id} receives the whole amount."
        )
    return f"Direct by tag ({keys}): {resolution.explanation} The whole amount stays unallocated."
