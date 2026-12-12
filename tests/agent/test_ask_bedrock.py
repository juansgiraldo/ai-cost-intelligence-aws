"""The ask command with a Bedrock model, run as the installed command with nothing sent.

Each command runs in a process of its own with dummy AWS credentials, the instance metadata
service disabled, no AWS configuration files, and sockets, name lookups and tracers blocked
and recorded. botocore's send step is replaced in the child: it records each request beside
a plan file and answers with the plan's next raw HTTP response, or raises the failure the
plan names, so the real client parses, retries or gives up as it would. The requests are
counted across processes, so a resumed conversation that sent a request again would show.

These are stubbed tests. They show what the command does with the responses planned here,
not how Bedrock behaves.
"""

import json
import os
import shlex
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

if not os.environ.get("REQUIRE_BEDROCK_TESTS"):
    pytest.importorskip("langchain_aws")

from bedrock_support import calls_answer, text, use

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from ask_support import AWS_TEST_ENVIRONMENT, DECODINGS, Ask, Facts, value

from ai_cost_intelligence import cli
from ai_cost_intelligence.analyst.source import open_published_run, open_scenario

QUESTION = "What is the variance?"
SONNET = "us.anthropic.claude-sonnet-4-6"
MODEL = ["--model", f"bedrock:{SONNET}", "--region", "us-east-1"]
SECRET = AWS_TEST_ENVIRONMENT["AWS_SECRET_ACCESS_KEY"]
ENDPOINT = (
    "https://bedrock-runtime.us-east-1.amazonaws.com/model/us.anthropic.claude-sonnet-4-6/converse"
)


@pytest.fixture
def ask(tmp_path: Path) -> Iterator[Ask]:
    work = tmp_path / "work dir"
    work.mkdir()
    runner = Ask(work, tmp_path / "guard", tmp_path / "attempts.log")
    yield runner
    runner.stop_all()


@pytest.fixture
def published(inputs) -> Path:
    return inputs.published("demo")


@pytest.fixture
def variance(published: Path) -> dict[str, Any]:
    return Facts.find(
        Facts(open_published_run(published)).read("financial_summary"), "variance_amount"
    )


@pytest.fixture
def plan(tmp_path: Path) -> "Plan":
    return Plan(tmp_path / "bedrock-plan.json")


