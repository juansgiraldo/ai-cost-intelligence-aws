"""Facts, handles and evidence references: the values the analyst's tools return.

A fact is one value about one subject: an amount, a count, a percentage, a moment or a code,
or an explicit unknown with the reason it is unknown. It names its measure, unit and basis,
whether the engine stored it or a named calculation derived it from other facts, and the
evidence it rests on. An amount that rests on a bill also names the bill's amount basis, the
source cost its amounts are, so that amounts on different bases are never ordered. A known zero is the value `0`; an unknown is a null value with a
reason, and the two are never confused.

Text taken from a report, such as names, identifiers, file paths and descriptions, never
appears in a tool result. It is replaced by a handle such as `R2` or `O1`, which only the
local registry can resolve. A tool result therefore holds only handles, codes this version
defines, numbers, moments and flags, and `to_model` refuses anything else, so report text
cannot reach a model by way of a tool result.
"""

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from re import fullmatch
from typing import Any, Self

from ai_cost_intelligence.reconciliation.revision_difference import (
    AmountBasis,
    NotComparableReason,
)

__all__ = [
    "AMOUNT_BASES",
    "BASES",
    "MEASURES",
    "UNITS",
    "Code",
    "Evidence",
    "EvidenceId",
    "EvidenceStore",
    "Fact",
    "FactId",
    "FactStore",
    "Handle",
    "Handles",
    "Moment",
    "Token",
    "ValueKind",
    "Version",
    "canonical",
    "code",
    "resolve_evidence",
    "to_model",
]


# --- Values a tool result may hold -------------------------------------------------------


class Handle(str):
    """An opaque name for report-derived text, resolved only by the local registry."""

    __slots__ = ()


class Code(str):
    """A code this version defines. Made only by `code`, which checks its vocabulary."""

    __slots__ = ()


class Moment(str):
    """A timestamp written as the report writes it, checked against its format."""

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        if not isinstance(value, str) or not fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?([+-]\d{2}:\d{2}|Z)", value
        ):
            raise ValueError(f"{value!r} is not a timestamp")
        datetime.fromisoformat(value)
        return super().__new__(cls, value)


class Version(str):
    """A package version, checked against its format."""

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        if not isinstance(value, str) or not fullmatch(
            r"\d{1,4}(\.\d{1,4}){1,3}((a|b|rc|\.dev|\.post)\d{1,6})*", value
        ):
            raise ValueError(f"{value!r} is not a version")
        return super().__new__(cls, value)


class FactId(str):
    __slots__ = ()


class EvidenceId(str):
    __slots__ = ()


class Token(str):
    """A continuation token for a list that did not fit in one result."""

    __slots__ = ()


def code(value: str, *vocabularies: type[StrEnum] | Iterable[str]) -> Code:
    """The value as a code, if one of the vocabularies defines it."""
    for vocabulary in vocabularies:
        members = (
            {member.value for member in vocabulary}
            if isinstance(vocabulary, type) and issubclass(vocabulary, StrEnum)
            else set(vocabulary)
        )
        if isinstance(value, str) and value in members:
            return Code(value)
    raise ValueError(f"{value!r} is not a code this version defines")


# --- Vocabularies ------------------------------------------------------------------------

