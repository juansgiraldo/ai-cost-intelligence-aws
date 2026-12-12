"""Build the versioned, machine-readable report of one run.

The report presents a `RunResult` and adds no financial rule or arithmetic of its own.
Every amount in it is an amount the run already holds, written out exactly. The only
figures this module derives are counts of records, requests and lines, and labels that
classify outcomes the run has already decided.

The document is plain JSON data. Amounts, rates, tolerances, quantities that can be
fractional and weights are fixed-point decimal strings, never floating-point numbers,
written from the Decimal's own digits so the ambient Decimal context cannot change them.
Counts are integers and flags are booleans. A value that is unknown or does not apply is
null, never zero. Timestamps are ISO 8601 with an explicit offset. Lists are in a stable
order, and the serialized form sorts its keys, so rendering the same result always gives
the same bytes. Nothing here reads the clock or the filesystem.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ai_cost_intelligence.application.runner import (
    BillingRevisionOutcome,
    RunResult,
    UsageSourceOutcome,
)
from ai_cost_intelligence.attribution.allocation_policy import (
    AllocationKind,
    LineAllocation,
    PolicyAllocation,
    PooledBasis,
)
from ai_cost_intelligence.attribution.ownership import (
    OwnershipResolution,
    OwnershipStatus,
    RequestOwnership,
)
from ai_cost_intelligence.contracts.billing import BillingLine
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.pricing import RequestEstimate, RequestEstimateStatus
from ai_cost_intelligence.contracts.usage import ObservationSource
from ai_cost_intelligence.normalization.parsers import (
    DeliveryCheck,
    ExcludedRecord,
    RejectedRecord,
    SourceRecord,
)
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    RequestConsolidation,
)
from ai_cost_intelligence.scenario.declarations import CUR_DELIVERY_PROFILE, GatewayDeclaration

__all__ = [
    "REPORT_FORMAT",
    "REPORT_FORMATS",
    "REPORT_FORMAT_V2",
    "AllocationOutcome",
    "allocation_outcome",
    "build_report",
    "charge_key",
    "decimal_text",
    "render_json_report",
    "report_format",
    "serialize_report",
    "timestamp_text",
]

REPORT_FORMAT = "ai-cost-intelligence-report/v1"
"""The identifier of this report structure. A change to its meaning changes the version."""

REPORT_FORMAT_V2 = "ai-cost-intelligence-report/v2"
"""The report of a scenario-manifest/v2 run.

It differs from v1 in the scenario's manifest version and in each billing revision: its
files with their S3 URIs, its delivery checks and cost basis, and the replaced lines
split into replaced source rows and a comparison of charges by their structured key.
"""

REPORT_FORMATS = (REPORT_FORMAT, REPORT_FORMAT_V2)

MANIFEST_VERSION_V2 = "scenario-manifest/v2"

CHARGE_KEY_FIELDS = (
    "line_item_type",
    "currency",
    "usage_start",
    "usage_end",
    "usage_type",
    "operation",
    "resource_id",
    "source_region",
    "usage_unit",
)
"""The structured grain that matches charges across revisions. It is not unique."""


def report_format(result: RunResult) -> str:
    """The report format of a run: v2 for a scenario-manifest/v2 run, v1 otherwise."""
    if result.scenario.manifest_version == MANIFEST_VERSION_V2:
        return REPORT_FORMAT_V2
    return REPORT_FORMAT


class AllocationOutcome:
    """What actually happened to a line's amount, as distinct from the rule's method.

    The recorded method follows the rule, so a usage-weighted line whose basis was blocked
    is still usage-weighted. The outcome says plainly that it was blocked.
    """

    ALLOCATED = "allocated"
    OWNERLESS_SHARE_UNALLOCATED = "ownerless_share_unallocated"
    BLOCKED = "blocked"
    OWNER_UNRESOLVED = "owner_unresolved"
    UNALLOCATED_BY_POLICY = "unallocated_by_policy"


# --- Exact values ------------------------------------------------------------------------


def decimal_text(value: Decimal) -> str:
    """The exact fixed-point text of a finite Decimal, without exponent notation.

    It is built from the Decimal's sign, digits and exponent, so no Decimal context is
    consulted and nothing is rounded. Trailing zeros the value carries are kept. A
    negative zero is written as `0`, because its sign carries no financial meaning.
    """
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("only a finite Decimal can be written as a report amount")
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    text = "".join(str(digit) for digit in digits)
    if exponent >= 0:
        integer, fraction = text + "0" * exponent, ""
    else:
        places = -exponent
        text = text.rjust(places + 1, "0")
        integer, fraction = text[:-places], text[-places:]
    integer = integer.lstrip("0") or "0"
    body = f"{integer}.{fraction}" if fraction else integer
    return f"-{body}" if sign and any(digits) else body


def timestamp_text(value: datetime) -> str:
    """ISO 8601 text of a timezone-aware moment, keeping its own offset."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("report timestamps must be timezone-aware")
    return value.isoformat()


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else decimal_text(value)


def _moment(value: datetime | None) -> str | None:
    return None if value is None else timestamp_text(value)


def _code(value: Any) -> str | None:
    return None if value is None else str(value.value if hasattr(value, "value") else value)


def _codes(values: Iterable[Any]) -> list[str]:
    return [str(value.value) for value in values]


# --- Entry points ------------------------------------------------------------------------