class Plan:
    """The raw responses the child's botocore is given, and the requests it handed over."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(self, *answers: dict[str, Any]) -> Path:
        self.path.write_text(json.dumps(list(answers)), encoding="utf-8")
        return self.path

    @property
    def sent(self) -> list[dict[str, Any]]:
        log = Path(f"{self.path}.sent")
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text("utf-8").splitlines()]


def ok(parsed: dict[str, Any]) -> dict[str, Any]:
    return {"status": 200, "headers": {}, "body": json.dumps(parsed)}


def refused(code: str, status: int, message: str) -> dict[str, Any]:
    return {
        "status": status,
        "headers": {"x-amzn-errortype": f"{code}:http://internal.amazon.com/coral/"},
        "body": json.dumps({"message": message}),
    }


def _summary() -> dict[str, Any]:
    return ok(calls_answer(text("Reading."), use("financial_summary", {}, "tooluse_summary")))


def _answer(variance: dict[str, Any], identifier: str = "tooluse_submit") -> dict[str, Any]:
    return ok(calls_answer(use("submit_answer", {"statements": [value(variance)]}, identifier)))


def _continuation(stderr: str) -> list[str]:
    lines = stderr.splitlines()
    (at,) = [i for i, line in enumerate(lines) if line.endswith("Continue it with:")]
    command = shlex.split(lines[at + 1])
    assert command[:2] == ["ai-cost-intelligence", "ask"]
    return command[1:]


def _no_secret(*texts: str) -> None:
    for shown in texts:
        assert SECRET not in shown and "AKIATESTNOTAREALKEY0" not in shown


# --- Agreement, before anything is sent ---------------------------------------------------


def test_a_one_shot_question_with_yes_is_answered_after_the_disclosure(
    ask: Ask, published, variance, plan
) -> None:
    sent = plan(_summary(), _answer(variance))
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--question", QUESTION,
        bedrock=sent,
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    err = completed.stderr
    assert (
        "Hosted model: Amazon Bedrock, Claude Sonnet 4.6 through the inference profile "
        f"{SONNET} in us-east-1. Hosted: requests leave this machine." in err
    )
    assert "report text such as account ids, ARNs, names" in err
    assert "ask --preview-data shows every one." in err
    assert "Limits: " in err and "per conversation (" in err
    assert "4096 output tokens at most, tool choice auto, thinking off, temperature 0" in err
    assert "verified on 2026-12-09" in err
    assert "Sending was agreed to with --yes." in err
    assert "Type yes to agree" not in err + completed.stdout
    assert completed.stdout.startswith("\nQuestion 1: answered.")
    assert f"variance amount of period: {variance['value']} USD" in completed.stdout
    _no_secret(completed.stdout, err)

    requests = plan.sent
    assert [r["url"] for r in requests] == [ENDPOINT, ENDPOINT]
    first = requests[0]["body"]
    assert first["inferenceConfig"] == {"maxTokens": 4096, "temperature": 0.0}
    assert first["toolConfig"]["toolChoice"] == {"auto": {}}
    assert first["additionalModelRequestFields"] == {"thinking": {"type": "disabled"}}
    assert first["messages"] == [{"role": "user", "content": [{"text": QUESTION}]}]
    assert sorted(os.listdir(ask.cwd)) == []


def test_an_interactive_conversation_asks_before_sending_and_shows_what_was_sent(
    ask: Ask, published, variance, plan
) -> None:
    thought = {"reasoningContent": {"reasoningText": {"text": "PRIVATE-REASONING"}}}
    first = ok(
        calls_answer(thought, text("Reading."), use("financial_summary", {}, "tooluse_summary"))
    )
    completed = ask(
        "ask", "--published", str(published), *MODEL,
        stdin=f"yes\n{QUESTION}\n:sent\n:quit\n", bedrock=plan(first, _answer(variance)),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout
    assert out.index("Hosted model: Amazon Bedrock") < out.index(
        "Send requests to Amazon Bedrock? Type yes to agree: "
    )
    assert "Question 1: answered." in out
    sent = out[out.index("Requests this process handed to the model: 2.") :]
    assert "model: text: Reading.; call financial_summary {} [tooluse_summary]; 1 reasoning" in sent
    assert "PRIVATE-REASONING" not in out + completed.stderr
    assert len(plan.sent) == 2
    _no_secret(out, completed.stderr)


@pytest.mark.parametrize("stdin", ["no\n", "", "\n", "later\nyes\n"])
def test_without_agreement_nothing_is_sent_or_stored(ask: Ask, published, plan, stdin) -> None:
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--session-db", "analyst.db",
        stdin=stdin, bedrock=plan(),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    assert completed.stdout.rstrip().endswith("Not agreed. Nothing was sent.")
    assert "Question 1" not in completed.stdout
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


def test_a_conversation_whose_output_is_closed_sends_nothing(
    ask: Ask, published, variance, plan
) -> None:
    """The disclosure cannot be written, so agreement is never asked for and nothing is
    sent, whatever standard input holds."""
    completed = ask.closed(
        "ask", "--published", str(published), *MODEL, "--session-db", "analyst.db",
        stdin=f"yes\n{QUESTION}\n", bedrock=plan(_summary(), _answer(variance)),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert completed.stderr == ""
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


def test_a_one_shot_answer_to_a_closed_output_sends_only_its_own_requests(
    ask: Ask, published, variance, plan
) -> None:
    completed = ask.closed(
        "ask", "--published", str(published), *MODEL, "--yes", "--question", QUESTION,
        bedrock=plan(_summary(), _answer(variance)),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OUTPUT_CLOSED
    assert "Sending was agreed to with --yes." in completed.stderr
    assert "Traceback" not in completed.stderr and "Exception ignored" not in completed.stderr
    assert [r["url"] for r in plan.sent] == [ENDPOINT, ENDPOINT]
    _no_secret(completed.stderr)


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
@pytest.mark.parametrize("stdin", [b"y\xff\n", b"\xed\xa0\x80\nyes\n"])
def test_an_agreement_that_is_not_text_is_not_agreement(
    ask: Ask, published, plan, stdin: bytes, decoding: str
) -> None:
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--session-db", "analyst.db",
        stdin=stdin, bedrock=plan(), **ask.decoding(decoding),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    out = completed.stdout.rstrip()
    assert "That answer was not read, because it is not utf-8 text (byte " in out
    assert out.endswith("Not agreed. Nothing was sent.")
    assert "Question 1" not in out
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


@pytest.mark.parametrize("decoding", sorted(DECODINGS))
def test_a_one_shot_question_that_is_not_text_sends_nothing(
    ask: Ask, published, plan, decoding: str
) -> None:
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", os.fsdecode(b"Q\xff?"), bedrock=plan(), **ask.decoding(decoding),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_USAGE_ERROR
    assert "--question was not used, because it is not utf-8 text (byte 2" in completed.stderr
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


def test_an_input_not_declared_synthetic_is_refused_before_anything_is_sent(
    ask: Ask, inputs, tmp_path: Path, plan
) -> None:
    real = tmp_path / "not synthetic"
    shutil.copytree(inputs.directory("demo"), real)
    scenario = real / "scenario.json"
    document = json.loads(scenario.read_text("utf-8"))
    document["synthetic"] = False
    scenario.write_text(json.dumps(document), encoding="utf-8")
    completed = ask(
        "ask", "--input", str(real), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=plan(),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_MODEL_ERROR
    assert completed.stderr == (
        f"{cli.PROG}: error: Amazon Bedrock is used only for inputs declared synthetic, and "
        "this input is not. Nothing was sent. --tool and --preview-data show what the tools "
        "return without any model.\n"
    )
    assert completed.stdout == ""
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


def test_without_credentials_the_command_says_so_and_sends_nothing(
    ask: Ask, published, plan
) -> None:
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=plan(),
        unset=("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_MODEL_ERROR
    assert completed.stderr.endswith(
        f"{cli.PROG}: error: no AWS credentials were found through the standard chain "
        "(environment, shared configuration, single sign-on, container or instance metadata). "
        "Nothing was sent.\n"
    )
    assert "Sending was agreed to with --yes." in completed.stderr
    assert plan.sent == []
    assert sorted(os.listdir(ask.cwd)) == []


# --- Failures ------------------------------------------------------------------------------


def test_a_service_error_is_shown_sanitized_and_sent_once(ask: Ask, published, plan) -> None:
    denied = refused(
        "AccessDeniedException", 403, "User arn:aws:iam::123456789012:user/someone is denied"
    )
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--question", QUESTION,
        bedrock=plan(denied),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_MODEL_ERROR, completed.stderr
    shown = completed.stdout + completed.stderr
    assert "Bedrock refused the request: AccessDeniedException (HTTP 403)" in shown
    assert "model access is not granted in this account and Region" in shown
    assert "It was not retried and is not sent again; it stays counted." in shown
    assert "123456789012" not in shown and "someone" not in shown
    assert len(plan.sent) == 1
    _no_secret(shown)


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("ThrottlingException", 429),
        ("ServiceUnavailableException", 503),
        ("InternalServerException", 500),
    ],
)
def test_a_failure_the_sdk_would_retry_is_sent_once(
    ask: Ask, published, variance, plan, code: str, status: int
) -> None:
    # botocore retries these by default; the planned second answer would let a retry succeed.
    completed = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--question", QUESTION,
        bedrock=plan(refused(code, status, "busy"), _summary(), _answer(variance)),
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_MODEL_ERROR, completed.stderr
    assert f"{code} (HTTP {status})" in completed.stdout + completed.stderr
    assert len(plan.sent) == 1


def test_a_response_that_never_arrives_is_never_sent_again(
    ask: Ask, published, variance, plan
) -> None:
    sent = plan(_summary(), {"raise": "ReadTimeoutError"}, _answer(variance))
    first = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=sent,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_MODEL_ERROR, first.stderr
    shown = first.stdout + first.stderr
    assert "Question 1: the outcome of a model request is unknown." in shown
    assert "Bedrock sent no response within 180 seconds (ReadTimeoutError)" in shown
    assert "never sent again" in shown
    assert len(plan.sent) == 2

    continued = _continuation(first.stderr)
    assert continued[-4:] == ["--model", f"bedrock:{SONNET}", "--region", "us-east-1"]
    assert "--yes" not in continued
    second = ask(*continued, "--yes", "--question", "And now?", bedrock=sent)
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert "Hosted model: Amazon Bedrock" in second.stderr, "agreement is asked again"
    assert "1 with an unknown" in second.stderr
    assert second.stdout.startswith("\nQuestion 2: answered.")
    requests = plan.sent
    assert len(requests) == 3
    third = requests[2]["body"]["messages"]
    assert third[0] == {"role": "user", "content": [{"text": QUESTION}]}
    assert third[-1]["content"][-1] == {"text": "And now?"}
    assert requests[1]["body"] != requests[2]["body"]


def test_a_stop_during_a_request_is_never_sent_again(ask: Ask, published, variance, plan) -> None:
    sent = plan(_summary(), {"raise": "KeyboardInterrupt"}, _answer(variance))
    stopped = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=sent,
    )  # fmt: skip
    assert stopped.returncode == cli.EXIT_INTERRUPTED, stopped.stderr
    assert "is not sent again" in stopped.stderr
    assert len(plan.sent) == 2

    resumed = ask(*_continuation(stopped.stderr), stdin="yes\n:quit\n", bedrock=sent)
    assert resumed.returncode == cli.EXIT_OK, resumed.stderr
    out = resumed.stdout
    assert "Send requests to Amazon Bedrock? Type yes to agree: " in out
    assert "Question 1: the outcome of a model request is unknown." in out
    assert len(plan.sent) == 2


def test_a_declined_resume_sends_nothing_and_leaves_the_conversation(
    ask: Ask, published, variance, plan
) -> None:
    sent = plan(_summary(), _answer(variance))
    first = ask(
        "ask", "--published", str(published), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=sent,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_OK, first.stderr
    listed = ask("ask", "--session-db", "analyst.db", "--list-sessions")
    second = ask(*_continuation(first.stderr), stdin="no\n", bedrock=sent)
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert second.stdout.rstrip().endswith("Not agreed. Nothing was sent.")
    assert len(plan.sent) == 2
    assert ask("ask", "--session-db", "analyst.db", "--list-sessions").stdout == listed.stdout


def test_no_bedrock_command_reaches_the_network_or_a_tracer(ask: Ask, published, plan) -> None:
    # Without a plan the child's send step records the attempt and refuses, so a request
    # that got past the gate would fail the check every command runs.
    completed = ask(
        "ask", "--published", str(published), *MODEL, stdin="no\n",
    )  # fmt: skip
    assert completed.returncode == cli.EXIT_OK, completed.stderr
    ask.check_offline()


def test_a_lone_surrogate_from_bedrock_is_refused_and_the_stored_session_resumes(
    ask: Ask, inputs, tmp_path: Path, plan
) -> None:
    # An application named support?assistant: a find for "?" matches it, a find for the
    # lone surrogate the model sent matches nothing.
    scenario = tmp_path / "question mark"
    shutil.copytree(inputs.directory("demo"), scenario)
    ownership_path = scenario / "reference" / "ownership.json"
    ownership = json.loads(ownership_path.read_text("utf-8"))
    (mapping,) = [m for m in ownership["mappings"] if m["mapping_id"] == "own-001"]
    mapping["application_id"] = "support?assistant"
    ownership_path.write_text(json.dumps(ownership), "utf-8")
    variance = Facts.find(
        Facts(open_scenario(scenario)).read("financial_summary"), "variance_amount"
    )
    lone = ok(calls_answer(use("find", {"text": "\ud800"}, "tooluse_find")))
    assert '"\\ud800"' in lone["body"], "sent as the JSON escape"
    sent = plan(lone, _summary(), _answer(variance))

    first = ask(
        "ask", "--input", str(scenario), *MODEL, "--yes", "--session-db", "analyst.db",
        "--question", QUESTION, bedrock=sent,
    )  # fmt: skip
    assert first.returncode == cli.EXIT_MODEL_ERROR, first.stderr
    shown = first.stdout + first.stderr
    assert "Question 1: a model request failed, so the question ended." in shown
    assert "unpaired surrogate (U+D800), which is not a character" in shown
    assert "It was not retried and is not sent again; it stays counted." in shown
    assert "Tool activity" not in shown, "no tool ran"
    assert len(plan.sent) == 1

    second = ask(*_continuation(first.stderr), "--yes", "--question", "Next?", bedrock=sent)
    assert second.returncode == cli.EXIT_OK, second.stderr
    assert "Resumed: 1 question(s) asked and 1 model request(s) made so far" in second.stderr
    assert second.stdout.startswith("\nQuestion 2: answered.")
    requests = plan.sent
    assert len(requests) == 3, "the refused request is never sent again"
    for request in requests[1:]:
        names = [
            block["toolUse"]["name"]
            for message in request["body"]["messages"]
            for block in message["content"]
            if "toolUse" in block
        ]
        assert "find" not in names
