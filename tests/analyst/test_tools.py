"""The analyst's tools on every input: agreement, evidence, isolation, pagination and refusals.

Every check runs on the demo, the twelve example scenarios and six edited copies, from
the scenario run in memory and from the run the command published, unless it is about one
behaviour of one input.
"""

import builtins
import copy
import io
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from typing import Any

import pytest
from analyst_inputs import SOURCES, every_call, every_result

from ai_cost_intelligence.analyst.facts import (
    NUMERIC_KINDS,
    SUBJECTS,
    UNITS,
    EvidenceId,
    FactId,
    ValueKind,
    code,
    resolve_evidence,
    to_model,
)
from ai_cost_intelligence.analyst.source import InputKind
from ai_cost_intelligence.analyst.tools import Analyst, ToolResult, is_code

KINDS = ("scenario", "published")


def _local(analyst: Analyst, result: ToolResult) -> dict[str, Any]:
    """A result with every handle and evidence id resolved, as a user would see it."""

    def resolve(value: Any) -> Any:
        if isinstance(value, EvidenceId):
            return analyst.evidence_reference(value).describe()
        if (
            isinstance(value, str)
            and analyst.lookup(value) is not None
            and type(value).__name__ == "Handle"
        ):
            kind, identifier = analyst.lookup(value)
            return [kind, repr(identifier)]
        if isinstance(value, dict):
            return {name: resolve(item) for name, item in value.items()}
        if isinstance(value, list | tuple):
            return [resolve(item) for item in value]
        return value

    model = to_model(result)
    return {
        **model,
        "facts": [
            {
                **fact,
                "subject": resolve(f.subject),
                "qualifier": resolve(f.qualifier),
                "evidence": [resolve(e) for e in f.evidence],
            }
            for fact, f in zip(model["facts"], result.facts, strict=True)
        ],
        "rows": [resolve(row) for row in result.rows],
    }


def _without_provenance(result: dict[str, Any]) -> dict[str, Any]:
    rows = [row for row in result["rows"] if not row.get("provenance")]
    return {**result, "rows": rows}


# --- Both inputs -------------------------------------------------------------------------


@pytest.mark.parametrize("source", SOURCES)
def test_a_scenario_and_its_published_run_give_identical_results(inputs, source: str) -> None:
    scenario = Analyst(inputs.open(source, "scenario"))
    published = Analyst(inputs.open(source, "published"))
    assert scenario.input.kind == InputKind.SCENARIO
    assert published.input.kind == InputKind.PUBLISHED_RUN
    assert scenario.input.document == published.input.document
    calls = list(every_call(scenario))
    assert calls == list(every_call(published))
    for tool, arguments in calls:
        first, second = scenario.call(tool, arguments), published.call(tool, arguments)
        if tool == "overview":
            assert _without_provenance(to_model(first)) == _without_provenance(to_model(second))
            assert _without_provenance(_local(scenario, first)) == _without_provenance(
                _local(published, second)
            )
        else:
            assert to_model(first) == to_model(second), (tool, arguments)
            assert _local(scenario, first) == _local(published, second), (tool, arguments)


def test_the_overview_says_where_the_report_came_from(inputs) -> None:
    rows = {}
    for kind in KINDS:
        analyst = Analyst(inputs.open("demo", kind))
        (rows[kind],) = [r for r in analyst.call("overview").rows if r.get("provenance")]
        assert analyst.input.note
    assert rows["scenario"]["input_kind"] == "scenario"
    assert rows["scenario"]["consistency"] == "run_in_memory"
    assert rows["scenario"]["evidence_opened"] is True
    assert rows["scenario"]["implementation_version"] is None
    assert rows["published"]["input_kind"] == "published_run"
    assert rows["published"]["consistency"] == "files_consistent_not_authenticated"
    assert rows["published"]["evidence_opened"] is False
    published = Analyst(inputs.open("demo", "published"))
    assert "consistency, not authenticity" in published.input.note
    assert "not opened" in published.input.note


