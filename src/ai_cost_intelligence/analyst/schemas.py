"""The calls a model may make, described as plain JSON Schema, and a checker for them.

There are two kinds of call. The twelve analytical tools read the report, return facts, and
count against a question's tool-call limit, invalid calls included. The two control calls,
`submit_answer` and `ask_clarification`, read nothing and do not count as tool calls; each
must be the only call in its response. A response that mixes a control call with any other
call is `mixed_control_call`.

Descriptions are fixed text, so no report-derived text reaches a model through a schema.
The checker covers the part of JSON Schema these schemas use, and reports a path made only
of member names the schema defines and list positions, never of a name the model wrote.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from re import fullmatch
from typing import Any

from ai_cost_intelligence.analyst.facts import AMOUNT_BASES, BASES, MEASURES, PREFIXES
from ai_cost_intelligence.analyst.tools import _PARAMETERS, TOOLS

__all__ = [
    "ANALYTICAL_TOOLS",
    "ASK_CLARIFICATION",
    "CONTROL_CALLS",
    "STATUS_KINDS",
    "SUBMIT_ANSWER",
    "UNSUPPORTED_REQUESTS",
    "CallKind",
    "ToolSchema",
    "check_arguments",
    "classify_calls",
    "schema_of",
    "tool_schemas",
]

ANALYTICAL_TOOLS = TOOLS
SUBMIT_ANSWER = "submit_answer"
ASK_CLARIFICATION = "ask_clarification"
CONTROL_CALLS = (SUBMIT_ANSWER, ASK_CLARIFICATION)

STATUS_KINDS = ("financial_review", "ownership", "allocation")
UNSUPPORTED_REQUESTS = (
    "forecast",
    "change_data",
    "unapproved_calculation",
    "causal_explanation",
    "outside_report",
)
MAX_STATEMENTS = 40
MAX_PROSE = 2000
MAX_CLARIFICATION = 500


class CallKind(StrEnum):
    NONE = "none"
    ANALYTICAL = "analytical"
    SUBMIT_ANSWER = "submit_answer"
    ASK_CLARIFICATION = "ask_clarification"
    MIXED_CONTROL_CALL = "mixed_control_call"


def classify_calls(names: Sequence[str]) -> CallKind:
    """What one model response asks for, from the names of the calls it makes."""
    if not names:
        return CallKind.NONE
    controls = [name for name in names if name in CONTROL_CALLS]
    if not controls:
        return CallKind.ANALYTICAL
    if len(names) > 1:
        return CallKind.MIXED_CONTROL_CALL
    return CallKind(controls[0])


@dataclass(frozen=True)
class ToolSchema:
    name: str
    description: str
    parameters: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


# --- Shared pieces -----------------------------------------------------------------------

_NUMBER = "[1-9][0-9]{0,8}"
_FACT = {"type": "string", "pattern": f"^F{_NUMBER}$"}
_CODE = {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"}
_HANDLE = {"type": "string", "pattern": f"^[{''.join(sorted(PREFIXES.values()))}]{_NUMBER}$"}
_SUBJECT = {"type": "string", "pattern": f"{_HANDLE['pattern']}|{_CODE['pattern']}"}
_UNIT = {"type": ["string", "null"], "pattern": "^[A-Z]{3}$|^[a-z]+$"}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema, also allowing null. An enum names null too, as JSON Schema requires."""
    nullable = {**schema, "type": [schema["type"], "null"]}
    if "enum" in schema:
        nullable["enum"] = [*schema["enum"], None]
    return nullable


