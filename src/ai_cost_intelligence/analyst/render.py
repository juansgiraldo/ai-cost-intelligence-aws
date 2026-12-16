"""Local rendering: an answer as the user reads it, written by the program, not the model.

Each statement's sentence is built from its fact: the exact value text with its sign, its
unit, its basis and amount basis, the subject resolved from its handle, and the evidence ids,
whose references are listed in full at the end. The reading conditions come first, and the
three separate statuses follow the statements, each on its own line.

Report-derived text and model prose reach a terminal only through `escape`, which replaces
control characters, escape sequences and invisible formatting characters, such as
direction overrides, with a visible code. The model's prose is printed apart, under a
heading that says its meaning was not verified.

The same content is also available as structured views (`answer_view`, `unverified_view`,
`clarification_view`, `activity_view`), for a terminal presentation that lays it out
differently. A view holds the escaped texts the plain renderer prints, part by part, and
each statement's `sentence` is exactly its plain line, so the two never say different
things.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from unicodedata import category

from ai_cost_intelligence.analyst.answer import Answer, Statement
from ai_cost_intelligence.analyst.conversation import Clarification
from ai_cost_intelligence.analyst.facts import Fact, FactId, ValueKind
from ai_cost_intelligence.analyst.tools import Analyst

__all__ = [
    "ActivityView",
    "AnswerView",
    "ClarificationView",
    "FactView",
    "ReferenceView",
    "StatementView",
    "activity_view",
    "answer_view",
    "clarification_view",
    "escape",
    "render_activity",
    "render_answer",
    "render_clarification",
    "render_evidence",
    "render_unverified",
    "unverified_view",
]

BASIS_LABELS = {
    "measured_usage": "measured usage",
    "estimated_cost": "estimated cost",
    "billed_charge": "billed charge",
    "policy_allocation": "policy allocation",
    "calculated_difference": "calculated difference",
    "declared": "declared",
    "count": "count",
    "status": "status",
}
AMOUNT_BASIS_LABELS = {
    "net_unblended_cost": "net unblended cost",
    "unblended_cost": "unblended cost",
    "net_else_unblended_per_row": "net cost where stated, else unblended, per row",
    "basis_not_established": "amount basis not established",
    "basis_differs": "amount bases differ",
}
PROSE_HEADING = (
    "Model's explanation (not verified: only its form was checked, and it holds no numbers "
    "in digits):"
)


def escape(text: object) -> str:
    """Text safe to print: every control or invisible formatting character made visible."""
    out = []
    for char in str(text):
        if char == "\n":
            out.append("\\n")
        elif category(char) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp") or char == "\\":
            out.append("\\\\" if char == "\\" else f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return "".join(out)


def _prose(text: str) -> list[str]:
    """Model prose keeps its line breaks, and everything else is escaped."""
    return ["  " + escape(line) for line in text.split("\n")]


class _Writer:
    def __init__(self, analyst: Analyst) -> None:
        self.analyst = analyst
        self.evidence: dict[str, None] = {}

    def name(self, value: object) -> str:
        """A subject or qualifier: a code as it is, a handle with its local value."""
        if value is None:
            return ""
        found = self.analyst.lookup(str(value))
        if found is None:
            return escape(value)
        kind, identifier = found
        shown = " / ".join(identifier) if isinstance(identifier, tuple) else identifier
        return f"{escape(value)} ({escape(kind)} {escape(shown)})"

    def measure(self, fact: Fact) -> str:
        label = str(fact.measure).replace("_", " ")
        subject = self.name(fact.subject)
        qualifier = "" if fact.qualifier is None else f", {self.name(fact.qualifier)}"
        return f"{label} of {subject}{qualifier}"

    def value(self, fact: Fact) -> str:
        if fact.value is None:
            return f"unknown ({escape(fact.reason)})"
        unit = "" if fact.unit is None else str(fact.unit)
        if fact.kind == ValueKind.PERCENT:
            unit = "percent"
        return f"{fact.value} {escape(unit)}".rstrip()

    def label_parts(self, fact: Fact) -> list[str]:
        parts = [BASIS_LABELS[str(fact.basis)]]
        if fact.amount_basis is not None:
            parts.append(AMOUNT_BASIS_LABELS[str(fact.amount_basis)])
        if str(fact.origin) != "engine":
            parts.append(f"by {escape(fact.origin)}")
        return parts

    def label(self, fact: Fact) -> str:
        return "[" + "; ".join(self.label_parts(fact)) + "]"

    def cite(self, facts: Iterable[Fact]) -> str:
        ids = []
        for fact in facts:
            for evidence in fact.evidence:
                self.evidence.setdefault(str(evidence))
                if str(evidence) not in ids:
                    ids.append(str(evidence))
        return "[" + ", ".join(ids) + "]"

    def fact(self, fact_id: object) -> Fact:
        found = self.analyst.facts.get(str(fact_id))
        assert found is not None, "an accepted statement names only known facts"
        return found

    def sentence(self, statement: Statement) -> str:
        kind, get = statement.kind, statement.get
        if kind == "value":
            fact = self.fact(get("fact"))
            return (
                f"{self.measure(fact)}: {self.value(fact)} {self.label(fact)}  {self.cite([fact])}"
            )
        if kind == "unknown":
            fact = self.fact(get("fact"))
            return f"{self.measure(fact)}: {self.value(fact)}  {self.cite([fact])}"
        if kind == "difference":
            fact, first, second = (self.fact(get(n)) for n in ("fact", "minuend", "subtrahend"))
            return (
                f"{self.measure(fact)}: {self.value(fact)} {self.label(fact)}, which is "
                f"{self.value(first)} minus {self.value(second)}  "
                f"{self.cite([fact, first, second])}"
            )
        if kind == "comparison":
            fact, left, right = (self.fact(get(n)) for n in ("fact", "left", "right"))
            return (
                f"{self.measure(left)}, {self.value(left)}, is {escape(fact.value)} "
                f"{'to' if fact.value == 'equal' else 'than'} {self.measure(right)}, "
                f"{self.value(right)}  {self.cite([fact, left, right])}"
            )
        if kind == "status":
            fact = self.fact(get("fact"))
            heading = str(get("kind")).replace("_", " ")
            return f"{heading} status, {self.measure(fact)}: {fact.value}  {self.cite([fact])}"
        if kind == "unsupported":
            closest = [self.fact(fact_id) for fact_id in get("closest") or ()]
            text = f"Not supported: {escape(str(get('request')).replace('_', ' '))}."
            if closest:
                shown = "; ".join(f"{self.measure(f)}: {self.value(f)}" for f in closest)
                text += f" Closest available: {shown}  {self.cite(closest)}"
            return text
        raise AssertionError(kind)

    def conditions(self) -> list[str]:
        found = self.analyst.reading_conditions()
        if not found:
            return ["Reading conditions: none"]
        return ["Reading conditions: " + ", ".join(escape(code) for code in found)]

    def statuses(self) -> list[str]:
        statuses = self.analyst.statuses()
        review, ownership = statuses["financial_review"], statuses["ownership"]
        allocation = statuses["allocation"]
        reasons = ", ".join(escape(reason) for reason in review["reasons"])
        if allocation["available"]:
            fully = allocation["every_line_fully_allocated"]
            allocated = "every line fully allocated" if fully else "not every line fully allocated"
        else:
            allocated = "unavailable (no_complete_bill)"
        return [
            f"Financial review: {'REQUIRED' if review['required'] else 'not required'}"
            + (f" ({reasons})" if reasons else ""),
            (
                f"Ownership: {ownership['attributed']} of {ownership['requests']} attributed, "
                f"{ownership['unattributed']} unattributed, {ownership['conflict']} in conflict"
            ),
            f"Allocation: {allocated}",
        ]

    def references(self) -> list[str]:
        return [self.reference(evidence_id) for evidence_id in self.evidence]

    def reference_parts(self, evidence_id: str) -> tuple[str, str]:
        """An evidence reference's escaped kind and detail."""
        found = self.analyst.evidence_reference(evidence_id)
        assert found is not None
        members = found.describe()
        kind = members.pop("kind")
        detail = "; ".join(
            f"{name} {escape(' / '.join(v) if isinstance(v, list) else v)}"
            for name, v in members.items()
        )
        return escape(kind), detail

    def reference(self, evidence_id: str) -> str:
        kind, detail = self.reference_parts(evidence_id)
        return f"{evidence_id}  {kind}: {detail}"

    # -- Structured views -----------------------------------------------------------------

    def fact_view(self, fact: Fact) -> "FactView":
        return FactView(
            id=str(fact.id),
            measure=str(fact.measure),
            phrase=self.measure(fact),
            subject=str(fact.subject) if fact.subject is not None else "",
            subject_text=self.name(fact.subject),
            qualifier_text="" if fact.qualifier is None else self.name(fact.qualifier),
            value=self.value(fact),
            known=fact.value is not None,
            reason=None if fact.reason is None else escape(fact.reason),
            labels=tuple(self.label_parts(fact)),
            evidence=tuple(_ids([fact])),
        )

    def statement_view(self, number: int, statement: Statement) -> "StatementView":
        # The sentence is written first, as the plain renderer writes it, so that the
        # evidence is registered in the same order.
        sentence = self.sentence(statement)
        kind, get = statement.kind, statement.get
        if kind == "unsupported":
            closest = [self.fact(fact_id) for fact_id in get("closest") or ()]
            return StatementView(
                number=number,
                kind=kind,
                sentence=sentence,
                request=escape(str(get("request")).replace("_", " ")),
                closest=tuple(self.fact_view(f) for f in closest),
                citations=tuple(_ids(closest)),
            )
        fact = self.fact(get("fact"))
        operands: list[Fact] = []
        relation = None
        if kind == "difference":
            operands = [self.fact(get("minuend")), self.fact(get("subtrahend"))]
        elif kind == "comparison":
            operands = [self.fact(get("left")), self.fact(get("right"))]
            relation = escape(fact.value)
        elif kind == "status":
            relation = str(get("kind")).replace("_", " ")
        return StatementView(
            number=number,
            kind=kind,
            sentence=sentence,
            fact=self.fact_view(fact),
            operands=tuple(self.fact_view(f) for f in operands),
            relation=relation,
            citations=tuple(_ids([fact, *operands])),
        )

    def status_view(self) -> dict[str, Any]:
        statuses = self.analyst.statuses()
        review = statuses["financial_review"]
        return {
            "financial_review": {
                "required": review["required"],
                "reasons": [escape(reason) for reason in review["reasons"]],
            },
            "ownership": dict(statuses["ownership"]),
            "allocation": dict(statuses["allocation"]),
        }

    def reference_views(self) -> tuple["ReferenceView", ...]:
        return tuple(
            ReferenceView(evidence_id, *self.reference_parts(evidence_id))
            for evidence_id in self.evidence
        )


