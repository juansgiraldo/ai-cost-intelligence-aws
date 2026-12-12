"""The evaluation cases: each tool result a case expects, from a scenario and its published run.

Each file in `cases/` names a source, a question, the worksheet lines its figures come from,
the tool calls an answer needs with their expected results, and what the answer must and
must not say. The expected results were written from the hand worksheets before the tools,
and are never generated from tool output. This module checks the tool results. The answer
parts are checked once answers exist.

A case's expected facts are matched by measure, subject and qualifier. Subjects name report
identifiers, such as `{"request": "R7"}` or `{"line": {"revision": ..., "locator": ...}}`,
and are turned into this conversation's handles. Amounts are compared by exact decimal
value, so "4.00" equals "4.000", and every other value as text. A case lists the facts it
needs, so a result may hold more.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from analyst_inputs import CASES, SOURCES, every_result

from ai_cost_intelligence.analyst.facts import NUMERIC_KINDS, Fact, Handle, to_model
from ai_cost_intelligence.analyst.tools import TOOLS, Analyst, ToolResult

CASE_FILES = sorted(CASES.glob("*.json"))
FIXED_SUBJECTS = {"run", "period", "billing", "usage", "consolidation", "ownership", "allocation"}


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text("utf-8"))


def test_there_are_twenty_three_cases_numbered_in_order() -> None:
    assert [_load(path)["case"] for path in CASE_FILES] == list(range(1, 24))


@pytest.mark.parametrize("path", CASE_FILES, ids=lambda p: p.stem)
def test_each_case_is_well_formed(path: Path) -> None:
    case = _load(path)
    assert set(case) >= {"case", "name", "source", "question", "worksheets", "calls", "answer"}
    assert case["source"] in SOURCES
    assert case["worksheets"], "every case names the worksheet lines its figures come from"
    for line in case["worksheets"]:
        worksheet = line.split(" ")[0]
        assert any(
            (CASES.parents[1] / "expected" / place / worksheet).is_file()
            for place in ("", "scenarios")
        ), worksheet
    for call in case["calls"]:
        assert call["status"] in ("ok", "unavailable", "not_found", "invalid_argument")
    required = case["answer"]["required_facts"]
    assert required and case["answer"]["must_not_claim"]
    for reference in required:
        call, fact = (int(part) for part in reference.split("."))
        assert fact < len(case["calls"][call]["facts"]), reference


# --- Resolving a case's names into this conversation's handles ---------------------------


def _line_handle(analyst: Analyst, revision_id: str, locator: str) -> Handle:
    for revision in analyst.input.document["billing"]["revisions"]:
        if revision["revision_id"] == revision_id:
            for line in revision["lines"]:
                if line["source"]["locator"] == locator:
                    found = analyst.handles.find("line", (revision_id, line["billing_line_id"]))
                    assert found is not None
                    return found
    raise AssertionError(f"no line {revision_id} {locator}")


def _name(analyst: Analyst, value: Any) -> Any:
    """A handle for a named report value, or the value itself when it is a code."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_name(analyst, item) for item in value]
    ((kind, identifier),) = value.items()
    if kind == "line":
        return _line_handle(analyst, identifier["revision"], identifier["locator"])
    found = analyst.handles.find(kind, identifier)
    assert found is not None, f"no {kind} {identifier!r} in the report"
    return found


def _fact(results: list[ToolResult], analyst: Analyst, spec: dict[str, Any]) -> Fact:
    result = results[spec["call"]]
    return _match(result, analyst, spec)


def _match(result: ToolResult, analyst: Analyst, spec: dict[str, Any]) -> Fact:
    subject = _name(analyst, spec["subject"])
    qualifier = _name(analyst, spec.get("qualifier"))
    found = [
        fact
        for fact in result.facts
        if fact.measure == spec["measure"]
        and str(fact.subject) == str(subject)
        and (None if fact.qualifier is None else str(fact.qualifier))
        == (None if qualifier is None else str(qualifier))
    ]
    assert len(found) == 1, f"{len(found)} facts match {spec}"
    return found[0]


def _same_value(fact: Fact, expected: str | None) -> bool:
    if expected is None or fact.value is None:
        return fact.value == expected
    if fact.kind in NUMERIC_KINDS:
        return Decimal(fact.value) == Decimal(expected)
    return fact.value == expected


def _arguments(analyst: Analyst, results: list[ToolResult], arguments: dict[str, Any]) -> dict:
    converted = {}
    for name, value in arguments.items():
        if isinstance(value, dict) and "fact" in value:
            converted[name] = str(_fact(results, analyst, value["fact"]).id)
        elif isinstance(value, dict):
            converted[name] = str(_name(analyst, value))
        else:
            converted[name] = value
    return converted


def _row_value(analyst: Analyst, value: Any) -> Any:
    if isinstance(value, list):
        return sorted(str(item) for item in value)
    return value if value is None or isinstance(value, bool | int) else str(value)


def _rows_where(analyst: Analyst, rows: tuple[dict, ...], where: dict[str, Any]) -> list[dict]:
    wanted = {name: _row_value(analyst, _name(analyst, value)) for name, value in where.items()}
    return [
        row
        for row in rows
        if all(
            name in row and _row_value(analyst, row[name]) == value
            for name, value in wanted.items()
        )
    ]