def build_report(result: RunResult) -> dict[str, Any]:
    """The report document for one run, as plain JSON data.

    The result is only read. The document holds no reference to it, so changing the
    document cannot change the result.
    """
    if not isinstance(result, RunResult):
        raise TypeError("result must be a RunResult")
    labels = _request_labels(result.ownership)
    v2 = report_format(result) == REPORT_FORMAT_V2
    document = {
        "report_format": report_format(result),
        "scenario": _scenario(result, v2),
        "references": _references(result),
        "warnings": _warnings(result),
        "flags": _flags(result),
        "review": _review(result),
        "financial": _financial(result),
        "evidence": _evidence(result, labels),
        "requests": _requests(result, labels),
        "ownership": _ownership(result, labels),
        "billing": _billing(result, v2),
        "allocation": _allocation(result.allocation, labels),
    }
    _check_plain(document, "report")
    return document


def render_json_report(result: RunResult) -> str:
    """The serialized JSON report: sorted keys, two-space indent, UTF-8 text, final newline."""
    return serialize_report(build_report(result))


def serialize_report(document: Mapping[str, Any]) -> str:
    """Serialize a report document deterministically."""
    _check_plain(document, "report")
    return (
        json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )


def _check_plain(value: Any, at: str) -> None:
    """Refuse anything that is not plain JSON data, above all a float or a Decimal."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{at}: report keys must be strings")
            _check_plain(item, f"{at}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_plain(item, f"{at}[{index}]")
        return
    raise TypeError(f"{at}: {type(value).__name__} is not allowed in a report")


# --- Shared pieces -----------------------------------------------------------------------


def _group_key(row: RequestOwnership) -> tuple[str, ...]:
    return tuple(sorted(o.usage_observation_id for o in row.consolidation.evidence))


_NO_TIME = datetime.min.replace(tzinfo=UTC)


def _request_order(row: RequestOwnership) -> tuple[object, ...]:
    primary = row.consolidation.primary
    if primary is None:
        return (1, _NO_TIME, _group_key(row))
    return (0, primary.window_start, _group_key(row))


def _ordered_requests(rows: Iterable[RequestOwnership]) -> list[RequestOwnership]:
    """Requests by provider event time, then identity; groups without one come last."""
    return sorted(rows, key=_request_order)


def _request_labels(rows: Iterable[RequestOwnership]) -> dict[tuple[str, ...], str]:
    return {_group_key(row): f"R{n}" for n, row in enumerate(_ordered_requests(rows), start=1)}


def _source(record: SourceRecord) -> dict[str, Any]:
    return {
        "batch_id": record.batch_id,
        "file": record.file,
        "locator": record.locator,
        "record_hash": record.record_hash,
    }


def _lineage(lineage: RawLineage) -> dict[str, Any]:
    return {
        "batch_id": lineage.raw_batch_id,
        "file": lineage.raw_object_uri,
        "locator": lineage.raw_record_locator,
        "record_hash": lineage.raw_record_hash,
        "profile": lineage.source_schema_version,
    }


def _line(line: BillingLine) -> dict[str, Any]:
    """One billing line, every financial field kept as the run holds it."""
    return {
        "billing_line_id": line.billing_line_id,
        "snapshot_id": line.export_snapshot_id,
        "source": _lineage(line.lineage),
        "line_item_type": line.line_item_type,
        "charge_type": line.charge_type.value,
        "billing_status": line.billing_status.value,
        "invoice_id": line.invoice_id,
        "usage_start": _moment(line.usage_start),
        "usage_end": _moment(line.usage_end),
        "usage_type": line.usage_type,
        "operation": line.operation,
        "resource_id": line.resource_id,
        "source_region": line.source_region,
        "canonical_model_id": line.canonical_model_id,
        "usage_quantity": _amount(line.usage_quantity),
        "usage_unit": line.usage_unit,
        "currency": line.currency,
        "net_amount": decimal_text(line.net_amount),
        "unblended_cost": _amount(line.unblended_cost),
        "net_unblended_cost": _amount(line.net_unblended_cost),
        "gross_amount": _amount(line.gross_amount),
        "discount_amount": _amount(line.discount_amount),
        "credit_amount": _amount(line.credit_amount),
        "tax_amount": _amount(line.tax_amount),
        "cost_allocation_tags_json": line.cost_allocation_tags_json,
        "provider_line_item_id": line.provider_line_item_id,
    }


def _line_position(line: BillingLine) -> tuple[object, ...]:
    """A billing line's place in its source file: file, then row number, then identity."""
    lineage = line.lineage
    kind, _, number = (lineage.raw_record_locator or "").partition(":")
    return (
        lineage.raw_object_uri,
        kind,
        int(number) if number.isdigit() else -1,
        lineage.raw_record_locator or "",
        line.billing_line_id,
    )


def _line_ref(line: BillingLine) -> dict[str, Any]:
    """A short reference to a billing line, for lists that point at one."""
    return {
        "billing_line_id": line.billing_line_id,
        "file": line.lineage.raw_object_uri,
        "locator": line.lineage.raw_record_locator,
        "line_item_type": line.line_item_type,
        "charge_type": line.charge_type.value,
        "net_amount": decimal_text(line.net_amount),
    }


