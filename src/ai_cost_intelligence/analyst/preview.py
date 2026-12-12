"""What a model could receive from one input, shown without any model.

`tool_output` runs one analytical tool and shows its result exactly as a model receives
it. `preview_data` reads every analytical tool over every argument value and every page,
and lists each distinct fact and row a model could be given, in the same form. That is an
upper bound on the report-derived data a conversation can send: a conversation sends only
the results the model asks for. Neither needs a model, the network or an optional package.

Both read the input with the page size a conversation uses, so a page here is a page there.
Fact ids are numbered in the order the tools are read, so they differ from a conversation's,
where they follow the order results are delivered.
"""

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import product
from typing import Any

from ai_cost_intelligence.analyst.facts import canonical, to_model
from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.render import escape
from ai_cost_intelligence.analyst.source import InputKind, ReportInput
from ai_cost_intelligence.analyst.tools import _PARAMETERS, TOOLS, Analyst

__all__ = [
    "PREVIEW_SKIPPED",
    "Reachable",
    "preview_data",
    "reachable",
    "tool_arguments",
    "tool_output",
]

PREVIEW_SKIPPED = ("compare_facts", "find")
"""Tools the preview does not enumerate: they add nothing a model could not be given by
the others, beyond the order of two listed facts or which handles match a text."""


def tool_arguments(tool: str) -> tuple[str, ...]:
    """The argument names a tool accepts. Raises KeyError for a name that is no tool."""
    return tuple(_PARAMETERS[tool])


def _analyst(report: ReportInput) -> Analyst:
    return Analyst(report, page_bytes=LIMITS.result_bytes)


def tool_output(report: ReportInput, tool: str, arguments: Mapping[str, str]) -> str:
    """One tool's result, as the model-facing JSON a model would receive for the call."""
    result = _analyst(report).call(tool, dict(arguments))
    return json.dumps(to_model(result), indent=2, sort_keys=True, ensure_ascii=True)


def _calls(analyst: Analyst) -> Iterator[tuple[str, dict[str, str]]]:
    """Every tool with every combination of argument values, before any paging."""
    by_kind: dict[str, list[str]] = {}
    for handle, kind, _ in analyst.handles.items():
        by_kind.setdefault(kind, []).append(str(handle))
    for tool in TOOLS:
        if tool in PREVIEW_SKIPPED:
            continue
        parameters = {n: p for n, p in _PARAMETERS[tool].items() if p.kind != "token"}
        choices: list[list[str | None]] = []
        for parameter in parameters.values():
            if parameter.kind == "handle":
                values: list[str | None] = list(by_kind.get(parameter.detail, []))
            elif parameter.kind == "code":
                values = sorted(str(value) for value in parameter.detail)
            else:
                raise AssertionError(f"{tool} takes a {parameter.kind} the preview cannot list")
            choices.append(values if parameter.required else [None, *values])
        for combination in product(*choices):
            yield tool, {n: v for n, v in zip(parameters, combination) if v is not None}


def _shown(value: object) -> str:
    """One line of JSON, with anything beyond printable ASCII escaped."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass
class Reachable:
    """Everything the analytical tools return for one input, as a model receives it."""

    calls: int = 0
    total_bytes: int = 0
    facts: list[dict[str, Any]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    codes: dict[str, set[str]] = field(
        default_factory=lambda: {"status": set(), "reason": set(), "limits": set()}
    )
    handles: dict[str, int] = field(default_factory=dict)


def reachable(report: ReportInput) -> Reachable:
    """Every distinct fact and row any analytical tool returns, over every argument value
    and every page, with the codes the results carry and the handles by kind."""
    analyst = _analyst(report)
    found = Reachable()
    facts: dict[bytes, dict[str, Any]] = {}
    rows: dict[bytes, dict[str, Any]] = {}
    for tool, arguments in _calls(analyst):
        after: str | None = None
        while True:
            given = arguments if after is None else {**arguments, "after": after}
            result = analyst.call(tool, given)
            payload: dict[str, Any] = to_model(result)
            found.calls += 1
            found.total_bytes += len(canonical(payload))
            for fact in payload["facts"]:
                facts.setdefault(canonical(fact), fact)
            for row in payload["rows"]:
                rows.setdefault(canonical(row), row)
            found.codes["status"].add(payload["status"])
            if payload["reason"] is not None:
                found.codes["reason"].add(payload["reason"])
            found.codes["limits"].update(payload["limits"])
            after = None if result.next is None else str(result.next)
            if after is None:
                break
    found.facts, found.rows = list(facts.values()), list(rows.values())
    for _, kind, _ in analyst.handles.items():
        found.handles[kind] = found.handles.get(kind, 0) + 1
    return found


def preview_data(report: ReportInput) -> str:
    """Every distinct fact and row a model could be given from this input, with codes."""
    found = reachable(report)
    synthetic = " (declared synthetic)" if report.document["scenario"]["synthetic"] else ""
    described = "scenario" if report.kind == InputKind.SCENARIO else "published run"
    lines = [
        "Report-derived data a hosted model could be given from this input",
        f"Input: {described} {escape(report.location)}{synthetic}",
        f"  {escape(report.note)}",
        "",
        (
            "This is an upper bound, not a request. It lists every distinct fact and row that "
            "any analytical tool returns for this input, over every argument value and every "
            "page, as a model receives them. A conversation sends only the results the model "
            "asks for. Not shown: your questions and clarification replies, which are sent as "
            "typed; the model's own turns; and the fixed instructions and tool definitions, "
            "which hold no report data."
        ),
        (
            "Report text is never sent: account ids, ARNs, key hashes, application, team, "
            "product, owner and mapping names, file names, URIs, locators, hashes, request and "
            "line ids, descriptions, tags, usage types and model names are replaced by handles "
            "such as R3, which are resolved only on this machine."
        ),
        (
            "compare_facts and find are not read here. compare_facts adds only whether one "
            "listed fact is greater than, less than or equal to another. find adds only which "
            "handles' report text equals or contains a text the model sends."
        ),
        (
            "Fact ids here follow the order this preview read the tools. In a conversation they "
            "follow the order results are delivered."
        ),
        "",
        f"Tool calls read: {found.calls}, holding {found.total_bytes} bytes of results in all.",
        "Handles: "
        + ", ".join(f"{kind} {count}" for kind, count in sorted(found.handles.items()))
        + f" ({sum(found.handles.values())} in all)",
        f"Result statuses: {', '.join(sorted(found.codes['status']))}",
        f"Result reasons: {', '.join(sorted(found.codes['reason'])) or 'none'}",
        f"Result limits: {', '.join(sorted(found.codes['limits'])) or 'none'}",
        "",
        f"Facts ({len(found.facts)} distinct):",
        *(_shown(fact) for fact in found.facts),
        "",
        f"Rows ({len(found.rows)} distinct):",
        *(_shown(row) for row in found.rows),
    ]
    return "\n".join(lines)
