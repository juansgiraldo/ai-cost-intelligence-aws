"""Run part of a stored conversation in a process of its own, for the session tests.

The test process starts this file with one JSON argument naming the session database, the
thread or the input to start one on, the limits, the scripted model's steps and what to
do: ask, reply or resume. The child runs offline, with the network and tracing blocked as
in the test process, and prints one JSON line saying what happened, including every
network or tracing attempt. It can also die on purpose, part way through a model request
or a tool step, or hold a thread open until told to let go.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE), str(HERE.parent / "analyst")]

from offline import ATTEMPTS, TRACERS, block_everything

block_everything()

from agent_scripts import find_fact, submit, value

from ai_cost_intelligence.analyst.agent.scripted import (
    ScriptedChatModel,
    call,
    respond,
)
from ai_cost_intelligence.analyst.agent.session import (
    resume_session,
    start_session,
)
from ai_cost_intelligence.analyst.agent.state import registry_digests
from ai_cost_intelligence.analyst.agent.store import SessionError
from ai_cost_intelligence.analyst.limits import LIMITS, Limits
from ai_cost_intelligence.analyst.source import open_published_run, open_scenario
from ai_cost_intelligence.analyst.tools import Analyst

DIED = 17


def _variance(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount")))


def _wrong(messages: list) -> Any:
    return submit(value(find_fact(messages, "variance_amount"), unit="tokens"))


def _die(messages: list) -> Any:
    # The process ends while the request is out, as if killed: nothing after it runs.
    os._exit(DIED)


ASK = respond(call("ask_clarification", {"question": "Which bill?", "options": []}))

SCRIPTS: dict[str, list[Any]] = {
    "never": [],
    "variance": [respond(call("financial_summary")), _variance],
    "cite": [_variance],
    "clarify": [respond(call("financial_summary")), ASK],
    "die_in_request": [_die],
    "tools": [
        respond(
            call("financial_summary"),
            call("overview"),
            call("find", {"text": 1.5}),
            call("discrepancies"),
            call("billing_history"),
        ),
        _variance,
    ],
    "budget_first": [respond(call("financial_summary"), call("overview")), _wrong, ASK],
    "budget_second": [respond(call("discrepancies"), call("billing_history")), _wrong, _wrong],
    "three_reads": [respond(call("overview"))] * 3,
}


def _die_after(calls: int) -> None:
    original = Analyst.call
    made = [0]

    def counted(self: Analyst, *args: Any, **kwargs: Any) -> Any:
        made[0] += 1
        if made[0] > calls:
            os._exit(DIED)
        return original(self, *args, **kwargs)

    Analyst.call = counted  # type: ignore[method-assign]


def main(spec: dict[str, Any]) -> dict[str, Any]:
    limits = Limits(**spec["limits"]) if spec.get("limits") else LIMITS
    model = ScriptedChatModel(steps=list(SCRIPTS[spec["script"]]), max_tokens=limits.output_tokens)
    if spec.get("die_after_calls") is not None:
        _die_after(spec["die_after_calls"])
    try:
        if spec.get("thread"):
            agent = resume_session(spec["db"], spec["thread"], model, limits)
        else:
            kind, location = spec["input"]
            report = (open_scenario if kind == "scenario" else open_published_run)(location)
            agent = start_session(spec["db"], report, model, limits)
    except SessionError as error:
        return {"error": error.code}
    if spec.get("hold"):
        print(json.dumps({"ready": agent.thread}), flush=True)
        sys.stdin.readline()
    turns = []
    try:
        for operation, *text in spec.get("ops", []):
            turn = getattr(agent, operation)(*text)
            turns.append([turn.status, turn.reason, turn.question])
        return {
            "thread": agent.thread,
            "turns": turns,
            "requests": len(model.requests),
            "conversation": agent.conversation.state(),
            "registry": registry_digests(agent.analyst),
            "outcomes": agent.values().get("outcomes", []),
            "activity": agent.values().get("activity", []),
        }
    finally:
        agent.close()


if __name__ == "__main__":
    result = main(json.loads(sys.argv[1]))
    result["attempts"], result["tracers"] = ATTEMPTS, TRACERS
    print(json.dumps(result))