def _resolution(resolution: OwnershipResolution) -> dict[str, Any]:
    return {
        "status": resolution.status.value,
        "reason": _code(resolution.reason),
        "explanation": resolution.explanation,
        "evaluated_at": _moment(resolution.evaluated_at),
        "application_id": resolution.application_id,
        "product_id": resolution.product_id,
        "team_id": resolution.team_id,
        "evidence_class": _code(resolution.evidence_class),
        "mapping_ids": list(resolution.mapping_ids),
        "conflicting_application_ids": list(resolution.conflicting_application_ids),
        "evidence": [
            {
                "evidence_class": item.evidence_class.value,
                "evidence_key": item.evidence_key,
                "record_id": item.record_id,
                "source_field": item.source_field,
                "source_value": item.source_value,
            }
            for item in resolution.evidence
        ],
        "matched_mappings": [
            {
                "mapping_id": match.mapping.mapping_id,
                "evidence_class": match.mapping.evidence_class.value,
                "evidence_key": match.mapping.evidence_key,
                "application_id": match.mapping.application_id,
                "effective_from": timestamp_text(match.mapping.effective_from),
                "effective_to": _moment(match.mapping.effective_to),
                "in_force": match.in_force,
                "record_id": match.evidence.record_id,
                "source_field": match.evidence.source_field,
            }
            for match in resolution.matches
        ],
    }


# --- Scope and provenance ----------------------------------------------------------------


def _scenario(result: RunResult, v2: bool) -> dict[str, Any]:
    scenario = result.scenario
    scope = scenario.scope
    version = {"manifest_version": scenario.manifest_version} if v2 else {}
    return {
        **version,
        "scenario_id": scenario.scenario_id,
        "description": scenario.description,
        "synthetic": scenario.synthetic,
        "as_of": timestamp_text(scenario.as_of),
        "currency": scenario.currency,
        "scope": {
            "provider": scope.provider,
            "channel": scope.channel,
            "payer_account_id": scope.payer_account_id,
            "source_account_id": scope.source_account_id,
            "billing_period_start": timestamp_text(scope.billing_period_start),
            "billing_period_end": timestamp_text(scope.billing_period_end),
        },
    }


def _references(result: RunResult) -> dict[str, Any]:
    scenario = result.scenario
    references = result.references
    pricing = scenario.pricing
    files = scenario.reference
    allocation = result.allocation

    return {
        "files": {
            "rate_card": files.rate_card,
            "model_catalog": files.model_catalog,
            "ownership": files.ownership,
            "allocation_policy": files.allocation_policy,
        },
        "rate_card_version": references.rate_card_version,
        "model_catalog_version": references.model_catalog_version,
        "ownership_version": references.ownership_version,
        "pricing_policy_id": references.pricing_policy_id,
        "allocation_policy_id": references.allocation_policy_id,
        "pricing": {
            "required_metrics": _codes(pricing.required_metrics),
            "contract_version": pricing.contract_version,
            "absolute_tolerance": decimal_text(pricing.absolute_tolerance),
            "relative_tolerance": decimal_text(pricing.relative_tolerance),
        },
        "policies": {
            "reconciliation_policy_id": (
                None if result.period is None else result.period.key.policy_id
            ),
            "cost_bridge_policy_id": None if result.bridge is None else result.bridge.policy_id,
            "consolidation_policy_ids": sorted(
                {group.policy_id for group in result.consolidation.groups}
            ),
            "pricing_arithmetic_policies": sorted(
                {row.arithmetic_policy for row in result.request_estimates}
            ),
            "pooled_weighting_policy_ids": (
                []
                if allocation is None
                else sorted({basis.weighting_policy_id for basis in allocation.bases})
            ),
            "allocation_rounding_policy_ids": (
                []
                if allocation is None
                else sorted({row.allocation.rounding_policy_id for row in allocation.lines})
            ),
        },
    }


def _warnings(result: RunResult) -> list[dict[str, Any]]:
    rows = [
        {
            "code": warning.code.value,
            "file": warning.file,
            "field": warning.field,
            "message": warning.message,
        }
        for warning in result.warnings
    ]
    return sorted(rows, key=lambda row: (row["file"], row["field"], row["code"], row["message"]))


def _flags(result: RunResult) -> dict[str, Any]:
    billing = result.billing
    period = result.period
    allocation = result.allocation
    return {
        "synthetic": result.scenario.synthetic,
        "requires_review": result.requires_review,
        "usage_complete": result.usage_complete,
        "consolidation_unresolved": result.consolidation.has_unresolved,
        "pricing_complete": all(
            row.status == RequestEstimateStatus.PRICED for row in result.request_estimates
        ),
        "billing_complete": billing.complete,
        "billing_final": billing.is_final,
        "provisional_billing": billing.provisional,
        "adjusts_final_revision": billing.adjusts_final_revision,
        "stale_active_revision": billing.stale,
        "compared": period is not None and period.comparison is not None,
        "every_request_attributed": all(
            row.resolution.status == OwnershipStatus.ATTRIBUTED for row in result.ownership
        ),
        "allocation_available": allocation is not None,
        "every_line_fully_allocated": (
            None
            if allocation is None
            # Judged line by line: offsetting unallocated charges and credits can net to zero
            # while lines still carry unallocated money.
            else all(
                not row.unallocated_reasons and row.unallocated_amount == 0
                for row in allocation.lines
            )
        ),
    }


def _review(result: RunResult) -> dict[str, Any]:
    return {
        "requires_review": result.requires_review,
        "scope": "financial_reconciliation",
        "reasons": _codes(result.review_reasons),
    }


# --- Financial summary -------------------------------------------------------------------