def _object(properties: dict[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _statement(kind: str, properties: dict[str, Any], required: Sequence[str]) -> dict[str, Any]:
    return _object({"type": {"const": kind}, **properties}, ["type", *required])


# --- Analytical tools --------------------------------------------------------------------

_DESCRIPTIONS = {
    "overview": "The input, its scope and period, the three separate statuses (financial "
    "review, ownership, allocation) and the conditions that weaken any reading.",
    "financial_summary": "The period's estimate, usage cost and bill, the comparison and "
    "its variance, the bridge amounts, and the charges behind them, a page at a time.",
    "discrepancies": "Requests whose usage sources disagree, with each field's difference, "
    "and requests that are unresolved, replayed or in conflict.",
    "request_detail": "One request's quantities, consolidation, estimate components and ownership.",
    "billing_history": "Every billing revision in chain order, with its status and amount "
    "basis. Gives no totals.",
    "revision_difference": "Totals of two bills, the later minus the earlier, and changes by "
    "charge type and charge key. Defaults to the active bill and the bill it replaced.",
    "ownership": "Ownership decisions, their mappings and conflicts, optionally for one "
    "request or one status.",
    "allocation": "How the active bill is allocated: totals, owners, reasons, weights and "
    "the unallocated amounts split by sign, optionally for one owner.",
    "allocation_line": "One billing line's allocation rule, outcome, shares and weights.",
    "source_completeness": "Each usage source and billing revision's completeness, "
    "rejected records and exclusions.",
    "compare_facts": "Whether one fact is greater than, less than or equal to another. "
    "Refused for facts of different measures, units, bases or amount bases, and for "
    "unknown values.",
    "find": "Handles whose identifier equals or contains a text from the question.",
}


def _parameter(parameter: Any) -> dict[str, Any]:
    if parameter.kind == "handle":
        prefix = PREFIXES[parameter.detail]
        return {
            "type": "string",
            "pattern": f"^{prefix}{_NUMBER}$",
            "description": f"A {parameter.detail} handle.",
        }
    if parameter.kind == "code":
        return {"type": "string", "enum": sorted(str(value) for value in parameter.detail)}
    if parameter.kind == "token":
        return {
            "type": "string",
            "pattern": f"^rows:{_NUMBER}$",
            "description": "The continuation token a previous page returned as next.",
        }
    if parameter.kind == "fact":
        return {**_FACT, "description": "A fact id returned by an earlier tool result."}
    if parameter.kind == "text":
        return {"type": "string", "minLength": 1, "maxLength": 200}
    raise AssertionError(parameter.kind)


def _analytical(tool: str) -> ToolSchema:
    # The tools read an optional member given as null as not given, so its schema allows
    # null. A required member stays a string, and the tools refuse null for it.
    parameters = _PARAMETERS[tool]
    return ToolSchema(
        tool,
        _DESCRIPTIONS[tool],
        _object(
            {
                name: _parameter(parameter)
                if parameter.required
                else _nullable(_parameter(parameter))
                for name, parameter in parameters.items()
            },
            [name for name, parameter in parameters.items() if parameter.required],
        ),
    )


# --- Control calls -----------------------------------------------------------------------

_STATEMENTS = [
    _statement(
        "value",
        {
            "fact": _FACT,
            "subject": _SUBJECT,
            "measure": {"type": "string", "enum": sorted(MEASURES)},
            "qualifier": _nullable(_SUBJECT),
            "unit": _UNIT,
            "basis": {"type": "string", "enum": sorted(BASES)},
            "amount_basis": {"type": ["string", "null"], "enum": [*sorted(AMOUNT_BASES), None]},
        },
        ["fact", "subject", "measure", "qualifier", "unit", "basis", "amount_basis"],
    ),
    _statement(
        "unknown",
        {
            "fact": _FACT,
            "subject": _SUBJECT,
            "measure": {"type": "string", "enum": sorted(MEASURES)},
            "qualifier": _nullable(_SUBJECT),
            "reason": _CODE,
        },
        ["fact", "subject", "measure", "qualifier", "reason"],
    ),
    _statement(
        "difference",
        {"fact": _FACT, "minuend": _FACT, "subtrahend": _FACT},
        ["fact", "minuend", "subtrahend"],
    ),
    _statement(
        "comparison",
        {
            "fact": _FACT,
            "left": _FACT,
            "relation": {"type": "string", "enum": ["equal", "greater", "less"]},
            "right": _FACT,
        },
        ["fact", "left", "relation", "right"],
    ),
    _statement(
        "status",
        {
            "fact": _FACT,
            "kind": {"type": "string", "enum": list(STATUS_KINDS)},
            "code": _CODE,
        },
        ["fact", "kind", "code"],
    ),
    _statement(
        "unsupported",
        {
            "request": {"type": "string", "enum": list(UNSUPPORTED_REQUESTS)},
            "closest": {"type": "array", "items": _FACT, "maxItems": 10},
        },
        ["request", "closest"],
    ),
]

_SUBMIT = ToolSchema(
    SUBMIT_ANSWER,
    "End the question with an answer. Every figure, unknown, difference, comparison and "
    "status goes in a typed statement that names facts already returned to you; the program "
    "writes the figures. Prose is optional, may refer to statements as [S1], and must hold no "
    "amount, percentage or token figure. Call it alone.",
    _object(
        {
            "statements": {
                "type": "array",
                "items": {"oneOf": _STATEMENTS},
                "minItems": 1,
                "maxItems": MAX_STATEMENTS,
            },
            "prose": {"type": ["string", "null"], "maxLength": MAX_PROSE},
        },
        ["statements"],
    ),
)

_CLARIFY = ToolSchema(
    ASK_CLARIFICATION,
    "Ask the user one question when theirs is ambiguous, optionally naming the handles "
    "they might mean. Call it alone. Their reply continues the same question.",
    _object(
        {
            "question": {"type": "string", "minLength": 1, "maxLength": MAX_CLARIFICATION},
            "options": {"type": "array", "items": _HANDLE, "maxItems": 10},
        },
        ["question"],
    ),
)


def tool_schemas() -> tuple[ToolSchema, ...]:
    """Every call a model may make: the analytical tools, then the two control calls."""
    return (*(_analytical(tool) for tool in ANALYTICAL_TOOLS), _SUBMIT, _CLARIFY)


def schema_of(name: str) -> ToolSchema | None:
    for schema in tool_schemas():
        if schema.name == name:
            return schema
    return None


# --- Checking arguments ------------------------------------------------------------------

_JSON_TYPES = {
    "object": lambda v: isinstance(v, Mapping),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: type(v) is int,
    "boolean": lambda v: type(v) is bool,
    "null": lambda v: v is None,
}


def check_arguments(schema: Mapping[str, Any], value: Any) -> list[tuple[str, str]]:
    """Every way the value breaks the schema, as (path, code) pairs. Empty when it fits."""
    problems: list[tuple[str, str]] = []
    _check(schema, value, "", problems)
    return problems


def _check(schema: Mapping[str, Any], value: Any, path: str, out: list[tuple[str, str]]) -> None:
    if "oneOf" in schema:
        _check_one_of(schema["oneOf"], value, path, out)
        return
    if "const" in schema and value != schema["const"]:
        out.append((path, "invalid_value"))
        return
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(_JSON_TYPES[kind](value) for kind in kinds):
            out.append((path, "invalid_type"))
            return
    if value is None:
        return
    if "enum" in schema and value not in schema["enum"]:
        out.append((path, "invalid_value"))
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            out.append((path, "too_short"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append((path, "too_long"))
        if "pattern" in schema and not fullmatch(schema["pattern"], value):
            out.append((path, "invalid_value"))
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            out.append((path, "too_few"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append((path, "too_many"))
            return
        for index, item in enumerate(value):
            _check(schema.get("items", {}), item, f"{path}/{index}", out)
    if isinstance(value, Mapping):
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and any(
            not isinstance(name, str) or name not in properties for name in value
        ):
            # The unknown name is the model's text, so only its parent is reported.
            out.append((path, "unknown_member"))
        for name in schema.get("required", ()):
            if name not in value:
                out.append((f"{path}/{name}", "missing_member"))
        for name, member in properties.items():
            if name in value:
                _check(member, value[name], f"{path}/{name}", out)


def _check_one_of(choices: Sequence[Mapping[str, Any]], value: Any, path: str, out: list) -> None:
    # Statements name their form in `type`, so the matching form's problems are reported.
    if isinstance(value, Mapping):
        for choice in choices:
            if choice.get("properties", {}).get("type", {}).get("const") == value.get("type"):
                _check(choice, value, path, out)
                return
    out.append((f"{path}/type" if isinstance(value, Mapping) else path, "no_matching_form"))