# --- Facts and evidence ------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("source", SOURCES)
def test_every_fact_is_well_formed_and_every_reference_resolves(inputs, source, kind) -> None:
    analyst = Analyst(inputs.open(source, kind))
    document = analyst.input.document
    results = every_result(analyst)
    for result in results:
        for fact in result.facts:
            assert fact.evidence, fact
            if fact.value is None:
                assert fact.reason is not None, fact
            else:
                assert fact.reason is None, fact
            if fact.kind in NUMERIC_KINDS and fact.value is not None:
                # Plain decimal text, never an exponent or a rounded form.
                assert fullmatch(r"-?\d+(\.\d+)?", fact.value), fact
            for operand in fact.operands:
                assert analyst.facts.get(operand) is not None
        for fact_id in _ids(result.rows, FactId):
            assert any(f.id == fact_id for f in result.facts), (result.tool, fact_id)
    for _evidence_id, reference in analyst.evidence:
        resolve_evidence(document, reference)


def _ids(value: Any, kind: type) -> list[Any]:
    if isinstance(value, kind):
        return [value]
    if isinstance(value, dict):
        return [i for item in value.values() for i in _ids(item, kind)]
    if isinstance(value, list | tuple):
        return [i for item in value for i in _ids(item, kind)]
    return []


def test_amounts_are_the_report_text_exactly(inputs) -> None:
    analyst = Analyst(inputs.open("delivered-cur-export", "published"))
    facts = {f.measure: f for f in analyst.call("financial_summary").facts}
    assert facts["variance_amount"].value == "0.0000000003"
    assert facts["variance_percent"].value == "0.00000005"
    assert facts["variance_label"].value == "nonzero_within_tolerance"
    assert facts["actual_usage_cost"].value == "0.6000000003"


def test_the_same_fact_keeps_its_id_across_calls_and_tools(inputs) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    first = analyst.call("financial_summary")
    again = analyst.call("financial_summary")
    assert [f.id for f in first.facts] == [f.id for f in again.facts]
    (r7,) = [h for h, k, v in analyst.handles.items() if k == "request" and v == "R7"]
    detail = {f.measure: f for f in analyst.call("request_detail", {"request": r7}).facts}
    owner = {f.measure: f for f in analyst.call("ownership", {"request": r7}).facts}
    assert detail["ownership_status"] is owner["ownership_status"]
    usage = [f for f in analyst.call("overview").facts if f.measure == "usage_complete"]
    completeness = [
        f for f in analyst.call("source_completeness").facts if f.measure == "usage_complete"
    ]
    assert usage == completeness


def test_request_handles_are_the_report_labels(inputs) -> None:
    for source in SOURCES:
        analyst = Analyst(inputs.open(source, "published"))
        for handle, kind, value in analyst.handles.items():
            if kind == "request":
                assert handle == value


def test_engine_and_calculated_facts_are_told_apart(inputs) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    origins = {
        f.measure: f.origin
        for tool in ("financial_summary", "revision_difference", "allocation")
        for f in analyst.call(tool).facts
    }
    assert origins["variance_amount"] == "engine"
    assert origins["variance_label"] == "fact-relation-v1"
    assert origins["bill_difference"] == "billing-revision-difference-v1"
    assert origins["unallocated_positive_total"] == "unallocated-sign-split-v1"
    assert origins["owner_total"] == "engine"
    gateway = Analyst(inputs.open("gateway-disagrees-bill-matches", "scenario"))
    (difference,) = [
        f for f in gateway.call("discrepancies").facts if f.measure == "source_difference"
    ]
    assert difference.origin == "token-difference-v1"
    gateway_side, provider_side = (gateway.facts.get(i) for i in difference.operands)
    assert (gateway_side.qualifier, provider_side.qualifier) == ("gateway", "cloud_invocation_log")
    assert int(gateway_side.value) - int(provider_side.value) == int(difference.value) == -2000


# --- Unknowns, signs and statuses --------------------------------------------------------


def test_without_a_bill_every_billed_figure_is_unknown_never_zero(inputs) -> None:
    analyst = Analyst(inputs.open("demo:no-bill", "published"))
    for result in every_result(analyst):
        for fact in result.facts:
            if (
                fact.basis in ("billed_charge", "policy_allocation")
                and fact.measure != "line_amount"
            ):
                assert fact.value is None, fact
                assert fact.reason == "no_complete_bill", fact
    summary = analyst.call("financial_summary")
    assert (summary.status, summary.reason) == ("unavailable", "no_complete_bill")
    line = next(h for h, k, _ in analyst.handles.items() if k == "line")
    refused = analyst.call("allocation_line", {"line": line})
    assert (refused.status, refused.reason) == ("unavailable", "no_complete_bill")