def _financial(result: RunResult) -> dict[str, Any]:
    period = result.period
    bridge = result.bridge

    if period is None:
        unavailable: str | None = "no_complete_bill"
    elif period.comparison is None:
        unavailable = period.status.value
    else:
        unavailable = None

    period_doc = None
    if period is not None:
        comparison = period.comparison
        period_doc = {
            "status": period.status.value,
            "reconciliation_policy_id": period.key.policy_id,
            "snapshot_id": period.snapshot_id,
            "usage_complete": period.usage_complete,
            "is_final": period.is_final,
            "estimated_usage_cost": _amount(period.estimated_cost),
            "actual_usage_cost": decimal_text(period.actual_usage_cost),
            "actual_total_cost": decimal_text(period.actual_total_cost),
            "usage_charge_line_ids": list(period.usage_charge_ids),
            "other_charge_line_ids": [line.billing_line_id for line in period.other_charges],
            "comparison": (
                None
                if comparison is None
                else {
                    "status": comparison.status.value,
                    "estimated_cost": decimal_text(comparison.estimated_cost),
                    "actual_usage_cost": decimal_text(comparison.actual_billed_cost),
                    "variance_amount": decimal_text(comparison.variance_amount),
                    "variance_percent": _amount(comparison.variance_percent),
                    "absolute_tolerance": decimal_text(comparison.absolute_tolerance),
                    "relative_tolerance": decimal_text(comparison.relative_tolerance),
                    "arithmetic_policy": comparison.arithmetic_policy,
                }
            ),
        }

    bridge_doc = None
    if bridge is not None:
        bridge_doc = {
            "policy_id": bridge.policy_id,
            "actual_usage_cost": decimal_text(bridge.period.actual_usage_cost),
            "actual_total_cost": decimal_text(bridge.period.actual_total_cost),
            "estimated_usage_cost": _amount(bridge.period.estimated_cost),
            "identified_amount": decimal_text(bridge.identified_amount),
            "unclassified_amount": decimal_text(bridge.unclassified_amount),
            "usage_difference": _amount(bridge.usage_difference),
            "total_difference": _amount(bridge.total_difference),
            "residual_amount": _amount(bridge.residual_amount),
            "usage_within_tolerance": bridge.usage_within_tolerance,
            "requires_review": bridge.requires_review,
            "identified_charges": [
                _line_ref(line) for line in sorted(bridge.identified_charges, key=_line_position)
            ],
            "unclassified_charges": [
                _line_ref(line) for line in sorted(bridge.unclassified_charges, key=_line_position)
            ],
        }

    return {
        "currency": result.scenario.currency,
        "comparison_available": unavailable is None,
        "comparison_unavailable_reason": unavailable,
        "period": period_doc,
        "bridge": bridge_doc,
    }


# --- Evidence quality --------------------------------------------------------------------


def _gateway(gateway: GatewayDeclaration) -> dict[str, Any]:
    return {
        "namespace": gateway.namespace,
        "litellm_version": gateway.litellm_version,
        "routed_models": [
            {
                "model_id": model_id,
                "model_group": routed.model_group,
                "account_id": routed.account_id,
                "region": routed.region,
            }
            for model_id, routed in gateway.routed_models
        ],
        "application_identity": {
            "source": gateway.application_identity.value,
            "field": gateway.application_field,
        },
    }


def _usage_source(source: UsageSourceOutcome) -> dict[str, Any]:
    # Only a gateway payload source carries a declaration, so other sources keep their shape.
    gateway = {} if source.gateway is None else {"gateway": _gateway(source.gateway)}
    return {
        "source_id": source.source_id,
        "profile": source.profile,
        "declared_complete": source.declared_complete,
        "complete": source.complete,
        "incomplete_reasons": _codes(source.incomplete_reasons),
        "raw_records": sum(result.records for result in source.results),
        "accepted_observations": len(source.observations),
        "excluded_records": len(source.excluded),
        "relevant_rejections": len(source.rejections),
        "files": [
            {
                "file": result.file,
                "raw_records": result.records,
                "accepted_observations": len(result.observations),
                "excluded_records": len(result.excluded),
                "relevant_rejections": len(result.rejections),
            }
            for result in source.results
        ],
        **gateway,
    }


def _origins(result: RunResult) -> dict[str, dict[str, str]]:
    origins = {
        source.source_id: {"kind": "usage_source", "id": source.source_id}
        for source in result.usage_sources
    }
    origins.update(
        {
            revision.revision_id: {"kind": "billing_revision", "id": revision.revision_id}
            for revision in result.billing.revisions
        }
    )
    return origins


def _excluded(row: ExcludedRecord, origins: dict[str, dict[str, str]]) -> dict[str, Any]:
    return {
        "origin": dict(origins[row.record.batch_id]),
        "source": _source(row.record),
        "reason": row.reason.value,
        "detail": row.detail,
    }


_REJECTION_EFFECT = {
    "usage_source": "usage_source_incomplete",
    "billing_revision": "billing_revision_incomplete",
}


def _rejected(row: RejectedRecord, origins: dict[str, dict[str, str]]) -> dict[str, Any]:
    origin = dict(origins[row.record.batch_id])
    return {
        "origin": origin,
        "source": _source(row.record),
        "reason": row.reason.value,
        "field": row.field,
        "detail": row.detail,
        "completeness_effect": _REJECTION_EFFECT[origin["kind"]],
    }


