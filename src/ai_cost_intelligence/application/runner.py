"""Run one scenario directory from its evidence files to a structured financial result.

The runner connects the existing pieces and adds no financial rule or arithmetic of its
own. It loads the scenario, parses every declared evidence file, decides which billing
revision is active by replaying the declared chain through the snapshot guard, reconciles
the period, builds the cost bridge, resolves ownership and divides the active bill under
the declared allocation policy. Every amount in the result comes from those components.
The runner only selects, looks up and labels.

Nothing is dropped on the way. Every parsed record stays in its parse result as accepted,
excluded or rejected, every revision stays in the billing history whether or not it was
applied, and replayed or conflicting usage reaches the core's own deduplication, so a
conflict keeps usage incomplete instead of disappearing before reconciliation.

The result also lists every scenario file the run consumed, with the size and SHA-256
digest of the exact bytes that were parsed: configuration files as the loader read them,
and evidence files as each parser received them.

A result depends only on the scenario's contents. It holds no clock reading or absolute
path, and the order in which the manifest happens to list usage sources, their files or
billing revisions does not change it.

Input errors raised by the loader or parsers, such as a provisional line in a revision
declared final, stop the run with the file and field named. Incomplete evidence does not:
it is carried into the result and explained by review reasons.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from importlib.resources.abc import Traversable
from os import PathLike

from ai_cost_intelligence.application.inputs import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    CUR_DELIVERY_PROFILE,
    LITELLM_GATEWAY_EVENT_PROFILE,
    LITELLM_PAYLOAD_PROFILE,
    BillingRevisionDeclaration,
    GatewayDeclaration,
    InputError,
    InputFile,
    InputRole,
    InputWarning,
    PricingSettings,
    ReferenceFiles,
    ScenarioInputs,
    load_scenario,
)
from ai_cost_intelligence.attribution.allocation_policy import PolicyAllocation, allocate_bill
from ai_cost_intelligence.attribution.ownership import (
    OwnershipStatus,
    RequestOwnership,
    resolve_ownership,
)
from ai_cost_intelligence.contracts.billing import BillingLine
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.contracts.pricing import RequestEstimate, RequestEstimateStatus
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.contracts.usage import UsageObservation
from ai_cost_intelligence.normalization.deduplication import UsageDeduplication
from ai_cost_intelligence.normalization.parsers import (
    BillingParseResult,
    CostBasis,
    ExcludedRecord,
    RejectedRecord,
    UsageParseResult,
    parse_bedrock_invocation_log,
    parse_bedrock_model_invocation_log,
    parse_cur_delivery,
    parse_cur_revision,
    parse_litellm_gateway_events,
    parse_litellm_standard_logging_payloads,
    usage_source_complete,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import (
    SnapshotReplacement,
    apply_billing_snapshot,
)
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    RequestConsolidationBatch,
    consolidate_bedrock_requests,
)
from ai_cost_intelligence.reconciliation.explanations import CostBridge, build_cost_bridge
from ai_cost_intelligence.reconciliation.period import (
    PeriodReconciliation,
    PeriodStatus,
    reconcile_bedrock_period,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request

__all__ = [
    "BillingOutcome",
    "BillingRevisionOutcome",
    "BillingState",
    "IncompleteReason",
    "ReferenceVersions",
    "ReviewReason",
    "RunResult",
    "ScenarioIdentity",
    "UsageSourceOutcome",
    "review_reasons",
    "run_inputs",
    "run_scenario",
]


# --- Result vocabulary -------------------------------------------------------------------


class IncompleteReason(StrEnum):
    """Why a usage source or billing revision is not complete."""

    DECLARED_INCOMPLETE = "declared_incomplete"
    RELEVANT_REJECTIONS = "relevant_rejections"


class BillingState(StrEnum):
    """What kind of bill the run is using.

    `adjusted` is an invoiced revision that corrects an earlier final one. Whether the
    active bill is stale is reported separately, because a bill of any kind can be stale.
    """

    INCOMPLETE = "incomplete"
    PROVISIONAL = "provisional"
    FINAL = "final"
    ADJUSTED = "adjusted"


class ReviewReason(StrEnum):
    """Why a run requires review. Provisional billing is deliberately not one of them."""

    USAGE_INCOMPLETE = "usage_incomplete"
    CONSOLIDATION_UNRESOLVED = "consolidation_unresolved"
    PRICING_INCOMPLETE = "pricing_incomplete"
    BILLING_INCOMPLETE = "billing_incomplete"
    STALE_ACTIVE_REVISION = "stale_active_revision"
    PERIOD_NOT_COMPARED = "period_not_compared"
    USAGE_VARIANCE_OUTSIDE_TOLERANCE = "usage_variance_outside_tolerance"
    UNCLASSIFIED_CHARGES = "unclassified_charges"
    CONSOLIDATION_DISCREPANCY = "consolidation_discrepancy"
    UNBLENDED_COST_BASIS = "unblended_cost_basis"


# --- Result records ----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ScenarioIdentity:
    """What the run covers, as the manifest declares it.

    `pricing.required_metrics` is sorted, because the order in which the manifest lists
    the metrics carries no meaning.
    """

    scenario_id: str
    manifest_version: str
    description: str
    synthetic: bool
    as_of: datetime
    scope: BillingScope
    currency: str
    pricing: PricingSettings
    reference: ReferenceFiles


@dataclass(frozen=True, kw_only=True)
class ReferenceVersions:
    """The versions and policy identifiers of the reference files the run used."""

    rate_card_version: str
    model_catalog_version: str
    ownership_version: str
    allocation_policy_id: str
    pricing_policy_id: str


@dataclass(frozen=True, kw_only=True)
class UsageSourceOutcome:
    """One usage source: its parse results, one per file in path order, and completeness.

    `gateway` is the trusted declaration of a LiteLLM payload source, reported so that a
    reader can see where its account, region and identity source came from.
    """

    source_id: str
    profile: str
    declared_complete: bool
    results: tuple[UsageParseResult, ...]
    complete: bool
    incomplete_reasons: tuple[IncompleteReason, ...]
    gateway: GatewayDeclaration | None = None

    @property
    def observations(self) -> tuple[UsageObservation, ...]:
        return tuple(o for result in self.results for o in result.observations)

    @property
    def excluded(self) -> tuple[ExcludedRecord, ...]:
        return tuple(row for result in self.results for row in result.excluded)

    @property
    def rejections(self) -> tuple[RejectedRecord, ...]:
        return tuple(row for result in self.results for row in result.rejections)


@dataclass(frozen=True, kw_only=True)
class BillingRevisionOutcome:
    """One billing revision in chain order, and what happened to it.

    `replacement` is the snapshot core's record of applying the revision, or None when it
    was not applied because it is incomplete. `previous_revision_id` is the revision that
    was active just before this one was applied, which differs from the declared
    `supersedes` when an incomplete revision in between was skipped. `removed_lines` are
    that previous revision's lines whose identities this revision no longer contains.
    `replaced_by_revision_id` is the revision applied after this one, if any.
    """

    declaration: BillingRevisionDeclaration
    parse: BillingParseResult
    replacement: SnapshotReplacement | None
    previous_revision_id: str | None
    removed_lines: tuple[BillingLine, ...]
    replaced_by_revision_id: str | None
    incomplete_reasons: tuple[IncompleteReason, ...]

    @property
    def revision_id(self) -> str:
        return self.declaration.revision_id

    @property
    def complete(self) -> bool:
        return self.parse.complete

    @property
    def applied(self) -> bool:
        return self.replacement is not None


@dataclass(frozen=True, kw_only=True)
class BillingOutcome:
    """The billing revision history and the bill the run uses.

    `stale_because` names the revisions later in the chain than the active one. Each of
    them is incomplete, because a complete one would have been applied, so the active bill
    may be out of date and requires review.
    """

    revisions: tuple[BillingRevisionOutcome, ...]
    active_revision_id: str | None
    stale_because: tuple[str, ...]

    @property
    def active(self) -> BillingRevisionOutcome | None:
        return next(
            (row for row in self.revisions if row.revision_id == self.active_revision_id), None
        )

    @property
    def active_snapshot(self) -> BillingSnapshot | None:
        active = self.active
        return None if active is None else active.parse.snapshot

    @property
    def complete(self) -> bool:
        """True when some complete revision is active."""
        return self.active_revision_id is not None

    @property
    def stale(self) -> bool:
        return bool(self.stale_because)

    @property
    def is_final(self) -> bool:
        active = self.active
        return active is not None and active.declaration.declared_final

    @property
    def provisional(self) -> bool:
        active = self.active
        return active is not None and not active.declaration.declared_final

    @property
    def adjusts_final_revision(self) -> bool:
        active = self.active
        return active is not None and active.declaration.adjusts_final_revision

    @property
    def state(self) -> BillingState:
        active = self.active
        if active is None:
            return BillingState.INCOMPLETE
        if not active.declaration.declared_final:
            return BillingState.PROVISIONAL
        if active.declaration.adjusts_final_revision:
            return BillingState.ADJUSTED
        return BillingState.FINAL


@dataclass(frozen=True, kw_only=True)
class RunResult:
    """The structured result of one scenario run.

    `consolidation` and `request_estimates` are the period reconciliation's own results
    when a complete bill exists. Without one there is no period and no bridge, and they
    come from the same core functions called directly, so usage and ownership stay
    available while nothing is compared. `requires_review` is true exactly when there is
    at least one review reason, and it concerns the financial reconciliation only.
    Ownership conflicts and unattributed requests are not review reasons. They stay
    visible in `ownership` with their status and reason, and a run that does not
    require review has not resolved them.

    `allocation` divides the active bill under the declared policy, and is None when no
    complete bill exists. It is a policy outcome, not measured spending per application.
    Its unallocated amounts and their reasons are not review reasons either, and
    allocation never changes `period`, `bridge` or `billing`.

    `input_files` lists every scenario file the run consumed, sorted by path and role, with
    the digest of the bytes actually parsed. It is provenance, not a financial result.
    """

    scenario: ScenarioIdentity
    references: ReferenceVersions
    warnings: tuple[InputWarning, ...]
    usage_sources: tuple[UsageSourceOutcome, ...]
    usage_complete: bool
    billing: BillingOutcome
    consolidation: RequestConsolidationBatch
    request_estimates: tuple[RequestEstimate, ...]
    ownership: tuple[RequestOwnership, ...]
    period: PeriodReconciliation | None
    bridge: CostBridge | None
    allocation: PolicyAllocation | None
    review_reasons: tuple[ReviewReason, ...]
    input_files: tuple[InputFile, ...]

    @property
    def requires_review(self) -> bool:
        return bool(self.review_reasons)

    @property
    def deduplication(self) -> UsageDeduplication:
        return self.consolidation.deduplication

    @property
    def excluded_records(self) -> tuple[ExcludedRecord, ...]:
        """Every excluded record, usage sources first, then revisions in chain order."""
        return (
            *(row for source in self.usage_sources for row in source.excluded),
            *(row for revision in self.billing.revisions for row in revision.parse.excluded),
        )

    @property
    def relevant_rejections(self) -> tuple[RejectedRecord, ...]:
        """Every relevant rejection, usage sources first, then revisions in chain order."""
        return (
            *(row for source in self.usage_sources for row in source.rejections),
            *(row for revision in self.billing.revisions for row in revision.parse.rejections),
        )

    def ownership_count(self, status: OwnershipStatus) -> int:
        return sum(1 for row in self.ownership if row.resolution.status == status)


# --- Running -----------------------------------------------------------------------------


def run_scenario(directory: Traversable | str | PathLike[str]) -> RunResult:
    """Load a scenario directory and run it. Raises InputError for invalid input."""
    return run_inputs(load_scenario(directory))


def run_inputs(inputs: ScenarioInputs) -> RunResult:
    """Run a loaded scenario. Evidence is read only through `inputs.evidence_bytes`.

    Every step reads this one `inputs` instance. Nothing reloads the manifest or the
    reference files during the run, so all results come from the same configuration.
    """
    manifest = inputs.manifest
    pricing = manifest.pricing
    evidence = _EvidenceReader(inputs)

    usage_sources = _usage_sources(inputs, evidence)
    usage_complete = all(source.complete for source in usage_sources)
    observations = tuple(o for source in usage_sources for o in source.observations)

    billing = _billing(inputs, evidence)
    active = billing.active

    period: PeriodReconciliation | None = None
    bridge: CostBridge | None = None
    if active is not None:
        period = reconcile_bedrock_period(
            active.parse.snapshot,
            observations,
            inputs.rate_card.rates,
            currency=manifest.currency,
            pricing_policy_id=pricing.pricing_policy_id,
            required_metrics=pricing.required_metrics,
            usage_complete=usage_complete,
            billing_final=active.declaration.declared_final,
            contract_version=pricing.contract_version,
            absolute_tolerance=pricing.absolute_tolerance,
            relative_tolerance=pricing.relative_tolerance,
        )
        bridge = build_cost_bridge(period)
        consolidation = period.consolidation
        request_estimates = period.request_estimates
    else:
        # No bill to reconcile against: keep the usage evidence, priced per request
        # exactly as the period reconciliation would, but compare and total nothing.
        consolidation = consolidate_bedrock_requests(observations)
        request_estimates = tuple(
            estimate_request(
                primary,
                pricing_policy_id=pricing.pricing_policy_id,
                required_metrics=pricing.required_metrics,
                rates=inputs.rate_card.rates,
                currency=manifest.currency,
                contract_version=pricing.contract_version,
            )
            for primary in sorted(
                consolidation.primary_observations, key=lambda row: row.usage_observation_id
            )
        )

    ownership = resolve_ownership(consolidation.groups, inputs.ownership.mappings)

    # The active bill is divided from this run's own consolidation, estimates and owners,
    # under the policy and mappings of this same `inputs`. Without a bill nothing is divided.
    allocation: PolicyAllocation | None = None
    if active is not None:
        allocation = allocate_bill(
            active.parse.snapshot,
            revision_id=active.declaration.revision_id,
            stale_because=billing.stale_because,
            policy=inputs.allocation_policy,
            mappings=inputs.ownership.mappings,
            ownership=ownership,
            request_estimates=request_estimates,
            consolidation=consolidation,
            usage_complete=usage_complete,
            currency=manifest.currency,
        )

    reasons = review_reasons(
        usage_complete=usage_complete,
        billing=billing,
        consolidation=consolidation,
        request_estimates=request_estimates,
        period=period,
        bridge=bridge,
    )
    if bridge is not None and bridge.requires_review and not reasons:
        raise RuntimeError("the cost bridge requires review, but no review reason explains why")

    return RunResult(
        scenario=ScenarioIdentity(
            scenario_id=manifest.scenario_id,
            manifest_version=manifest.manifest_version,
            description=manifest.description,
            synthetic=manifest.synthetic,
            as_of=manifest.as_of,
            scope=manifest.scope,
            currency=manifest.currency,
            pricing=replace(
                pricing,
                required_metrics=tuple(sorted(pricing.required_metrics, key=lambda m: m.value)),
            ),
            reference=manifest.reference,
        ),
        references=ReferenceVersions(
            rate_card_version=inputs.rate_card.rate_card_version,
            model_catalog_version=inputs.model_catalog.catalog_version,
            ownership_version=inputs.ownership.ownership_version,
            allocation_policy_id=inputs.allocation_policy.allocation_policy_id,
            pricing_policy_id=pricing.pricing_policy_id,
        ),
        warnings=inputs.warnings,
        usage_sources=usage_sources,
        usage_complete=usage_complete,
        billing=billing,
        consolidation=consolidation,
        request_estimates=request_estimates,
        ownership=ownership,
        period=period,
        bridge=bridge,
        allocation=allocation,
        review_reasons=reasons,
        input_files=tuple(
            sorted(
                (*inputs.configuration_files, *evidence.files),
                key=lambda row: (row.path, row.role.value),
            )
        ),
    )


class _EvidenceReader:
    """Read declared evidence files once each, recording the bytes handed to the parsers."""

    def __init__(self, inputs: ScenarioInputs) -> None:
        self._inputs = inputs
        self._files: dict[str, InputFile] = {}

    def read(self, relative_path: str) -> bytes:
        data = self._inputs.evidence_bytes(relative_path)
        record = InputFile.of(relative_path, InputRole.EVIDENCE, data)
        if self._files.setdefault(relative_path, record) != record:
            raise InputError(relative_path, None, "the file changed while the run was reading it")
        return data

    @property
    def files(self) -> tuple[InputFile, ...]:
        return tuple(self._files.values())


_USAGE_PARSERS: dict[str, Callable[..., UsageParseResult]] = {
    BEDROCK_INVOCATION_LOG_PROFILE: parse_bedrock_invocation_log,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE: parse_bedrock_model_invocation_log,
    LITELLM_GATEWAY_EVENT_PROFILE: parse_litellm_gateway_events,
    LITELLM_PAYLOAD_PROFILE: parse_litellm_standard_logging_payloads,
}


def _usage_sources(
    inputs: ScenarioInputs, evidence: _EvidenceReader
) -> tuple[UsageSourceOutcome, ...]:
    manifest = inputs.manifest
    outcomes: list[UsageSourceOutcome] = []

    for source in sorted(manifest.usage_sources, key=lambda row: row.source_id):
        parse = _USAGE_PARSERS[source.profile]
        results = tuple(
            parse(
                evidence.read(file),
                source=source,
                file=file,
                scope=manifest.scope,
                as_of=manifest.as_of,
                catalog=inputs.model_catalog,
            )
            for file in sorted(source.files)
        )
        outcomes.append(
            UsageSourceOutcome(
                source_id=source.source_id,
                profile=source.profile,
                declared_complete=source.declared_complete,
                results=results,
                complete=usage_source_complete(source, results),
                incomplete_reasons=_incomplete_reasons(
                    source.declared_complete, any(result.rejections for result in results)
                ),
                gateway=source.gateway,
            )
        )

    return tuple(outcomes)


@dataclass
class _RevisionStep:
    """A revision's outcome while the chain is being replayed."""

    declaration: BillingRevisionDeclaration
    parse: BillingParseResult
    replacement: SnapshotReplacement | None = None
    previous_revision_id: str | None = None
    removed_lines: tuple[BillingLine, ...] = ()