MEASURES = frozenset(
    [
        "synthetic",
        "currency",
        "as_of",
        "billing_period_start",
        "billing_period_end",
        "financial_review",
        "review_reason",
        "billing_state",
        "billing_complete",
        "billing_final",
        "billing_provisional",
        "billing_adjusts_final",
        "billing_stale",
        "usage_complete",
        "pricing_complete",
        "consolidation_unresolved",
        "request_count",
        "attributed_count",
        "unattributed_count",
        "conflict_count",
        "every_request_attributed",
        "allocation_available",
        "every_line_fully_allocated",
        "period_status",
        "period_final",
        "comparison_status",
        "estimated_usage_cost",
        "actual_usage_cost",
        "actual_total_cost",
        "variance_amount",
        "variance_percent",
        "variance_label",
        "absolute_tolerance",
        "relative_tolerance",
        "identified_amount",
        "unclassified_amount",
        "usage_difference",
        "total_difference",
        "residual_amount",
        "usage_within_tolerance",
        "bridge_requires_review",
        "line_amount",
        "discrepancy_count",
        "unresolved_count",
        "replay_count",
        "conflicting_identity_count",
        "request_count_reported",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "error_count",
        "source_difference",
        "event_time",
        "consolidation_status",
        "estimate_status",
        "estimate_total",
        "component_quantity",
        "component_amount",
        "ownership_status",
        "ownership_reason",
        "ownership_evidence_class",
        "mapping_in_force",
        "mapping_decided",
        "reason_count",
        "revision_complete",
        "revision_declared_complete",
        "revision_declared_final",
        "revision_applied",
        "revision_active",
        "revision_accepted_lines",
        "revision_raw_records",
        "revision_excluded_records",
        "revision_relevant_rejections",
        "bill_total",
        "bill_difference",
        "charge_type_total",
        "charge_type_change",
        "charge_key_total",
        "charge_key_change",
        "allocation_bill_total",
        "allocated_total",
        "unallocated_total",
        "allocation_stale",
        "monetary_unit",
        "owner_direct",
        "owner_usage_weighted",
        "owner_total",
        "unallocated_reason_lines",
        "basis_usable",
        "basis_weight",
        "basis_owned_weight",
        "basis_unattributed_weight",
        "basis_conflict_weight",
        "basis_total_weight",
        "unallocated_positive_total",
        "unallocated_negative_total",
        "line_unallocated_amount",
        "line_share",
        "line_weight",
        "tag_ownership_status",
        "source_declared_complete",
        "source_complete",
        "source_raw_records",
        "source_accepted_observations",
        "source_excluded_records",
        "source_relevant_rejections",
        "usage_raw_records",
        "usage_accepted_observations",
        "usage_excluded_records",
        "usage_relevant_rejections",
        "relation",
    ]
)
"""Every measure a fact can have."""

BASES = frozenset(
    [
        "measured_usage",
        "estimated_cost",
        "billed_charge",
        "policy_allocation",
        "calculated_difference",
        "declared",
        "count",
        "status",
    ]
)
UNITS = frozenset(
    ["tokens", "requests", "errors", "lines", "records", "percent", "ratio", "timestamp"]
)
SUBJECTS = frozenset(
    [
        "run",
        "period",
        "billing",
        "usage",
        "consolidation",
        "deduplication",
        "ownership",
        "allocation",
        "unowned",
    ]
)
ENGINE = "engine"

AMOUNT_BASES = frozenset(
    [
        *AmountBasis,
        NotComparableReason.BASIS_NOT_ESTABLISHED,
        NotComparableReason.BASIS_DIFFERS,
    ]
)
"""The amount basis of an amount that rests on a bill.

A basis the billing profile and the revision establish, `basis_not_established` when they
establish none or there is no bill, and `basis_differs` for a difference between two bills
whose bases differ.
"""


class ValueKind(StrEnum):
    AMOUNT = "amount"
    COUNT = "count"
    PERCENT = "percent"
    RATIO = "ratio"
    CODE = "code"
    FLAG = "flag"
    MOMENT = "moment"
    CURRENCY = "currency"


NUMERIC_KINDS = frozenset({ValueKind.AMOUNT, ValueKind.COUNT, ValueKind.PERCENT, ValueKind.RATIO})


def _check_value(kind: ValueKind, value: str) -> None:
    patterns = {
        ValueKind.AMOUNT: r"-?\d+(\.\d+)?",
        ValueKind.PERCENT: r"-?\d+(\.\d+)?",
        ValueKind.RATIO: r"-?\d+(\.\d+)?",
        ValueKind.COUNT: r"-?\d+",
        ValueKind.FLAG: r"true|false",
        ValueKind.CURRENCY: r"[A-Z]{3}",
    }
    if kind == ValueKind.CODE:
        if not isinstance(value, Code):
            raise ValueError("a code value must be a Code")
    elif kind == ValueKind.MOMENT:
        if not isinstance(value, Moment):
            raise ValueError("a moment value must be a Moment")
    elif not isinstance(value, str) or not fullmatch(patterns[kind], value):
        raise ValueError(f"{value!r} is not a {kind} value")