def _evidence(result: RunResult, labels: dict[tuple[str, ...], str]) -> dict[str, Any]:
    origins = _origins(result)
    deduplication = result.deduplication
    consolidation = result.consolidation
    accepted = {o.usage_observation_id: o for o in deduplication.accepted}

    statuses = {status.value: 0 for status in ConsolidationStatus}
    for group in consolidation.groups:
        statuses[group.status.value] += 1

    def label(group: Any) -> str:
        return labels[tuple(sorted(o.usage_observation_id for o in group.evidence))]

    return {
        "usage_complete": result.usage_complete,
        "usage_sources": [_usage_source(source) for source in result.usage_sources],
        "usage_records": {
            "raw_records": sum(r.records for s in result.usage_sources for r in s.results),
            "excluded_records": sum(len(s.excluded) for s in result.usage_sources),
            "relevant_rejections": sum(len(s.rejections) for s in result.usage_sources),
            "accepted_observations": sum(len(s.observations) for s in result.usage_sources),
        },
        "excluded_records": [_excluded(row, origins) for row in result.excluded_records],
        "relevant_rejections": [_rejected(row, origins) for row in result.relevant_rejections],
        "deduplication": {
            "observations_parsed": sum(len(source.observations) for source in result.usage_sources),
            "unique_observations": len(deduplication.accepted),
            "replays": len(deduplication.replays),
            "conflicting_identities": len(deduplication.conflicts),
            "conflicting_observations": sum(
                len(conflict.observations) for conflict in deduplication.conflicts
            ),
            "replay_records": [
                {
                    "usage_observation_id": replay.usage_observation_id,
                    "kept": _lineage(accepted[replay.usage_observation_id].lineage),
                    "replay": _lineage(replay.lineage),
                }
                for replay in deduplication.replays
            ],
            "conflict_records": [
                {
                    "usage_observation_id": conflict.usage_observation_id,
                    "records": [_lineage(o.lineage) for o in conflict.observations],
                }
                for conflict in deduplication.conflicts
            ],
        },
        "consolidation": {
            "policy_ids": sorted({group.policy_id for group in consolidation.groups}),
            "requests": len(consolidation.groups),
            "requests_with_provider_record": sum(
                1 for group in consolidation.groups if _source_counts(group)["provider_records"]
            ),
            "requests_with_primary_record": len(consolidation.primary_observations),
            "status_counts": statuses,
            "has_unresolved": consolidation.has_unresolved,
            "unresolved_requests": [
                {
                    "request": label(group),
                    "status": group.status.value,
                    "reason": group.reason,
                    **_source_counts(group),
                }
                for group in _sorted_groups(consolidation.groups, labels)
                if group.primary is None
            ],
            "discrepancies": [
                {
                    "request": label(group),
                    "differing_fields": list(group.differing_fields),
                }
                for group in _sorted_groups(consolidation.groups, labels)
                if group.status == ConsolidationStatus.DISCREPANCY
            ],
        },
    }


def _source_counts(group: RequestConsolidation) -> dict[str, int]:
    """How many of a group's observations come from the provider log and from the gateway."""
    sources = [o.observation_source for o in group.evidence]
    return {
        "provider_records": sources.count(ObservationSource.CLOUD_INVOCATION_LOG),
        "gateway_records": sources.count(ObservationSource.GATEWAY),
    }


def _estimate_unavailable_reason(group: RequestConsolidation, has_estimate: bool) -> str | None:
    """Why a request has no estimate: the consolidation reason when no record is primary."""
    if has_estimate:
        return None
    if group.primary is None:
        return group.reason or "no_primary_record"
    return "estimate_not_in_result"


def _sorted_groups(groups: Iterable[Any], labels: dict[tuple[str, ...], str]) -> list[Any]:
    def number(group: Any) -> int:
        return int(labels[tuple(sorted(o.usage_observation_id for o in group.evidence))][1:])

    return sorted(groups, key=number)


# --- Requests ----------------------------------------------------------------------------


_QUANTITIES = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _estimate(estimate: RequestEstimate) -> dict[str, Any]:
    return {
        "status": estimate.status.value,
        "total_amount": _amount(estimate.total_amount),
        "currency": estimate.currency,
        "pricing_policy_id": estimate.pricing_policy_id,
        "contract_version": estimate.contract_version,
        "arithmetic_policy": estimate.arithmetic_policy,
        "required_metrics": _codes(estimate.required_metrics),
        "components": [
            {
                "metric": component.pricing_metric.value,
                "quantity": component.quantity,
                "status": component.status.value,
                "amount": _amount(component.amount),
                "rate_card_id": component.rate_card_id,
                "candidate_rate_ids": list(component.candidate_rate_ids),
            }
            for component in sorted(estimate.components, key=lambda c: c.pricing_metric.value)
        ],
    }


def _requests(result: RunResult, labels: dict[tuple[str, ...], str]) -> list[dict[str, Any]]:
    estimates = {row.usage_observation_id: row for row in result.request_estimates}
    rows = []
    for row in _ordered_requests(result.ownership):
        group = row.consolidation
        primary = group.primary
        estimate = None if primary is None else estimates.get(primary.usage_observation_id)

        differences = []
        others = [o for o in group.evidence if o is not primary]
        if primary is not None and len(others) == 1:
            for name in group.differing_fields:
                differences.append(
                    {
                        "field": name,
                        "primary": getattr(primary, name),
                        "other": getattr(others[0], name),
                        "other_source": others[0].observation_source.value,
                    }
                )

        rows.append(
            {
                "label": labels[_group_key(row)],
                "group_key": list(_group_key(row)),
                "primary_observation_id": (
                    None if primary is None else primary.usage_observation_id
                ),
                "provider_request_id": None if primary is None else primary.provider_request_id,
                "event_time": None if primary is None else timestamp_text(primary.window_start),
                "provider_model_id": None if primary is None else primary.provider_model_id,
                "canonical_model_id": None if primary is None else primary.canonical_model_id,
                "quantities": {
                    name: None if primary is None else getattr(primary, name)
                    for name in _QUANTITIES
                },
                "consolidation": {
                    "status": group.status.value,
                    "reason": group.reason,
                    "policy_id": group.policy_id,
                    "compared_fields": list(group.compared_fields),
                    "differing_fields": list(group.differing_fields),
                    "differences": differences,
                    **_source_counts(group),
                },
                "observations": [
                    {
                        "usage_observation_id": o.usage_observation_id,
                        "observation_source": o.observation_source.value,
                        "primary": o is primary,
                        "source": _lineage(o.lineage),
                    }
                    for o in sorted(group.evidence, key=lambda o: o.usage_observation_id)
                ],
                "estimate": None if estimate is None else _estimate(estimate),
                "estimate_unavailable_reason": _estimate_unavailable_reason(
                    group, estimate is not None
                ),
                "ownership": _resolution(row.resolution),
            }
        )
    return rows


