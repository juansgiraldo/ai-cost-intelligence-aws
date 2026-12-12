"""The Bedrock adapter through the real graph, with every response stubbed and nothing sent.

Each test builds the actual ChatBedrockConverse adapter from a checked configuration and a
real botocore client with dummy credentials. Parsed responses come from botocore's Stubber;
raw HTTP answers, transport failures and retries come from a stand-in for the client's HTTP
session. Sockets and name lookups are blocked and recorded, and tracing is switched on in
the environment, so a test passes only if nothing leaves the process.

A stubbed response shows that the library accepts the requests and that the adapter reads
the responses. It does not show how the live service behaves.
"""

import contextlib
import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

if not os.environ.get("REQUIRE_BEDROCK_TESTS"):
    pytest.importorskip("langchain_aws")

import boto3
from bedrock_support import (
    HAIKU,
    SONNET,
    Stubbed,
    Transport,
    calls_answer,
    clean_aws_environment,
    connected,
    error,
    ok,
    raw,
    response,
    text,
    use,
)
from botocore import exceptions as aws
from botocore.config import Config

from ai_cost_intelligence.analyst.agent.choice import ProviderUnavailable
from ai_cost_intelligence.analyst.agent.graph import Agent
from ai_cost_intelligence.analyst.agent.session import resume_session, start_session
from ai_cost_intelligence.analyst.agent.terminal import render_sent
from ai_cost_intelligence.analyst.facts import to_model
from ai_cost_intelligence.analyst.limits import LIMITS, REQUEST_OUTCOME_UNKNOWN
from ai_cost_intelligence.analyst.providers import bedrock
from ai_cost_intelligence.analyst.providers.bedrock import BedrockChoice
from ai_cost_intelligence.analyst.providers.bedrock_config import configure
from ai_cost_intelligence.analyst.schemas import tool_schemas
from ai_cost_intelligence.analyst.source import open_scenario
from ai_cost_intelligence.analyst.tools import Analyst

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from analyst_inputs import INJECTED_APPLICATION, INJECTED_DESCRIPTION, INJECTED_TAG
from ask_support import Facts, value

QUESTION = "What is the variance?"
PROFILE_ARN = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4"


@pytest.fixture(autouse=True)
def aws_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_aws_environment(monkeypatch)


@pytest.fixture
def report(inputs):
    return inputs.open("demo", "published")


@pytest.fixture
def variance(report) -> dict[str, Any]:
    """The variance fact, as a conversation's first financial_summary call delivers it."""
    return Facts.find(Facts(report).read("financial_summary"), "variance_amount")


def _answer(variance: dict[str, Any], identifier: str = "tooluse_submit") -> dict:
    submission = {"statements": [value(variance)]}
    return calls_answer(use("submit_answer", submission, identifier))


def _summary(identifier: str = "tooluse_summary") -> dict:
    return calls_answer(use("financial_summary", {}, identifier))