def _billing(inputs: ScenarioInputs, evidence: _EvidenceReader) -> BillingOutcome:
    """Parse every revision and apply the complete ones in chain order."""
    manifest = inputs.manifest
    steps: list[_RevisionStep] = []
    active: _RevisionStep | None = None

    for revision in manifest.billing_revisions:
        context = {
            "revision": revision,
            "scope": manifest.scope,
            "currency": manifest.currency,
            "as_of": manifest.as_of,
            "catalog": inputs.model_catalog,
            "monetary_unit": inputs.allocation_policy.monetary_unit,
        }
        if revision.profile == CUR_DELIVERY_PROFILE:
            # Every chunk is read before the manifest, and the execution is parsed whole.
            chunks = {path: evidence.read(path) for path in sorted(f.path for f in revision.files)}
            parse = parse_cur_delivery(
                chunks, evidence.read(revision.delivery_manifest or ""), **context
            )
        else:
            parse = parse_cur_revision(evidence.read(revision.file), **context)
        step = _RevisionStep(declaration=revision, parse=parse)
        steps.append(step)
        if not step.parse.complete:
            continue

        current = None if active is None else active.parse.snapshot
        step.replacement = apply_billing_snapshot(
            current,
            step.parse.snapshot,
            expected_current_snapshot_id=None if current is None else current.snapshot_id,
        )
        # Every revision has its own snapshot identity, so a replacement is never a replay.
        if active is not None:
            step.previous_revision_id = active.declaration.revision_id
            removed = set(step.replacement.removed_line_ids)
            step.removed_lines = tuple(
                sorted(
                    (
                        line
                        for line in active.parse.snapshot.lines
                        if line.billing_line_id in removed
                    ),
                    key=lambda line: line.billing_line_id,
                )
            )
        active = step

    replaced_by = {
        step.previous_revision_id: step.declaration.revision_id
        for step in steps
        if step.previous_revision_id is not None
    }
    active_position = None if active is None else steps.index(active)

    return BillingOutcome(
        revisions=tuple(
            BillingRevisionOutcome(
                declaration=step.declaration,
                parse=step.parse,
                replacement=step.replacement,
                previous_revision_id=step.previous_revision_id,
                removed_lines=step.removed_lines,
                replaced_by_revision_id=replaced_by.get(step.declaration.revision_id),
                incomplete_reasons=_incomplete_reasons(
                    step.declaration.declared_complete, bool(step.parse.rejections)
                ),
            )
            for step in steps
        ),
        active_revision_id=None if active is None else active.declaration.revision_id,
        stale_because=(
            ()
            if active_position is None
            else tuple(step.declaration.revision_id for step in steps[active_position + 1 :])
        ),
    )