def test_signed_amounts_keep_their_sign(inputs) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    facts = analyst.call("allocation").facts
    by = {(f.measure, str(f.subject)): f for f in facts}
    assert Decimal(by["unallocated_total", "allocation"].value) == Decimal("-0.793999")
    assert Decimal(by["unallocated_negative_total", "allocation"].value) == Decimal("-1.00")
    negative = [f for f in facts if f.measure == "line_amount" and f.value.startswith("-")]
    assert [f.value for f in negative] == ["-1.0000000000"]


def test_the_three_statuses_stay_separate(inputs) -> None:
    analyst = Analyst(inputs.open("ownership-conflict", "scenario"))
    facts = {f.measure: f for f in analyst.call("overview").facts}
    assert facts["financial_review"].value == "not_required"
    assert facts["conflict_count"].value == "1"
    assert facts["every_line_fully_allocated"].value == "false"
    assert {facts[m].subject for m in ("financial_review", "conflict_count")} == {
        "run",
        "ownership",
    }
    assert facts["every_line_fully_allocated"].subject == "allocation"


def test_the_default_difference_is_against_the_bill_actually_replaced(inputs) -> None:
    analyst = Analyst(inputs.open("demo:bypassed", "scenario"))
    default = analyst.call("revision_difference")
    assert (default.status, default.reason) == ("unavailable", "no_previous_revision")
    provisional = analyst.handles.find("revision", "cur-2026-10-provisional")
    explicit = analyst.call("revision_difference", {"earlier": provisional})
    assert (explicit.status, explicit.reason) == ("unavailable", "revision_not_applied")


def test_bills_on_different_bases_keep_totals_without_a_difference(inputs) -> None:
    # The delivered and synthetic profiles never share a basis within one example, so the
    # refusal is shown on the delivered example with one revision's stated basis changed.
    analyst = Analyst(inputs.open("delivered-cur-export", "scenario"))
    revisions = analyst.input.document["billing"]["revisions"]
    altered = copy.deepcopy(analyst.input.document)
    altered["billing"]["revisions"][0]["cost_basis"] = "unblended_cost"
    other = Analyst(type(analyst.input)(**{**vars(analyst.input), "document": altered}))
    result = other.call("revision_difference")
    assert (result.status, result.reason) == ("ok", "basis_differs")
    totals = {str(f.subject): f for f in result.facts if f.measure == "bill_total"}
    assert len(totals) == 2 and all(f.value is not None for f in totals.values())
    (difference,) = [f for f in result.facts if f.measure == "bill_difference"]
    assert (difference.value, difference.reason) == (None, "basis_differs")
    assert all(f.value is None for f in result.facts if f.measure.endswith("_change"))
    assert revisions[0]["cost_basis"] == "net_unblended_cost"


# --- Comparisons -------------------------------------------------------------------------


def test_comparisons_need_compatible_known_values(inputs) -> None:
    analyst = Analyst(inputs.open("delivered-cur-export", "scenario"))
    difference = analyst.call("revision_difference").facts
    totals = [f for f in difference if f.measure == "bill_total"]
    earlier, later = sorted(totals, key=lambda f: Decimal(f.value))
    assert (
        analyst.call("compare_facts", {"left": earlier.id, "right": later.id}).facts[0].value
        == "less"
    )
    same = analyst.call("compare_facts", {"left": later.id, "right": later.id})
    assert same.facts[0].value == "equal"
    summary = {f.measure: f for f in analyst.call("financial_summary").facts}
    refusals = {
        "different_measure": (summary["actual_usage_cost"], summary["estimated_usage_cost"]),
        "not_a_quantity": (summary["comparison_status"], summary["comparison_status"]),
    }
    for reason, pair in refusals.items():
        result = analyst.call("compare_facts", {"left": pair[0].id, "right": pair[1].id})
        assert (result.status, result.reason) == ("invalid_argument", reason)
    missing = analyst.call("compare_facts", {"left": "F999999", "right": later.id})
    assert (missing.status, missing.reason) == ("not_found", "unknown_fact")


def test_an_unknown_value_is_never_ordered(inputs) -> None:
    analyst = Analyst(inputs.open("missing-price", "scenario"))
    r2 = analyst.handles.find("request", "R2")
    r1 = analyst.handles.find("request", "R1")
    unknown = {f.measure: f for f in analyst.call("request_detail", {"request": r2}).facts}
    known = {f.measure: f for f in analyst.call("request_detail", {"request": r1}).facts}
    result = analyst.call(
        "compare_facts",
        {"left": known["estimate_total"].id, "right": unknown["estimate_total"].id},
    )
    assert (result.status, result.reason) == ("unavailable", "unknown_value")


