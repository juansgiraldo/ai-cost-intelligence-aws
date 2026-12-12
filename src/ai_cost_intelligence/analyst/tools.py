"""Read-only analytical tools over one report document.

Each tool reads the report document and nothing else. It takes handles or enumerated values
as arguments, never a path, and returns a result envelope: a status, facts, rows, the
conditions that weaken the result, and when relevant a reason and a continuation token.

- `ok` holds the answer. An empty list is `ok` with a row count of zero, a known zero.
- `unavailable` means that the report cannot give the answer, such as a bill difference
  when there is no complete bill. Values the report does give are still returned.
- `not_found` means that a handle or fact names nothing in this conversation.
- `invalid_argument` means that the call itself is wrong, such as an unknown argument or
  two facts that cannot be compared.

Figures come from the report as it states them, or from four named calculations: the bill
difference and the unallocated split in `reconciliation`, and the count difference and the
ordering in `analyst.calculations`. Nothing is rounded, and a saved figure is never
repaired or recomputed. Each amount that rests on a bill names that bill's amount basis, by
the policy the bill difference uses, and two amounts are ordered only when their bases are
established and equal. The tools check consistency with the report, not the evidence
behind it, so they are not a financial audit.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from re import fullmatch
from typing import Any

from ai_cost_intelligence.analyst.calculations import (
    FACT_RELATION_POLICY_ID,
    TOKEN_DIFFERENCE_POLICY_ID,
    Relation,
    VarianceLabel,
    amount_basis_conflict,
    relate,
    source_difference,
    variance_label,
)
from ai_cost_intelligence.analyst.facts import (
    AMOUNT_BASES,
    MEASURES,
    NUMERIC_KINDS,
    SUBJECTS,
    UNITS,
    Code,
    Evidence,
    EvidenceId,
    EvidenceStore,
    Fact,
    FactId,
    FactStore,
    Handle,
    Handles,
    Moment,
    Subject,
    Token,
    ValueKind,
    Version,
    canonical,
    code,
    to_model,
)
from ai_cost_intelligence.analyst.source import InputKind, ReportInput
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
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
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
from ai_cost_intelligence.reconciliation.revision_difference import (
    REVISION_DIFFERENCE_POLICY_ID,
    Bill,
    BilledCharge,
    ChargeKey,
    NotComparableReason,
    RevisionDifference,
    amount_basis,
    compare_bills,
)
from ai_cost_intelligence.reconciliation.unallocated_split import (
    UNALLOCATED_SPLIT_POLICY_ID,
    UnallocatedLine,
    split_unallocated,
)
from ai_cost_intelligence.reporting import REPORT_FORMATS, AllocationOutcome, decimal_text
from ai_cost_intelligence.reporting.json_report import CHARGE_KEY_FIELDS
from ai_cost_intelligence.reporting.report_structure import COMPLETENESS_EFFECTS
from ai_cost_intelligence.scenario.declarations import BILLING_PROFILES, USAGE_PROFILES

__all__ = ["PAGE_SIZE", "TOOLS", "Analyst", "Limit", "ToolResult", "ToolStatus", "is_code"]

PAGE_SIZE = 50
"""The most rows one result holds. The rest are reached with the continuation token.

Every tool that returns rows accepts the token as its `after` argument, and the token is
`rows:N`, the position of the first row the next page holds.
"""

Document = dict[str, Any]


class ToolStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    NOT_FOUND = "not_found"
    INVALID_ARGUMENT = "invalid_argument"


class Limit(StrEnum):
    """A reading condition that weakens a result."""

    USAGE_INCOMPLETE = "usage_incomplete"
    CONSOLIDATION_UNRESOLVED = "consolidation_unresolved"
    PRICING_INCOMPLETE = "pricing_incomplete"
    BILLING_INCOMPLETE = "billing_incomplete"
    PROVISIONAL_BILLING = "provisional_billing"
    ADJUSTED_BILLING = "adjusted_billing"
    STALE_ACTIVE_REVISION = "stale_active_revision"
    PERIOD_NOT_COMPARED = "period_not_compared"


_NO_ARGUMENTS: Any = object()
"""The default of `Analyst.call`: no arguments were given."""

_USAGE_LIMITS = (
    Limit.USAGE_INCOMPLETE,
    Limit.CONSOLIDATION_UNRESOLVED,
    Limit.PRICING_INCOMPLETE,
)
_BILLING_LIMITS = (
    Limit.BILLING_INCOMPLETE,
    Limit.PROVISIONAL_BILLING,
    Limit.ADJUSTED_BILLING,
    Limit.STALE_ACTIVE_REVISION,
)
_ALL_LIMITS = tuple(Limit)

# Codes a tool can give as its own reason, or as the reason a value is unknown.
_TOOL_REASONS = [
    "no_complete_bill",
    "no_active_revision",
    "no_previous_revision",
    "revision_not_applied",
    "wrong_order",
    "unknown_value",
    "different_measure",
    "different_unit",
    "different_basis",
    "not_a_quantity",
    "unknown_tool",
    "unknown_argument",
    "missing_argument",
    "invalid_value",
    "wrong_kind",
    "unknown_handle",
    "unknown_fact",
    "invalid_token",
    "not_stated",
    "not_produced",
    "not_a_count",
    "not_provider_and_gateway",
    "basis_blocked",
    "lines_disagree_with_total",
    "line_not_allocated",
    "owner_not_in_allocation",
    "zero_estimate",
    "unit_not_recognised",
]
_ESTIMATE_UNAVAILABLE = [
    "missing_request_scope",
    "different_request_scope",
    "provider_evidence_not_available",
    "multiple_observations_from_same_source",
    "no_primary_record",
    "estimate_not_in_result",
]
_COMPARED_FIELDS = [
    "request_count",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "error_count",
    "canonical_model_id",
    "model_channel_id",
]
_COUNT_FIELDS = {
    "request_count": ("request_count_reported", "requests"),
    "input_tokens": ("input_tokens", "tokens"),
    "output_tokens": ("output_tokens", "tokens"),
    "cache_read_tokens": ("cache_read_tokens", "tokens"),
    "cache_write_tokens": ("cache_write_tokens", "tokens"),
    "error_count": ("error_count", "errors"),
}
_PROVIDER_SOURCES = (ObservationSource.CLOUD_INVOCATION_LOG, ObservationSource.PROVIDER_USAGE_API)
_DELIVERY_CHECKS = [
    "execution_matches",
    "files_match",
    "partition_matches",
    "row_count_matches",
    "columns_match",
]
_OUTCOMES = tuple(
    value for name, value in vars(AllocationOutcome).items() if not name.startswith("_")
)
_REPORT_VOCABULARIES: tuple[type[StrEnum] | Iterable[str], ...] = (
    ChargeType,
    ConsolidationStatus,
    OwnershipStatus,
    OwnershipReason,
    EvidenceClass,
    UnallocatedReason,
    AllocationKind,
    AllocationMethod,
    BillingStatus,
    BillingState,
    IncompleteReason,
    ReviewReason,
    RequestEstimateStatus,
    EstimateStatus,
    PricingMetric,
    ComparisonStatus,
    ObservationSource,
    CostBasis,
    ExclusionReason,
    RejectionReason,
    SnapshotApplyStatus,
    PeriodStatus,
    InputWarningCode,
    NotComparableReason,
    _ESTIMATE_UNAVAILABLE,
    _COMPARED_FIELDS,
    ("no_complete_bill", "incomplete_usage", "incomplete_pricing"),
    tuple(COMPLETENESS_EFFECTS),
    tuple(COMPLETENESS_EFFECTS.values()),
    _OUTCOMES,
    ("source_row", "charge_grain"),
    CHARGE_KEY_FIELDS,
    REPORT_FORMATS,
    BILLING_PROFILES,
    USAGE_PROFILES,
)


def _report_code(value: str) -> Code:
    """A code the report holds where the report format allows only codes."""
    return code(value, *_REPORT_VOCABULARIES)


def _own(value: str) -> Code:
    """A code of the analyst's own vocabulary."""
    return code(
        value,
        ToolStatus,
        Limit,
        MEASURES,
        SUBJECTS,
        UNITS,
        _TOOL_REASONS,
        Relation,
        VarianceLabel,
        ("true", "false", "required", "not_required", "unowned"),
        ("identified", "unclassified", "charge_type", "charge_key"),
        ("in_both", "only_in_earlier", "only_in_later"),
        ("usage_source", "billing_revision", "relevant_rejection", "excluded_record"),
        ("discrepancy", "unresolved", "replay", "conflict"),
        ("equal", "contains"),
        tuple(InputKind),
        ("run_in_memory", "files_consistent_not_authenticated"),
        _DELIVERY_CHECKS,
        TOOLS,
        [
            "request",
            "line",
            "revision",
            "application",
            "product",
            "team",
            "mapping",
            "source",
            "file",
            "model",
            "identifier",
            "account",
            "scenario",
            "charge_key",
            "text",
        ],
    )


def is_code(value: str) -> bool:
    """Whether this version defines the value as a code, in the report or in the analyst."""
    for make in (_report_code, _own):
        try:
            make(value)
        except ValueError:
            continue
        return True
    return False


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _moment(value: str | None) -> Moment | None:
    return None if value is None else Moment(value)


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _pointer(*parts: object) -> str:
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


# --- Results -----------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ToolResult:
    """One tool's answer. `row_count` is the full count; `next` continues the list."""

    tool: Code | None
    status: Code
    facts: tuple[Fact, ...] = ()
    rows: tuple[dict[str, Any], ...] = ()
    row_count: int = 0
    limits: tuple[Code, ...] = ()
    reason: Code | None = None
    next: Token | None = None


