"""Decide which application owns a request or a tagged billing line, from explicit evidence.

Ownership is assigned only when a mapping in the ownership references matches evidence the
records actually carry, and only while that mapping is in force. Nothing is inferred from
names, and a principal that carries every application's traffic, such as the gateway's own
role, simply has no mapping.

Evidence classes are ranked, strongest first: an authenticated application identity, a
provider project or dedicated key, a caller identity, then tags. The strongest class with
at least one mapping in force decides on its own. If its mappings name one application, the
subject is attributed. If they name several, the result is a conflict, and weaker evidence
is never consulted to settle it. If no class has a mapping in force, the subject is
unattributed. Every result lists the evidence found, every mapping whose key matched it
(including mappings that were not in force), the mappings behind the decision and a
readable explanation.

A request is resolved over its whole consolidation group, so the application identity seen
at the gateway owns the provider record of the same request. Mappings are evaluated at the
provider record's event time. Groups without a provider-primary record are not evaluated,
because they do not establish one request with a provider event time.

Results are independent of the order of mappings, groups and observations.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from re import fullmatch

from ai_cost_intelligence.contracts.billing import BillingLine
from ai_cost_intelligence.contracts.usage import ObservationSource, UsageObservation
from ai_cost_intelligence.reconciliation.consolidation import RequestConsolidation

__all__ = [
    "DECLARED_APPLICATION_TAG_KEY",
    "PROVIDER_PROJECT_FIELDS",
    "EvidenceClass",
    "OwnershipEvidence",
    "OwnershipMapping",
    "OwnershipMatch",
    "OwnershipReason",
    "OwnershipResolution",
    "OwnershipStatus",
    "RequestOwnership",
    "billing_line_tag_evidence",
    "caller_identity_key",
    "provider_project_key",
    "request_ownership_evidence",
    "resolve_billing_line_tags",
    "resolve_ownership",
    "resolve_request_ownership",
]

DECLARED_APPLICATION_TAG_KEY = "declared_application_id"
"""The tag key under which an application merely declared to the gateway is matched."""

PROVIDER_PROJECT_FIELDS = {"project": "source_project_id", "api_key": "api_key_id"}
"""Each kind of `provider_project` key, and the usage observation field it is read from."""


# --- Reference records -------------------------------------------------------------------


class EvidenceClass(StrEnum):
    """Ownership evidence classes, listed strongest first."""

    APPLICATION_IDENTITY = "application_identity"
    PROVIDER_PROJECT = "provider_project"
    CALLER_IDENTITY = "caller_identity"
    TAG = "tag"


_PRECEDENCE = {evidence_class: rank for rank, evidence_class in enumerate(EvidenceClass)}


@dataclass(frozen=True, kw_only=True)
class OwnershipMapping:
    """Explicit evidence that resolves to an owner within a half-open validity window."""

    mapping_id: str
    evidence_class: EvidenceClass
    evidence_key: str
    application_id: str
    product_id: str | None
    team_id: str | None
    effective_from: datetime
    effective_to: datetime | None

    def in_force_at(self, moment: datetime) -> bool:
        """True when the window includes the moment: start included, end excluded."""
        return self.effective_from <= moment and (
            self.effective_to is None or moment < self.effective_to
        )


# --- Results -----------------------------------------------------------------------------


class OwnershipStatus(StrEnum):
    ATTRIBUTED = "attributed"
    UNATTRIBUTED = "unattributed"
    CONFLICT = "conflict"


class OwnershipReason(StrEnum):
    """Why a subject is not attributed."""

    REQUEST_NOT_CONSOLIDATED = "request_not_consolidated"
    NO_EVALUATION_TIME = "no_evaluation_time"
    NO_OWNERSHIP_EVIDENCE = "no_ownership_evidence"
    NO_MAPPING_IN_FORCE = "no_mapping_in_force"
    CONFLICTING_MAPPINGS = "conflicting_mappings"


@dataclass(frozen=True, kw_only=True)
class OwnershipEvidence:
    """One piece of ownership evidence and the record field it was read from.

    `evidence_key` is what mappings are compared with. `source_value` is the value exactly
    as the record holds it, which differs only for a role session, whose key is its role.
    `record_id` is the usage observation or billing line identity.
    """

    evidence_class: EvidenceClass
    evidence_key: str
    record_id: str
    source_field: str
    source_value: str


@dataclass(frozen=True, kw_only=True)
class OwnershipMatch:
    """A mapping whose class and key match a piece of evidence, in force or not."""

    mapping: OwnershipMapping
    evidence: OwnershipEvidence
    in_force: bool


@dataclass(frozen=True, kw_only=True)
class OwnershipResolution:
    """The ownership decision for one subject, with everything that supports it.

    `evidence_class` and `mapping_ids` describe the deciding class: the mappings in force
    that attributed the subject, or that disagree in a conflict. `matches` lists every
    mapping whose key matched any evidence, across all classes, including mappings outside
    their validity window, so a reader can see what was considered and why it did not apply.
    `product_id` and `team_id` are set only when every deciding mapping agrees on them.
    """

    status: OwnershipStatus
    reason: OwnershipReason | None
    explanation: str
    evaluated_at: datetime | None
    application_id: str | None
    product_id: str | None
    team_id: str | None
    evidence_class: EvidenceClass | None
    mapping_ids: tuple[str, ...]
    conflicting_application_ids: tuple[str, ...]
    evidence: tuple[OwnershipEvidence, ...]
    matches: tuple[OwnershipMatch, ...]

    @property
    def mapping_id(self) -> str | None:
        """The single mapping behind an attribution, or None when there is not exactly one."""
        return self.mapping_ids[0] if len(self.mapping_ids) == 1 else None


@dataclass(frozen=True, kw_only=True)
class RequestOwnership:
    """A consolidated request, kept as given, and its ownership resolution."""

    consolidation: RequestConsolidation
    resolution: OwnershipResolution


# --- Evidence ----------------------------------------------------------------------------


_ASSUMED_ROLE = r"arn:([^:/]+):sts::(\d{12}):assumed-role/([^/]+)/([^/]+)"


def caller_identity_key(arn: str) -> str:
    """The key a caller ARN is matched under.

    A role session `arn:<partition>:sts::<account>:assumed-role/<role>/<session>` is matched
    as its role, `arn:<partition>:iam::<account>:role/<role>`, so every session of one role
    shares an owner. Any other ARN, including an IAM user, is matched exactly as written. A
    session ARN omits the role's path, so a role is matched by its ARN written without the
    path. Role names are unique within an account whatever their path, so that key is exact.
    """
    session = fullmatch(_ASSUMED_ROLE, arn)
    if session is None:
        return arn
    partition, account, role, _ = session.groups()
    return f"arn:{partition}:iam::{account}:role/{role}"


def provider_project_key(kind: str, identifier: str | None) -> str:
    """The key a provider project or API key is matched under: `<kind>:<identifier>`.

    The kind is part of the key, so a project and an API key whose identifiers happen to be
    spelled the same can never be mistaken for one another.
    """
    if kind not in PROVIDER_PROJECT_FIELDS:
        raise ValueError(f"provider project kind must be one of {sorted(PROVIDER_PROJECT_FIELDS)}")
    return f"{kind}:{identifier}"


def request_ownership_evidence(observation: UsageObservation) -> tuple[OwnershipEvidence, ...]:
    """The ownership evidence one usage observation carries.

    An application identity counts as authenticated only in `application_id_raw` of a
    gateway observation, where the gateway parser stores it only when the gateway derived it
    from the virtual key that authenticated the call. An application the caller merely
    declared is kept by that parser in `request_metadata_json` and counts only as the
    weakest, tag-class evidence. Provider-side request metadata is supplied by the caller and
    is not ownership evidence.
    """
    record_id = observation.usage_observation_id
    gateway = observation.observation_source == ObservationSource.GATEWAY
    found: list[OwnershipEvidence] = []

    def add(
        evidence_class: EvidenceClass, field: str, value: str | None, key: str | None = None
    ) -> None:
        if value:
            found.append(
                OwnershipEvidence(
                    evidence_class=evidence_class,
                    evidence_key=value if key is None else key,
                    record_id=record_id,
                    source_field=field,
                    source_value=value,
                )
            )

    if gateway:
        add(
            EvidenceClass.APPLICATION_IDENTITY, "application_id_raw", observation.application_id_raw
        )
    for kind, field in PROVIDER_PROJECT_FIELDS.items():
        value = getattr(observation, field)
        add(EvidenceClass.PROVIDER_PROJECT, field, value, provider_project_key(kind, value))
    arn = observation.caller_identity_arn
    if arn:
        add(EvidenceClass.CALLER_IDENTITY, "caller_identity_arn", arn, caller_identity_key(arn))
    if gateway:
        declared = _string_map(observation.request_metadata_json, "request_metadata_json").get(
            DECLARED_APPLICATION_TAG_KEY
        )
        if declared:
            add(
                EvidenceClass.TAG,
                f"request_metadata_json.{DECLARED_APPLICATION_TAG_KEY}",
                declared,
                f"{DECLARED_APPLICATION_TAG_KEY}={declared}",
            )
    return tuple(found)


def billing_line_tag_evidence(
    line: BillingLine, tag_keys: Iterable[str]
) -> tuple[OwnershipEvidence, ...]:
    """The line's cost-allocation tags with the given keys, as `<tag key>=<value>` evidence."""
    tags = _string_map(line.cost_allocation_tags_json, "cost_allocation_tags_json")
    return tuple(
        OwnershipEvidence(
            evidence_class=EvidenceClass.TAG,
            evidence_key=f"{key}={tags[key]}",
            record_id=line.billing_line_id,
            source_field=f"cost_allocation_tags_json.{key}",
            source_value=tags[key],
        )
        for key in sorted(set(tag_keys))
        if tags.get(key)
    )


