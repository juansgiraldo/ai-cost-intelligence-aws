"""Check the structure of a parsed JSON report: members, types, decimals, timestamps, codes.

Every documented member must be present with its documented type, and every code must be one
this version knows. The result is a new document holding only the documented members, so a
member this version does not know never reaches a reader unchecked.
"""

from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from typing import Any

from ai_cost_intelligence.application.inputs import InputWarningCode
from ai_cost_intelligence.application.runner import BillingState, IncompleteReason, ReviewReason
from ai_cost_intelligence.attribution.allocation_policy import (
    AllocationKind,
    AllocationMethod,
    UnallocatedReason,
)
from ai_cost_intelligence.attribution.ownership import (
    EvidenceClass,
    OwnershipReason,
    OwnershipStatus,
)
from ai_cost_intelligence.contracts.billing import BillingStatus, ChargeType
from ai_cost_intelligence.contracts.pricing import (
    EstimateStatus,
    PricingMetric,
    RequestEstimateStatus,
)
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.contracts.usage import ObservationSource
from ai_cost_intelligence.normalization.parsers import CostBasis
from ai_cost_intelligence.normalization.parsers.records import ExclusionReason, RejectionReason
from ai_cost_intelligence.reconciliation.billing_snapshots import SnapshotApplyStatus
from ai_cost_intelligence.reconciliation.consolidation import ConsolidationStatus
from ai_cost_intelligence.reconciliation.period import PeriodStatus
from ai_cost_intelligence.reporting.json_report import (
    CHARGE_KEY_FIELDS,
    MANIFEST_VERSION_V2,
    REPORT_FORMAT,
    REPORT_FORMAT_V2,
    AllocationOutcome,
    decimal_text,
)
from ai_cost_intelligence.scenario.declarations import (
    BILLING_PROFILES,
    USAGE_PROFILES,
    ApplicationIdentitySource,
)
from ai_cost_intelligence.scenario.json_input import (
    At,
    decimal,
    describe,
    flag,
    items,
    json_number_text,
    text,
    timestamp,
)

__all__ = [
    "COMPLETENESS_EFFECTS",
    "REFERENCES",
    "Check",
    "Document",
    "check_plain",
    "code_of",
    "list_of",
    "object_of",
    "parse_structure",
]

Check = Callable[[Any, At], Any]
Document = dict[str, Any]


# --- Values ------------------------------------------------------------------------------