class _Refusal(Exception):
    def __init__(self, status: ToolStatus, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class _Parameter:
    kind: str
    required: bool = False
    detail: Any = None


@dataclass(frozen=True)
class _OnBill:
    """The bill an amount rests on: its amount basis and the report members that state it."""

    basis: Code
    evidence: tuple[EvidenceId, ...]


def _handle(kind: str, *, required: bool = False) -> _Parameter:
    return _Parameter("handle", required, kind)


_AFTER = _Parameter("token")
_PARAMETERS: dict[str, dict[str, _Parameter]] = {
    "overview": {"after": _AFTER},
    "financial_summary": {"after": _AFTER},
    "discrepancies": {"after": _AFTER},
    "request_detail": {"request": _handle("request", required=True), "after": _AFTER},
    "billing_history": {"after": _AFTER},
    "revision_difference": {
        "earlier": _handle("revision"),
        "later": _handle("revision"),
        "after": _AFTER,
    },
    "ownership": {
        "request": _handle("request"),
        "status": _Parameter("code", False, OwnershipStatus),
        "after": _AFTER,
    },
    "allocation": {"owner": _handle("application"), "after": _AFTER},
    "allocation_line": {"line": _handle("line", required=True), "after": _AFTER},
    "source_completeness": {"after": _AFTER},
    "compare_facts": {
        "left": _Parameter("fact", True),
        "right": _Parameter("fact", True),
    },
    "find": {"text": _Parameter("text", True), "after": _AFTER},
}
TOOLS = tuple(_PARAMETERS)
"""The tools, in the order they are described."""


# --- The analyst -------------------------------------------------------------------------


class Analyst:
    """The tools over one report input, with the facts and evidence of one conversation.

    Handles are assigned when the analyst is made, in the report's own order, so the same
    report always gives the same handles. Facts and evidence references are numbered as
    tools first return them, and the same fact keeps its id for the whole conversation.
    The report document is only read.
    """

    def __init__(
        self,
        source: ReportInput,
        *,
        page_size: int = PAGE_SIZE,
        page_bytes: int | None = None,
    ) -> None:
        """`page_bytes`, when given, also bounds each page by the size a model receives.

        A page then holds as many rows as fit, and always at least one, so every row stays
        reachable through the continuation token. A result too large even with one row is
        left for the caller's size limit to refuse.
        """
        if not isinstance(source, ReportInput):
            raise TypeError("source must be a ReportInput")
        if type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE:
            raise ValueError(f"page_size must be an integer from 1 to {PAGE_SIZE}")
        if page_bytes is not None and (type(page_bytes) is not int or page_bytes < 1):
            raise ValueError("page_bytes must be a positive integer")
        self.input = source
        self._doc: Document = source.document
        self._page_size = page_size
        self.page_bytes = page_bytes
        self.handles = Handles()
        self.facts = FactStore()
        self.evidence = EvidenceStore()
        self._currency = Code(code(self._doc["scenario"]["currency"], [self._valid_currency()]))
        self._search: list[tuple[str, Handle, str]] = []
        self._register()

    # -- Entry points ---------------------------------------------------------------------

    def call(self, tool: str, arguments: object = _NO_ARGUMENTS) -> ToolResult:
        """Run one tool. A wrong call is a result, never an exception.

        Leaving `arguments` out means none. Any value given is checked as it is, so an empty
        list, an empty string, zero, false or null is refused rather than read as none.
        """
        if not isinstance(tool, str) or tool not in _PARAMETERS:
            return ToolResult(
                tool=None,
                status=_own(ToolStatus.INVALID_ARGUMENT),
                reason=_own("unknown_tool"),
            )
        name = _own(tool)
        try:
            values = self._arguments(tool, {} if arguments is _NO_ARGUMENTS else arguments)
            return getattr(self, f"_tool_{tool}")(name, **values)
        except _Refusal as refusal:
            return ToolResult(tool=name, status=_own(refusal.status), reason=_own(refusal.reason))

    def lookup(self, handle: str) -> tuple[str, object] | None:
        """The kind of a handle and the report's own value behind it, for local display."""
        return self.handles.lookup(handle)

    def evidence_reference(self, evidence_id: str) -> Evidence | None:
        """The full evidence reference behind an id, for local display."""
        return self.evidence.get(evidence_id)

    def reading_conditions(self) -> tuple[Code, ...]:
        """Every condition that weakens a reading of this report. Registers no fact."""
        return self._limits(_ALL_LIMITS)

    def statuses(self) -> dict[str, dict[str, Any]]:
        """The three separate statuses, for local display. Registers no fact."""
        doc = self._doc
        review, ownership, flags = doc["review"], doc["ownership"], doc["flags"]
        return {
            "financial_review": {
                "required": bool(review["requires_review"]),
                "reasons": [_report_code(reason) for reason in review["reasons"]],
            },
            "ownership": {
                name: ownership[name]
                for name in ("requests", "attributed", "unattributed", "conflict")
            },
            "allocation": {
                "available": bool(flags["allocation_available"]),
                "every_line_fully_allocated": flags["every_line_fully_allocated"],
            },
        }

    # -- Arguments ------------------------------------------------------------------------

    def _valid_currency(self) -> str:
        value = self._doc["scenario"]["currency"]
        if not isinstance(value, str) or not fullmatch(r"[A-Z]{3}", value):
            raise ValueError("the report's currency is not a three-letter code")
        return value

    def _arguments(self, tool: str, arguments: Mapping[str, object]) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value")
        parameters = _PARAMETERS[tool]
        for name in arguments:
            if name not in parameters:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "unknown_argument")
        values: dict[str, Any] = {}
        for name, parameter in parameters.items():
            raw = arguments.get(name)
            if raw is None:
                if parameter.required:
                    raise _Refusal(ToolStatus.INVALID_ARGUMENT, "missing_argument")
                values[name] = None
                continue
            if not isinstance(raw, str):
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value")
            values[name] = self._argument(parameter, raw)
        return values

    def _argument(self, parameter: _Parameter, raw: str) -> Any:
        if parameter.kind == "handle":
            if not fullmatch(r"[A-Z][1-9][0-9]{0,8}", raw):
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value")
            found = self.handles.lookup(raw)
            if found is None:
                raise _Refusal(ToolStatus.NOT_FOUND, "unknown_handle")
            if found[0] != parameter.detail:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "wrong_kind")
            return Handle(raw)
        if parameter.kind == "code":
            try:
                return code(raw, parameter.detail)
            except ValueError:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value") from None
        if parameter.kind == "token":
            match = fullmatch(r"rows:([1-9][0-9]{0,8})", raw)
            if match is None:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_token")
            return int(match.group(1))
        if parameter.kind == "fact":
            if not fullmatch(r"F[1-9][0-9]{0,8}", raw):
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value")
            fact = self.facts.get(raw)
            if fact is None:
                raise _Refusal(ToolStatus.NOT_FOUND, "unknown_fact")
            return fact
        if parameter.kind == "text":
            if not raw.strip() or len(raw) > 200:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_value")
            return raw.strip()
        raise AssertionError(parameter.kind)

    # -- Result helpers -------------------------------------------------------------------

    def _limits(self, chosen: Sequence[Limit]) -> tuple[Code, ...]:
        flags = self._doc["flags"]
        period = self._doc["financial"]["period"]
        holds = {
            Limit.USAGE_INCOMPLETE: not flags["usage_complete"],
            Limit.CONSOLIDATION_UNRESOLVED: flags["consolidation_unresolved"],
            Limit.PRICING_INCOMPLETE: not flags["pricing_complete"],
            Limit.BILLING_INCOMPLETE: not flags["billing_complete"],
            Limit.PROVISIONAL_BILLING: flags["provisional_billing"],
            Limit.ADJUSTED_BILLING: flags["adjusts_final_revision"],
            Limit.STALE_ACTIVE_REVISION: flags["stale_active_revision"],
            Limit.PERIOD_NOT_COMPARED: period is not None
            and period["status"] in (PeriodStatus.UNMATCHED_USAGE, PeriodStatus.UNMATCHED_BILLING),
        }
        return tuple(_own(limit) for limit in chosen if holds[limit])

    def _result(
        self,
        tool: Code,
        facts: Iterable[Fact],
        rows: Sequence[dict[str, Any]] = (),
        *,
        limits: Sequence[Limit] = (),
        after: int | None = None,
        status: ToolStatus = ToolStatus.OK,
        reason: str | None = None,
    ) -> ToolResult:
        start = after or 0
        if start > len(rows) or (start and start == len(rows)):
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "invalid_token")
        unique = tuple(dict.fromkeys(facts))
        everywhere = _referenced(rows)

        def page_of(count: int) -> ToolResult:
            page = tuple(rows[start : start + count])
            end = start + len(page)
            shown = _referenced(page)
            # Facts that belong to rows on other pages stay out of this page.
            kept = tuple(f for f in unique if f.id in shown or f.id not in everywhere)
            return ToolResult(
                tool=tool,
                status=_own(status),
                facts=kept,
                rows=page,
                row_count=len(rows),
                limits=self._limits(limits),
                reason=_code_of_reason(reason),
                next=Token(f"rows:{end}") if end < len(rows) else None,
            )

        def size(result: ToolResult) -> int:
            return len(canonical(to_model(result)))

        count = min(self._page_size, len(rows) - start)
        result = page_of(count)
        if self.page_bytes is not None and count > 1 and size(result) > self.page_bytes:
            # The most rows whose page fits, found by halving. One row always goes, so
            # every row stays reachable; a row too large alone is refused by the caller.
            low, high = 1, count - 1
            while low < high:
                middle = (low + high + 1) // 2
                if size(page_of(middle)) <= self.page_bytes:
                    low = middle
                else:
                    high = middle - 1
            result = page_of(low)
        # A tool continues only where it accepts the token it gives.
        assert result.next is None or "after" in _PARAMETERS[str(tool)], tool
        return result

    # -- Evidence -------------------------------------------------------------------------

    def _section(self, *parts: object) -> EvidenceId:
        return self.evidence.add(Evidence(kind="report_section", pointer=_pointer(*parts)))

    def _request_evidence(self, index: int) -> EvidenceId:
        row = self._doc["requests"][index]
        return self.evidence.add(
            Evidence(
                kind="request",
                label=row["label"],
                group_key=tuple(row["group_key"]),
                provider_request_id=row["provider_request_id"],
            )
        )

    def _line_evidence(self, revision_id: str, line: Mapping[str, Any]) -> EvidenceId:
        source = line["source"]
        return self.evidence.add(
            Evidence(
                kind="billing_line",
                billing_line_id=line["billing_line_id"],
                revision_id=revision_id,
                file=source["file"],
                locator=source["locator"],
                record_hash=source["record_hash"],
            )
        )

    def _record_evidence(self, source: Mapping[str, Any]) -> EvidenceId:
        return self.evidence.add(
            Evidence(
                kind="source_record",
                batch_id=source["batch_id"],
                file=source["file"],
                locator=source["locator"],
                record_hash=source["record_hash"],
            )
        )

    def _identifier_evidence(self, kind: str, identifier: str) -> EvidenceId:
        return self.evidence.add(Evidence(kind=kind, identifier=identifier))

    # -- Fact helpers ---------------------------------------------------------------------

    def _fact(self, measure: str, subject: Subject, **values: Any) -> Fact:
        return self.facts.add(measure=measure, subject=subject, **values)

    def _amount(
        self,
        measure: str,
        subject: Subject,
        value: str | None,
        basis: str,
        evidence: Iterable[EvidenceId],
        *,
        on: "_OnBill | None",
        reason: str | None = None,
        **values: Any,
    ) -> Fact:
        """An amount. `on` names the bill it rests on, or is None when it rests on none."""
        return self._fact(
            measure,
            subject,
            value=value,
            kind=ValueKind.AMOUNT,
            unit=self._currency,
            basis=basis,
            evidence=[*evidence, *(() if on is None else on.evidence)],
            reason=None if value is not None else _code_of_reason(reason),
            amount_basis=None if on is None else on.basis,
            **values,
        )

    # -- Amount bases ---------------------------------------------------------------------

    def _on_revision(self, revision_id: str) -> "_OnBill":
        """The amount basis of one revision's bill, by the policy the bill difference uses."""
        index, revision = self._revision(revision_id)
        established = amount_basis(revision["profile"], revision.get("cost_basis"))
        evidence = [self._section("billing", "revisions", index, "profile")]
        if "cost_basis" in revision:
            evidence.append(self._section("billing", "revisions", index, "cost_basis"))
        value = NotComparableReason.BASIS_NOT_ESTABLISHED if established is None else established
        return _OnBill(code(value, AMOUNT_BASES), tuple(evidence))

    def _on_no_bill(self) -> "_OnBill":
        """The amount basis of an amount that would rest on a bill, when there is none."""
        return _OnBill(
            code(NotComparableReason.BASIS_NOT_ESTABLISHED, AMOUNT_BASES),
            (self._section("billing", "state"),),
        )

    def _on_pair(self, earlier: str, later: str) -> "_OnBill":
        """The amount basis of a difference between two bills."""
        first, second = self._on_revision(earlier), self._on_revision(later)
        conflict = amount_basis_conflict(first.basis, second.basis)
        value = second.basis if conflict is None else code(conflict, AMOUNT_BASES)
        return _OnBill(value, (*second.evidence, *first.evidence))

    def _on_period(self) -> "_OnBill":
        period = self._doc["financial"]["period"]
        if period is None:
            return self._on_no_bill()
        return self._on_revision(self._revision_of_snapshot(period["snapshot_id"]))

    def _on_allocation(self) -> "_OnBill":
        allocation = self._doc["allocation"]
        if allocation is None:
            return self._on_no_bill()
        return self._on_revision(allocation["revision_id"])

    def _status(
        self,
        measure: str,
        subject: Subject,
        value: str | None,
        evidence: Iterable[EvidenceId],
        *,
        reason: str | None = None,
        **values: Any,
    ) -> Fact:
        """A status fact, whose value is a code or a flag."""
        if value is None:
            known, kind = None, ValueKind.CODE
        elif value in ("true", "false"):
            known, kind = value, ValueKind.FLAG
        else:
            try:
                known = _report_code(value)
            except ValueError:
                known = _own(value)
            kind = ValueKind.CODE
        return self._fact(
            measure,
            subject,
            value=known,
            kind=kind,
            unit=None,
            basis="status",
            evidence=evidence,
            reason=None if value is not None else _code_of_reason(reason),
            **values,
        )

    def _count(
        self,
        measure: str,
        subject: Subject,
        value: int | None,
        unit: str,
        evidence: Iterable[EvidenceId],
        *,
        basis: str = "count",
        reason: str | None = None,
        **values: Any,
    ) -> Fact:
        return self._fact(
            measure,
            subject,
            value=None if value is None else str(value),
            kind=ValueKind.COUNT,
            unit=_own(unit),
            basis=basis,
            evidence=evidence,
            reason=None if value is not None else _code_of_reason(reason),
            **values,
        )

    # -- Registration ---------------------------------------------------------------------

    def _register(self) -> None:
        doc = self._doc
        scenario = doc["scenario"]
        self._index("scenario", scenario["scenario_id"])
        for name in ("payer_account_id", "source_account_id"):
            self._index("account", scenario["scope"][name])
        self._request_index: dict[str, int] = {}
        for index, row in enumerate(doc["requests"]):
            handle = self._index("request", row["label"])
            self._request_index[row["label"]] = index
            if row["provider_request_id"] is not None:
                self._search.append((row["provider_request_id"], handle, "request"))
            for name in ("canonical_model_id", "provider_model_id"):
                if row[name] is not None:
                    self._index("model", row[name])
        for row in doc["requests"]:
            self._register_resolution(row["ownership"])
        for application in doc["ownership"]["applications"]:
            self._index("application", application["application_id"])
            for name, kind in (("product_ids", "product"), ("team_ids", "team")):
                for value in application[name]:
                    if value is not None:
                        self._index(kind, value)
        for source in doc["evidence"]["usage_sources"]:
            self._index("source", source["source_id"])
            for file in source["files"]:
                self._index("file", file["file"])
        self._lines: dict[tuple[str, str], tuple[int, int]] = {}
        for r_index, revision in enumerate(doc["billing"]["revisions"]):
            self._index("revision", revision["revision_id"])
            for l_index, line in enumerate(revision["lines"]):
                key = (revision["revision_id"], line["billing_line_id"])
                handle = self._index("line", key, line["billing_line_id"])
                self._lines[key] = (r_index, l_index)
                if line["provider_line_item_id"] is not None:
                    self._search.append((line["provider_line_item_id"], handle, "line"))
                self._index("file", line["source"]["file"])
        allocation = doc["allocation"]
        if allocation is not None:
            for owner in allocation["by_owner"]:
                self._index("application", owner["owner_id"])
            for line in allocation["lines"]:
                for share in line["shares"]:
                    self._index("application", share["owner_id"])
                if line["tag_ownership"] is not None:
                    self._register_resolution(line["tag_ownership"])
            for basis in allocation["bases"]:
                for weight in basis["weights"]:
                    if weight["owner_id"] is not None:
                        self._index("application", weight["owner_id"])
        references = doc["references"]
        for name in (
            "rate_card_version",
            "model_catalog_version",
            "ownership_version",
            "pricing_policy_id",
            "allocation_policy_id",
        ):
            self._index("identifier", references[name])
        for value in references["files"].values():
            self._index("file", value)

    def _register_resolution(self, resolution: Mapping[str, Any]) -> None:
        for name, kind in (
            ("application_id", "application"),
            ("product_id", "product"),
            ("team_id", "team"),
        ):
            if resolution[name] is not None:
                self._index(kind, resolution[name])
        for value in resolution["conflicting_application_ids"]:
            self._index("application", value)
        for mapping in resolution["matched_mappings"]:
            self._index("mapping", mapping["mapping_id"])
            self._index("application", mapping["application_id"])
        for value in resolution["mapping_ids"]:
            self._index("mapping", value)

    def _index(self, kind: str, value: object, text: str | None = None) -> Handle:
        handle = self.handles.of(kind, value)
        searchable = text if text is not None else value
        entry = (str(searchable), handle, kind)
        if entry not in self._search:
            self._search.append(entry)
        return handle

    def _h(self, kind: str, value: object) -> Handle:
        return self.handles.of(kind, value)

    def _maybe(self, kind: str, value: object | None) -> Handle | None:
        return None if value is None else self.handles.of(kind, value)

    def _text(self, value: str | None) -> Handle | None:
        return self.handles.text(value)

    # -- Shared facts ---------------------------------------------------------------------

    def _revision(self, revision_id: str) -> tuple[int, Document]:
        for index, revision in enumerate(self._doc["billing"]["revisions"]):
            if revision["revision_id"] == revision_id:
                return index, revision
        raise KeyError(revision_id)

    def _line_amount(self, revision_id: str, billing_line_id: str) -> Fact:
        r_index, l_index = self._lines[(revision_id, billing_line_id)]
        line = self._doc["billing"]["revisions"][r_index]["lines"][l_index]
        return self._amount(
            "line_amount",
            self._h("line", (revision_id, billing_line_id)),
            line["net_amount"],
            "billed_charge",
            [
                self._section("billing", "revisions", r_index, "lines", l_index, "net_amount"),
                self._line_evidence(revision_id, line),
            ],
            on=self._on_revision(revision_id),
        )

    def _revision_facts(self, index: int) -> list[Fact]:
        revision = self._doc["billing"]["revisions"][index]
        subject = self._h("revision", revision["revision_id"])
        reference = self._identifier_evidence("revision", revision["revision_id"])

        def at(name: str) -> list[EvidenceId]:
            return [self._section("billing", "revisions", index, name), reference]

        facts = [
            self._status(name, subject, _flag(revision[member]), at(member))
            for name, member in (
                ("revision_declared_complete", "declared_complete"),
                ("revision_complete", "complete"),
                ("revision_declared_final", "declared_final"),
                ("revision_applied", "applied"),
                ("revision_active", "active"),
            )
        ]
        facts += [
            self._count(name, subject, revision[member], unit, at(member))
            for name, member, unit in (
                ("revision_raw_records", "raw_records", "records"),
                ("revision_accepted_lines", "accepted_lines", "lines"),
                ("revision_excluded_records", "excluded_records", "records"),
                ("revision_relevant_rejections", "relevant_rejections", "records"),
            )
        ]
        return facts

    def _usage_complete(self) -> Fact:
        return self._status(
            "usage_complete",
            _own("usage"),
            _flag(self._doc["evidence"]["usage_complete"]),
            [self._section("evidence", "usage_complete"), self._section("flags", "usage_complete")],
        )

    def _ownership_facts(self, index: int) -> tuple[list[Fact], dict[str, Any]]:
        row = self._doc["requests"][index]
        resolution = row["ownership"]
        subject = self._h("request", row["label"])
        request = self._request_evidence(index)
        mappings = [self._identifier_evidence("mapping", m) for m in resolution["mapping_ids"]]

        def at(name: str) -> list[EvidenceId]:
            return [self._section("requests", index, "ownership", name), request, *mappings]

        facts = [self._status("ownership_status", subject, resolution["status"], at("status"))]
        if resolution["reason"] is not None:
            facts.append(
                self._status("ownership_reason", subject, resolution["reason"], at("reason"))
            )
        if resolution["evidence_class"] is not None:
            facts.append(
                self._status(
                    "ownership_evidence_class",
                    subject,
                    resolution["evidence_class"],
                    at("evidence_class"),
                )
            )
        matched = []
        for m_index, mapping in enumerate(resolution["matched_mappings"]):
            handle = self._h("mapping", mapping["mapping_id"])
            where = [
                self._section("requests", index, "ownership", "matched_mappings", m_index),
                self._identifier_evidence("mapping", mapping["mapping_id"]),
                request,
            ]
            decided = mapping["mapping_id"] in resolution["mapping_ids"]
            facts.append(
                self._status(
                    "mapping_in_force", handle, _flag(mapping["in_force"]), where, qualifier=subject
                )
            )
            facts.append(
                self._status(
                    "mapping_decided",
                    handle,
                    _flag(decided),
                    [*where, self._section("requests", index, "ownership", "mapping_ids")],
                    qualifier=subject,
                )
            )
            matched.append(
                {
                    "mapping": handle,
                    "application": self._h("application", mapping["application_id"]),
                    "evidence_class": _report_code(mapping["evidence_class"]),
                    "in_force": mapping["in_force"],
                    "decided": decided,
                    "effective_from": Moment(mapping["effective_from"]),
                    "effective_to": _moment(mapping["effective_to"]),
                    "evidence_key": self._text(mapping["evidence_key"]),
                    "source_field": self._text(mapping["source_field"]),
                }
            )
        result = {
            "request": subject,
            "status": _report_code(resolution["status"]),
            "reason": None if resolution["reason"] is None else _report_code(resolution["reason"]),
            "evidence_class": None
            if resolution["evidence_class"] is None
            else _report_code(resolution["evidence_class"]),
            "application": self._maybe("application", resolution["application_id"]),
            "product": self._maybe("product", resolution["product_id"]),
            "team": self._maybe("team", resolution["team_id"]),
            "deciding_mappings": [self._h("mapping", m) for m in resolution["mapping_ids"]],
            "conflicting_applications": [
                self._h("application", a) for a in resolution["conflicting_application_ids"]
            ],
            "event_time": _moment(resolution["evaluated_at"]),
            "matched": matched,
            "evidence": [
                {
                    "evidence_class": _report_code(item["evidence_class"]),
                    "evidence_key": self._text(item["evidence_key"]),
                    "source_field": self._text(item["source_field"]),
                }
                for item in resolution["evidence"]
            ],
            "explanation": self._text(resolution["explanation"]),
            "facts": [fact.id for fact in facts],
        }
        return facts, result

    # -- overview -------------------------------------------------------------------------

    def _tool_overview(self, tool: Code, after: int | None) -> ToolResult:
        doc = self._doc
        scenario, flags, review = doc["scenario"], doc["flags"], doc["review"]
        billing, ownership = doc["billing"], doc["ownership"]
        run, scope = _own("run"), scenario["scope"]
        facts = [
            self._fact(
                "synthetic",
                run,
                value=_flag(scenario["synthetic"]),
                kind=ValueKind.FLAG,
                unit=None,
                basis="declared",
                evidence=[self._section("scenario", "synthetic")],
            ),
            self._fact(
                "currency",
                run,
                value=str(self._currency),
                kind=ValueKind.CURRENCY,
                unit=None,
                basis="declared",
                evidence=[self._section("scenario", "currency")],
            ),
            self._moment_fact("as_of", run, scenario["as_of"], ("scenario", "as_of")),
        ]
        for name in ("billing_period_start", "billing_period_end"):
            facts.append(self._moment_fact(name, run, scope[name], ("scenario", "scope", name)))
        facts.append(
            self._status(
                "financial_review",
                run,
                "required" if review["requires_review"] else "not_required",
                [self._section("review", "requires_review")],
            )
        )
        facts += [
            self._status(
                "review_reason",
                run,
                reason,
                [self._section("review", "reasons", index)],
                qualifier=_report_code(reason),
            )
            for index, reason in enumerate(review["reasons"])
        ]
        facts.append(
            self._status(
                "billing_state",
                _own("billing"),
                billing["state"],
                [self._section("billing", "state")],
            )
        )
        for name, member in (
            ("billing_complete", "complete"),
            ("billing_final", "is_final"),
            ("billing_provisional", "provisional"),
            ("billing_adjusts_final", "adjusts_final_revision"),
            ("billing_stale", "stale"),
        ):
            facts.append(
                self._status(
                    name,
                    _own("billing"),
                    _flag(billing[member]),
                    [self._section("billing", member)],
                )
            )
        facts.append(self._usage_complete())
        for name in ("pricing_complete", "consolidation_unresolved"):
            facts.append(
                self._status(
                    name, _own("usage"), _flag(flags[name]), [self._section("flags", name)]
                )
            )
        facts += [
            self._count(
                name,
                _own("ownership"),
                ownership[member],
                "requests",
                [self._section("ownership", member)],
            )
            for name, member in (
                ("request_count", "requests"),
                ("attributed_count", "attributed"),
                ("unattributed_count", "unattributed"),
                ("conflict_count", "conflict"),
            )
        ]
        facts.append(
            self._status(
                "every_request_attributed",
                _own("ownership"),
                _flag(flags["every_request_attributed"]),
                [self._section("flags", "every_request_attributed")],
            )
        )
        facts.append(
            self._status(
                "allocation_available",
                _own("allocation"),
                _flag(flags["allocation_available"]),
                [self._section("flags", "allocation_available")],
            )
        )
        fully = flags["every_line_fully_allocated"]
        facts.append(
            self._status(
                "every_line_fully_allocated",
                _own("allocation"),
                None if fully is None else _flag(fully),
                [self._section("flags", "every_line_fully_allocated"), self._section("allocation")],
                reason="no_complete_bill",
            )
        )
        published = self.input.kind == InputKind.PUBLISHED_RUN
        rows = [
            {
                "provenance": True,
                "input_kind": _own(self.input.kind),
                "report_format": _report_code(doc["report_format"]),
                "implementation_version": _version(self.input.implementation_version),
                "consistency": _own(
                    "files_consistent_not_authenticated" if published else "run_in_memory"
                ),
                "evidence_opened": not published,
            },
            {
                "provenance": False,
                "scenario": self._h("scenario", scenario["scenario_id"]),
                "description": self._text(scenario["description"]),
                "provider": self._text(scope["provider"]),
                "channel": self._text(scope["channel"]),
                "payer_account": self._h("account", scope["payer_account_id"]),
                "source_account": self._h("account", scope["source_account_id"]),
            },
        ]
        return self._result(tool, facts, rows, limits=_ALL_LIMITS, after=after)

    def _moment_fact(self, measure: str, subject: Subject, value: str, at: tuple[str, ...]) -> Fact:
        return self._fact(
            measure,
            subject,
            value=Moment(value),
            kind=ValueKind.MOMENT,
            unit=_own("timestamp"),
            basis="declared",
            evidence=[self._section(*at)],
        )

    # -- financial_summary ----------------------------------------------------------------

    def _tool_financial_summary(self, tool: Code, after: int | None) -> ToolResult:
        financial = self._doc["financial"]
        period, bridge = financial["period"], financial["bridge"]
        unavailable = financial["comparison_unavailable_reason"]
        subject = _own("period")
        pricing = self._doc["references"]["pricing"]
        facts = [
            self._amount(
                "absolute_tolerance",
                subject,
                pricing["absolute_tolerance"],
                "declared",
                [self._section("references", "pricing", "absolute_tolerance")],
                on=None,
            ),
            self._fact(
                "relative_tolerance",
                subject,
                value=pricing["relative_tolerance"],
                kind=ValueKind.RATIO,
                unit=_own("ratio"),
                basis="declared",
                evidence=[self._section("references", "pricing", "relative_tolerance")],
            ),
        ]
        if period is None:
            reason = unavailable or "no_complete_bill"
            missing = [
                self._section("financial", "period"),
                self._section("financial", "comparison_unavailable_reason"),
            ]
            facts += [
                self._status(name, subject, None, missing, reason=reason)
                for name in ("period_status", "period_final", "comparison_status")
            ]
            facts += [
                self._amount(
                    name,
                    subject,
                    None,
                    basis,
                    missing,
                    reason=reason,
                    on=None if basis == "estimated_cost" else self._on_no_bill(),
                )
                for name, basis in (
                    ("estimated_usage_cost", "estimated_cost"),
                    ("actual_usage_cost", "billed_charge"),
                    ("actual_total_cost", "billed_charge"),
                    ("variance_amount", "calculated_difference"),
                    ("identified_amount", "billed_charge"),
                    ("unclassified_amount", "billed_charge"),
                    ("usage_difference", "calculated_difference"),
                    ("total_difference", "calculated_difference"),
                    ("residual_amount", "calculated_difference"),
                )
            ]
            return self._result(
                tool,
                facts,
                limits=_ALL_LIMITS,
                after=after,
                status=ToolStatus.UNAVAILABLE,
                reason=reason,
            )

        def at(*parts: object) -> list[EvidenceId]:
            return [self._section("financial", *parts)]

        not_produced = unavailable or "not_produced"
        on_bill = self._on_period()
        facts += [
            self._status("period_status", subject, period["status"], at("period", "status")),
            self._status(
                "period_final", subject, _flag(period["is_final"]), at("period", "is_final")
            ),
            self._amount(
                "estimated_usage_cost",
                subject,
                period["estimated_usage_cost"],
                "estimated_cost",
                at("period", "estimated_usage_cost"),
                reason=not_produced,
                on=None,
            ),
            self._amount(
                "actual_usage_cost",
                subject,
                period["actual_usage_cost"],
                "billed_charge",
                at("period", "actual_usage_cost"),
                on=on_bill,
            ),
            self._amount(
                "actual_total_cost",
                subject,
                period["actual_total_cost"],
                "billed_charge",
                at("period", "actual_total_cost"),
                on=on_bill,
            ),
        ]
        comparison = period["comparison"]
        if comparison is None:
            missing = at("period", "comparison") + at("comparison_unavailable_reason")
            facts += [
                self._status("comparison_status", subject, None, missing, reason=not_produced),
                self._amount(
                    "variance_amount",
                    subject,
                    None,
                    "calculated_difference",
                    missing,
                    reason=not_produced,
                    on=on_bill,
                ),
                self._fact(
                    "variance_percent",
                    subject,
                    value=None,
                    kind=ValueKind.PERCENT,
                    unit=_own("percent"),
                    basis="calculated_difference",
                    evidence=missing,
                    reason=_code_of_reason(not_produced),
                ),
            ]
        else:
            status = self._status(
                "comparison_status",
                subject,
                comparison["status"],
                at("period", "comparison", "status"),
            )
            variance = self._amount(
                "variance_amount",
                subject,
                comparison["variance_amount"],
                "calculated_difference",
                at("period", "comparison", "variance_amount"),
                on=on_bill,
            )
            label = variance_label(Decimal(comparison["variance_amount"]), comparison["status"])
            assert label is not None
            facts += [
                status,
                variance,
                self._fact(
                    "variance_percent",
                    subject,
                    value=comparison["variance_percent"],
                    kind=ValueKind.PERCENT,
                    unit=_own("percent"),
                    basis="calculated_difference",
                    evidence=at("period", "comparison", "variance_percent"),
                    reason=None
                    if comparison["variance_percent"] is not None
                    else _own("zero_estimate"),
                ),
                self._status(
                    "variance_label",
                    subject,
                    label,
                    [*variance.evidence, *status.evidence],
                    origin=FACT_RELATION_POLICY_ID,
                    operands=(variance.id, status.id),
                ),
            ]
        rows: list[dict[str, Any]] = []
        if bridge is not None:
            facts += [
                self._amount(
                    name,
                    subject,
                    bridge[name],
                    basis,
                    at("bridge", name),
                    reason=not_produced,
                    on=on_bill,
                )
                for name, basis in (
                    ("identified_amount", "billed_charge"),
                    ("unclassified_amount", "billed_charge"),
                    ("usage_difference", "calculated_difference"),
                    ("total_difference", "calculated_difference"),
                    ("residual_amount", "calculated_difference"),
                )
            ]
            within = bridge["usage_within_tolerance"]
            facts += [
                self._status(
                    "usage_within_tolerance",
                    subject,
                    None if within is None else _flag(within),
                    at("bridge", "usage_within_tolerance"),
                    reason=not_produced,
                ),
                self._status(
                    "bridge_requires_review",
                    subject,
                    _flag(bridge["requires_review"]),
                    at("bridge", "requires_review"),
                ),
            ]
            revision_id = self._revision_of_snapshot(period["snapshot_id"])
            for classification, member in (
                ("identified", "identified_charges"),
                ("unclassified", "unclassified_charges"),
            ):
                for line in bridge[member]:
                    amount = self._line_amount(revision_id, line["billing_line_id"])
                    facts.append(amount)
                    rows.append(
                        {
                            "classification": _own(classification),
                            "line": amount.subject,
                            "charge_type": _report_code(line["charge_type"]),
                            "line_item_type": self._text(line["line_item_type"]),
                            "amount": amount.id,
                        }
                    )
        return self._result(tool, facts, rows, limits=_ALL_LIMITS, after=after)

    def _revision_of_snapshot(self, snapshot_id: str) -> str:
        for revision in self._doc["billing"]["revisions"]:
            if revision["snapshot_id"] == snapshot_id:
                return str(revision["revision_id"])
        raise KeyError(snapshot_id)

    # -- discrepancies --------------------------------------------------------------------

    def _tool_discrepancies(self, tool: Code, after: int | None) -> ToolResult:
        evidence = self._doc["evidence"]
        consolidation, deduplication = evidence["consolidation"], evidence["deduplication"]
        counts = consolidation["status_counts"]
        facts = [
            self._count(
                "discrepancy_count",
                _own("consolidation"),
                counts["discrepancy"],
                "requests",
                [self._section("evidence", "consolidation", "status_counts", "discrepancy")],
            ),
            self._count(
                "unresolved_count",
                _own("consolidation"),
                counts["unresolved"],
                "requests",
                [self._section("evidence", "consolidation", "status_counts", "unresolved")],
            ),
            self._count(
                "replay_count",
                _own("deduplication"),
                deduplication["replays"],
                "records",
                [self._section("evidence", "deduplication", "replays")],
            ),
            self._count(
                "conflicting_identity_count",
                _own("deduplication"),
                deduplication["conflicting_identities"],
                "records",
                [self._section("evidence", "deduplication", "conflicting_identities")],
            ),
        ]
        rows: list[dict[str, Any]] = []
        for index, request in enumerate(self._doc["requests"]):
            for d_index, difference in enumerate(request["consolidation"]["differences"]):
                found, row = self._difference(index, d_index, difference)
                facts += found
                rows.append(row)
        for row in consolidation["unresolved_requests"]:
            rows.append(
                {
                    "kind": _own("unresolved"),
                    "request": self._h("request", row["request"]),
                    "status": _report_code(row["status"]),
                    "reason": None if row["reason"] is None else _report_code(row["reason"]),
                    "provider_records": row["provider_records"],
                    "gateway_records": row["gateway_records"],
                }
            )
        for row in deduplication["replay_records"]:
            rows.append(
                {
                    "kind": _own("replay"),
                    "kept": self._record_evidence(row["kept"]),
                    "replay": self._record_evidence(row["replay"]),
                }
            )
        for row in deduplication["conflict_records"]:
            rows.append(
                {
                    "kind": _own("conflict"),
                    "records": [self._record_evidence(item) for item in row["records"]],
                }
            )
        return self._result(tool, facts, rows, limits=_USAGE_LIMITS, after=after)

    def _difference(
        self, index: int, d_index: int, difference: Mapping[str, Any]
    ) -> tuple[list[Fact], dict[str, Any]]:
        request = self._doc["requests"][index]
        subject = self._h("request", request["label"])
        field = _report_code(difference["field"])
        primary_source = next(
            (o["observation_source"] for o in request["observations"] if o["primary"]), None
        )
        other_source = difference["other_source"]
        row: dict[str, Any] = {
            "kind": _own("discrepancy"),
            "request": subject,
            "field": field,
            "primary_source": None if primary_source is None else _report_code(primary_source),
            "other_source": _report_code(other_source),
            "provider": None,
            "gateway": None,
            "difference": None,
            "values": None,
        }
        pointer = ("requests", index, "consolidation", "differences", d_index)
        request_evidence = self._request_evidence(index)
        if field not in _COUNT_FIELDS:
            row["values"] = [
                self._text(str(difference["primary"])),
                self._text(str(difference["other"])),
            ]
            return [], row
        measure, unit = _COUNT_FIELDS[field]

        def side(member: str, source: str | None, primary: bool) -> Fact:
            records = [
                self._record_evidence(o["source"])
                for o in request["observations"]
                if o["primary"] == primary and (primary or o["observation_source"] == source)
            ]
            value = difference[member]
            return self._count(
                measure,
                subject,
                value if type(value) is int else None,
                unit,
                [self._section(*pointer, member), request_evidence, *records],
                basis="measured_usage",
                reason="not_a_count",
                qualifier=None if source is None else _report_code(source),
            )

        first = side("primary", primary_source, True)
        second = side("other", other_source, False)
        sides = {primary_source: first, other_source: second}
        provider = next((sides[s] for s in _PROVIDER_SOURCES if s in sides), None)
        gateway = sides.get(ObservationSource.GATEWAY)
        facts = [first, second]
        if provider is not None and gateway is not None:
            value = source_difference(
                None if gateway.value is None else int(gateway.value),
                None if provider.value is None else int(provider.value),
            )
            change = self._count(
                "source_difference",
                subject,
                value,
                unit,
                [*gateway.evidence, *provider.evidence],
                basis="calculated_difference",
                reason="unknown_value",
                qualifier=field,
                origin=TOKEN_DIFFERENCE_POLICY_ID,
                operands=(gateway.id, provider.id),
            )
            facts.append(change)
            row.update(provider=provider.id, gateway=gateway.id, difference=change.id)
        else:
            row["values"] = [first.id, second.id]
        return facts, row

    # -- request_detail -------------------------------------------------------------------

    def _tool_request_detail(self, tool: Code, request: Handle, after: int | None) -> ToolResult:
        label = self._label(request)
        index = self._request_index[label]
        row = self._doc["requests"][index]
        evidence = self._request_evidence(index)
        records = [self._record_evidence(o["source"]) for o in row["observations"]]

        def at(*parts: object) -> list[EvidenceId]:
            return [self._section("requests", index, *parts), evidence]

        facts = [
            self._fact(
                "event_time",
                request,
                value=_moment(row["event_time"]),
                kind=ValueKind.MOMENT,
                unit=_own("timestamp"),
                basis="measured_usage",
                evidence=at("event_time") + records,
                reason=None if row["event_time"] is not None else _own("not_stated"),
            )
        ]
        for metric in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            facts.append(
                self._count(
                    metric,
                    request,
                    row["quantities"][metric],
                    "tokens",
                    at("quantities", metric) + records,
                    basis="measured_usage",
                    reason="not_stated",
                )
            )
        facts.append(
            self._status(
                "consolidation_status",
                request,
                row["consolidation"]["status"],
                at("consolidation", "status"),
            )
        )
        estimate = row["estimate"]
        components: list[dict[str, Any]] = []
        if estimate is None:
            reason = row["estimate_unavailable_reason"] or "not_produced"
            missing = at("estimate") + at("estimate_unavailable_reason")
            facts += [
                self._status("estimate_status", request, None, missing, reason=reason),
                self._amount(
                    "estimate_total",
                    request,
                    None,
                    "estimated_cost",
                    missing,
                    reason=reason,
                    on=None,
                ),
            ]
        else:
            facts += [
                self._status(
                    "estimate_status", request, estimate["status"], at("estimate", "status")
                ),
                self._amount(
                    "estimate_total",
                    request,
                    estimate["total_amount"],
                    "estimated_cost",
                    at("estimate", "total_amount"),
                    reason=estimate["status"],
                    on=None,
                ),
            ]
            for c_index, component in enumerate(estimate["components"]):
                metric = _report_code(component["metric"])
                place = ("estimate", "components", c_index)
                quantity = self._count(
                    "component_quantity",
                    request,
                    component["quantity"],
                    "requests" if metric == PricingMetric.REQUESTS else "tokens",
                    at(*place, "quantity") + records,
                    basis="measured_usage",
                    reason=component["status"],
                    qualifier=metric,
                )
                amount = self._amount(
                    "component_amount",
                    request,
                    component["amount"],
                    "estimated_cost",
                    at(*place, "amount"),
                    reason=component["status"],
                    qualifier=metric,
                    on=None,
                )
                facts += [quantity, amount]
                components.append(
                    {
                        "metric": metric,
                        "component_status": _report_code(component["status"]),
                        "quantity": quantity.id,
                        "amount": amount.id,
                        "rate": self._maybe("identifier", component["rate_card_id"]),
                        "candidate_rates": [
                            self._h("identifier", rate) for rate in component["candidate_rate_ids"]
                        ],
                    }
                )
        ownership_facts, ownership_row = self._ownership_facts(index)
        facts += ownership_facts
        summary = {
            "request": request,
            "event_time": _moment(row["event_time"]),
            "canonical_model": self._maybe("model", row["canonical_model_id"]),
            "provider_model": self._maybe("model", row["provider_model_id"]),
            "consolidation_status": _report_code(row["consolidation"]["status"]),
            "estimate_status": None if estimate is None else _report_code(estimate["status"]),
            "reason": None
            if row["estimate_unavailable_reason"] is None
            else _report_code(row["estimate_unavailable_reason"]),
            "status": ownership_row["status"],
            "application": ownership_row["application"],
            "observations": [
                {
                    "kind": _report_code(o["observation_source"]),
                    "primary": o["primary"],
                    "evidence": self._record_evidence(o["source"]),
                }
                for o in row["observations"]
            ],
            "facts": [fact.id for fact in facts],
        }
        return self._result(tool, facts, [summary, *components], limits=_USAGE_LIMITS, after=after)

    def _label(self, handle: Handle) -> str:
        found = self.handles.lookup(handle)
        assert found is not None and found[0] == "request"
        return str(found[1])

    # -- billing_history ------------------------------------------------------------------

    def _tool_billing_history(self, tool: Code, after: int | None) -> ToolResult:
        billing = self._doc["billing"]
        facts = [
            self._status(
                "billing_state",
                _own("billing"),
                billing["state"],
                [self._section("billing", "state")],
            ),
            self._status(
                "billing_stale",
                _own("billing"),
                _flag(billing["stale"]),
                [self._section("billing", "stale")],
            ),
        ]
        rows = []
        for index, revision in enumerate(billing["revisions"]):
            found = self._revision_facts(index)
            facts += found
            delivery = revision.get("delivery")
            rows.append(
                {
                    "revision": self._h("revision", revision["revision_id"]),
                    "chain_position": revision["chain_position"],
                    "profile": _report_code(revision["profile"]),
                    "declared_complete": revision["declared_complete"],
                    "declared_final": revision["declared_final"],
                    "complete": revision["complete"],
                    "applied": revision["applied"],
                    "active": revision["active"],
                    "apply_status": None
                    if revision["apply_status"] is None
                    else _report_code(revision["apply_status"]),
                    "supersedes": self._maybe("revision", revision["supersedes"]),
                    "previous_revision": self._maybe("revision", revision["previous_revision_id"]),
                    "replaced_by": self._maybe("revision", revision["replaced_by_revision_id"]),
                    "bypassed_by": self._maybe("revision", revision["bypassed_by_revision_id"]),
                    "makes_active_bill_stale": revision["makes_active_bill_stale"],
                    "adjusts_final_revision": revision["adjusts_final_revision"],
                    "incomplete_reasons": [
                        _report_code(reason) for reason in revision["incomplete_reasons"]
                    ],
                    "line_statuses": [
                        {"status": _code_or_text(self, status), "count": count}
                        for status, count in sorted(revision["line_statuses"].items())
                    ],
                    "cost_basis": None
                    if revision.get("cost_basis") is None
                    else _report_code(revision["cost_basis"]),
                    "amount_basis": self._on_revision(revision["revision_id"]).basis,
                    "line_identity": None
                    if revision.get("line_identity") is None
                    else _report_code(revision["line_identity"]),
                    "delivery_rejections": revision.get("delivery_rejections"),
                    "delivery_checks": None
                    if delivery is None
                    else [
                        {"check": _own(name), "passed": delivery["checks"][name]}
                        for name in _DELIVERY_CHECKS
                    ],
                    "facts": [fact.id for fact in found],
                }
            )
        return self._result(tool, facts, rows, limits=_BILLING_LIMITS, after=after)

    # -- revision_difference --------------------------------------------------------------

    def _tool_revision_difference(
        self,
        tool: Code,
        earlier: Handle | None,
        later: Handle | None,
        after: int | None,
    ) -> ToolResult:
        revisions = self._doc["billing"]["revisions"]
        if later is None:
            active = next((r for r in revisions if r["active"]), None)
            if active is None:
                raise _Refusal(ToolStatus.UNAVAILABLE, "no_active_revision")
            later_id = str(active["revision_id"])
        else:
            later_id = self._revision_id(later)
        later_index, later_revision = self._revision(later_id)
        if earlier is None:
            if later_revision["previous_revision_id"] is None:
                raise _Refusal(ToolStatus.UNAVAILABLE, "no_previous_revision")
            earlier_id = str(later_revision["previous_revision_id"])
        else:
            earlier_id = self._revision_id(earlier)
        earlier_index, earlier_revision = self._revision(earlier_id)
        if not earlier_revision["applied"] or not later_revision["applied"]:
            raise _Refusal(ToolStatus.UNAVAILABLE, "revision_not_applied")
        if earlier_revision["chain_position"] >= later_revision["chain_position"]:
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "wrong_order")

        result = compare_bills(self._bill(earlier_revision), self._bill(later_revision))
        return self._difference_result(
            tool, result, (earlier_index, earlier_revision), (later_index, later_revision), after
        )

    def _revision_id(self, handle: Handle) -> str:
        found = self.handles.lookup(handle)
        assert found is not None and found[0] == "revision"
        return str(found[1])

    def _scope(self) -> BillingScope:
        scope = self._doc["scenario"]["scope"]
        start, end = _time(scope["billing_period_start"]), _time(scope["billing_period_end"])
        assert start is not None and end is not None
        return BillingScope(
            provider=scope["provider"],
            channel=scope["channel"],
            payer_account_id=scope["payer_account_id"],
            source_account_id=scope["source_account_id"],
            billing_period_start=start,
            billing_period_end=end,
        )

    def _bill(self, revision: Mapping[str, Any]) -> Bill:
        charges = tuple(
            BilledCharge(
                billing_line_id=line["billing_line_id"],
                charge_type=ChargeType(line["charge_type"]),
                key=ChargeKey(
                    line_item_type=line["line_item_type"],
                    currency=line["currency"],
                    usage_start=_time(line["usage_start"]),
                    usage_end=_time(line["usage_end"]),
                    usage_type=line["usage_type"],
                    operation=line["operation"],
                    resource_id=line["resource_id"],
                    source_region=line["source_region"],
                    usage_unit=line["usage_unit"],
                ),
                net_amount=Decimal(line["net_amount"]),
            )
            for line in revision["lines"]
        )
        return Bill(
            revision_id=revision["revision_id"],
            scope=self._scope(),
            currency=str(self._currency),
            basis=amount_basis(revision["profile"], revision.get("cost_basis")),
            is_complete=revision["complete"],
            charges=charges,
        )

    def _difference_result(
        self,
        tool: Code,
        result: RevisionDifference,
        earlier: tuple[int, Mapping[str, Any]],
        later: tuple[int, Mapping[str, Any]],
        after: int | None,
    ) -> ToolResult:
        policy = REVISION_DIFFERENCE_POLICY_ID
        reason = (
            None if not result.not_comparable_reasons else str(result.not_comparable_reasons[0])
        )
        sides = {}
        for name, (index, revision) in (("earlier", earlier), ("later", later)):
            revision_id = revision["revision_id"]
            lines = {line["billing_line_id"]: line for line in revision["lines"]}
            sides[name] = {
                "index": index,
                "id": revision_id,
                "subject": self._h("revision", revision_id),
                "lines": lines,
                "reference": self._identifier_evidence("revision", revision_id),
            }

        def line_evidence(side: dict[str, Any], ids: Iterable[str]) -> list[EvidenceId]:
            return [self._line_evidence(side["id"], side["lines"][i]) for i in ids]

        def total(side: dict[str, Any], value: Decimal | None) -> Fact:
            return self._amount(
                "bill_total",
                side["subject"],
                None if value is None else decimal_text(value),
                "billed_charge",
                [
                    side["reference"],
                    self._section("billing", "revisions", side["index"], "lines"),
                    *line_evidence(side, side["lines"]),
                ],
                reason="not_produced",
                origin=policy,
                on=self._on_revision(side["id"]),
            )

        pair = self._on_pair(sides["earlier"]["id"], sides["later"]["id"])
        before = total(sides["earlier"], result.earlier_total)
        after_total = total(sides["later"], result.later_total)
        change = self._amount(
            "bill_difference",
            sides["later"]["subject"],
            None if result.difference is None else decimal_text(result.difference),
            "calculated_difference",
            [*after_total.evidence, *before.evidence],
            reason=reason,
            qualifier=sides["earlier"]["subject"],
            origin=policy,
            operands=(after_total.id, before.id),
            on=pair,
        )
        facts = [before, after_total, change]
        rows: list[dict[str, Any]] = []
        groups: list[tuple[str, Any, Any]] = [
            ("charge_type", _report_code(row.charge_type), row) for row in result.by_charge_type
        ]
        groups += [
            ("charge_key", self._h("charge_key", row.key), row) for row in result.by_charge_key
        ]
        for group, qualifier, row in groups:
            measure = f"{group}_total"
            group_totals = []
            for name, part in (("earlier", row.earlier), ("later", row.later)):
                side = sides[name]
                evidence = line_evidence(side, part.billing_line_ids) or [
                    side["reference"],
                    self._section("billing", "revisions", side["index"], "lines"),
                ]
                group_totals.append(
                    self._amount(
                        measure,
                        side["subject"],
                        decimal_text(part.total),
                        "billed_charge",
                        evidence,
                        qualifier=qualifier,
                        origin=policy,
                        on=self._on_revision(side["id"]),
                    )
                )
            first, second = group_totals
            delta = self._amount(
                f"{group}_change",
                sides["later"]["subject"],
                None if row.difference is None else decimal_text(row.difference),
                "calculated_difference",
                [*second.evidence, *first.evidence],
                reason=reason,
                qualifier=qualifier,
                origin=policy,
                operands=(second.id, first.id),
                on=pair,
            )
            facts += [first, second, delta]
            entry: dict[str, Any] = {
                "group": _own(group),
                "presence": _own(row.presence),
                "earlier_present": row.earlier.present,
                "later_present": row.later.present,
                "earlier_total": first.id,
                "later_total": second.id,
                "change": delta.id,
                "earlier_lines": [
                    self._h("line", (sides["earlier"]["id"], i))
                    for i in row.earlier.billing_line_ids
                ],
                "later_lines": [
                    self._h("line", (sides["later"]["id"], i)) for i in row.later.billing_line_ids
                ],
            }
            if group == "charge_type":
                entry["charge_type"] = qualifier
            else:
                key = row.key
                entry.update(
                    key=qualifier,
                    line_item_type=self._text(key.line_item_type),
                    currency=_report_currency(key.currency),
                    usage_start=None
                    if key.usage_start is None
                    else Moment(key.usage_start.isoformat()),
                    usage_end=None if key.usage_end is None else Moment(key.usage_end.isoformat()),
                    usage_type=self._text(key.usage_type),
                    operation=self._text(key.operation),
                    resource_id=self._text(key.resource_id),
                    source_region=self._text(key.source_region),
                    usage_unit=self._text(key.usage_unit),
                )
            rows.append(entry)
        return self._result(
            tool,
            facts,
            rows,
            limits=_BILLING_LIMITS,
            after=after,
            reason=None if reason is None else reason,
        )

    # -- ownership ------------------------------------------------------------------------

    def _tool_ownership(
        self,
        tool: Code,
        request: Handle | None,
        status: Code | None,
        after: int | None,
    ) -> ToolResult:
        ownership = self._doc["ownership"]
        subject = _own("ownership")
        facts = [
            self._count(
                name, subject, ownership[member], "requests", [self._section("ownership", member)]
            )
            for name, member in (
                ("request_count", "requests"),
                ("attributed_count", "attributed"),
                ("unattributed_count", "unattributed"),
                ("conflict_count", "conflict"),
            )
        ]
        for reason, count in sorted(ownership["reason_counts"].items()):
            facts.append(
                self._count(
                    "reason_count",
                    subject,
                    count,
                    "requests",
                    [self._section("ownership", "reason_counts", reason)],
                    qualifier=_code_or_text(self, reason),
                )
            )
        rows = []
        wanted = None if request is None else self._label(request)
        for index, row in enumerate(self._doc["requests"]):
            if wanted is not None and row["label"] != wanted:
                continue
            if status is not None and row["ownership"]["status"] != status:
                continue
            found, entry = self._ownership_facts(index)
            facts += found
            rows.append(entry)
        return self._result(tool, facts, rows, limits=_USAGE_LIMITS, after=after)

    # -- allocation -----------------------------------------------------------------------

    def _no_allocation(self, tool: Code, *, with_facts: bool, after: int | None) -> ToolResult:
        missing = [self._section("allocation"), self._section("billing", "complete")]
        facts = []
        if with_facts:
            subject = _own("allocation")
            facts = [
                self._amount(
                    "allocation_bill_total",
                    subject,
                    None,
                    "billed_charge",
                    missing,
                    reason="no_complete_bill",
                    on=self._on_no_bill(),
                ),
                self._amount(
                    "allocated_total",
                    subject,
                    None,
                    "policy_allocation",
                    missing,
                    reason="no_complete_bill",
                    on=self._on_no_bill(),
                ),
                self._amount(
                    "unallocated_total",
                    subject,
                    None,
                    "policy_allocation",
                    missing,
                    reason="no_complete_bill",
                    on=self._on_no_bill(),
                ),
                self._amount(
                    "unallocated_positive_total",
                    subject,
                    None,
                    "policy_allocation",
                    missing,
                    reason="no_complete_bill",
                    on=self._on_no_bill(),
                    origin=UNALLOCATED_SPLIT_POLICY_ID,
                ),
                self._amount(
                    "unallocated_negative_total",
                    subject,
                    None,
                    "policy_allocation",
                    missing,
                    reason="no_complete_bill",
                    on=self._on_no_bill(),
                    origin=UNALLOCATED_SPLIT_POLICY_ID,
                ),
            ]
        return self._result(
            tool,
            facts,
            limits=_ALL_LIMITS,
            after=after,
            status=ToolStatus.UNAVAILABLE,
            reason="no_complete_bill",
        )

    def _tool_allocation(self, tool: Code, owner: Handle | None, after: int | None) -> ToolResult:
        allocation = self._doc["allocation"]
        if allocation is None:
            return self._no_allocation(tool, with_facts=True, after=after)
        subject = _own("allocation")
        policy = self._identifier_evidence("policy", allocation["allocation_policy_id"])

        def at(*parts: object) -> list[EvidenceId]:
            return [self._section("allocation", *parts), policy]

        on_bill = self._on_allocation()
        facts = [
            self._amount(
                "allocation_bill_total",
                subject,
                allocation["total_amount"],
                "billed_charge",
                at("total_amount"),
                on=on_bill,
            ),
            self._amount(
                "allocated_total",
                subject,
                allocation["allocated_total"],
                "policy_allocation",
                at("allocated_total"),
                on=on_bill,
            ),
            self._amount(
                "unallocated_total",
                subject,
                allocation["unallocated_total"],
                "policy_allocation",
                at("unallocated_total"),
                on=on_bill,
            ),
            self._amount(
                "monetary_unit",
                subject,
                allocation["monetary_unit"],
                "declared",
                at("monetary_unit"),
                on=None,
            ),
            self._status("allocation_stale", subject, _flag(allocation["stale"]), at("stale")),
        ]
        for reason, count in sorted(allocation["unallocated_reason_line_counts"].items()):
            facts.append(
                self._count(
                    "unallocated_reason_lines",
                    subject,
                    count,
                    "lines",
                    at("unallocated_reason_line_counts", reason),
                    qualifier=_code_or_text(self, reason),
                )
            )
        facts += self._split(allocation, at)
        owners = allocation["by_owner"]
        if owner is not None:
            owner_id = self.handles.lookup(owner)[1]  # type: ignore[index]
            owners = [row for row in owners if row["owner_id"] == owner_id]
            if not owners:
                raise _Refusal(ToolStatus.NOT_FOUND, "owner_not_in_allocation")
        for o_index, row in enumerate(allocation["by_owner"]):
            if row not in owners:
                continue
            handle = self._h("application", row["owner_id"])
            for name, member in (
                ("owner_direct", "direct"),
                ("owner_usage_weighted", "usage_weighted"),
                ("owner_total", "total"),
            ):
                facts.append(
                    self._amount(
                        name,
                        handle,
                        row[member],
                        "policy_allocation",
                        at("by_owner", o_index, member),
                        on=on_bill,
                    )
                )
        for b_index, basis in enumerate(allocation["bases"]):
            facts += self._basis_facts(b_index, basis, at)
        rows = []
        owner_id = None if owner is None else self.handles.lookup(owner)[1]  # type: ignore[index]
        for l_index, line in enumerate(allocation["lines"]):
            if owner_id is not None and owner_id not in (s["owner_id"] for s in line["shares"]):
                continue
            amount = self._line_amount(line["revision_id"], line["billing_line_id"])
            unallocated = self._unallocated_amount(l_index, line)
            facts += [amount, unallocated]
            rows.append(
                {
                    "line": amount.subject,
                    "revision": self._h("revision", line["revision_id"]),
                    "charge_type": _report_code(line["charge_type"]),
                    "kind": _report_code(line["kind"]),
                    "policy_method": _report_code(line["policy_method"]),
                    "outcome": _report_code(line["outcome"]),
                    "amount": amount.id,
                    "unallocated": unallocated.id,
                    "unallocated_reasons": [_report_code(r) for r in line["unallocated_reasons"]],
                }
            )
        return self._result(tool, facts, rows, limits=_ALL_LIMITS, after=after)

    def _unallocated_amount(self, index: int, line: Mapping[str, Any]) -> Fact:
        return self._amount(
            "line_unallocated_amount",
            self._h("line", (line["revision_id"], line["billing_line_id"])),
            line["unallocated_amount"],
            "policy_allocation",
            [self._section("allocation", "lines", index, "unallocated_amount")],
            on=self._on_allocation(),
        )

    def _split(
        self, allocation: Mapping[str, Any], at: Callable[..., list[EvidenceId]]
    ) -> list[Fact]:
        subject = _own("allocation")
        lines = []
        for line in allocation["lines"]:
            r_index, l_index = self._lines[(line["revision_id"], line["billing_line_id"])]
            billed = self._doc["billing"]["revisions"][r_index]["lines"][l_index]
            lines.append(
                UnallocatedLine(
                    billing_line_id=line["billing_line_id"],
                    currency=billed["currency"],
                    unallocated_amount=Decimal(line["unallocated_amount"]),
                )
            )
        evidence = at("lines") + at("unallocated_total")
        try:
            split = split_unallocated(
                lines,
                currency=allocation["currency"],
                unallocated_total=Decimal(allocation["unallocated_total"]),
            )
        except ValueError:
            values: tuple[str | None, str | None] = (None, None)
        else:
            values = (decimal_text(split.positive_total), decimal_text(split.negative_total))
        return [
            self._amount(
                name,
                subject,
                value,
                "policy_allocation",
                evidence,
                reason="lines_disagree_with_total",
                origin=UNALLOCATED_SPLIT_POLICY_ID,
                on=self._on_allocation(),
            )
            for name, value in zip(
                ("unallocated_positive_total", "unallocated_negative_total"), values, strict=True
            )
        ]

    def _basis_facts(
        self, index: int, basis: Mapping[str, Any], at: Callable[..., list[EvidenceId]]
    ) -> list[Fact]:
        method = _report_code(basis["method"])
        subject = _own("allocation")
        unit, kind, weight_basis = self._weight_unit(basis["weight_unit"])
        facts = [
            self._status(
                "basis_usable",
                subject,
                _flag(basis["usable"]),
                at("bases", index, "usable"),
                qualifier=method,
            )
        ]

        def weight(
            measure: str, owner: Subject, value: str | None, where: list[EvidenceId]
        ) -> Fact:
            return self._fact(
                measure,
                owner,
                value=value if unit is not None else None,
                kind=kind,
                unit=unit,
                basis=weight_basis,
                evidence=where,
                reason=None
                if value is not None and unit is not None
                else _own("unit_not_recognised" if unit is None else "basis_blocked"),
                qualifier=method,
            )

        for name in ("owned_weight", "unattributed_weight", "conflict_weight", "total_weight"):
            facts.append(weight(f"basis_{name}", subject, basis[name], at("bases", index, name)))
        for w_index, row in enumerate(basis["weights"]):
            owner = (
                _own("unowned")
                if row["owner_id"] is None
                else self._h("application", row["owner_id"])
            )
            facts.append(
                weight("basis_weight", owner, row["weight"], at("bases", index, "weights", w_index))
            )
        return facts

    def _weight_unit(self, value: str) -> tuple[Code | None, ValueKind, str]:
        if value == str(self._currency):
            return self._currency, ValueKind.AMOUNT, "estimated_cost"
        if value == "requests":
            return _own("requests"), ValueKind.COUNT, "count"
        return None, ValueKind.AMOUNT, "policy_allocation"

    # -- allocation_line ------------------------------------------------------------------

    def _tool_allocation_line(self, tool: Code, line: Handle, after: int | None) -> ToolResult:
        allocation = self._doc["allocation"]
        if allocation is None:
            return self._no_allocation(tool, with_facts=False, after=after)
        found = self.handles.lookup(line)
        assert found is not None
        revision_id, billing_line_id = found[1]  # type: ignore[misc]
        for index, row in enumerate(allocation["lines"]):
            if row["revision_id"] == revision_id and row["billing_line_id"] == billing_line_id:
                break
        else:
            raise _Refusal(ToolStatus.NOT_FOUND, "line_not_allocated")
        policy = self._identifier_evidence("policy", allocation["allocation_policy_id"])

        def at(*parts: object) -> list[EvidenceId]:
            return [self._section("allocation", "lines", index, *parts), policy]

        amount = self._line_amount(revision_id, billing_line_id)
        unallocated = self._unallocated_amount(index, row)
        facts = [amount, unallocated]
        shares = []
        for s_index, share in enumerate(row["shares"]):
            owner = self._h("application", share["owner_id"])
            fact = self._amount(
                "line_share",
                line,
                share["amount"],
                "policy_allocation",
                at("shares", s_index, "amount"),
                qualifier=owner,
                on=self._on_allocation(),
            )
            facts.append(fact)
            shares.append({"owner": owner, "amount": fact.id})
        unit, kind, weight_basis = self._weight_unit(
            next(
                (
                    b["weight_unit"]
                    for b in allocation["bases"]
                    if b["method"] == row["basis_method"]
                ),
                "",
            )
        )
        weights = []
        for w_index, weight in enumerate(row["weights"]):
            owner = (
                _own("unowned")
                if weight["owner_id"] is None
                else self._h("application", weight["owner_id"])
            )
            fact = self._fact(
                "line_weight",
                line,
                value=weight["weight"] if unit is not None else None,
                kind=kind,
                unit=unit,
                basis=weight_basis,
                evidence=at("weights", w_index, "weight"),
                reason=None if unit is not None else _own("unit_not_recognised"),
                qualifier=owner,
            )
            facts.append(fact)
            weights.append({"owner": owner, "weight": fact.id})
        tag = row["tag_ownership"]
        if tag is not None:
            facts.append(
                self._status(
                    "tag_ownership_status", line, tag["status"], at("tag_ownership", "status")
                )
            )
        entry = {
            "line": line,
            "revision": self._h("revision", revision_id),
            "charge_type": _report_code(row["charge_type"]),
            "kind": _report_code(row["kind"]),
            "policy_method": _report_code(row["policy_method"]),
            "from_default": row["from_default"],
            "outcome": _report_code(row["outcome"]),
            "basis_method": None
            if row["basis_method"] is None
            else _report_code(row["basis_method"]),
            "amount": amount.id,
            "unallocated": unallocated.id,
            "unallocated_reasons": [_report_code(r) for r in row["unallocated_reasons"]],
            "ownerless_weight_without_unallocated_amount": row[
                "ownerless_weight_without_unallocated_amount"
            ],
            "shares": shares,
            "weights": weights,
            "tag_keys": [self._text(key) for key in row["tag_keys"]],
            "mappings": [self._h("mapping", m) for m in row["mapping_ids"]],
            "tag_ownership": None
            if tag is None
            else {
                "status": _report_code(tag["status"]),
                "reason": None if tag["reason"] is None else _report_code(tag["reason"]),
                "application": self._maybe("application", tag["application_id"]),
                "evidence_class": None
                if tag["evidence_class"] is None
                else _report_code(tag["evidence_class"]),
                "deciding_mappings": [self._h("mapping", m) for m in tag["mapping_ids"]],
            },
            "rounding_policy": self._h("identifier", row["rounding_policy_id"]),
            "weighting_policy": self._maybe("identifier", row["weighting_policy_id"]),
            "explanation": self._text(row["explanation"]),
        }
        return self._result(tool, facts, [entry], limits=_ALL_LIMITS, after=after)

    # -- source_completeness --------------------------------------------------------------

    def _tool_source_completeness(self, tool: Code, after: int | None) -> ToolResult:
        evidence = self._doc["evidence"]
        usage = _own("usage")
        facts = [self._usage_complete()]
        for name, member, unit in (
            ("usage_raw_records", "raw_records", "records"),
            ("usage_accepted_observations", "accepted_observations", "records"),
            ("usage_excluded_records", "excluded_records", "records"),
            ("usage_relevant_rejections", "relevant_rejections", "records"),
        ):
            facts.append(
                self._count(
                    name,
                    usage,
                    evidence["usage_records"][member],
                    unit,
                    [self._section("evidence", "usage_records", member)],
                )
            )
        rows: list[dict[str, Any]] = []
        for s_index, source in enumerate(evidence["usage_sources"]):
            handle = self._h("source", source["source_id"])
            reference = self._identifier_evidence("source", source["source_id"])

            def at(
                name: str, s_index: int = s_index, reference: EvidenceId = reference
            ) -> list[EvidenceId]:
                return [self._section("evidence", "usage_sources", s_index, name), reference]

            found = [
                self._status(
                    "source_declared_complete",
                    handle,
                    _flag(source["declared_complete"]),
                    at("declared_complete"),
                ),
                self._status("source_complete", handle, _flag(source["complete"]), at("complete")),
            ]
            found += [
                self._count(name, handle, source[member], "records", at(member))
                for name, member in (
                    ("source_raw_records", "raw_records"),
                    ("source_accepted_observations", "accepted_observations"),
                    ("source_excluded_records", "excluded_records"),
                    ("source_relevant_rejections", "relevant_rejections"),
                )
            ]
            facts += found
            rows.append(
                {
                    "kind": _own("usage_source"),
                    "source": handle,
                    "profile": _report_code(source["profile"]),
                    "declared_complete": source["declared_complete"],
                    "complete": source["complete"],
                    "incomplete_reasons": [_report_code(r) for r in source["incomplete_reasons"]],
                    "files": [
                        {
                            "file": self._h("file", file["file"]),
                            "records": file["raw_records"],
                        }
                        for file in source["files"]
                    ],
                    "facts": [fact.id for fact in found],
                }
            )
        for r_index, revision in enumerate(self._doc["billing"]["revisions"]):
            found = self._revision_facts(r_index)
            facts += found
            rows.append(
                {
                    "kind": _own("billing_revision"),
                    "revision": self._h("revision", revision["revision_id"]),
                    "declared_complete": revision["declared_complete"],
                    "complete": revision["complete"],
                    "incomplete_reasons": [_report_code(r) for r in revision["incomplete_reasons"]],
                    "facts": [fact.id for fact in found],
                }
            )
        for kind, member in (
            ("relevant_rejection", "relevant_rejections"),
            ("excluded_record", "excluded_records"),
        ):
            for row in evidence[member]:
                origin = row["origin"]
                origin_kind = "source" if origin["kind"] == "usage_source" else "revision"
                entry = {
                    "kind": _own(kind),
                    "origin_kind": _report_code(origin["kind"]),
                    "origin": self._h(origin_kind, origin["id"]),
                    "reason": _report_code(row["reason"]),
                    "detail": self._text(row["detail"]),
                    "evidence": self._record_evidence(row["source"]),
                }
                if kind == "relevant_rejection":
                    entry["field"] = self._text(row["field"])
                    entry["completeness_effect"] = _report_code(row["completeness_effect"])
                rows.append(entry)
        return self._result(
            tool, facts, rows, limits=(*_USAGE_LIMITS, Limit.BILLING_INCOMPLETE), after=after
        )

    # -- compare_facts --------------------------------------------------------------------

    def _tool_compare_facts(self, tool: Code, left: Fact, right: Fact) -> ToolResult:
        for fact in (left, right):
            if fact.kind not in NUMERIC_KINDS:
                raise _Refusal(ToolStatus.INVALID_ARGUMENT, "not_a_quantity")
        if left.measure != right.measure:
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "different_measure")
        if left.unit != right.unit:
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "different_unit")
        if left.basis != right.basis:
            raise _Refusal(ToolStatus.INVALID_ARGUMENT, "different_basis")
        conflict = amount_basis_conflict(left.amount_basis, right.amount_basis)
        if conflict is not None:
            # The amounts stay available; only their order is refused.
            return self._result(
                tool,
                [left, right],
                status=ToolStatus.INVALID_ARGUMENT
                if conflict == NotComparableReason.BASIS_DIFFERS
                else ToolStatus.UNAVAILABLE,
                reason=conflict,
            )
        first, second = left.number, right.number
        if first is None or second is None:
            raise _Refusal(ToolStatus.UNAVAILABLE, "unknown_value")
        relation = self._status(
            "relation",
            left.subject,
            relate(first, second),
            [*left.evidence, *right.evidence],
            qualifier=right.subject,
            origin=FACT_RELATION_POLICY_ID,
            operands=(left.id, right.id),
        )
        return self._result(tool, [relation])

    # -- find -----------------------------------------------------------------------------

    def _tool_find(self, tool: Code, text: str, after: int | None) -> ToolResult:
        equal, contains = [], []
        folded = text.casefold()
        seen: set[Handle] = set()
        for value, handle, kind in self._search:
            if value == text and handle not in seen:
                equal.append((handle, kind))
                seen.add(handle)
        for value, handle, kind in self._search:
            if handle not in seen and folded in value.casefold():
                contains.append((handle, kind))
                seen.add(handle)
        rows = [
            {"handle": handle, "kind": _own(kind), "match": _own(match)}
            for match, found in (("equal", equal), ("contains", contains))
            for handle, kind in found
        ]
        return self._result(tool, [], rows, after=after)


# --- Module helpers ----------------------------------------------------------------------


def _referenced(rows: Iterable[object]) -> set[FactId]:
    found: set[FactId] = set()

    def walk(value: object) -> None:
        if isinstance(value, FactId):
            found.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list | tuple):
            for item in value:
                walk(item)

    for row in rows:
        walk(row)
    return found


def _code_of_reason(reason: str | None) -> Code | None:
    if reason is None:
        return None
    try:
        return _report_code(reason)
    except ValueError:
        return _own(reason)


def _code_or_text(analyst: Analyst, value: str) -> Handle | Code:
    """A table key the report format leaves unchecked: a code if this version defines it."""
    try:
        return _report_code(value)
    except ValueError:
        return analyst.handles.of("text", value)


def _report_currency(value: str) -> Code:
    if not fullmatch(r"[A-Z]{3}", value):
        raise ValueError(f"{value!r} is not a currency")
    return Code(value)


def _version(value: str | None) -> Version | None:
    if value is None:
        return None
    try:
        return Version(value)
    except ValueError:
        return None