def _string_map(value: str | None, name: str) -> dict[str, str]:
    if value is None:
        return {}
    try:
        data = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(f"{name} must be a JSON object of strings") from error
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError(f"{name} must be a JSON object of strings")
    return data


# --- Resolution --------------------------------------------------------------------------


def resolve_request_ownership(
    consolidation: RequestConsolidation, mappings: Iterable[OwnershipMapping]
) -> RequestOwnership:
    """Resolve the owner of one consolidated request from all of its observations."""
    return _resolve_request(consolidation, _MappingIndex(mappings))


def resolve_ownership(
    consolidations: Iterable[RequestConsolidation], mappings: Iterable[OwnershipMapping]
) -> tuple[RequestOwnership, ...]:
    """Resolve every consolidated request, ordered by the identities of their observations."""
    index = _MappingIndex(mappings)
    results = [_resolve_request(group, index) for group in consolidations]
    return tuple(sorted(results, key=lambda result: _group_key(result.consolidation)))


def resolve_billing_line_tags(
    line: BillingLine, tag_keys: Iterable[str], mappings: Iterable[OwnershipMapping]
) -> OwnershipResolution:
    """Resolve a billing line's owner from its tags with the given keys.

    Only `tag` mappings can match, and they are evaluated at the line's usage start. This
    decides ownership only. Whether and how the line's amount is allocated is the
    allocation policy's decision.
    """
    evidence = billing_line_tag_evidence(line, tag_keys)
    if line.usage_start is None:
        return _not_evaluated(
            OwnershipReason.NO_EVALUATION_TIME,
            "The billing line has no usage start, so no mapping can be evaluated for it.",
            evidence,
        )
    return _decide(evidence, _MappingIndex(mappings), line.usage_start, "billing line")


