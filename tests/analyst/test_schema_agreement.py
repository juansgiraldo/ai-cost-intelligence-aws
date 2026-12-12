"""The model-facing schemas and the tools agree on what a call may hold.

An optional member given as null is read by the tools as not given, so its schema allows
null; a required member given as null is refused by both. Every call the tools accept
fits its schema, and the wrong shapes the schemas refuse are refused by the tools too.
"""

from typing import Any

import pytest
from analyst_inputs import every_call

from ai_cost_intelligence.analyst.facts import to_model
from ai_cost_intelligence.analyst.schemas import check_arguments, schema_of
from ai_cost_intelligence.analyst.tools import _PARAMETERS, TOOLS, Analyst

KINDS = ("scenario", "published")
OPTIONAL = [
    (tool, name)
    for tool, parameters in _PARAMETERS.items()
    for name, parameter in parameters.items()
    if not parameter.required
]
REQUIRED = [
    (tool, name)
    for tool, parameters in _PARAMETERS.items()
    for name, parameter in parameters.items()
    if parameter.required
]


def _schema(tool: str) -> dict[str, Any]:
    schema = schema_of(tool)
    assert schema is not None
    return schema.parameters


def _valid(analyst: Analyst, tool: str) -> dict[str, Any]:
    """A call of the tool that the tools accept, for its required members."""
    if tool == "compare_facts":
        facts = [f for f in to_model(analyst.call("overview"))["facts"]]
        return {"left": facts[0]["id"], "right": facts[0]["id"]}
    return next(arguments for name, arguments in every_call(analyst) if name == tool)


def test_every_member_is_either_optional_or_required() -> None:
    assert len(OPTIONAL) + len(REQUIRED) == sum(len(p) for p in _PARAMETERS.values())
    assert set(_PARAMETERS) == set(TOOLS)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(("tool", "name"), OPTIONAL, ids=lambda v: str(v))
def test_an_optional_null_is_not_given_for_both(inputs, kind: str, tool: str, name: str) -> None:
    analyst = Analyst(inputs.open("demo", kind))
    arguments = _valid(analyst, tool)
    given = {**arguments, name: None}
    assert check_arguments(_schema(tool), given) == []
    assert to_model(analyst.call(tool, given)) == to_model(analyst.call(tool, arguments))
    member = _schema(tool)["properties"][name]
    assert "null" in member["type"]
    if "enum" in member:
        assert None in member["enum"]


@pytest.mark.parametrize(("tool", "name"), REQUIRED, ids=lambda v: str(v))
def test_a_required_null_is_refused_by_both(inputs, tool: str, name: str) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    given = {**_valid(analyst, tool), name: None}
    assert (f"/{name}", "invalid_type") in check_arguments(_schema(tool), given)
    refused = analyst.call(tool, given)
    assert (refused.status, refused.reason) == ("invalid_argument", "missing_argument")
    assert _schema(tool)["properties"][name]["type"] == "string"


@pytest.mark.parametrize("kind", KINDS)
def test_every_call_the_tools_accept_fits_its_schema(inputs, kind: str) -> None:
    analyst = Analyst(inputs.open("demo", kind))
    checked = 0
    for tool, arguments in every_call(analyst):
        result = analyst.call(tool, arguments)
        if result.status != "invalid_argument":
            assert check_arguments(_schema(tool), arguments) == [], (tool, arguments)
            checked += 1
    assert checked > len(TOOLS)


@pytest.mark.parametrize(
    "wrong",
    [1, 1.5, True, ["R1"], {"request": "R1"}, ""],
    ids=["integer", "number", "boolean", "array", "object", "empty"],
)
@pytest.mark.parametrize(("tool", "name"), OPTIONAL + REQUIRED, ids=lambda v: str(v))
def test_a_wrong_value_is_refused_by_both(inputs, tool: str, name: str, wrong: Any) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    given = {**_valid(analyst, tool), name: wrong}
    assert check_arguments(_schema(tool), given), (tool, name, wrong)
    assert analyst.call(tool, given).status == "invalid_argument"


@pytest.mark.parametrize("tool", TOOLS)
def test_an_unknown_member_is_refused_by_both(inputs, tool: str) -> None:
    analyst = Analyst(inputs.open("demo", "scenario"))
    given = {**_valid(analyst, tool), "extra": None}
    assert ("", "unknown_member") in check_arguments(_schema(tool), given)
    refused = analyst.call(tool, given)
    assert (refused.status, refused.reason) == ("invalid_argument", "unknown_argument")