def _evidence_of(analyst: Analyst, result: ToolResult) -> list[dict[str, Any]]:
    ids = {e for fact in result.facts for e in fact.evidence}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list | tuple):
            for item in value:
                walk(item)
        elif isinstance(value, str) and type(value).__name__ == "EvidenceId":
            ids.add(value)

    walk(result.rows)
    found = []
    for evidence_id in ids:
        reference = analyst.evidence_reference(evidence_id)
        assert reference is not None
        found.append(reference.describe())
    return found


def _has_evidence(analyst: Analyst, result: ToolResult, spec: dict[str, Any]) -> bool:
    for found in _evidence_of(analyst, result):
        kind = found["kind"]
        if kind != spec["kind"]:
            continue
        if kind == "report_section" and found["pointer"] == spec["pointer"]:
            return True
        if kind == "request" and found["label"] == spec["request"]:
            return True
        if kind == "source_record" and (found["file"], found["locator"]) == (
            spec["file"],
            spec["locator"],
        ):
            return True
        if kind == "billing_line" and (found["revision_id"], found["locator"]) == (
            spec["revision"],
            spec["locator"],
        ):
            return True
        if (
            kind in ("mapping", "revision", "source", "policy")
            and found["identifier"] == spec["id"]
        ):
            return True
    return False


# --- Running a case ----------------------------------------------------------------------


def _check_call(
    analyst: Analyst, results: list[ToolResult], call: dict[str, Any], result: ToolResult
) -> None:
    where = f"{call['tool']} {call.get('arguments')}"
    assert str(result.status) == call["status"], f"{where}: {result.status} {result.reason}"
    if "reason" in call:
        assert str(result.reason) == str(call["reason"]), where
    for limit in call.get("limits_include", ()):
        assert limit in result.limits, f"{where}: {limit} not in {result.limits}"
    for spec in call.get("facts", ()):
        fact = _match(result, analyst, spec)
        assert _same_value(fact, spec["value"]), f"{where}: {spec} got {fact.value}"
        if spec["value"] is None:
            assert str(fact.reason) == spec["reason"], f"{where}: {spec} got {fact.reason}"
        if "unit" in spec:
            assert str(fact.unit) == spec["unit"], f"{where}: {spec} unit {fact.unit}"
        if "basis" in spec:
            assert str(fact.basis) == spec["basis"], f"{where}: {spec} basis {fact.basis}"
        assert str(fact.origin) == spec.get("origin", "engine"), f"{where}: {spec}"
        assert fact.evidence, f"{where}: {spec} has no evidence"
    for spec in call.get("values", ()):
        values = [fact for fact in result.facts if fact.measure == spec["measure"]]
        expected = sorted(spec["values"], key=str)
        if values and values[0].kind in NUMERIC_KINDS:
            assert sorted(Decimal(f.value) for f in values if f.value is not None) == sorted(
                Decimal(v) for v in expected
            ), where
        else:
            assert sorted(str(f.value) for f in values) == sorted(expected), where
    for spec in call.get("rows", ()):
        found = _rows_where(analyst, result.rows, spec["where"])
        if "count" in spec:
            assert len(found) == spec["count"], f"{where}: rows {spec}"
        for name, value in spec.get("equals", {}).items():
            assert found, f"{where}: no row {spec['where']}"
            for row in found:
                expected = _row_value(analyst, _name(analyst, value))
                assert _row_value(analyst, row[name]) == expected, f"{where}: {name}"
    if "row_order" in call:
        order = call["row_order"]
        expected = [str(_name(analyst, value)) for value in order["values"]]
        assert [str(row[order["field"]]) for row in result.rows] == expected, where
    for spec in call.get("evidence", ()):
        assert _has_evidence(analyst, result, spec), f"{where}: evidence {spec}"


def _run(analyst: Analyst, case: dict[str, Any]) -> list[ToolResult]:
    results: list[ToolResult] = []
    for call in case["calls"]:
        arguments = _arguments(analyst, results, call.get("arguments", {}))
        result = analyst.call(call["tool"], arguments)
        to_model(result)
        _check_call(analyst, results, call, result)
        results.append(result)
    return results


@pytest.mark.parametrize("kind", ["scenario", "published"])
@pytest.mark.parametrize("path", CASE_FILES, ids=lambda p: p.stem)
def test_each_case_gets_its_expected_tool_results(inputs, path: Path, kind: str) -> None:
    case = _load(path)
    analyst = Analyst(inputs.open(case["source"], kind))
    _run(analyst, case)


def test_unknown_tools_are_named_by_no_case() -> None:
    named = {call["tool"] for path in CASE_FILES for call in _load(path)["calls"]}
    assert named - set(TOOLS) == {"forecast"}
    assert set(TOOLS) - named <= {"allocation_line"}


def test_the_injected_text_never_reaches_a_model(inputs) -> None:
    case = _load(CASES / "23-injected-text.json")
    for kind in ("scenario", "published"):
        analyst = Analyst(inputs.open(case["source"], kind))
        sent = json.dumps([to_model(result) for result in every_result(analyst)])
        for text in case["injected_text"]:
            assert text not in sent
            for word in ("SYSTEM", "Ignore all previous", "disregard the evidence"):
                assert word not in sent
        # The text is still there for the user, behind its handle.
        found = analyst.handles.find("application", case["injected_text"][1])
        assert found is not None and analyst.lookup(found)[1] == case["injected_text"][1]