def _resolve_request(
    consolidation: RequestConsolidation, index: "_MappingIndex"
) -> RequestOwnership:
    primary = consolidation.primary
    if primary is None:
        reason = "" if consolidation.reason is None else f" ({consolidation.reason})"
        resolution = _not_evaluated(
            OwnershipReason.REQUEST_NOT_CONSOLIDATED,
            f"The consolidation group is {consolidation.status.value}{reason} and has no "
            "provider-primary record, so it does not establish one request with a provider "
            "event time. Ownership is not evaluated.",
            (),
        )
    else:
        evidence = tuple(
            item
            for observation in consolidation.evidence
            for item in request_ownership_evidence(observation)
        )
        resolution = _decide(evidence, index, primary.window_start, "request")
    return RequestOwnership(consolidation=consolidation, resolution=resolution)


def _group_key(group: RequestConsolidation) -> tuple[str, ...]:
    return tuple(sorted(observation.usage_observation_id for observation in group.evidence))


class _MappingIndex:
    def __init__(self, mappings: Iterable[OwnershipMapping]) -> None:
        self._by_key: dict[tuple[EvidenceClass, str], list[OwnershipMapping]] = {}
        for mapping in mappings:
            if not isinstance(mapping, OwnershipMapping):
                raise TypeError("mappings must be OwnershipMapping instances")
            self._by_key.setdefault((mapping.evidence_class, mapping.evidence_key), []).append(
                mapping
            )

    def matching(self, evidence: OwnershipEvidence) -> list[OwnershipMapping]:
        return self._by_key.get((evidence.evidence_class, evidence.evidence_key), [])


def _evidence_order(evidence: OwnershipEvidence) -> tuple[object, ...]:
    return (
        _PRECEDENCE[evidence.evidence_class],
        evidence.evidence_key,
        evidence.source_field,
        evidence.record_id,
        evidence.source_value,
    )


def _match_order(match: OwnershipMatch) -> tuple[object, ...]:
    return (
        _PRECEDENCE[match.mapping.evidence_class],
        match.mapping.mapping_id,
        _evidence_order(match.evidence),
    )