def test_values_of_different_units_or_bases_are_not_ordered(inputs) -> None:
    # No example states one measure in two units or on two bases, so the facts are made
    # here: the same measure of the same subject, differing only in unit or in basis.
    analyst = Analyst(inputs.open("demo", "scenario"))
    evidence = analyst.call("overview").facts[0].evidence
    unowned = code("unowned", SUBJECTS)

    def made(qualifier: str, unit: str, basis: str) -> Any:
        return analyst.facts.add(
            measure="basis_weight",
            subject=unowned,
            qualifier=code(qualifier, ["first", "second", "third"]),
            value="5",
            kind=ValueKind.COUNT,
            unit=code(unit, UNITS),
            basis=basis,
            evidence=evidence,
        )

    first = made("first", "requests", "count")
    other_unit = made("second", "tokens", "count")
    other_basis = made("third", "requests", "declared")
    result = analyst.call("compare_facts", {"left": first.id, "right": other_unit.id})
    assert (result.status, result.reason) == ("invalid_argument", "different_unit")
    result = analyst.call("compare_facts", {"left": first.id, "right": other_basis.id})
    assert (result.status, result.reason) == ("invalid_argument", "different_basis")


def test_ordering_ignores_the_ambient_decimal_context(inputs) -> None:
    analyst = Analyst(inputs.open("delivered-cur-export", "scenario"))
    with localcontext() as context:
        context.prec = 1
        facts = {f.measure: f for f in analyst.call("financial_summary").facts}
        totals = [f for f in analyst.call("revision_difference").facts if f.measure == "bill_total"]
        relation = analyst.call("compare_facts", {"left": totals[1].id, "right": totals[0].id})
    assert facts["variance_label"].value == "nonzero_within_tolerance"
    assert relation.facts[0].value == "greater"


# --- Arguments and pagination ------------------------------------------------------------


def test_wrong_calls_are_results_not_errors(inputs) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    r7 = analyst.handles.find("request", "R7")
    revision = analyst.handles.find("revision", "cur-2026-10-final")
    fresh = Analyst(inputs.open("demo", "scenario"))
    result = fresh.call("compare_facts", {"left": "F1", "right": "F2"})
    assert (result.status, result.reason) == ("not_found", "unknown_fact")
    cases = [
        (("forecast", {}), ("invalid_argument", "unknown_tool")),
        (("overview", {"verbose": "yes"}), ("invalid_argument", "unknown_argument")),
        (("request_detail", {}), ("invalid_argument", "missing_argument")),
        (("request_detail", {"request": revision}), ("invalid_argument", "wrong_kind")),
        (("request_detail", {"request": "R99"}), ("not_found", "unknown_handle")),
        (
            ("request_detail", {"request": "support-assistant"}),
            ("invalid_argument", "invalid_value"),
        ),
        (("request_detail", {"request": 7}), ("invalid_argument", "invalid_value")),
        (("ownership", {"status": "resolved"}), ("invalid_argument", "invalid_value")),
        (("ownership", {"after": "page 2"}), ("invalid_argument", "invalid_token")),
        (("ownership", {"after": "rows:500"}), ("invalid_argument", "invalid_token")),
        (("find", {"text": "  "}), ("invalid_argument", "invalid_value")),
        (("compare_facts", {"left": "F1"}), ("invalid_argument", "missing_argument")),
        (
            ("allocation", {"owner": analyst.handles.find("application", "contract-analyzer")}),
            ("ok", None),
        ),
        (("ownership", {"request": r7, "status": "unattributed"}), ("ok", None)),
    ]
    for (tool, arguments), expected in cases:
        result = analyst.call(tool, arguments)
        assert (result.status, result.reason) == expected, (tool, arguments)
        to_model(result)
    unknown = analyst.call("forecast", {})
    assert unknown.tool is None and not unknown.facts and not unknown.rows


def test_an_owner_without_allocated_amounts_is_not_found(inputs) -> None:
    analyst = Analyst(inputs.open("ownership-conflict", "scenario"))
    owner = analyst.handles.find("application", "research-assistant")
    result = analyst.call("allocation", {"owner": owner})
    assert (result.status, result.reason) == ("not_found", "owner_not_in_allocation")