# --- Facts -------------------------------------------------------------------------------

Subject = Handle | Code


@dataclass(frozen=True, kw_only=True)
class Fact:
    """One value about one subject, or an unknown with its reason.

    `origin` is `engine` for a value the report stores, and otherwise the policy identifier
    of the calculation that derived it from `operands`, in order. A difference is always the
    first operand minus the second.

    `amount_basis` is set on an amount that rests on a bill, and None on every other fact.
    """

    id: FactId
    measure: Code
    subject: Subject
    qualifier: Subject | None
    value: str | None
    kind: ValueKind
    unit: Code | None
    basis: Code
    origin: Code
    reason: Code | None
    operands: tuple[FactId, ...]
    evidence: tuple[EvidenceId, ...]
    amount_basis: Code | None

    @property
    def number(self) -> Decimal | None:
        """The value as an exact number, for a numeric fact whose value is known."""
        if self.value is None or self.kind not in NUMERIC_KINDS:
            return None
        return Decimal(self.value)

    @property
    def key(self) -> tuple[object, ...]:
        return (self.measure, self.subject, self.qualifier, self.origin, self.operands)


class FactStore:
    """The facts of one conversation. The same fact always keeps the same id."""

    def __init__(self) -> None:
        self._by_key: dict[tuple[object, ...], Fact] = {}
        self._by_id: dict[FactId, Fact] = {}

    def add(
        self,
        *,
        measure: str,
        subject: Subject,
        qualifier: Subject | None = None,
        value: str | None,
        kind: ValueKind,
        unit: Code | None,
        basis: str,
        evidence: Iterable[EvidenceId],
        origin: str = ENGINE,
        reason: Code | None = None,
        operands: tuple[FactId, ...] = (),
        amount_basis: Code | None = None,
    ) -> Fact:
        if measure not in MEASURES:
            raise ValueError(f"{measure!r} is not a measure")
        if basis not in BASES:
            raise ValueError(f"{basis!r} is not a basis")
        if not isinstance(subject, Handle | Code) or (
            qualifier is not None and not isinstance(qualifier, Handle | Code)
        ):
            raise TypeError("a subject or qualifier must be a handle or a code")
        if unit is not None and not isinstance(unit, Code):
            raise TypeError("a unit must be a code")
        if amount_basis is not None:
            if kind != ValueKind.AMOUNT:
                raise ValueError(f"{measure} is not an amount, so it has no amount basis")
            if not isinstance(amount_basis, Code) or amount_basis not in AMOUNT_BASES:
                raise ValueError(f"{amount_basis!r} is not an amount basis")
        if value is None:
            if reason is None:
                raise ValueError(f"an unknown {measure} needs a reason")
        else:
            if reason is not None:
                raise ValueError(f"a known {measure} has no reason")
            _check_value(kind, value)
        references = tuple(dict.fromkeys(evidence))
        if not references:
            raise ValueError(f"{measure} needs evidence")
        key = (measure, subject, qualifier, origin, operands)
        existing = self._by_key.get(key)
        candidate = Fact(
            id=existing.id if existing else FactId(f"F{len(self._by_key) + 1}"),
            measure=Code(measure),
            subject=subject,
            qualifier=qualifier,
            value=value,
            kind=kind,
            unit=unit,
            basis=Code(basis),
            origin=Code(origin),
            reason=reason,
            operands=operands,
            evidence=references,
            amount_basis=amount_basis,
        )
        if existing is not None:
            if existing != candidate:
                raise ValueError(f"{measure} of {subject} was stated twice with different values")
            return existing
        self._by_key[key] = candidate
        self._by_id[candidate.id] = candidate
        return candidate

    def get(self, fact_id: str) -> Fact | None:
        return self._by_id.get(FactId(fact_id))

    def __iter__(self) -> Iterator[Fact]:
        return iter(self._by_id.values())


# --- Handles -----------------------------------------------------------------------------