def _ids(facts: Iterable[Fact]) -> list[str]:
    """The evidence ids of facts, in order and once each, as `_Writer.cite` lists them."""
    ids: list[str] = []
    for fact in facts:
        for evidence in fact.evidence:
            if str(evidence) not in ids:
                ids.append(str(evidence))
    return ids


@dataclass(frozen=True)
class FactView:
    """One fact as the plain renderer shows it, part by part; every text is escaped.

    `phrase` is the plain "measure of subject" text, `value` the exact value with its unit,
    or `unknown (reason)`, and `labels` the basis, amount basis and origin labels.
    """

    id: str
    measure: str
    phrase: str
    subject: str
    subject_text: str
    qualifier_text: str
    value: str
    known: bool
    reason: str | None
    labels: tuple[str, ...]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class StatementView:
    """One accepted statement. `sentence` is exactly the plain line after `S{number}  `.

    `fact` is the stated fact (none for an unsupported request); `operands` are a
    difference's minuend and subtrahend or a comparison's left and right; `relation` is a
    comparison's relation or a status statement's category.
    """

    number: int
    kind: str
    sentence: str
    fact: FactView | None = None
    operands: tuple[FactView, ...] = ()
    relation: str | None = None
    request: str | None = None
    closest: tuple[FactView, ...] = ()
    citations: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReferenceView:
    """An evidence reference: its id, and its escaped kind and detail."""

    id: str
    kind: str
    detail: str