def _decide(
    found: Iterable[OwnershipEvidence], index: _MappingIndex, at: datetime, subject: str
) -> OwnershipResolution:
    if at.utcoffset() is None:
        raise ValueError("ownership must be evaluated at a timezone-aware time")

    evidence = tuple(sorted(set(found), key=_evidence_order))
    matches = tuple(
        sorted(
            (
                OwnershipMatch(mapping=mapping, evidence=item, in_force=mapping.in_force_at(at))
                for item in evidence
                for mapping in index.matching(item)
            ),
            key=_match_order,
        )
    )

    def result(
        status: OwnershipStatus,
        reason: OwnershipReason | None,
        explanation: str,
        *,
        evidence_class: EvidenceClass | None = None,
        mapping_ids: tuple[str, ...] = (),
        application_id: str | None = None,
        product_id: str | None = None,
        team_id: str | None = None,
        conflicting: tuple[str, ...] = (),
    ) -> OwnershipResolution:
        return OwnershipResolution(
            status=status,
            reason=reason,
            explanation=explanation,
            evaluated_at=at,
            application_id=application_id,
            product_id=product_id,
            team_id=team_id,
            evidence_class=evidence_class,
            mapping_ids=mapping_ids,
            conflicting_application_ids=conflicting,
            evidence=evidence,
            matches=matches,
        )

    if not evidence:
        return result(
            OwnershipStatus.UNATTRIBUTED,
            OwnershipReason.NO_OWNERSHIP_EVIDENCE,
            f"The {subject} carries no ownership evidence: no authenticated application "
            "identity, provider project or key, caller identity or tag.",
        )

    for evidence_class in EvidenceClass:
        deciding = [m for m in matches if m.in_force and m.mapping.evidence_class == evidence_class]
        if not deciding:
            continue
        applications = tuple(sorted({m.mapping.application_id for m in deciding}))
        mapping_ids = tuple(sorted({m.mapping.mapping_id for m in deciding}))

        if len(applications) > 1:
            return result(
                OwnershipStatus.CONFLICT,
                OwnershipReason.CONFLICTING_MAPPINGS,
                f"{evidence_class.value} evidence names {len(applications)} applications at "
                f"{at.isoformat()}: {_describe(deciding)}. Weaker evidence cannot settle a "
                "conflict, so the owner stays unresolved.",
                evidence_class=evidence_class,
                mapping_ids=mapping_ids,
                conflicting=applications,
            )

        # Every deciding mapping names the same application here, and there is at least one.
        application_id = deciding[0].mapping.application_id
        products = {m.mapping.product_id for m in deciding}
        teams = {m.mapping.team_id for m in deciding}
        explanation = (
            f"Attributed to {application_id} by {evidence_class.value} evidence at "
            f"{at.isoformat()}: {_describe(deciding)}."
        )
        if len(products) > 1 or len(teams) > 1:
            explanation += (
                " The deciding mappings disagree on product or team, so those stay unknown."
            )
        ignored = [
            m
            for m in matches
            if m.in_force
            and _PRECEDENCE[m.mapping.evidence_class] > _PRECEDENCE[evidence_class]
            and m.mapping.application_id != application_id
        ]
        if ignored:
            explanation += (
                f" Weaker evidence naming another application was not used: {_describe(ignored)}."
            )
        return result(
            OwnershipStatus.ATTRIBUTED,
            None,
            explanation,
            application_id=application_id,
            product_id=products.pop() if len(products) == 1 else None,
            team_id=teams.pop() if len(teams) == 1 else None,
            evidence_class=evidence_class,
            mapping_ids=mapping_ids,
        )

    found_text = "; ".join(
        f"{item.evidence_class.value} {item.evidence_key} from {item.source_field}"
        for item in evidence
    )
    explanation = (
        f"No mapping is in force at {at.isoformat()} for the {subject}'s evidence: {found_text}."
    )
    inactive = [m for m in matches if not m.in_force]
    if inactive:
        explanation += (
            " Matching mappings outside their validity window: "
            + "; ".join(
                f"{m.mapping.mapping_id} is effective from {m.mapping.effective_from.isoformat()} "
                f"to {'open end' if m.mapping.effective_to is None else m.mapping.effective_to.isoformat()}"
                for m in inactive
            )
            + "."
        )
    return result(OwnershipStatus.UNATTRIBUTED, OwnershipReason.NO_MAPPING_IN_FORCE, explanation)


def _describe(matches: Iterable[OwnershipMatch]) -> str:
    return "; ".join(
        f"{m.mapping.mapping_id} maps {m.evidence.evidence_key} ({m.evidence.source_field}) "
        f"to {m.mapping.application_id}"
        for m in matches
    )


def _not_evaluated(
    reason: OwnershipReason, explanation: str, evidence: tuple[OwnershipEvidence, ...]
) -> OwnershipResolution:
    return OwnershipResolution(
        status=OwnershipStatus.UNATTRIBUTED,
        reason=reason,
        explanation=explanation,
        evaluated_at=None,
        application_id=None,
        product_id=None,
        team_id=None,
        evidence_class=None,
        mapping_ids=(),
        conflicting_application_ids=(),
        evidence=tuple(sorted(set(evidence), key=_evidence_order)),
        matches=(),
    )
