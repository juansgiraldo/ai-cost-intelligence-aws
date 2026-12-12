"""Typed answers: the statements a model submits, and the checks that each must pass.

Every financial claim is a typed statement that names facts already delivered to the model,
and every field the model gives is checked together against those facts: a right number
under the wrong subject, qualifier, unit, basis or amount basis matches nothing. The model
never writes a figure. The program writes each statement's sentence from the fact itself,
so a value keeps its exact digits and sign, and an unknown stays unknown.

- A `value` states a known fact. Status facts are stated with `status`, which names which of
  the three separate statuses the fact belongs to: financial review, ownership or allocation.
- An `unknown` states a fact whose value is null, with the fact's own reason.
- A `difference` names a difference a helper calculated and the two facts it subtracted, in
  order. A `comparison` names a `compare_facts` result and its two operands, in order.
- An `unsupported` statement says that a request is outside what the analyst does.

A fact counts as delivered only once a tool result holding it reached the model. A fact the
registry holds from an unread page, a withheld result or a refused call cannot be cited.

Optional prose joins the statements. Only its form is checked: it may refer to statements
as `[S1]`, and it may not hold a number written in digits, other than a date or a digit
inside an identifier such as `R7` or `own-004`. Numbers written as words are not caught.
What it says is not verified.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from re import compile as regex
from typing import Any

from ai_cost_intelligence.analyst.calculations import (
    FACT_RELATION_POLICY_ID,
    TOKEN_DIFFERENCE_POLICY_ID,
)
from ai_cost_intelligence.analyst.facts import Fact, FactId
from ai_cost_intelligence.analyst.schemas import (
    STATUS_KINDS,
    SUBMIT_ANSWER,
    check_arguments,
    schema_of,
)
from ai_cost_intelligence.reconciliation.revision_difference import REVISION_DIFFERENCE_POLICY_ID

__all__ = [
    "STATUS_MEASURES",
    "Answer",
    "Failure",
    "Statement",
    "check_answer",
]

STATUS_MEASURES: dict[str, frozenset[str]] = {
    "financial_review": frozenset(["financial_review", "review_reason", "bridge_requires_review"]),
    "ownership": frozenset(
        [
            "ownership_status",
            "ownership_reason",
            "every_request_attributed",
            "tag_ownership_status",
        ]
    ),
    "allocation": frozenset(
        ["allocation_available", "every_line_fully_allocated", "allocation_stale"]
    ),
}
assert set(STATUS_MEASURES) == set(STATUS_KINDS)
_KIND_OF = {measure: kind for kind, measures in STATUS_MEASURES.items() for measure in measures}

# A difference is a helper's subtraction of two facts, in this order.
DIFFERENCES: dict[str, str] = {
    "bill_difference": REVISION_DIFFERENCE_POLICY_ID,
    "charge_type_change": REVISION_DIFFERENCE_POLICY_ID,
    "charge_key_change": REVISION_DIFFERENCE_POLICY_ID,
    "source_difference": TOKEN_DIFFERENCE_POLICY_ID,
}

# Amounts, percentages and token figures, written as figures, and any other number written
# in digits on its own, such as "a bill of 0". Digits inside an identifier, such as R7,
# own-004 or cur-2026-10-final, and ISO dates are not figures in this sense.
_FIGURES = (
    regex(r"\d[\d,]*\.\d+"),  # 0.12, 4,000.50
    regex(r"\d+(\.\d+)?\s*(%|percent\b|per cent\b)"),
    regex(r"\d{1,3}(,\d{3})+"),  # 48,000
    regex(r"(?<![\w-])\d{5,}(?![\w-])"),  # 48000
    regex(r"(USD|EUR|GBP|\$|€|£)\s*-?\d|\d\s*(USD|EUR|GBP)\b"),
    regex(r"\d\s*(tokens?|cents?|dollars?)\b"),
)
_STATEMENT_REFERENCE = regex(r"\[S(\d{1,3})\]")
_WORD = regex(r"[^\s()\[\]{}<>\"'`:;!?/,]+")
_DATE = regex(r"\d{4}-\d{2}-\d{2}")


def _bare_number(prose: str) -> bool:
    """Whether some word is a number in digits: it holds a digit and no letter."""
    for match in _WORD.finditer(prose):
        word = match.group().strip(".-")
        digits = any(c.isdigit() for c in word) and not any(c.isalpha() for c in word)
        if digits and not _DATE.fullmatch(word):
            return True
    return False


@dataclass(frozen=True)
class Failure:
    """One failed check: the statement's position (None for the whole answer) and a code."""

    statement: int | None
    code: str
    field: str | None = None

    def for_model(self) -> dict[str, object]:
        return {"statement": self.statement, "field": self.field, "code": self.code}


@dataclass(frozen=True)
class Statement:
    """One accepted statement, as the model gave it. Its facts were all checked."""

    kind: str
    fields: tuple[tuple[str, Any], ...]

    def get(self, name: str) -> Any:
        return dict(self.fields).get(name)

    def facts(self) -> tuple[FactId, ...]:
        """Every fact the statement names, in the order it names them."""
        found = []
        for name in ("fact", "minuend", "subtrahend", "left", "right"):
            value = self.get(name)
            if value is not None:
                found.append(FactId(value))
        found += [FactId(value) for value in self.get("closest") or ()]
        return tuple(found)


