"""Reading JSON so that a document can mean only one thing."""

import sys

import pytest

from ai_cost_intelligence.ingestion.strict_json import StrictJsonError, loads


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        ('{"a": 1, "a": 1}', "repeats a key"),
        ('{"a": {"b": [{"c": 1, "c": 2}]}}', "repeats a key"),
        ('[{"x": [1, {"y": 1, "y": 1}]}]', "repeats a key"),
        ("NaN", "has a number that is not finite"),
        ('{"a": [-Infinity]}', "has a number that is not finite"),
        ('{"a": {"b": 1e999}}', "has a number that is not finite"),
        ("[-1e999]", "has a number that is not finite"),
        ("1E309", "has a number that is not finite"),
        ("9" * (sys.get_int_max_str_digits() + 1), "has an integer too long to read"),
        ("[" * 100_000 + "]" * 100_000, "nests too deeply"),
        ("{not json", "is not valid JSON"),
        ("", "is not valid JSON"),
        (b"\xff\xfe\x00", "is not valid JSON"),
    ],
)
def test_a_document_that_could_be_read_two_ways_is_refused(document, problem: str) -> None:
    with pytest.raises(StrictJsonError) as refused:
        loads(document)
    assert refused.value.problem == problem == str(refused.value)
    assert refused.value.__context__ is None and refused.value.__cause__ is None


def test_a_refusal_quotes_nothing_from_the_document() -> None:
    with pytest.raises(StrictJsonError) as refused:
        loads('{"secret-bucket": 1, "secret-bucket": 2}')
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize(
    ("document", "value"),
    [
        (
            '{"a": [1, -0.0, 1.5e3, 2.5E-3, "x", null, true, false]}',
            {"a": [1, -0.0, 1500.0, 0.0025, "x", None, True, False]},
        ),
        ("1.7976931348623157e308", 1.7976931348623157e308),
        ("123456789012345678901234567890", 123456789012345678901234567890),
        ('{"a": 1, "b": {"a": 2}}', {"a": 1, "b": {"a": 2}}),
    ],
)
def test_finite_numbers_and_distinct_keys_read_as_written(document: str, value: object) -> None:
    assert loads(document) == value