# --- Ownership ---------------------------------------------------------------------------


def _ownership(result: RunResult, labels: dict[tuple[str, ...], str]) -> dict[str, Any]:
    ordered = _ordered_requests(result.ownership)
    counts = {status.value: 0 for status in OwnershipStatus}
    reasons: dict[str, int] = {}
    applications: dict[str, dict[str, Any]] = {}

    for row in ordered:
        resolution = row.resolution
        counts[resolution.status.value] += 1
        if resolution.reason is not None:
            reasons[resolution.reason.value] = reasons.get(resolution.reason.value, 0) + 1
        if resolution.status == OwnershipStatus.ATTRIBUTED:
            assert resolution.application_id is not None
            entry = applications.setdefault(
                resolution.application_id, {"products": set(), "teams": set(), "requests": 0}
            )
            entry["products"].add(resolution.product_id)
            entry["teams"].add(resolution.team_id)
            entry["requests"] += 1

    def known_first(values: set[str | None]) -> list[str | None]:
        return sorted(v for v in values if v is not None) + ([None] if None in values else [])

    return {
        "scope": "ownership_of_requests",
        "requests": len(ordered),
        "attributed": counts[OwnershipStatus.ATTRIBUTED.value],
        "unattributed": counts[OwnershipStatus.UNATTRIBUTED.value],
        "conflict": counts[OwnershipStatus.CONFLICT.value],
        "reason_counts": dict(sorted(reasons.items())),
        "applications": [
            {
                "application_id": application,
                "product_ids": known_first(entry["products"]),
                "team_ids": known_first(entry["teams"]),
                "requests": entry["requests"],
            }
            for application, entry in sorted(applications.items())
        ],
        "unattributed_requests": [
            {"request": labels[_group_key(row)], "reason": _code(row.resolution.reason)}
            for row in ordered
            if row.resolution.status == OwnershipStatus.UNATTRIBUTED
        ],
        "conflicting_requests": [
            {
                "request": labels[_group_key(row)],
                "evidence_class": _code(row.resolution.evidence_class),
                "conflicting_application_ids": list(row.resolution.conflicting_application_ids),
                "mapping_ids": list(row.resolution.mapping_ids),
            }
            for row in ordered
            if row.resolution.status == OwnershipStatus.CONFLICT
        ],
    }


# --- Billing history ---------------------------------------------------------------------


def _bypassed_by(
    revision: BillingRevisionOutcome, revisions: Sequence[BillingRevisionOutcome]
) -> str | None:
    """The first later revision that was applied, for a revision that was not applied."""
    if revision.applied:
        return None
    position = next(n for n, other in enumerate(revisions) if other is revision)
    return next((other.revision_id for other in revisions[position + 1 :] if other.applied), None)


def _revision(revision: BillingRevisionOutcome, result: RunResult, v2: bool) -> dict[str, Any]:
    declaration = revision.declaration
    billing = result.billing
    parse = revision.parse
    statuses: dict[str, int] = {}
    for line in parse.lines:
        statuses[line.billing_status.value] = statuses.get(line.billing_status.value, 0) + 1

    document = {
        "revision_id": declaration.revision_id,
        "chain_position": declaration.chain_position,
        "profile": declaration.profile,
        "source_version": declaration.source_version,
        **({} if v2 else {"file": declaration.file}),
        "snapshot_id": declaration.snapshot_id,
        "declared_complete": declaration.declared_complete,
        "declared_final": declaration.declared_final,
        "supersedes": declaration.supersedes,
        "adjusts_final_revision": declaration.adjusts_final_revision,
        "invoiced_line_status": declaration.invoiced_line_status.value,
        "complete": revision.complete,
        "incomplete_reasons": _codes(revision.incomplete_reasons),
        "applied": revision.applied,
        "apply_status": (
            None if revision.replacement is None else revision.replacement.status.value
        ),
        "active": revision.revision_id == billing.active_revision_id,
        "makes_active_bill_stale": revision.revision_id in billing.stale_because,
        "previous_revision_id": revision.previous_revision_id,
        "replaced_previous_other_than_declared": (
            revision.applied
            and revision.previous_revision_id is not None
            and revision.previous_revision_id != declaration.supersedes
        ),
        "replaced_by_revision_id": revision.replaced_by_revision_id,
        "bypassed_by_revision_id": _bypassed_by(revision, billing.revisions),
        "raw_records": parse.records,
        "accepted_lines": len(parse.lines),
        "excluded_records": len(parse.excluded),
        "relevant_rejections": len(parse.rejections),
        "line_statuses": dict(sorted(statuses.items())),
        "removed_lines": [
            _line(line) for line in sorted(revision.removed_lines, key=_line_position)
        ],
        "lines": [_line(line) for line in sorted(parse.lines, key=_line_position)],
    }
    if v2:
        _revision_v2(document, revision, result)
    return document