@dataclass(frozen=True)
class AnswerView:
    """An answer, or the facts gathered when there is none, with what surrounds it.

    `conditions` are the reading conditions' codes. For an answer, `statements` are its
    statements and `prose` the model's unverified text; without one, `outcome` says why
    and `facts` are the facts gathered so far. `statuses` are the three separate
    statuses, with escaped reason codes.
    """

    conditions: tuple[str, ...]
    statements: tuple[StatementView, ...] = ()
    prose: str | None = None
    outcome: str | None = None
    facts: tuple[FactView, ...] = ()
    statuses: dict[str, Any] = field(default_factory=dict)
    references: tuple[ReferenceView, ...] = ()


@dataclass(frozen=True)
class ClarificationView:
    """A clarification the model asked for: its escaped question and named options."""

    question: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class ActivityView:
    """One tool call: its question, the tool and the handles it named, status and rows."""

    question: str
    tool: str
    handles: tuple[str, ...]
    status: str
    ok: bool
    detail: str


def render_answer(analyst: Analyst, answer: Answer) -> str:
    """An accepted answer, every figure and label written from its fact."""
    writer = _Writer(analyst)
    lines = [*writer.conditions(), ""]
    for number, statement in enumerate(answer.statements, start=1):
        lines.append(f"S{number}  {writer.sentence(statement)}")
    if answer.prose:
        lines += ["", PROSE_HEADING, *_prose(answer.prose)]
    lines += ["", *writer.statuses(), "", *writer.references()]
    return "\n".join(lines)


def render_unverified(analyst: Analyst, delivered: Iterable[FactId], outcome: str) -> str:
    """The facts delivered so far, when no verified answer was produced."""
    writer = _Writer(analyst)
    lines = [
        *writer.conditions(),
        "",
        f"No verified answer was produced ({escape(outcome)}).",
        "Facts gathered so far, which no answer has stated:",
    ]
    for fact_id in delivered:
        fact = writer.fact(fact_id)
        lines.append(
            f"{fact.id}  {writer.measure(fact)}: {writer.value(fact)} {writer.label(fact)}  "
            f"{writer.cite([fact])}"
        )
    lines += ["", *writer.statuses(), "", *writer.references()]
    return "\n".join(lines)