PREFIXES = {
    "request": "R",
    "line": "L",
    "revision": "V",
    "application": "O",
    "product": "P",
    "team": "T",
    "mapping": "M",
    "source": "S",
    "file": "D",
    "model": "N",
    "identifier": "K",
    "account": "A",
    "scenario": "C",
    "charge_key": "G",
    "text": "X",
}
HANDLE_KINDS = frozenset(PREFIXES)


class Handles:
    """The local registry that names report-derived values with handles.

    Within one kind a value always gets the same handle, and handles are numbered in the
    order values are first registered, so the same report gives the same handles.
    """

    def __init__(self) -> None:
        self._by_value: dict[tuple[str, object], Handle] = {}
        self._by_handle: dict[Handle, tuple[str, object]] = {}
        self._counts = dict.fromkeys(PREFIXES, 0)

    def of(self, kind: str, value: object) -> Handle:
        if kind not in PREFIXES:
            raise ValueError(f"{kind!r} is not a kind of handle")
        found = self._by_value.get((kind, value))
        if found is not None:
            return found
        self._counts[kind] += 1
        handle = Handle(f"{PREFIXES[kind]}{self._counts[kind]}")
        self._by_value[(kind, value)] = handle
        self._by_handle[handle] = (kind, value)
        return handle

    def text(self, value: str | None) -> Handle | None:
        """A handle for free text from the report, or None for a missing value."""
        return None if value is None else self.of("text", value)

    def find(self, kind: str, value: object) -> Handle | None:
        return self._by_value.get((kind, value))

    def lookup(self, handle: str) -> tuple[str, object] | None:
        """The kind and the report's own value behind a handle."""
        return self._by_handle.get(Handle(handle))

    def items(self) -> Iterator[tuple[Handle, str, object]]:
        for handle, (kind, value) in self._by_handle.items():
            yield handle, kind, value


# --- Evidence ----------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Evidence:
    """One evidence reference, resolved locally and printed in full, never sent.

    `kind` says what it points at:

    - `report_section`: `pointer` is a JSON pointer into the report document;
    - `request`: `label`, `group_key` and `provider_request_id` of one request;
    - `billing_line`: `billing_line_id` and `revision_id`, with the line's `file`,
      `locator` and `record_hash`;
    - `source_record`: one record of a usage source or billing revision, by `batch_id`,
      `file`, `locator` and `record_hash`;
    - `mapping`, `revision`, `source` or `policy`: `identifier` as the report states it.
    """

    kind: str
    pointer: str | None = None
    label: str | None = None
    group_key: tuple[str, ...] = ()
    provider_request_id: str | None = None
    billing_line_id: str | None = None
    revision_id: str | None = None
    batch_id: str | None = None
    file: str | None = None
    locator: str | None = None
    record_hash: str | None = None
    identifier: str | None = None

    def describe(self) -> dict[str, Any]:
        """The reference's members that apply to its kind, for printing."""
        values = {
            "pointer": self.pointer,
            "label": self.label,
            "group_key": list(self.group_key) or None,
            "provider_request_id": self.provider_request_id,
            "billing_line_id": self.billing_line_id,
            "revision_id": self.revision_id,
            "batch_id": self.batch_id,
            "file": self.file,
            "locator": self.locator,
            "record_hash": self.record_hash,
            "identifier": self.identifier,
        }
        return {"kind": self.kind, **{name: v for name, v in values.items() if v is not None}}


EVIDENCE_KINDS = frozenset(
    [
        "report_section",
        "request",
        "billing_line",
        "source_record",
        "mapping",
        "revision",
        "source",
        "policy",
    ]
)


class EvidenceStore:
    """The evidence references of one conversation, each numbered once."""

    def __init__(self) -> None:
        self._ids: dict[Evidence, EvidenceId] = {}
        self._by_id: dict[EvidenceId, Evidence] = {}

    def add(self, evidence: Evidence) -> EvidenceId:
        if evidence.kind not in EVIDENCE_KINDS:
            raise ValueError(f"{evidence.kind!r} is not a kind of evidence")
        found = self._ids.get(evidence)
        if found is None:
            found = EvidenceId(f"E{len(self._ids) + 1}")
            self._ids[evidence] = found
            self._by_id[found] = evidence
        return found

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(EvidenceId(evidence_id))

    def __iter__(self) -> Iterator[tuple[EvidenceId, Evidence]]:
        return iter(self._by_id.items())