def _results(params: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool results the last user message of a request carries."""
    last = params["messages"][-1]
    assert last["role"] == "user"
    return [block["toolResult"] for block in last["content"] if "toolResult" in block]


def _notice(params: dict[str, Any]) -> dict[str, Any]:
    (result,) = _results(params)
    return json.loads(result["content"][0]["text"])


# --- Requests ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "region", "temperature"),
    [(SONNET, "us-east-1", 0.0), (HAIKU, "ca-central-1", None)],
    ids=["sonnet-4-6", "haiku-5-5"],
)
def test_each_request_carries_the_tools_and_the_settings_the_allowlist_records(
    report, variance, model: str, region: str, temperature: float | None
) -> None:
    choice = connected(model, region)
    agent = Agent(report, choice.chat)
    with Stubbed(choice).respond(_summary(), _answer(variance)) as stub:
        turn = agent.ask(QUESTION)
    assert turn.status == "answered"
    first = stub.params[0]
    assert first["modelId"] == model
    assert first["inferenceConfig"] == (
        {"maxTokens": 4096} if temperature is None else {"maxTokens": 4096, "temperature": 0.0}
    )
    assert first["additionalModelRequestFields"] == {"thinking": {"type": "disabled"}}
    assert first["toolConfig"]["toolChoice"] == {"auto": {}}
    names = [tool["toolSpec"]["name"] for tool in first["toolConfig"]["tools"]]
    assert names == [schema.name for schema in tool_schemas()]
    assert first["system"][0]["text"].startswith("You answer questions about one reconciliation")
    assert first["messages"] == [{"role": "user", "content": [{"text": QUESTION}]}]
    assert set(first) == {
        "modelId",
        "messages",
        "system",
        "inferenceConfig",
        "toolConfig",
        "additionalModelRequestFields",
    }


def test_an_application_profile_runs_its_declared_model_without_asking_aws(
    report, variance
) -> None:
    choice = connected(PROFILE_ARN, "us-east-1", "anthropic.claude-sonnet-4-6")
    assert choice.model.base_model_id == "anthropic.claude-sonnet-4-6"
    with pytest.raises(RuntimeError, match="no Bedrock control-plane call"):
        choice.model.bedrock_client.get_inference_profile()
    agent = Agent(report, choice.chat)
    with Stubbed(choice).respond(_summary(), _answer(variance)) as stub:
        assert agent.ask(QUESTION).status == "answered"
    assert stub.params[0]["modelId"] == PROFILE_ARN


def test_no_client_exists_and_no_credential_is_held_before_connecting(
    monkeypatch: pytest.MonkeyPatch, report
) -> None:
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bearer-that-must-not-be-held")
    created = []
    monkeypatch.setattr(boto3.session.Session, "client", lambda *a, **k: created.append(a))
    choice = BedrockChoice(configure(SONNET, "us-east-1", None))
    Agent(report, choice.chat)
    assert created == [] and choice.client is None
    held = choice.model.model_dump()
    assert "bearer-that-must-not-be-held" not in repr(held)
    assert "test-secret-that-must-never-be-printed" not in repr(held)
    assert choice.model.aws_secret_access_key is None


def test_without_credentials_connecting_fails_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    choice = BedrockChoice(configure(SONNET, "us-east-1", None))
    with pytest.raises(ProviderUnavailable, match="no AWS credentials were found"):
        choice.connect()
    assert choice.client is None


def test_the_client_ignores_endpoints_set_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://elsewhere.example")
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "https://elsewhere.example")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    choice = connected()
    assert choice.client.meta.endpoint_url == "https://bedrock-runtime.us-east-1.amazonaws.com"
    assert choice.client.meta.region_name == "us-east-1"


# --- Tool calls, answers and follow-ups ----------------------------------------------------


def test_several_calls_run_in_order_and_their_results_return_together(report) -> None:
    facts = Facts(report)
    facts.read("overview")
    variance = Facts.find(facts.read("financial_summary"), "variance_amount")
    choice = connected()
    agent = Agent(report, choice.chat)
    both = calls_answer(
        text("Reading two tools."),
        use("overview", {}, "tooluse_a"),
        use("financial_summary", {}, "tooluse_b"),
    )
    with Stubbed(choice).respond(both, _answer(variance)) as stub:
        turn = agent.ask(QUESTION)
    assert turn.status == "answered"
    second = stub.params[1]
    assistant = second["messages"][1]
    assert assistant["role"] == "assistant"
    assert [b["toolUse"]["toolUseId"] for b in assistant["content"] if "toolUse" in b] == [
        "tooluse_a",
        "tooluse_b",
    ]
    results = _results(second)
    assert [r["toolUseId"] for r in results] == ["tooluse_a", "tooluse_b"]
    assert all(r.get("status") != "error" for r in results)
    tools = [entry["tool"] for entry in agent.values()["activity"]]
    assert tools == ["overview", "financial_summary"]


def test_a_checked_answer_and_a_follow_up_go_through_the_real_graph(report, variance) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    with Stubbed(choice).respond(_summary(), _answer(variance), _answer(variance, "tu_2")) as stub:
        first = agent.ask(QUESTION)
        second = agent.ask("And again?")
    assert (first.status, second.status) == ("answered", "answered")
    assert "variance amount of period" in second.text
    follow_up = stub.params[2]["messages"]
    assert follow_up[0]["content"] == [{"text": QUESTION}]
    # The accepted answer's result and the next question share one user turn, as Converse
    # requires every tool call to be answered before the conversation goes on.
    assert follow_up[-1] == {
        "role": "user",
        "content": [
            {
                "toolResult": {
                    "content": [{"text": '{"status":"accepted"}'}],
                    "toolUseId": "tooluse_submit",
                    "status": "success",
                }
            },
            {"text": "And again?"},
        ],
    }
    assert agent.conversation.budget.requests == 3


def test_a_wrong_answer_is_refused_and_repaired_with_codes_only(report, variance) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    wrong = calls_answer(use("submit_answer", {"statements": [value(variance, unit="EUR")]}))
    with Stubbed(choice).respond(_summary(), wrong, _answer(variance, "tu_fixed")) as stub:
        turn = agent.ask(QUESTION)
    assert turn.status == "answered"
    (result,) = _results(stub.params[2])
    assert result["status"] == "error"
    notice = json.loads(result["content"][0]["text"])
    assert notice["status"] == "rejected" and "EUR" not in json.dumps(notice)


# --- How a response stopped ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "code"),
    [
        ("max_tokens", "response_truncated"),
        ("malformed_model_output", "response_malformed"),
        ("malformed_tool_use", "response_malformed"),
    ],
)
def test_a_cut_or_malformed_response_is_repaired_never_used(report, variance, stop, code) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    cut = response(use("financial_summary", {}, "tooluse_cut"), stop=stop)
    with Stubbed(choice).respond(cut, _summary(), _answer(variance)) as stub:
        turn = agent.ask(QUESTION)
    assert turn.status == "answered"
    assert [f["code"] for f in _notice(stub.params[1])["failures"]] == [code]
    assert agent.values()["activity"][0]["tool"] == "financial_summary"
    assert len(agent.values()["activity"]) == 1  # the cut response's call never ran


@pytest.mark.parametrize(
    ("stop", "status", "reason"),
    [
        ("guardrail_intervened", "refused", "refused"),
        ("content_filtered", "refused", "refused"),
        ("model_context_window_exceeded", "unverified", "context_window_exceeded"),
        ("a_reason_added_later", "unverified", "unknown_stop_reason"),
    ],
)
def test_a_refusal_an_overflow_or_an_unknown_stop_ends_the_question(
    report, variance, stop: str, status: str, reason: str
) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    ended = response(text("Partial."), use("submit_answer", {"statements": []}), stop=stop)
    with Stubbed(choice).respond(ended, _summary(), _answer(variance)):
        turn = agent.ask(QUESTION)
        assert (turn.status, turn.reason) == (status, reason)
        assert agent.conversation.budget.requests == 1
        follow_up = agent.ask("Next?")
    assert follow_up.status == "answered"


def test_text_alone_gets_a_reminder(report, variance) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    with Stubbed(choice).respond(response(text("Let me think.")), _summary(), _answer(variance)):
        assert agent.ask(QUESTION).status == "answered"


# --- Responses that cannot be used -------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ([use("overview", ["not", "an", "object"])], "a tool call's arguments are not an object"),
        ([use("overview", {}, "same"), use("financial_summary", {}, "same")], "share an id"),
        ([{"citationsContent": {"content": [{"text": "x"}]}}], "citationsContent"),
        (
            [{"reasoningContent": {"redactedContent": b"opaque"}}],
            "reasoning in a form this program does not keep",
        ),
        ([use("overview", {"text": 2**63})], "an integer outside"),
    ],
    ids=["arguments-not-an-object", "repeated-id", "unused-block", "redacted-reasoning", "big"],
)
def test_a_parsed_response_the_graph_cannot_keep_is_refused_as_a_failure(
    report, variance, content, problem: str
) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    with Stubbed(choice).respond(calls_answer(*content), _summary(), _answer(variance)):
        turn = agent.ask(QUESTION)
        assert (turn.status, turn.reason) == ("model_error", "model_error")
        shown = choice.take_problem()
        assert shown is not None and problem in shown
        assert "It was not retried and is not sent again" in shown
        assert agent.sent[0].outcome == "model_error"
        assert agent.conversation.budget.requests == 1
        assert agent.ask("Next?").status == "answered"
    assert not any(m.type == "ai" for m in agent.values()["messages"][:2])


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def _with_input(arguments: str) -> str:
    use_text = '{"toolUseId": "t1", "name": "overview", "input": {"text": ' + arguments + "}}"
    return (
        '{"output": {"message": {"role": "assistant", "content": [{"toolUse": '
        + use_text
        + '}]}}, "stopReason": "tool_use", "usage": {"inputTokens": 1, "outputTokens": 1, '
        '"totalTokens": 2}, "metrics": {"latencyMs": 1}}'
    )


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (_with_input(_nested(100_000)), "nests objects and lists deeper than 32 levels"),
        (_with_input(_nested(600)), "nests objects and lists deeper than 32 levels"),
        (_with_input("1e999"), "the number 1e999 is too large"),
        (_with_input("-1e999"), "the number -1e999 is too large"),
        (_with_input("9" * 5000), "the integer 999999999999...(5000 characters) is outside"),
        (_with_input(str(2**63)), "is outside the range a response may hold"),
        (_with_input("NaN"), "NaN is not a JSON number"),
        ('{"output": {}, "output": {}}', "the member 'output' appears twice"),
        ("not json", "the response is not valid JSON"),
        (b"\xff\xfe", "is not UTF-8 text"),
        ('{"pad": "' + "x" * (1024 * 1024) + '"}', "is longer than 1048576 bytes"),
    ],
    ids=[
        "nesting-the-decoder-refuses",
        "nesting-copying-cannot-handle",
        "overflow",
        "negative-overflow",
        "integer-past-conversion-limit",
        "integer-past-64-bits",
        "nan",
        "repeated-member",
        "not-json",
        "not-utf-8",
        "too-long",
    ],
)
def test_a_raw_response_is_refused_before_it_is_parsed(report, variance, body, problem) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    transport = Transport(choice.client, raw(body), ok(_summary()), ok(_answer(variance)))
    turn = agent.ask(QUESTION)
    assert (turn.status, turn.reason) == ("model_error", "model_error")
    shown = choice.take_problem()
    assert shown is not None and problem in shown, shown
    assert agent.ask("Next?").status == "answered"
    assert len(transport.sent) == 3


# --- Failures and the one-attempt rule ----------------------------------------------------


@pytest.mark.parametrize(
    ("code", "status", "hint"),
    [
        ("AccessDeniedException", 403, "may not invoke this model or profile"),
        ("ResourceNotFoundException", 404, "was not found for this account and Region"),
        ("ThrottlingException", 429, "limiting requests"),
        ("ModelNotReadyException", 429, "not ready"),
        ("ModelTimeoutException", 408, "took too long"),
        ("ModelErrorException", 424, "failed while processing"),
        ("InternalServerException", 500, "internal error"),
        ("ServiceUnavailableException", 503, "unavailable"),
        ("ValidationException", 400, "found the request invalid"),
        ("SomethingNewException", 400, ""),
    ],
)
def test_a_service_error_ends_the_question_with_a_sanitized_reason(
    report, variance, code: str, status: int, hint: str
) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    message = "User arn:aws:iam::123456789012:user/someone is not authorized"
    with Stubbed(choice).fail(code, status, message).respond(_summary(), _answer(variance)):
        turn = agent.ask(QUESTION)
        assert (turn.status, turn.reason) == ("model_error", "model_error")
        shown = choice.take_problem()
        assert shown is not None
        assert shown.startswith(
            f"Bedrock: Bedrock refused the request: {code} (HTTP {status}), request id req-0001. "
        )
        assert hint in shown
        assert shown.endswith(". It was not retried and is not sent again; it stays counted.")
        assert "not authorized" not in shown
        assert "123456789012" not in shown and "someone" not in shown
        assert agent.sent[0].outcome == "model_error"
        assert agent.conversation.budget.unknown_requests == 0
        assert agent.ask("Next?").status == "answered"


def test_a_context_overflow_error_says_so(report) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    message = "Input is too long for requested model."
    with Stubbed(choice).fail("ValidationException", 400, message):
        turn = agent.ask(QUESTION)
    assert turn.reason == "model_error"
    shown = choice.take_problem()
    assert shown is not None and "no longer fits the model's context window" in shown


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (aws.ReadTimeoutError, REQUEST_OUTCOME_UNKNOWN),
        (aws.ConnectionClosedError, REQUEST_OUTCOME_UNKNOWN),
        (aws.EndpointConnectionError, "model_error"),
        (aws.ConnectTimeoutError, "model_error"),
    ],
)
def test_a_transport_failure_is_unknown_unless_nothing_was_sent(
    report, variance, failure, outcome: str
) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    transport = Transport(choice.client, failure, ok(_summary()), ok(_answer(variance)))
    turn = agent.ask(QUESTION)
    assert turn.reason == outcome
    shown = choice.take_problem()
    assert shown is not None and failure.__name__ in shown
    unknown = outcome == REQUEST_OUTCOME_UNKNOWN
    assert agent.conversation.budget.unknown_requests == int(unknown)
    assert agent.sent[0].outcome == ("unknown" if unknown else "model_error")
    assert agent.ask("Next?").status == "answered"
    assert len(transport.sent) == 3  # the failed request was made once and never again


@pytest.mark.parametrize(
    "answer",
    [
        error("ThrottlingException", 429),
        error("InternalServerException", 500),
        error("ServiceUnavailableException", 503),
        aws.ReadTimeoutError,
        aws.ConnectionClosedError,
    ],
    ids=["throttled", "internal-error", "unavailable", "read-timeout", "connection-closed"],
)
def test_each_request_is_sent_once_where_the_sdk_would_retry(report, answer) -> None:
    choice = connected()
    configured = Transport(choice.client, answer)
    Agent(report, choice.chat).ask(QUESTION)
    assert len(configured.sent) == 1

    # The same answer to a client allowed a second attempt is retried, so the path above is
    # one the SDK retries on, and only the configuration keeps it to one attempt.
    allowed = Config(retries={"total_max_attempts": 2, "mode": "standard"})
    session = boto3.session.Session(region_name="us-east-1")
    other = session.client("bedrock-runtime", config=allowed)
    retried = Transport(other, answer, answer)
    with pytest.raises((aws.ClientError, aws.BotoCoreError)):
        other.converse(modelId=SONNET, messages=[{"role": "user", "content": [{"text": "x"}]}])
    assert len(retried.sent) == 2


def test_the_client_configuration_is_one_attempt_with_explicit_timeouts() -> None:
    choice = connected()
    config: Config = choice.client.meta.config
    assert config.retries == {"total_max_attempts": 1, "mode": "standard"}
    assert (config.connect_timeout, config.read_timeout) == (10, 180)
    assert choice.model.max_retries is None


# --- Sessions and requests whose outcome is unknown ---------------------------------------


def test_a_stored_conversation_continues_with_a_new_client(tmp_path, report, variance) -> None:
    database = str(tmp_path / "analyst.db")
    choice = connected()
    with (
        Stubbed(choice).respond(_summary(), _answer(variance)),
        start_session(database, report, choice.chat) as agent,
    ):
        assert agent.ask(QUESTION).status == "answered"
        thread = agent.thread
    again = connected()
    with (
        Stubbed(again).respond(_answer(variance, "tu_again")) as stub,
        resume_session(database, thread, again.chat) as agent,
    ):
        assert agent.ask("Still?").status == "answered"
    assert stub.params[0]["messages"][0]["content"] == [{"text": QUESTION}]
    assert len(stub.params[0]["messages"]) == 5


def test_a_request_out_when_the_run_stopped_is_never_sent_again(tmp_path, report, variance) -> None:
    database = str(tmp_path / "analyst.db")
    choice = connected()
    transport = Transport(choice.client, ok(_summary()), KeyboardInterrupt())
    with start_session(database, report, choice.chat) as agent:
        with pytest.raises(KeyboardInterrupt):
            agent.ask(QUESTION)
        thread = agent.thread
    assert len(transport.sent) == 2

    again = connected()
    later = Transport(again.client, ok(_answer(variance, "tu_next")))
    with resume_session(database, thread, again.chat) as agent:
        assert agent.stopped()
        turn = agent.resume()
        assert turn.reason == REQUEST_OUTCOME_UNKNOWN
        assert later.sent == []
        assert agent.conversation.budget.unknown_requests == 1
        assert agent.ask("Next?").status == "answered"
    assert len(later.sent) == 1
    # The last result handed over before the stop and the next question share one user turn.
    last = later.sent[0]["messages"][-1]
    assert last["role"] == "user"
    assert [next(iter(block)) for block in last["content"]] == ["toolResult", "text"]
    assert last["content"][-1] == {"text": "Next?"}


# --- What is shown and what is sent -------------------------------------------------------


def test_reasoning_is_kept_for_the_model_but_never_shown(report, variance) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    thought = {
        "reasoningContent": {"reasoningText": {"text": "PRIVATE-REASONING", "signature": "s"}}
    }
    first = calls_answer(thought, text("Checking."), use("financial_summary", {}, "tu_r"))
    with Stubbed(choice).respond(first, _answer(variance)):
        turn = agent.ask(QUESTION)
    assert "PRIVATE-REASONING" not in turn.text
    sent = render_sent(agent)
    assert "PRIVATE-REASONING" not in sent
    assert "1 reasoning or other non-text block(s), not shown" in sent
    assert "Request 1 (question 1, its request 1): a response came back" in sent


def test_report_text_never_reaches_a_request(inputs) -> None:
    report = inputs.open("demo:injected", "scenario")
    choice = connected()
    agent = Agent(report, choice.chat)
    reads = calls_answer(
        use("overview", {}, "a"), use("ownership", {}, "b"), use("discrepancies", {}, "c")
    )
    with Stubbed(choice).respond(reads, response(text("done"), stop="a_new_reason")) as stub:
        agent.ask(QUESTION)
    sent = json.dumps(stub.params)
    for injected in (INJECTED_DESCRIPTION, INJECTED_APPLICATION, INJECTED_TAG):
        assert injected not in sent


def test_the_adapter_never_streams_or_caches(report, variance) -> None:
    choice = connected()
    assert choice.model.disable_streaming is True and choice.model.streaming is False
    assert choice.model.cache is False
    with pytest.raises(ValueError, match="tool choice is auto"):
        choice.chat.bind_tools([], tool_choice="any")
    assert bedrock.client_config("us-east-1").retries["total_max_attempts"] == 1


# --- Text that is not Unicode -------------------------------------------------------------

LONE = "\ud800"
"""A lone high surrogate. JSON can spell it as the escape \\ud800; it is not a character."""


@pytest.fixture(scope="module")
def question_mark(inputs, tmp_path_factory: pytest.TempPathFactory):
    """The demo with an application named support?assistant, which a find for "?" matches."""
    directory = tmp_path_factory.mktemp("question mark") / "scenario"
    shutil.copytree(inputs.directory("demo"), directory)
    path = directory / "reference" / "ownership.json"
    ownership = json.loads(path.read_text("utf-8"))
    (mapping,) = [m for m in ownership["mappings"] if m["mapping_id"] == "own-001"]
    mapping["application_id"] = "support?assistant"
    path.write_text(json.dumps(ownership), "utf-8")
    return open_scenario(directory)


def _found(report, text: str) -> list[str]:
    result = to_model(Analyst(report, page_bytes=LIMITS.result_bytes).call("find", {"text": text}))
    return [row["handle"] for row in result["rows"]]


def _delivered(
    choice: BedrockChoice, delivery: str, *responses: dict
) -> tuple[contextlib.AbstractContextManager, Callable[[], int]]:
    """The responses as raw HTTP bodies, whose JSON escapes the client reads, or as parsed
    responses handed over by the Stubber; and a count of the requests sent."""
    if delivery == "raw":
        transport = Transport(choice.client, *(ok(r) for r in responses))
        return contextlib.nullcontext(), lambda: len(transport.sent)
    stub = Stubbed(choice).respond(*responses)
    return stub, lambda: len(stub.params)


def _calls_in(request: dict[str, Any]) -> list[str]:
    return [
        block["toolUse"]["name"]
        for message in request["messages"]
        for block in message["content"]
        if "toolUse" in block
    ]


@pytest.mark.parametrize("delivery", ["raw", "parsed"])
def test_a_lone_surrogate_in_a_tool_call_is_refused_before_it_runs_or_is_stored(
    tmp_path, question_mark, delivery: str
) -> None:
    # Why it matters: the call as the model made it finds nothing, while the same call
    # with "?" in place of the surrogate, as a session store would have kept it, finds
    # the application. A replay of the stored call would not match what was sent.
    assert _found(question_mark, LONE) == []
    assert _found(question_mark, "?") == ["O1"]

    database = str(tmp_path / "analyst.db")
    bad = calls_answer(use("find", {"text": LONE}, "tooluse_find"))
    choice = connected()
    stub, sent = _delivered(choice, delivery, bad)
    with stub, start_session(database, question_mark, choice.chat) as agent:
        turn = agent.ask(QUESTION)
        thread = agent.thread
        assert (turn.status, turn.reason) == ("model_error", "model_error")
        shown = choice.take_problem()
        assert shown is not None and "unpaired surrogate (U+D800)" in shown, shown
        assert "It was not retried and is not sent again; it stays counted." in shown
        assert [request.outcome for request in agent.sent] == ["model_error"]
        assert agent.values()["activity"] == []
        assert [m.type for m in agent.values()["messages"]] == ["human"]
        assert agent.conversation.budget.requests == 1
        assert agent.conversation.budget.unknown_requests == 0
    assert sent() == 1

    variance = Facts.find(Facts(question_mark).read("financial_summary"), "variance_amount")
    again = connected()
    later = Transport(again.client, ok(_summary()), ok(_answer(variance)))
    with resume_session(database, thread, again.chat) as agent:
        assert not agent.stopped()
        assert agent.conversation.budget.requests == 1
        assert agent.ask("Is the variance known now?").status == "answered"
        assert agent.conversation.budget.requests == 3
    assert len(later.sent) == 2, "the refused request is never sent again"
    # Converse joins the two questions, now adjacent, into one user turn.
    first_turn = later.sent[0]["messages"][0]
    assert first_turn == {
        "role": "user",
        "content": [{"text": f"{QUESTION}\nIs the variance known now?"}],
    }
    assert all("find" not in _calls_in(request) for request in later.sent)


_LONE_SURROGATES = {
    "argument-value": [use("find", {"text": "a\ud800b"})],
    "argument-name": [use("find", {"te\ud800xt": "a"})],
    "argument-in-a-list": [use("compare_facts", {"facts": ["F1", "\udfff"]})],
    "low-surrogate-in-text": [text("before \udc00 after")],
    "pair-in-the-wrong-order": [text("\ude00\ud83d")],
    "high-surrogate-at-the-end": [text("ends with \ud83d")],
    "tool-name": [use("fi\ud800nd", {})],
    "tool-id": [use("find", {"text": "a"}, "tooluse_\ud800")],
    "reasoning": [{"reasoningContent": {"reasoningText": {"text": "\ud800"}}}, text("x")],
}


@pytest.mark.parametrize("delivery", ["raw", "parsed"])
@pytest.mark.parametrize("content", _LONE_SURROGATES.values(), ids=_LONE_SURROGATES)
def test_a_lone_surrogate_anywhere_in_a_response_is_a_definite_failure(
    report, variance, delivery: str, content: list[dict[str, Any]]
) -> None:
    choice = connected()
    agent = Agent(report, choice.chat)
    stub, sent = _delivered(choice, delivery, calls_answer(*content), _summary(), _answer(variance))
    with stub:
        turn = agent.ask(QUESTION)
        assert (turn.status, turn.reason) == ("model_error", "model_error")
        shown = choice.take_problem()
        assert shown is not None and "unpaired surrogate (U+D" in shown, shown
        assert agent.sent[0].outcome == "model_error"
        assert agent.values()["activity"] == []
        assert agent.conversation.budget.unknown_requests == 0
        assert agent.ask("Next?").status == "answered"
    assert sent() == 3


_WORDS = "📈 café 日本 \U0001f600 ok"
"""Valid text outside ASCII: characters beyond the Basic Multilingual Plane, which JSON
escapes as surrogate pairs, accented letters and CJK."""


@pytest.mark.parametrize("escaped", [True, False], ids=["surrogate-pair-escapes", "utf-8"])
def test_valid_unicode_is_used_stored_and_resumed_unchanged(
    tmp_path, report, variance, escaped: bool
) -> None:
    searching = calls_answer(
        text(f"Looking for {_WORDS}."), use("find", {"text": _WORDS}, "tooluse_find")
    )
    body = json.dumps(searching, ensure_ascii=escaped).encode("utf-8")
    if escaped:
        assert b"\\ud83d\\udcc8" in body and "📈".encode() not in body
    else:
        assert "📈".encode() in body
    database = str(tmp_path / "analyst.db")
    choice = connected()
    Transport(choice.client, (200, {}, body), ok(_summary()), ok(_answer(variance)))
    with start_session(database, report, choice.chat) as agent:
        assert agent.ask(QUESTION).status == "answered"
        thread = agent.thread
        activity = agent.values()["activity"][0]
        assert (activity["tool"], activity["status"], activity["rows"]) == ("find", "ok", 0)
        (searched, *_) = [m for m in agent.values()["messages"] if m.type == "ai"]
        assert searched.tool_calls[0]["args"] == {"text": _WORDS}

    again = connected()
    later = Transport(again.client, ok(_answer(variance, "tooluse_again")))
    with resume_session(database, thread, again.chat) as agent:
        (first, *_) = [m for m in agent.values()["messages"] if m.type == "ai"]
        assert first.tool_calls[0]["args"] == {"text": _WORDS}
        assert first.content[0] == {"type": "text", "text": f"Looking for {_WORDS}."}
        assert agent.ask("And again?").status == "answered"
    (resent,) = later.sent
    assistant = resent["messages"][1]
    assert assistant["content"][0] == {"text": f"Looking for {_WORDS}."}
    assert assistant["content"][1]["toolUse"]["input"] == {"text": _WORDS}