def _revision_v2(
    document: dict[str, Any], revision: BillingRevisionOutcome, result: RunResult
) -> None:
    """Turn a v1 revision entry into its v2 form.

    A v2 revision lists its files with their URIs and, when delivered, its delivery checks
    and cost basis. The lines the snapshot core reports as removed become replaced source
    rows: under the delivered profile every row is identified within its own execution,
    so a replaced row is not evidence that its charge disappeared. Charges are compared
    separately, by their structured key, with the bill this revision replaced.
    """
    declaration = revision.declaration
    parse = revision.parse
    delivery = parse.delivery
    at_manifest = sum(
        1 for row in parse.rejections if row.record.file == declaration.delivery_manifest
    )
    del document["removed_lines"]
    document.update(
        {
            "files": [{"path": row.path, "uri": row.uri} for row in declaration.files],
            "delivery_manifest": declaration.delivery_manifest,
            "line_identity": (
                "source_row" if declaration.profile == CUR_DELIVERY_PROFILE else "charge_grain"
            ),
            "raw_records": parse.records - at_manifest,
            "delivery_rejections": at_manifest,
            "delivery": None if delivery is None else _delivery(delivery),
            "cost_basis": (
                None
                if delivery is None or delivery.cost_basis is None
                else delivery.cost_basis.value
            ),
            "replaced_source_rows": [
                _line_ref(line) for line in sorted(revision.removed_lines, key=_line_position)
            ],
            "charge_comparison": _charge_comparison(revision, result),
        }
    )


def _delivery(check: DeliveryCheck) -> dict[str, Any]:
    return {
        "manifest_file": check.manifest_file,
        "execution_id": check.execution_id,
        "export_arn": check.export_arn,
        "columns": None if check.columns is None else list(check.columns),
        "data_files": None if check.data_files is None else list(check.data_files),
        "declared_row_count": check.declared_row_count,
        "counted_rows": check.counted_rows,
        "checks": {
            "execution_matches": check.execution_matches,
            "files_match": check.files_match,
            "partition_matches": check.partition_matches,
            "row_count_matches": check.row_count_matches,
            "columns_match": check.columns_match,
        },
    }


def charge_key(line: BillingLine) -> dict[str, str | None]:
    """A line's structured charge key, the fields of CHARGE_KEY_FIELDS as report text.

    Moments are expressed in UTC, so the same instant written with different offsets gives
    the same key. The lines themselves keep their original offsets.
    """
    values = {name: getattr(line, name) for name in CHARGE_KEY_FIELDS}
    return {
        name: _moment(value.astimezone(UTC)) if isinstance(value, datetime) else value
        for name, value in values.items()
    }


def _key_order(key: dict[str, str | None]) -> tuple[tuple[bool, str], ...]:
    return tuple((key[name] is None, key[name] or "") for name in CHARGE_KEY_FIELDS)


def _charge_comparison(
    revision: BillingRevisionOutcome, result: RunResult
) -> dict[str, Any] | None:
    """Charges of the replaced bill and of this revision, grouped by their structured key.

    The key is not unique, so a group can hold several lines on either side. A key present
    on one side only means that no line of the other bill has that grain; it is not by
    itself proof that a charge was cancelled or newly incurred. No amount is computed.
    """
    if not revision.applied or revision.previous_revision_id is None:
        return None
    previous = next(
        row for row in result.billing.revisions if row.revision_id == revision.previous_revision_id
    )

    groups: dict[str, dict[str, Any]] = {}
    for side, lines in (("previous_lines", previous.parse.lines), ("lines", revision.parse.lines)):
        for line in sorted(lines, key=_line_position):
            key = charge_key(line)
            entry = groups.setdefault(
                json.dumps(key, sort_keys=True), {"key": key, "previous_lines": [], "lines": []}
            )
            entry[side].append(line)

    charges = []
    for entry in sorted(groups.values(), key=lambda row: _key_order(row["key"])):
        before, after = entry["previous_lines"], entry["lines"]
        if before and after:
            status = "in_both"
        elif before:
            status = "only_in_previous"
        else:
            status = "only_in_this"
        charges.append(
            {
                "key": entry["key"],
                "status": status,
                "same_amounts": (
                    sorted(line.net_amount for line in before)
                    == sorted(line.net_amount for line in after)
                    if before and after
                    else None
                ),
                "previous_lines": [_line_ref(line) for line in before],
                "lines": [_line_ref(line) for line in after],
            }
        )

    return {
        "previous_revision_id": previous.revision_id,
        "key_fields": list(CHARGE_KEY_FIELDS),
        "charges": charges,
    }


def _billing(result: RunResult, v2: bool) -> dict[str, Any]:
    billing = result.billing
    active = billing.active
    extra: dict[str, Any] = {}
    if v2:
        delivery = None if active is None else active.parse.delivery
        extra["active_cost_basis"] = (
            None if delivery is None or delivery.cost_basis is None else delivery.cost_basis.value
        )
    return {
        **extra,
        "state": billing.state.value,
        "complete": billing.complete,
        "active_revision_id": billing.active_revision_id,
        "active_snapshot_id": None if active is None else active.parse.snapshot.snapshot_id,
        "active_line_count": None if active is None else len(active.parse.lines),
        "is_final": billing.is_final,
        "provisional": billing.provisional,
        "adjusts_final_revision": billing.adjusts_final_revision,
        "stale": billing.stale,
        "stale_because": list(billing.stale_because),
        "revisions": [_revision(revision, result, v2) for revision in billing.revisions],
    }