@dataclass(frozen=True)
class Answer:
    """An accepted answer: its statements, numbered S1 onwards, and the unchecked prose."""

    statements: tuple[Statement, ...]
    prose: str | None


def check_answer(
    arguments: object,
    lookup: Callable[[str], Fact | None],
    delivered: Collection[str],
) -> Answer | list[Failure]:
    """The accepted answer, or every failed check.

    `lookup` finds a fact in the registry, and `delivered` holds the ids of facts that
    reached the model in a delivered tool result.
    """
    schema = schema_of(SUBMIT_ANSWER)
    assert schema is not None
    problems = check_arguments(schema.parameters, arguments)
    if problems:
        return [_shape_failure(path, code) for path, code in problems]
    assert isinstance(arguments, Mapping)
    failures: list[Failure] = []
    statements = []
    for index, raw in enumerate(arguments["statements"]):
        found = _check_statement(index, raw, lookup, delivered)
        failures += found
        fields = ((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(raw.items()))
        statements.append(Statement(raw["type"], tuple(fields)))
    prose = arguments.get("prose")
    if prose is not None:
        failures += _check_prose(prose, len(statements))
    if failures:
        return failures
    return Answer(tuple(statements), prose)


def _shape_failure(path: str, code: str) -> Failure:
    parts = [part for part in path.split("/") if part]
    if len(parts) > 1 and parts[0] == "statements" and parts[1].isdigit():
        return Failure(int(parts[1]), code, parts[2] if len(parts) > 2 else None)
    return Failure(None, code, parts[0] if parts else None)


# --- Statements --------------------------------------------------------------------------


def _check_statement(
    index: int,
    raw: Mapping[str, Any],
    lookup: Callable[[str], Fact | None],
    delivered: Collection[str],
) -> list[Failure]:
    failures: list[Failure] = []

    def fail(code: str, field: str | None = None) -> None:
        failures.append(Failure(index, code, field))

    def fact(field: str) -> Fact | None:
        found = lookup(raw[field])
        if found is None:
            fail("unknown_fact", field)
            return None
        if found.id not in delivered:
            fail("fact_not_delivered", field)
            return None
        if not found.evidence:
            fail("no_evidence", field)
            return None
        return found

    def same(field: str, stated: Any, actual: Any) -> None:
        if stated != (None if actual is None else str(actual)):
            fail(f"wrong_{field}", field)

    kind = raw["type"]
    if kind == "unsupported":
        for position, _ in enumerate(raw["closest"]):
            found = lookup(raw["closest"][position])
            if found is None:
                fail("unknown_fact", "closest")
            elif found.id not in delivered:
                fail("fact_not_delivered", "closest")
        return failures

    main = fact("fact")
    if kind == "value" and main is not None:
        if main.measure in _KIND_OF:
            fail("use_status_statement", "fact")
        elif main.value is None:
            fail("fact_is_unknown", "fact")
        for field in ("subject", "measure", "qualifier", "unit", "basis", "amount_basis"):
            same(field, raw[field], getattr(main, field))
    elif kind == "unknown" and main is not None:
        fields = ["subject", "measure", "qualifier"]
        if main.value is not None:
            fail("fact_is_known", "fact")
        else:
            fields.append("reason")
        for field in fields:
            same(field, raw[field], getattr(main, field))
    elif kind == "difference":
        fact("minuend")
        fact("subtrahend")
        if main is not None:
            if DIFFERENCES.get(main.measure) != main.origin or len(main.operands) != 2:
                fail("not_a_difference", "fact")
            elif main.operands != (raw["minuend"], raw["subtrahend"]):
                fail("wrong_operands", "minuend")
            elif main.value is None:
                fail("fact_is_unknown", "fact")
    elif kind == "comparison":
        fact("left")
        fact("right")
        if main is not None:
            if main.measure != "relation" or main.origin != FACT_RELATION_POLICY_ID:
                fail("not_a_comparison", "fact")
            elif main.operands != (raw["left"], raw["right"]):
                fail("wrong_operands", "left")
            elif main.value != raw["relation"]:
                fail("wrong_relation", "relation")
    elif kind == "status" and main is not None:
        actual = _KIND_OF.get(main.measure)
        if actual is None:
            fail("not_a_status", "fact")
        elif actual != raw["kind"]:
            fail("wrong_status_kind", "kind")
        elif main.value is None:
            fail("fact_is_unknown", "fact")
        elif main.value != raw["code"]:
            fail("wrong_status_code", "code")
    return failures


# --- Prose -------------------------------------------------------------------------------


def _check_prose(prose: str, count: int) -> list[Failure]:
    failures = []
    if any(ord(c) < 32 and c not in "\n" or 0x7F <= ord(c) < 0xA0 for c in prose):
        failures.append(Failure(None, "invalid_prose", "prose"))
    if any(pattern.search(prose) for pattern in _FIGURES) or _bare_number(prose):
        failures.append(Failure(None, "figure_in_prose", "prose"))
    for match in _STATEMENT_REFERENCE.finditer(prose):
        if not 1 <= int(match.group(1)) <= count:
            failures.append(Failure(None, "unknown_statement_reference", "prose"))
            break
    return failures