def _incomplete_reasons(
    declared_complete: bool, has_rejections: bool
) -> tuple[IncompleteReason, ...]:
    reasons: list[IncompleteReason] = []
    if not declared_complete:
        reasons.append(IncompleteReason.DECLARED_INCOMPLETE)
    if has_rejections:
        reasons.append(IncompleteReason.RELEVANT_REJECTIONS)
    return tuple(reasons)


def review_reasons(
    *,
    usage_complete: bool,
    billing: BillingOutcome,
    consolidation: RequestConsolidationBatch,
    request_estimates: Iterable[RequestEstimate],
    period: PeriodReconciliation | None,
    bridge: CostBridge | None,
) -> tuple[ReviewReason, ...]:
    """Name every condition that requires review, in sorted order.

    The conditions read the statuses the core already produced. They cover every reason
    the cost bridge can require review for, and add the billing conditions the bridge
    cannot see: no complete bill, an active bill that a later revision may supersede, or
    an active delivered bill whose amounts are unblended costs, because its export carries
    no net cost and may leave discounts out.
    """
    found: set[ReviewReason] = set()

    if not usage_complete:
        found.add(ReviewReason.USAGE_INCOMPLETE)
    if consolidation.has_unresolved:
        found.add(ReviewReason.CONSOLIDATION_UNRESOLVED)
    if any(group.status == ConsolidationStatus.DISCREPANCY for group in consolidation.groups):
        found.add(ReviewReason.CONSOLIDATION_DISCREPANCY)
    if any(row.status != RequestEstimateStatus.PRICED for row in request_estimates):
        found.add(ReviewReason.PRICING_INCOMPLETE)
    if not billing.complete:
        found.add(ReviewReason.BILLING_INCOMPLETE)
    if billing.stale:
        found.add(ReviewReason.STALE_ACTIVE_REVISION)
    if period is not None:
        if period.status in (PeriodStatus.UNMATCHED_USAGE, PeriodStatus.UNMATCHED_BILLING):
            found.add(ReviewReason.PERIOD_NOT_COMPARED)
        if period.comparison is not None and period.comparison.status == ComparisonStatus.VARIANCE:
            found.add(ReviewReason.USAGE_VARIANCE_OUTSIDE_TOLERANCE)
    if bridge is not None and any(row.net_amount != 0 for row in bridge.unclassified_charges):
        found.add(ReviewReason.UNCLASSIFIED_CHARGES)
    active = billing.active
    if (
        active is not None
        and active.parse.delivery is not None
        and active.parse.delivery.cost_basis == CostBasis.UNBLENDED_COST
    ):
        # The export shows no discount, but its query may have left discounts out.
        found.add(ReviewReason.UNBLENDED_COST_BASIS)

    return tuple(sorted(found, key=lambda reason: reason.value))