@pytest.mark.parametrize("tool", ["ownership", "allocation", "revision_difference", "find"])
def test_long_lists_are_paged_without_losing_rows(inputs, tool: str) -> None:
    source = inputs.open("demo", "scenario")
    arguments = {"text": "own-"} if tool == "find" else {}
    whole = Analyst(source).call(tool, arguments)
    assert whole.next is None and len(whole.rows) == whole.row_count > 2
    paged = Analyst(source, page_size=2)
    rows, after, pages = [], None, 0
    while True:
        result = paged.call(tool, {**arguments, **({"after": after} if after else {})})
        assert result.status == "ok" and result.row_count == whole.row_count
        assert len(result.rows) <= 2
        shown = set(_ids(result.rows, FactId))
        listed = {f.id for f in result.facts}
        assert shown <= listed
        rows += [to_model(result)["rows"]]
        pages += 1
        if result.next is None:
            break
        after = str(result.next)
    assert pages == -(-whole.row_count // 2)
    flat = [row for page in rows for row in page]
    fresh = Analyst(source)
    assert flat == to_model(fresh.call(tool, arguments))["rows"]


def test_an_empty_list_is_a_known_zero(inputs) -> None:
    analyst = Analyst(inputs.open("correction-after-final", "scenario"))
    result = analyst.call("discrepancies")
    assert (result.status, result.row_count, result.rows) == ("ok", 0, ())
    counts = {f.measure: f.value for f in result.facts}
    assert counts["discrepancy_count"] == "0"


# --- Isolation ---------------------------------------------------------------------------


def _report_text(document: Any) -> set[str]:
    """Every text value in a report that is not a code, a number, a currency or a moment.

    Request labels are left out: the program writes them, not the evidence, and the analyst
    uses each label as its request's handle.
    """
    found: set[str] = set()
    labels = {row["label"] for row in document["requests"]}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            # Member names belong to the report format, not to the report's content.
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            if is_code(value) or value in labels:
                return
            if fullmatch(r"-?\d+(\.\d+)?|[A-Z]{3}|\d{4}-\d\d-\d\dT[\d:.]+([+-]\d\d:\d\d|Z)", value):
                return
            found.add(value)

    walk(document)
    return found


@pytest.mark.parametrize("source", SOURCES)
def test_no_report_text_reaches_the_model_facing_results(inputs, source: str) -> None:
    analyst = Analyst(inputs.open(source, "published"))
    forbidden = _report_text(analyst.input.document)
    long = [text for text in forbidden if len(text) >= 8]
    assert forbidden
    for result in every_result(analyst):
        for value in _values(to_model(result)):
            assert value not in forbidden, (result.tool, value)
            # A code is this version's own text, so only other values are searched.
            if not is_code(value):
                assert not any(text in value for text in long), (result.tool, value)


def _values(value: Any) -> list[str]:
    """Every string value, leaving out member names, which the analyst defines."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _values(item)]
    if isinstance(value, list):
        return [s for item in value for s in _values(item)]
    return []


def test_report_text_stays_available_locally(inputs) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    found = analyst.call("find", {"text": "contract-analyzer"})
    kinds = {str(row["kind"]) for row in found.rows if row["match"] == "equal"}
    assert kinds == {"application"}
    handle = next(row["handle"] for row in found.rows if row["match"] == "equal")
    assert analyst.lookup(handle) == ("application", "contract-analyzer")
    by_request_id = analyst.call("find", {"text": "3f9a1c52-6b1e-4d0a-9c11-000000000007"})
    assert [(str(r["handle"]), str(r["match"])) for r in by_request_id.rows] == [("R7", "equal")]
    facts = analyst.call("financial_summary").facts
    evidence = analyst.evidence_reference(facts[0].evidence[0])
    assert evidence.describe()["kind"] == "report_section"


def test_a_model_never_receives_plain_text() -> None:
    result = ToolResult(tool=None, status="ok", rows=({"line": "support-assistant"},))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        to_model(result)


# --- Reading only ------------------------------------------------------------------------


def _digests(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("kind", KINDS)
def test_tools_only_read_their_input(inputs, kind: str) -> None:
    source = "demo:stale"
    directory = inputs.directory(source) if kind == "scenario" else inputs.published(source)
    before = _digests(directory)
    report = inputs.open(source, kind)
    document = copy.deepcopy(report.document)
    analyst = Analyst(report)

    def refuse(*args: object, **kwargs: object) -> Any:
        raise AssertionError("a tool opened a file")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "open", refuse)
        patch.setattr(io, "open", refuse)
        patch.setattr(Path, "open", refuse)
        results = every_result(analyst)
    assert results
    assert report.document == document
    assert _digests(directory) == before
