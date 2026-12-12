"""Questions and replies that are not Unicode text are refused before anything keeps them.

Python decodes bytes it cannot read into lone UTF-16 surrogates when the locale asks it to,
and no UTF-8 encoder accepts one. The terminal reads each line as bytes and decodes it
strictly, so such a line is refused whatever the locale; the agent refuses a question or a
reply holding a lone surrogate before it touches the conversation, its counters, its
messages or a checkpoint, whoever calls it. Valid text outside ASCII, emoji included, is
used exactly.
"""

import io

import pytest
from agent_scripts import find_fact, submit, value
from langchain_core.messages import AIMessage, BaseMessage

from ai_cost_intelligence.analyst.agent.scripted import ScriptedChatModel, call, respond
from ai_cost_intelligence.analyst.agent.session import resume_session, start_session
from ai_cost_intelligence.analyst.agent.terminal import InputNotText, read_line

QUESTION = "What is the variance?"
ASK_BILL = respond(call("ask_clarification", {"question": "Which bill?", "options": ["V1", "V2"]}))
EMOJI = "Abweichung \U0001f4c8, caf\u00e9, \u65e5\u672c?"
NOT_TEXT = ["Q\udcff?", "\ud800", "a\udc80b", "\ude00\ud83d"]


def _answer(messages: list[BaseMessage]) -> AIMessage:
    return submit(value(find_fact(messages, "variance_amount")))


@pytest.mark.parametrize("question", NOT_TEXT)
def test_a_question_that_is_not_text_changes_nothing(inputs, tmp_path, question: str) -> None:
    report = inputs.open("demo", "scenario")
    database = str(tmp_path / "analyst.db")
    model = ScriptedChatModel(steps=[respond(call("financial_summary")), _answer])
    with start_session(database, report, model) as agent:
        with pytest.raises(ValueError, match="a question must be Unicode text, and this one"):
            agent.ask(question)
        assert agent.conversation.budget.requests == 0
        assert agent.values().get("messages", []) == []
        assert agent.sent == []
        turn = agent.ask(EMOJI)
        assert turn.status == "answered"
        thread = agent.thread
    assert model.requests[0]["messages"][-1].content == EMOJI
    with resume_session(database, thread, ScriptedChatModel(steps=[])) as agent:
        assert agent.values()["messages"][0].content == EMOJI
        assert agent.conversation.budget.requests == 2


@pytest.mark.parametrize("reply", NOT_TEXT)
def test_a_reply_that_is_not_text_leaves_the_clarification_waiting(
    inputs, tmp_path, reply: str
) -> None:
    report = inputs.open("demo", "scenario")
    database = str(tmp_path / "analyst.db")
    model = ScriptedChatModel(steps=[respond(call("financial_summary")), ASK_BILL])
    with start_session(database, report, model) as agent:
        assert agent.ask(QUESTION).status == "awaiting_clarification"
        thread = agent.thread
        before = agent.values()
        with pytest.raises(ValueError, match="a reply must be Unicode text, and this one"):
            agent.reply(reply)
        assert agent.conversation.pending is not None
        assert agent.conversation.budget.requests == 2
        assert agent.values() == before
    assert len(model.requests) == 2

    later = ScriptedChatModel(steps=[_answer])
    with resume_session(database, thread, later) as agent:
        assert agent.conversation.pending is not None
        assert agent.reply("the final bill \U0001f9fe").status == "answered"
    assert len(later.requests) == 1


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"Q\xff?\n", "it is not utf-8 text (byte 2 of the line, 0xff, cannot be decoded)"),
        (b"\xed\xa0\x80\n", "it is not utf-8 text (byte 1 of the line, 0xed, cannot be decoded)"),
        (
            b"ok \xf0\x9f\x93\n",
            "it is not utf-8 text (byte 4 of the line, 0xf0, cannot be decoded)",
        ),
    ],
)
@pytest.mark.parametrize("errors", ["strict", "surrogateescape", "replace"])
def test_a_line_of_bytes_is_decoded_strictly_whatever_the_stream_would_do(
    data: bytes, why: str, errors: str
) -> None:
    stream = io.TextIOWrapper(io.BytesIO(data + b"next\n"), encoding="utf-8", errors=errors)
    with pytest.raises(InputNotText) as refused:
        read_line(stream)
    assert str(refused.value) == why
    assert read_line(stream) == "next\n", "only the refused line was consumed"
    assert read_line(stream) == ""


def test_valid_text_is_read_exactly() -> None:
    line = f"{EMOJI} \U0001f9fe\n"
    stream = io.TextIOWrapper(io.BytesIO(line.encode() + b"\n"), encoding="utf-8")
    assert read_line(stream) == line
    assert read_line(stream) == "\n"
    assert read_line(stream) == ""


@pytest.mark.parametrize("text", NOT_TEXT)
def test_text_holding_a_lone_surrogate_is_refused(text: str) -> None:
    with pytest.raises(InputNotText, match=r"it holds an unpaired surrogate \(U\+D[89A-F]"):
        read_line(io.StringIO(text + "\n"))
    assert read_line(io.StringIO(EMOJI + "\n")) == EMOJI + "\n"