def check_plain(value: object, at: At) -> None:
    """Refuse a fractional number, or text that is not Unicode, anywhere in a document."""
    if json_number_text(value) is not None:
        raise at.error(f"must not be {describe(value)}; a report holds no fractional numbers")
    if isinstance(value, str):
        _unicode(value, at)
    elif isinstance(value, dict):
        for name, item in value.items():
            _unicode(name, at)
            check_plain(item, at.child(name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            check_plain(item, at.item(index))


def _unicode(value: str, at: At) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise at.error("holds text that is not valid Unicode") from None


def _any_text(value: object, at: At) -> str:
    if not isinstance(value, str):
        raise at.error(f"must be a string, not {describe(value)}")
    return value


def _count(value: object, at: At) -> int:
    if type(value) is not int or value < 0:
        raise at.error(f"must be a non-negative integer, not {describe(value)}")
    return value


def _decimal(value: object, at: At) -> str:
    if decimal_text(decimal(value, at)) != value:
        raise at.error(f"{describe(value)} is not written as a report writes decimals")
    return str(value)


def _moment(value: object, at: At) -> str:
    timestamp(value, at)
    return str(value)


def code_of(*kinds: type[StrEnum] | str) -> Check:
    """Accept a code of any of the enumerations, or one of the literal codes."""
    literals = [kind for kind in kinds if isinstance(kind, str)]
    vocabulary = [*literals, *(m.value for k in kinds if not isinstance(k, str) for m in k)]

    def check(value: object, at: At) -> str:
        if not isinstance(value, str) or value not in vocabulary:
            raise at.error(
                f"{describe(value)} is not a code this version knows: {', '.join(vocabulary)}"
            )
        return value

    return check


def _or_null(inner: Check) -> Check:
    return lambda value, at: None if value is None else inner(value, at)


def list_of(inner: Check) -> Check:
    return lambda value, at: [
        inner(row, row_at) for row_at, row in items(value, at, non_empty=False)
    ]


def _table(inner: Check) -> Check:
    def check(value: object, at: At) -> Document:
        if not isinstance(value, dict):
            raise at.error(f"must be a JSON object, not {describe(value)}")
        return {name: inner(item, at.child(name)) for name, item in value.items()}

    return check


def object_of(members: Mapping[str, Check], optional: Mapping[str, Check] | None = None) -> Check:
    def check(value: object, at: At) -> Document:
        if not isinstance(value, dict):
            raise at.error(f"must be a JSON object, not {describe(value)}")
        for name in members:
            if name not in value:
                raise at.child(name).error("is required")
        known = {**members, **(optional or {})}
        return {name: known[name](value[name], at.child(name)) for name in known if name in value}

    return check


def _members(inner: Check, names: str) -> dict[str, Check]:
    """The same check for each of several space-separated member names."""
    return dict.fromkeys(names.split(), inner)


_flag: Check = flag
_id: Check = text
_text_or_null = _or_null(_any_text)
_id_or_null = _or_null(text)
_decimal_or_null = _or_null(_decimal)
_moment_or_null = _or_null(_moment)
_count_or_null = _or_null(_count)
_flag_or_null = _or_null(flag)
_texts = list_of(_any_text)
_ids = list_of(text)


# --- The report's structure --------------------------------------------------------------

_CONSOLIDATION_REASONS = (
    "missing_request_scope",
    "different_request_scope",
    "provider_evidence_not_available",
    "multiple_observations_from_same_source",
)
_COMPARED_FIELDS = (
    "request_count",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "error_count",
    "canonical_model_id",
    "model_channel_id",
)
COMPLETENESS_EFFECTS = {
    "usage_source": "usage_source_incomplete",
    "billing_revision": "billing_revision_incomplete",
}
_OUTCOMES = tuple(
    value for name, value in vars(AllocationOutcome).items() if not name.startswith("_")
)

_charge_type = code_of(ChargeType)
_consolidation_status = code_of(ConsolidationStatus)
_ownership_status = code_of(OwnershipStatus)
_unallocated = list_of(code_of(UnallocatedReason))

_SOURCE = object_of(
    {"batch_id": _id, "file": _id, "locator": _text_or_null, "record_hash": _text_or_null}
)
_LINEAGE = object_of(
    {
        "batch_id": _id,
        "file": _id,
        "locator": _text_or_null,
        "record_hash": _text_or_null,
        "profile": _text_or_null,
    }
)
_LINE = object_of(
    {
        "billing_line_id": _id,
        "snapshot_id": _id,
        "source": _LINEAGE,
        "line_item_type": _text_or_null,
        "charge_type": _charge_type,
        "billing_status": code_of(BillingStatus),
        "currency": _id,
        "net_amount": _decimal,
        **_members(_moment_or_null, "usage_start usage_end"),
        **_members(
            _text_or_null,
            "invoice_id usage_type operation resource_id source_region "
            "canonical_model_id usage_unit cost_allocation_tags_json "
            "provider_line_item_id",
        ),
        **_members(
            _decimal_or_null,
            "usage_quantity unblended_cost net_unblended_cost "
            "gross_amount discount_amount credit_amount tax_amount",
        ),
    }
)
_LINE_REF = object_of(
    {
        "billing_line_id": _id,
        "file": _id,
        "locator": _text_or_null,
        "line_item_type": _text_or_null,
        "charge_type": _charge_type,
        "net_amount": _decimal,
    }
)
_RESOLUTION = object_of(
    {
        "status": _ownership_status,
        "reason": _or_null(code_of(OwnershipReason)),
        "explanation": _any_text,
        "evaluated_at": _moment_or_null,
        **_members(_id_or_null, "application_id product_id team_id"),
        "evidence_class": _or_null(code_of(EvidenceClass)),
        "mapping_ids": _ids,
        "conflicting_application_ids": _ids,
        "evidence": list_of(
            object_of(
                {
                    "evidence_class": code_of(EvidenceClass),
                    **_members(_any_text, "evidence_key record_id source_field source_value"),
                }
            )
        ),
        "matched_mappings": list_of(
            object_of(
                {
                    "mapping_id": _id,
                    "evidence_class": code_of(EvidenceClass),
                    "evidence_key": _any_text,
                    "application_id": _id,
                    "effective_from": _moment,
                    "effective_to": _moment_or_null,
                    "in_force": _flag,
                    "record_id": _any_text,
                    "source_field": _any_text,
                }
            )
        ),
    }
)

REFERENCES = object_of(
    {
        "files": object_of(_members(_id, "rate_card model_catalog ownership allocation_policy")),
        **_members(
            _id,
            "rate_card_version model_catalog_version ownership_version "
            "pricing_policy_id allocation_policy_id",
        ),
        "pricing": object_of(
            {
                "required_metrics": list_of(code_of(PricingMetric)),
                "contract_version": _text_or_null,
                "absolute_tolerance": _decimal,
                "relative_tolerance": _decimal,
            }
        ),
        "policies": object_of(
            {
                **_members(_id_or_null, "reconciliation_policy_id cost_bridge_policy_id"),
                **_members(
                    _ids,
                    "consolidation_policy_ids pricing_arithmetic_policies "
                    "pooled_weighting_policy_ids allocation_rounding_policy_ids",
                ),
            }
        ),
    }
)
"""The `references` section, which the run manifest repeats unchanged."""

_FLAG_NAMES = (
    "synthetic requires_review usage_complete consolidation_unresolved "
    "pricing_complete billing_complete billing_final provisional_billing "
    "adjusts_final_revision stale_active_revision compared every_request_attributed "
    "allocation_available"
)

_FINANCIAL = object_of(
    {
        "currency": _id,
        "comparison_available": _flag,
        "comparison_unavailable_reason": _or_null(
            code_of("no_complete_bill", "incomplete_usage", "incomplete_pricing")
        ),
        "period": _or_null(
            object_of(
                {
                    "status": code_of(PeriodStatus),
                    "reconciliation_policy_id": _id,
                    "snapshot_id": _id,
                    **_members(_flag, "usage_complete is_final"),
                    "estimated_usage_cost": _decimal_or_null,
                    **_members(_decimal, "actual_usage_cost actual_total_cost"),
                    **_members(_ids, "usage_charge_line_ids other_charge_line_ids"),
                    "comparison": _or_null(
                        object_of(
                            {
                                "status": code_of(ComparisonStatus),
                                **_members(
                                    _decimal,
                                    "estimated_cost actual_usage_cost variance_amount "
                                    "absolute_tolerance relative_tolerance",
                                ),
                                "variance_percent": _decimal_or_null,
                                "arithmetic_policy": _id,
                            }
                        )
                    ),
                }
            )
        ),
        "bridge": _or_null(
            object_of(
                {
                    "policy_id": _id,
                    **_members(
                        _decimal,
                        "actual_usage_cost actual_total_cost identified_amount unclassified_amount",
                    ),
                    **_members(
                        _decimal_or_null,
                        "estimated_usage_cost usage_difference total_difference residual_amount",
                    ),
                    "usage_within_tolerance": _flag_or_null,
                    "requires_review": _flag,
                    **_members(list_of(_LINE_REF), "identified_charges unclassified_charges"),
                }
            )
        ),
    }
)

_GATEWAY = object_of(
    {
        "namespace": _id,
        "litellm_version": _id,
        "routed_models": list_of(
            object_of(_members(_id, "model_id model_group account_id region"))
        ),
        "application_identity": object_of(
            {"source": code_of(ApplicationIdentitySource), "field": _id_or_null}
        ),
    }
)
_RECORD_COUNTS = _members(
    _count, "raw_records accepted_observations excluded_records relevant_rejections"
)
_ORIGIN = object_of({"kind": code_of(*COMPLETENESS_EFFECTS), "id": _id})
_GROUP_COUNTS = _members(_count, "provider_records gateway_records")

_EVIDENCE = object_of(
    {
        "usage_complete": _flag,
        "usage_sources": list_of(
            object_of(
                {
                    "source_id": _id,
                    "profile": code_of(*USAGE_PROFILES),
                    **_members(_flag, "declared_complete complete"),
                    "incomplete_reasons": list_of(code_of(IncompleteReason)),
                    **_RECORD_COUNTS,
                    "files": list_of(object_of({"file": _id, **_RECORD_COUNTS})),
                },
                {"gateway": _GATEWAY},
            )
        ),
        "usage_records": object_of(_RECORD_COUNTS),
        "excluded_records": list_of(
            object_of(
                {
                    "origin": _ORIGIN,
                    "source": _SOURCE,
                    "reason": code_of(ExclusionReason),
                    "detail": _any_text,
                }
            )
        ),
        "relevant_rejections": list_of(
            object_of(
                {
                    "origin": _ORIGIN,
                    "source": _SOURCE,
                    "reason": code_of(RejectionReason),
                    "field": _text_or_null,
                    "detail": _any_text,
                    "completeness_effect": code_of(*COMPLETENESS_EFFECTS.values()),
                }
            )
        ),
        "deduplication": object_of(
            {
                **_members(
                    _count,
                    "observations_parsed unique_observations replays "
                    "conflicting_identities conflicting_observations",
                ),
                "replay_records": list_of(
                    object_of({"usage_observation_id": _id, "kept": _LINEAGE, "replay": _LINEAGE})
                ),
                "conflict_records": list_of(
                    object_of({"usage_observation_id": _id, "records": list_of(_LINEAGE)})
                ),
            }
        ),
        "consolidation": object_of(
            {
                "policy_ids": _ids,
                **_members(
                    _count, "requests requests_with_provider_record requests_with_primary_record"
                ),
                "status_counts": object_of({s.value: _count for s in ConsolidationStatus}),
                "has_unresolved": _flag,
                "unresolved_requests": list_of(
                    object_of(
                        {
                            "request": _id,
                            "status": _consolidation_status,
                            "reason": _or_null(code_of(*_CONSOLIDATION_REASONS)),
                            **_GROUP_COUNTS,
                        }
                    )
                ),
                "discrepancies": list_of(
                    object_of(
                        {"request": _id, "differing_fields": list_of(code_of(*_COMPARED_FIELDS))}
                    )
                ),
            }
        ),
    }
)


def _field_value(value: object, at: At) -> int | str:
    return _any_text(value, at) if isinstance(value, str) else _count(value, at)


_ESTIMATE = object_of(
    {
        "status": code_of(RequestEstimateStatus),
        "total_amount": _decimal_or_null,
        "currency": _id,
        "pricing_policy_id": _id,
        "contract_version": _text_or_null,
        "arithmetic_policy": _id,
        "required_metrics": list_of(code_of(PricingMetric)),
        "components": list_of(
            object_of(
                {
                    "metric": code_of(PricingMetric),
                    "quantity": _count_or_null,
                    "status": code_of(EstimateStatus),
                    "amount": _decimal_or_null,
                    "rate_card_id": _id_or_null,
                    "candidate_rate_ids": _ids,
                }
            )
        ),
    }
)
_REQUEST = object_of(
    {
        "label": _id,
        "group_key": _ids,
        "primary_observation_id": _id_or_null,
        "provider_request_id": _text_or_null,
        "event_time": _moment_or_null,
        "provider_model_id": _text_or_null,
        "canonical_model_id": _text_or_null,
        "quantities": object_of(
            _members(
                _count_or_null, "input_tokens output_tokens cache_read_tokens cache_write_tokens"
            )
        ),
        "consolidation": object_of(
            {
                "status": _consolidation_status,
                "reason": _or_null(code_of(*_CONSOLIDATION_REASONS)),
                "policy_id": _id,
                **_members(list_of(code_of(*_COMPARED_FIELDS)), "compared_fields differing_fields"),
                "differences": list_of(
                    object_of(
                        {
                            "field": code_of(*_COMPARED_FIELDS),
                            "primary": _field_value,
                            "other": _field_value,
                            "other_source": code_of(ObservationSource),
                        }
                    )
                ),
                **_GROUP_COUNTS,
            }
        ),
        "observations": list_of(
            object_of(
                {
                    "usage_observation_id": _id,
                    "observation_source": code_of(ObservationSource),
                    "primary": _flag,
                    "source": _LINEAGE,
                }
            )
        ),
        "estimate": _or_null(_ESTIMATE),
        "estimate_unavailable_reason": _or_null(
            code_of(*_CONSOLIDATION_REASONS, "no_primary_record", "estimate_not_in_result")
        ),
        "ownership": _RESOLUTION,
    }
)

_OWNERSHIP = object_of(
    {
        "scope": code_of("ownership_of_requests"),
        **_members(_count, "requests attributed unattributed conflict"),
        "reason_counts": _table(_count),
        "applications": list_of(
            object_of(
                {
                    "application_id": _id,
                    **_members(list_of(_id_or_null), "product_ids team_ids"),
                    "requests": _count,
                }
            )
        ),
        "unattributed_requests": list_of(
            object_of({"request": _id, "reason": _or_null(code_of(OwnershipReason))})
        ),
        "conflicting_requests": list_of(
            object_of(
                {
                    "request": _id,
                    "evidence_class": _or_null(code_of(EvidenceClass)),
                    **_members(_ids, "conflicting_application_ids mapping_ids"),
                }
            )
        ),
    }
)

_REVISION = {
    "revision_id": _id,
    "chain_position": _count,
    "profile": code_of(*BILLING_PROFILES),
    "source_version": _id,
    "snapshot_id": _id,
    **_members(
        _flag,
        "declared_complete declared_final adjusts_final_revision "
        "complete applied active makes_active_bill_stale "
        "replaced_previous_other_than_declared",
    ),
    "invoiced_line_status": code_of(BillingStatus),
    "incomplete_reasons": list_of(code_of(IncompleteReason)),
    "apply_status": _or_null(code_of(SnapshotApplyStatus)),
    **_members(
        _id_or_null,
        "supersedes previous_revision_id replaced_by_revision_id bypassed_by_revision_id",
    ),
    **_members(_count, "raw_records accepted_lines excluded_records relevant_rejections"),
    "line_statuses": _table(_count),
    "lines": list_of(_LINE),
}
_REVISION_V1 = {"file": _id, "removed_lines": list_of(_LINE)}
_REVISION_V2 = {
    "files": list_of(object_of({"path": _id, "uri": _id_or_null})),
    "delivery_manifest": _id_or_null,
    "line_identity": code_of("source_row", "charge_grain"),
    "delivery_rejections": _count,
    "delivery": _or_null(
        object_of(
            {
                "manifest_file": _id,
                **_members(_text_or_null, "execution_id export_arn"),
                **_members(_or_null(_texts), "columns data_files"),
                **_members(_count_or_null, "declared_row_count counted_rows"),
                "checks": object_of(
                    _members(
                        _flag_or_null,
                        "execution_matches files_match partition_matches "
                        "row_count_matches columns_match",
                    )
                ),
            }
        )
    ),
    "cost_basis": _or_null(code_of(CostBasis)),
    "replaced_source_rows": list_of(_LINE_REF),
    "charge_comparison": _or_null(
        object_of(
            {
                "previous_revision_id": _id,
                "key_fields": list_of(code_of(*CHARGE_KEY_FIELDS)),
                "charges": list_of(
                    object_of(
                        {
                            "key": object_of(
                                {
                                    name: _moment_or_null
                                    if name in ("usage_start", "usage_end")
                                    else _text_or_null
                                    for name in CHARGE_KEY_FIELDS
                                }
                            ),
                            "status": code_of("in_both", "only_in_previous", "only_in_this"),
                            "same_amounts": _flag_or_null,
                            **_members(list_of(_LINE_REF), "previous_lines lines"),
                        }
                    )
                ),
            }
        )
    ),
}
_BILLING = {
    "state": code_of(BillingState),
    **_members(_flag, "complete is_final provisional adjusts_final_revision stale"),
    **_members(_id_or_null, "active_revision_id active_snapshot_id"),
    "active_line_count": _count_or_null,
    "stale_because": _ids,
}

_WEIGHTS = list_of(object_of({"owner_id": _id_or_null, "weight": _decimal}))
_ALLOCATION = object_of(
    {
        **_members(_id, "allocation_policy_id currency revision_id snapshot_id"),
        **_members(_decimal, "monetary_unit total_amount allocated_total unallocated_total"),
        "stale": _flag,
        "stale_because": _ids,
        "unallocated_reasons": _unallocated,
        "unallocated_reason_line_counts": _table(_count),
        "by_owner": list_of(
            object_of({"owner_id": _id, **_members(_decimal, "direct usage_weighted total")})
        ),
        "bases": list_of(
            object_of(
                {
                    "method": code_of(AllocationMethod),
                    "weighting_policy_id": _id,
                    "weight_unit": _id,
                    "usable": _flag,
                    **_members(_unallocated, "blocking_reasons ownerless_reasons"),
                    "weights": _WEIGHTS,
                    **_members(
                        _decimal_or_null,
                        "owned_weight unattributed_weight conflict_weight total_weight",
                    ),
                    "requests": list_of(
                        object_of(
                            {
                                "request": _id,
                                "group_key": _ids,
                                "primary_observation_id": _id_or_null,
                                "provider_request_id": _text_or_null,
                                "consolidation_status": _consolidation_status,
                                "ownership_status": _ownership_status,
                                "ownership_reason": _or_null(code_of(OwnershipReason)),
                                "owner_id": _id_or_null,
                                "conflicting_owner_ids": _ids,
                                "estimate_status": _or_null(code_of(RequestEstimateStatus)),
                                "weight": _decimal_or_null,
                            }
                        )
                    ),
                }
            )
        ),
        "lines": list_of(
            object_of(
                {
                    **_members(_id, "billing_line_id snapshot_id revision_id"),
                    "source": _LINEAGE,
                    "line_item_type": _text_or_null,
                    "charge_type": _charge_type,
                    "amount": _decimal,
                    "kind": code_of(AllocationKind),
                    "policy_method": code_of(AllocationMethod),
                    "from_default": _flag,
                    "tag_keys": _ids,
                    "outcome": code_of(*_OUTCOMES),
                    "basis_method": _or_null(code_of(AllocationMethod)),
                    "weighting_policy_id": _id_or_null,
                    "weights": _WEIGHTS,
                    "shares": list_of(object_of({"owner_id": _id, "amount": _decimal})),
                    "unallocated_amount": _decimal,
                    "unallocated_reasons": _unallocated,
                    "ownerless_weight_without_unallocated_amount": _flag,
                    "mapping_ids": _ids,
                    "tag_ownership": _or_null(_RESOLUTION),
                    "rounding_policy_id": _id,
                    "explanation": _any_text,
                }
            )
        ),
    }
)

_SCENARIO = {
    "scenario_id": _id,
    "description": _any_text,
    "synthetic": _flag,
    "as_of": _moment,
    "currency": _id,
    "scope": object_of(
        {
            **_members(_id, "provider channel payer_account_id source_account_id"),
            **_members(_moment, "billing_period_start billing_period_end"),
        }
    ),
}


def _structure(version_2: bool) -> Check:
    revision = {**_REVISION, **(_REVISION_V2 if version_2 else _REVISION_V1)}
    billing = {**_BILLING, "revisions": list_of(object_of(revision))}
    scenario = dict(_SCENARIO)
    if version_2:
        scenario["manifest_version"] = code_of(MANIFEST_VERSION_V2)
        billing["active_cost_basis"] = _or_null(code_of(CostBasis))
    return object_of(
        {
            "report_format": code_of(REPORT_FORMAT_V2 if version_2 else REPORT_FORMAT),
            "scenario": object_of(scenario),
            "references": REFERENCES,
            "warnings": list_of(
                object_of(
                    {"code": code_of(InputWarningCode), **_members(_any_text, "file field message")}
                )
            ),
            "flags": object_of(
                {**_members(_flag, _FLAG_NAMES), "every_line_fully_allocated": _flag_or_null}
            ),
            "review": object_of(
                {
                    "requires_review": _flag,
                    "scope": code_of("financial_reconciliation"),
                    "reasons": list_of(code_of(ReviewReason)),
                }
            ),
            "financial": _FINANCIAL,
            "evidence": _EVIDENCE,
            "requests": list_of(_REQUEST),
            "ownership": _OWNERSHIP,
            "billing": object_of(billing),
            "allocation": _or_null(_ALLOCATION),
        }
    )


_STRUCTURES = {REPORT_FORMAT: _structure(False), REPORT_FORMAT_V2: _structure(True)}

# Members that belong to the other format only, so their presence contradicts the format.
_FOREIGN = {
    REPORT_FORMAT: {
        "scenario": ("manifest_version",),
        "billing": ("active_cost_basis",),
        "revision": tuple(_REVISION_V2),
    },
    REPORT_FORMAT_V2: {"scenario": (), "billing": (), "revision": tuple(_REVISION_V1)},
}


def _refuse_foreign_members(value: Document, report_format: str, at: At) -> None:
    foreign = _FOREIGN[report_format]

    def refuse(holder: object, holder_at: At, names: Iterable[str]) -> None:
        for name in names:
            if isinstance(holder, dict) and name in holder:
                raise holder_at.child(name).error(f"does not belong in a {report_format} report")

    refuse(value.get("scenario"), at.child("scenario"), foreign["scenario"])
    billing = value.get("billing")
    refuse(billing, at.child("billing"), foreign["billing"])
    revisions = billing.get("revisions") if isinstance(billing, dict) else None
    for index, row in enumerate(revisions if isinstance(revisions, list) else ()):
        refuse(row, at.child("billing").child("revisions").item(index), foreign["revision"])


def parse_structure(value: object, at: At) -> Document:
    """The structurally valid report document in a parsed JSON value."""
    check_plain(value, at)
    if not isinstance(value, dict):
        raise at.error(f"must be a JSON object, not {describe(value)}")
    if "report_format" not in value:
        raise at.child("report_format").error("is required")
    report_format = value["report_format"]
    if not isinstance(report_format, str) or report_format not in _STRUCTURES:
        raise at.child("report_format").error(
            f"{describe(report_format)} is not a supported report format: {', '.join(_STRUCTURES)}"
        )
    _refuse_foreign_members(value, report_format, at)
    return _STRUCTURES[report_format](value, at)
