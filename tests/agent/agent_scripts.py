"""Scripts for the scripted model: reading what it was sent, and playing a case.

A script reads tool results only from the messages it was sent, as a model would, and
cites only facts it found there. To play an evaluation case it is told which calls to make
and which facts to state; the fact ids it cites come from the results it receives.
"""

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage
from test_cases import _arguments, _load, _match, _run

from ai_cost_intelligence.analyst.agent.scripted import call, respond
from ai_cost_intelligence.analyst.answer import DIFFERENCES, STATUS_MEASURES
from ai_cost_intelligence.analyst.facts import Fact
from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.tools import Analyst

_KIND_OF = {measure: kind for kind, measures in STATUS_MEASURES.items() for measure in measures}
UNSUPPORTED = {
    "Changing ownership": "change_data",
    "Forecasting": "forecast",
    "A percentage of the bill": "unapproved_calculation",
}


def received(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """Every tool result the model was sent, parsed."""
    return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage)]


def facts_received(messages: list[BaseMessage]) -> dict[str, dict[str, Any]]:
    return {f["id"]: f for result in received(messages) for f in result.get("facts", [])}


def find_fact(messages: list[BaseMessage], measure: str, **where: Any) -> dict[str, Any]:
    found = [
        f
        for f in facts_received(messages).values()
        if f["measure"] == measure and all(f[k] == v for k, v in where.items())
    ]
    assert len(found) == 1, (measure, where, len(found))
    return found[0]


def system_text(messages: list[BaseMessage]) -> str:
    assert isinstance(messages[0], SystemMessage)
    return str(messages[0].content)


def value(fact: dict[str, Any], **changed: Any) -> dict[str, Any]:
    statement = {"type": "value", "fact": fact["id"]}
    for name in ("subject", "measure", "qualifier", "unit", "basis", "amount_basis"):
        statement[name] = fact[name]
    return {**statement, **changed}


def statement_of(fact: dict[str, Any]) -> dict[str, Any]:
    """The statement a careful model makes about a fact it received."""
    if fact["value"] is None:
        return {
            "type": "unknown",
            "fact": fact["id"],
            **{k: fact[k] for k in ("subject", "measure", "qualifier", "reason")},
        }
    if fact["measure"] in _KIND_OF:
        kind = _KIND_OF[fact["measure"]]
        return {"type": "status", "fact": fact["id"], "kind": kind, "code": fact["value"]}
    if fact["measure"] == "relation":
        left, right = fact["operands"]
        return {
            "type": "comparison",
            "fact": fact["id"],
            "left": left,
            "relation": fact["value"],
            "right": right,
        }
    if fact["measure"] in DIFFERENCES and len(fact["operands"]) == 2:
        first, second = fact["operands"]
        return {"type": "difference", "fact": fact["id"], "minuend": first, "subtrahend": second}
    return value(fact)


def submit(*statements: dict[str, Any], prose: str | None = None, **options: Any):
    arguments: dict[str, Any] = {"statements": list(statements)}
    if prose is not None:
        arguments["prose"] = prose
    return respond(call("submit_answer", arguments), **options)


class CasePlay:
    """An evaluation case as a model would play it: its calls, then its answer.

    Independent calls go out together in one response; a call that needs a fact from an
    earlier call waits for that call's result. The facts to state are found by their ids
    in the results the model received.
    """

    def __init__(self, path: Path, analyst: Analyst) -> None:
        self.case = _load(path)
        # The same calls in the same order give the same handles and fact ids, so a
        # reference analyst tells the script which ids to look for in what it receives.
        results = _run(analyst, self.case)
        self.calls = []
        for index, spec in enumerate(self.case["calls"]):
            arguments = _arguments(analyst, results[:index], spec.get("arguments", {}))
            self.calls.append((spec["tool"], json.loads(json.dumps(arguments))))
        self.batches = self._batches()
        self.required: list[Fact] = []
        for reference in self.case["answer"]["required_facts"]:
            number, position = (int(part) for part in reference.split("."))
            spec = self.case["calls"][number]["facts"][position]
            self.required.append(_match(results[number], analyst, spec))

    def _batches(self) -> list[list[int]]:
        batches: list[list[int]] = [[]]
        for index, spec in enumerate(self.case["calls"]):
            needs = {
                value["fact"]["call"]
                for value in spec.get("arguments", {}).values()
                if isinstance(value, dict) and "fact" in value
            }
            if needs & set(batches[-1]):
                batches.append([])
            batches[-1].append(index)
        return batches

    def calling(self) -> list[Any]:
        return [respond(*(call(*self.calls[i]) for i in batch)) for batch in self.batches]

    def statements(self, messages: list[BaseMessage]) -> list[dict[str, Any]]:
        got = facts_received(messages)
        missing = [str(f.id) for f in self.required if str(f.id) not in got]
        assert not missing, f"the model never received {missing}"
        statements = [statement_of(got[str(f.id)]) for f in self.required]
        for request in self.case["answer"].get("unsupported", []):
            statements.append(
                {"type": "unsupported", "request": UNSUPPORTED[request], "closest": []}
            )
        return statements

    def answering(self, prose: str | None = None):
        return lambda messages: submit(*self.statements(messages), prose=prose)


def load_case(path: Path) -> dict[str, Any]:
    return _load(path)


def play(inputs, path: Path, kind: str) -> CasePlay:
    """A case's play, worked out on a reference analyst over the same input."""
    source = _load(path)["source"]
    return CasePlay(path, Analyst(inputs.open(source, kind), page_bytes=LIMITS.result_bytes))