def render_clarification(analyst: Analyst, clarification: Clarification) -> str:
    """A question the model asked the user, in its own words, with the options it named."""
    writer = _Writer(analyst)
    lines = [
        "The analyst asks (the model's words, not verified):",
        f"  {escape(clarification.question)}",
    ]
    if clarification.options:
        lines.append("Options:")
        lines += [f"  {writer.name(option)}" for option in clarification.options]
    return "\n".join(lines)


def render_evidence(analyst: Analyst, evidence_ids: Iterable[str]) -> str:
    """The full references behind evidence ids this conversation has returned."""
    writer = _Writer(analyst)
    lines = []
    for evidence_id in evidence_ids:
        if analyst.evidence_reference(evidence_id) is None:
            lines.append(f"{escape(evidence_id)}  not an evidence id returned in this conversation")
        else:
            lines.append(writer.reference(evidence_id))
    return "\n".join(lines)


def render_activity(analyst: Analyst, entries: Iterable[dict[str, object]]) -> str:
    """Tool activity: which tool ran, on which handles, with what status and rows.

    Nothing the model wrote is shown but tool names and the handles and fact ids it named,
    each resolved locally. A name that is no tool is shown as unknown.
    """
    writer = _Writer(analyst)
    lines = []
    for entry in entries:
        tool = entry.get("tool")
        named = entry.get("handles")
        handles = [writer.name(h) for h in named] if isinstance(named, list) else []
        status = escape(entry.get("status"))
        reason = entry.get("reason")
        if reason is not None:
            status += f" ({escape(reason)})"
        rows = entry.get("rows")
        detail = f"{rows} row{'' if rows == 1 else 's'}" if isinstance(rows, int) else ""
        if entry.get("next") is not None:
            detail += f", more from {escape(entry['next'])}"
        shown = escape(tool) if tool is not None else "unknown tool"
        parts = [f"Q{escape(entry.get('question'))}", " ".join([shown, *handles]), status]
        lines.append("  ".join(part for part in [*parts, detail] if part))
    return "\n".join(lines)


# --- Structured views ----------------------------------------------------------------------


def answer_view(analyst: Analyst, answer: Answer) -> AnswerView:
    """What `render_answer` prints, part by part."""
    writer = _Writer(analyst)
    conditions = tuple(escape(code) for code in analyst.reading_conditions())
    statements = tuple(
        writer.statement_view(number, statement)
        for number, statement in enumerate(answer.statements, start=1)
    )
    return AnswerView(
        conditions=conditions,
        statements=statements,
        prose=answer.prose or None,
        statuses=writer.status_view(),
        references=writer.reference_views(),
    )


def unverified_view(analyst: Analyst, delivered: Iterable[FactId], outcome: str) -> AnswerView:
    """What `render_unverified` prints, part by part."""
    writer = _Writer(analyst)
    conditions = tuple(escape(code) for code in analyst.reading_conditions())
    facts = []
    for fact_id in delivered:
        fact = writer.fact(fact_id)
        writer.cite([fact])  # registers its evidence, as the plain renderer does
        facts.append(writer.fact_view(fact))
    return AnswerView(
        conditions=conditions,
        outcome=escape(outcome),
        facts=tuple(facts),
        statuses=writer.status_view(),
        references=writer.reference_views(),
    )


def clarification_view(analyst: Analyst, clarification: Clarification) -> ClarificationView:
    """What `render_clarification` prints, part by part."""
    writer = _Writer(analyst)
    return ClarificationView(
        question=escape(clarification.question),
        options=tuple(writer.name(option) for option in clarification.options or ()),
    )


def activity_view(analyst: Analyst, entries: Iterable[dict[str, object]]) -> list[ActivityView]:
    """What `render_activity` prints, one view per tool call."""
    writer = _Writer(analyst)
    views = []
    for entry in entries:
        tool = entry.get("tool")
        named = entry.get("handles")
        handles = [writer.name(h) for h in named] if isinstance(named, list) else []
        status = escape(entry.get("status"))
        reason = entry.get("reason")
        if reason is not None:
            status += f" ({escape(reason)})"
        rows = entry.get("rows")
        detail = f"{rows} row{'' if rows == 1 else 's'}" if isinstance(rows, int) else ""
        if entry.get("next") is not None:
            detail += f", more from {escape(entry['next'])}"
        views.append(
            ActivityView(
                question=f"Q{escape(entry.get('question'))}",
                tool=escape(tool) if tool is not None else "unknown tool",
                handles=tuple(handles),
                status=status,
                ok=entry.get("status") == "ok",
                detail=detail,
            )
        )
    return views