# Members whose values are policy, version or catalogue identifiers.
POLICY_MEMBERS = frozenset(
    [
        "allocation_policy_id",
        "pricing_policy_id",
        "reconciliation_policy_id",
        "cost_bridge_policy_id",
        "rate_card_version",
        "model_catalog_version",
        "ownership_version",
        "weighting_policy_id",
        "rounding_policy_id",
        "policy_id",
        "consolidation_policy_ids",
        "pricing_arithmetic_policies",
        "pooled_weighting_policy_ids",
        "allocation_rounding_policy_ids",
        "policy_ids",
        "arithmetic_policy",
        "rate_card_id",
        "candidate_rate_ids",
    ]
)


def _walk(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def _pointer(document: Mapping[str, Any], pointer: str) -> object:
    if not pointer.startswith("/"):
        raise LookupError(f"{pointer!r} is not a JSON pointer")
    node: object = document
    for part in pointer[1:].split("/"):
        name = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and name in node:
            node = node[name]
        elif isinstance(node, list) and name.isdigit() and int(name) < len(node):
            node = node[int(name)]
        else:
            raise LookupError(f"{pointer} does not resolve")
    return node


def resolve_evidence(document: Mapping[str, Any], evidence: Evidence) -> object:
    """What the reference points at in the report document. Raises LookupError if nothing."""
    if evidence.kind == "report_section":
        assert evidence.pointer is not None
        return _pointer(document, evidence.pointer)
    if evidence.kind == "request":
        for row in document["requests"]:
            if (
                row["label"] == evidence.label
                and tuple(row["group_key"]) == evidence.group_key
                and row["provider_request_id"] == evidence.provider_request_id
            ):
                return row
    elif evidence.kind == "billing_line":
        for revision in document["billing"]["revisions"]:
            if revision["revision_id"] != evidence.revision_id:
                continue
            for row in revision["lines"]:
                source = row["source"]
                if (
                    row["billing_line_id"] == evidence.billing_line_id
                    and source["file"] == evidence.file
                    and source["locator"] == evidence.locator
                    and source["record_hash"] == evidence.record_hash
                ):
                    return row
    elif evidence.kind == "source_record":
        for row in _walk(document):
            if (
                row.get("batch_id") == evidence.batch_id
                and row.get("file") == evidence.file
                and "locator" in row
                and row["locator"] == evidence.locator
                and row.get("record_hash") == evidence.record_hash
            ):
                return row
    elif evidence.kind == "revision":
        for revision in document["billing"]["revisions"]:
            if revision["revision_id"] == evidence.identifier:
                return revision
    elif evidence.kind == "source":
        for source in document["evidence"]["usage_sources"]:
            if source["source_id"] == evidence.identifier:
                return source
    elif evidence.kind == "mapping":
        for row in _walk(document):
            if row.get("mapping_id") == evidence.identifier or evidence.identifier in (
                row.get("mapping_ids") or ()
            ):
                return row
    elif evidence.kind == "policy":
        for row in _walk(document):
            for name in POLICY_MEMBERS.intersection(row):
                value = row[name]
                if value == evidence.identifier or (
                    isinstance(value, list) and evidence.identifier in value
                ):
                    return row
    raise LookupError(f"{evidence.kind} reference {evidence.describe()} does not resolve")


# --- The model-facing projection ---------------------------------------------------------

_SAFE = (Handle, Code, Moment, Version, FactId, EvidenceId, Token)


def _plain(value: object, at: str) -> object:
    if value is None or isinstance(value, bool):
        return value
    if type(value) is int:
        return value
    if isinstance(value, _SAFE):
        return str(value)
    if isinstance(value, list | tuple):
        return [_plain(item, f"{at}[]") for item in value]
    if isinstance(value, dict):
        return {
            str(code(name, _ROW_FIELDS)): _plain(item, f"{at}.{name}")
            for name, item in value.items()
        }
    raise TypeError(f"{at} holds {type(value).__name__}, which a model may not receive")


def fact_for_model(fact: Fact) -> dict[str, object]:
    return {
        "id": str(fact.id),
        "measure": str(fact.measure),
        "subject": str(fact.subject),
        "qualifier": None if fact.qualifier is None else str(fact.qualifier),
        "value": fact.value,
        "unit": None if fact.unit is None else str(fact.unit),
        "basis": str(fact.basis),
        "amount_basis": None if fact.amount_basis is None else str(fact.amount_basis),
        "origin": str(fact.origin),
        "reason": None if fact.reason is None else str(fact.reason),
        "operands": [str(item) for item in fact.operands],
        "evidence": [str(item) for item in fact.evidence],
    }


def canonical(value: object) -> bytes:
    """The exact bytes a model receives for a value, and that digests are taken over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def to_model(result: Any) -> dict[str, object]:
    """The tool result as a model may receive it: handles, codes, numbers and moments only.

    Raises TypeError if a row holds any other value, so report text can never be sent by
    mistake. A fact's value is checked against its kind when the fact is made.
    """
    return {
        "tool": _plain(result.tool, "tool"),
        "status": _plain(result.status, "status"),
        "reason": _plain(result.reason, "reason"),
        "limits": _plain(list(result.limits), "limits"),
        "row_count": result.row_count,
        "next": _plain(result.next, "next"),
        "facts": [fact_for_model(fact) for fact in result.facts],
        "rows": [_plain(row, "rows") for row in result.rows],
    }


_ROW_FIELDS = frozenset(
    [
        "amount_basis",
        "input_kind",
        "report_format",
        "implementation_version",
        "consistency",
        "evidence_opened",
        "classification",
        "charge_type",
        "line",
        "revision",
        "line_item_type",
        "amount",
        "request",
        "field",
        "provider_side",
        "gateway_side",
        "provider",
        "gateway",
        "difference",
        "values",
        "provider_records",
        "gateway_records",
        "status",
        "reason",
        "kept",
        "replay",
        "records",
        "observation",
        "evidence",
        "kind",
        "chain_position",
        "profile",
        "previous_revision",
        "supersedes",
        "replaced_by",
        "bypassed_by",
        "apply_status",
        "incomplete_reasons",
        "line_statuses",
        "makes_active_bill_stale",
        "adjusts_final_revision",
        "cost_basis",
        "line_identity",
        "delivery_checks",
        "delivery_rejections",
        "declared_complete",
        "declared_final",
        "complete",
        "applied",
        "active",
        "facts",
        "group",
        "presence",
        "earlier_present",
        "later_present",
        "earlier_total",
        "later_total",
        "change",
        "earlier_lines",
        "later_lines",
        "key",
        "usage_start",
        "usage_end",
        "usage_type",
        "operation",
        "resource_id",
        "source_region",
        "usage_unit",
        "currency",
        "evidence_class",
        "application",
        "product",
        "team",
        "deciding_mappings",
        "conflicting_applications",
        "matched",
        "mapping",
        "in_force",
        "decided",
        "effective_from",
        "effective_to",
        "evidence_key",
        "source_field",
        "owner",
        "weight",
        "policy_method",
        "outcome",
        "unallocated",
        "unallocated_reasons",
        "basis_method",
        "from_default",
        "tag_keys",
        "mappings",
        "tag_ownership",
        "rounding_policy",
        "weighting_policy",
        "explanation",
        "ownerless_weight_without_unallocated_amount",
        "weights",
        "shares",
        "source",
        "origin_kind",
        "origin",
        "detail",
        "completeness_effect",
        "files",
        "file",
        "handle",
        "match",
        "method",
        "usable",
        "blocking_reasons",
        "ownerless_reasons",
        "requests",
        "owners",
        "estimate_status",
        "metric",
        "quantity",
        "rate",
        "candidate_rates",
        "component_status",
        "primary_source",
        "other_source",
        "model",
        "event_time",
        "consolidation_status",
        "canonical_model",
        "provider_model",
        "observations",
        "primary",
        "fact",
        "count",
        "provenance",
        "description",
        "channel",
        "payer_account",
        "source_account",
        "scenario",
        "check",
        "passed",
        "group_key",
    ]
)
"""Every member name a row may carry. Names come from this module, never from a report."""