# --- Allocation --------------------------------------------------------------------------


def _basis(basis: PooledBasis, labels: dict[tuple[str, ...], str]) -> dict[str, Any]:
    requests = sorted(basis.requests, key=lambda row: int(labels[row.group_key][1:]))
    return {
        "method": basis.method.value,
        "weighting_policy_id": basis.weighting_policy_id,
        "weight_unit": basis.weight_unit,
        "usable": basis.usable,
        "blocking_reasons": _codes(basis.blocking_reasons),
        "ownerless_reasons": _codes(basis.ownerless_reasons),
        "weights": [
            {"owner_id": row.owner_id, "weight": decimal_text(row.weight)} for row in basis.weights
        ],
        "owned_weight": _amount(basis.owned_weight),
        "unattributed_weight": _amount(basis.unattributed_weight),
        "conflict_weight": _amount(basis.conflict_weight),
        "total_weight": _amount(basis.total_weight),
        "requests": [
            {
                "request": labels[row.group_key],
                "group_key": list(row.group_key),
                "primary_observation_id": row.primary_observation_id,
                "provider_request_id": row.provider_request_id,
                "consolidation_status": row.consolidation_status.value,
                "ownership_status": row.ownership_status.value,
                "ownership_reason": _code(row.ownership_reason),
                "owner_id": row.owner_id,
                "conflicting_owner_ids": list(row.conflicting_owner_ids),
                "estimate_status": _code(row.estimate_status),
                "weight": _amount(row.weight),
            }
            for row in requests
        ],
    }


def allocation_outcome(row: LineAllocation) -> str:
    """Classify what happened to a line's amount, from the rule and its reasons."""
    if not row.unallocated_reasons:
        return AllocationOutcome.ALLOCATED
    if row.kind == AllocationKind.USAGE_WEIGHTED:
        if row.basis is not None and not row.basis.usable:
            return AllocationOutcome.BLOCKED
        return AllocationOutcome.OWNERLESS_SHARE_UNALLOCATED
    if row.kind == AllocationKind.DIRECT:
        return AllocationOutcome.OWNER_UNRESOLVED
    return AllocationOutcome.UNALLOCATED_BY_POLICY


def _line_allocation(row: LineAllocation) -> dict[str, Any]:
    allocation = row.allocation
    outcome = allocation_outcome(row)
    return {
        "billing_line_id": row.billing_line_id,
        "snapshot_id": row.snapshot_id,
        "revision_id": row.revision_id,
        "source": _lineage(row.line.lineage),
        "line_item_type": row.line.line_item_type,
        "charge_type": row.line.charge_type.value,
        "amount": decimal_text(allocation.original_amount),
        "kind": row.kind.value,
        "policy_method": row.policy_method.value,
        "from_default": row.from_default,
        "tag_keys": list(row.tag_keys),
        "outcome": outcome,
        "basis_method": None if row.basis is None else row.basis.method.value,
        "weighting_policy_id": None if row.basis is None else row.basis.weighting_policy_id,
        "weights": [
            {"owner_id": weight.owner_id, "weight": decimal_text(weight.weight)}
            for weight in allocation.weights
        ],
        "shares": [
            {"owner_id": share.owner_id, "amount": decimal_text(share.amount)}
            for share in allocation.shares
        ],
        "unallocated_amount": decimal_text(allocation.unallocated_amount),
        "unallocated_reasons": _codes(row.unallocated_reasons),
        "ownerless_weight_without_unallocated_amount": (
            outcome == AllocationOutcome.OWNERLESS_SHARE_UNALLOCATED
            and allocation.unallocated_amount == 0
        ),
        "mapping_ids": list(row.mapping_ids),
        "tag_ownership": None if row.tag_ownership is None else _resolution(row.tag_ownership),
        "rounding_policy_id": allocation.rounding_policy_id,
        "explanation": row.explanation,
    }


def _allocation(
    allocation: PolicyAllocation | None, labels: dict[tuple[str, ...], str]
) -> dict[str, Any] | None:
    if allocation is None:
        return None
    reason_lines: dict[str, int] = {}
    for row in allocation.lines:
        for reason in row.unallocated_reasons:
            reason_lines[reason.value] = reason_lines.get(reason.value, 0) + 1
    return {
        "allocation_policy_id": allocation.allocation_policy_id,
        "monetary_unit": decimal_text(allocation.monetary_unit),
        "currency": allocation.currency,
        "revision_id": allocation.revision_id,
        "snapshot_id": allocation.snapshot_id,
        "stale": allocation.stale,
        "stale_because": list(allocation.stale_because),
        "total_amount": decimal_text(allocation.total_amount),
        "allocated_total": decimal_text(allocation.allocated_total),
        "unallocated_total": decimal_text(allocation.unallocated_total),
        "unallocated_reasons": _codes(allocation.unallocated_reasons),
        "unallocated_reason_line_counts": dict(sorted(reason_lines.items())),
        "by_owner": [
            {
                "owner_id": row.owner_id,
                "direct": decimal_text(row.direct),
                "usage_weighted": decimal_text(row.usage_weighted),
                "total": decimal_text(row.total),
            }
            for row in allocation.by_owner
        ],
        "bases": [_basis(basis, labels) for basis in allocation.bases],
        "lines": [
            _line_allocation(row)
            for row in sorted(allocation.lines, key=lambda row: _line_position(row.line))
        ],
    }
