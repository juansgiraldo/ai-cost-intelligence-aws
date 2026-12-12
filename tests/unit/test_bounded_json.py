"""Bounded JSON: text read or checked here must be Unicode text, refused otherwise, never repaired.

JSON may spell a lone UTF-16 surrogate with an escape such as \\ud800. Python reads it into a
string no UTF-8 encoder accepts, so every string and member name is checked once read, and
a parsed value is checked the same way. A surrogate pair escape reads as the one character
it encodes and is accepted, as is the same character written directly.
"""

import json
import re

import pytest

from ai_cost_intelligence.analyst.bounded_json import (
    BoundsError,
    loads,
    surrogate_problem,
    value_problem,
)


def _read(text: str):
    return loads(text, subject="the text", holder="a text")


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (r'"\ud800"', "the text holds text with an unpaired surrogate (U+D800)"),
        (r'"a\udfffb"', "the text holds text with an unpaired surrogate (U+DFFF)"),
        (r'["ok", "\udc00"]', "the text holds text with an unpaired surrogate (U+DC00)"),
        (r'{"a": {"b": ["\ud83dx"]}}', "unpaired surrogate (U+D83D)"),
        (r'"\ude00\ud83d"', "unpaired surrogate (U+DE00)"),
        (r'"\ud83d\ud83d"', "unpaired surrogate (U+D83D)"),
        (r'"\ud83d"', "unpaired surrogate (U+D83D)"),
        (r'{"\ud800": 1}', "the text holds a member name with an unpaired surrogate (U+D800)"),
        (r'{"x": {"k\udbffey": 1}}', "a member name with an unpaired surrogate (U+DBFF)"),
    ],
)
def test_text_holding_a_lone_surrogate_is_refused(text: str, problem: str) -> None:
    with pytest.raises(BoundsError, match=re.escape(problem)):
        _read(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r'"\ud83d\ude00"', "\U0001f600"),
        ('"\U0001f600"', "\U0001f600"),
        (r'"\ud83d\udcc8 caf\u00e9"', "\U0001f4c8 caf\u00e9"),
        ('"\u65e5\u672c caf\u00e9 \U0001f4c8"', "\u65e5\u672c caf\u00e9 \U0001f4c8"),
        (r'{"\ud83d\ude00": ["\udbff\udfff"]}', {"\U0001f600": ["\U0010ffff"]}),
        (r'"\ud7ff\ue000"', "\ud7ff\ue000"),
    ],
)
def test_valid_unicode_reads_unchanged(text: str, expected: object) -> None:
    assert _read(text) == expected
    assert value_problem(expected) is None


def test_every_escape_a_json_encoder_writes_reads_back() -> None:
    value = {
        "text": "\U0001f4c8 caf\u00e9 \u65e5\u672c \U0001f600 \U0010ffff",
        "list": ["\u00e9", "\U0001f9ea"],
    }
    for ascii_only in (True, False):
        assert _read(json.dumps(value, ensure_ascii=ascii_only)) == value


@pytest.mark.parametrize(
    "value",
    [
        "\ud800",
        ["a", "b\udc00"],
        {"k": {"deeper": ["\udfff"]}},
        {"\ud800": 1},
        {"ok": {"\ude00": None}},
    ],
)
def test_a_parsed_value_holding_a_lone_surrogate_is_refused(value: object) -> None:
    problem = value_problem(value)
    assert problem is not None and "unpaired surrogate" in problem


def test_a_surrogate_is_named_by_its_code_point() -> None:
    assert surrogate_problem("ok \U0001f600") is None
    assert (
        surrogate_problem("x\udc80y") == "an unpaired surrogate (U+DC80), which is not a character"
    )
