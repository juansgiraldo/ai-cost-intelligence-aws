"""The styled view of an `ask` conversation: its header, tool activity and each turn.

Everything shown comes from the structured views in `analyst.render`, which hold the same
escaped texts the plain renderer prints. An answer names each figure by a readable label
and keeps its exact value, its basis labels and its evidence ids; the reading conditions,
the three separate statuses and every evidence reference in full follow it. The model's
prose is set apart under a heading that says its meaning was not verified. A turn without
an answer, a clarification and every message about how a question ended keep the plain
wording. The header says where the input came from, whether it is declared synthetic, which
model answers and whether it is scripted or hosted, whether the session is stored, and that
matching digests show consistency, not authenticity. Below NARROW columns it keeps only
those, in about four lines; the plain header, with --plain, gives the full wording and the
limits.

The hosted-model disclosure and its consent prompt are not part of this view: they are
always printed as plain text, before the header, exactly as without the `ui` extra.
"""

from collections.abc import Iterable, Sequence
from typing import Any

from rich import box
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ai_cost_intelligence.analyst.render import (
    AnswerView,
    FactView,
    StatementView,
    activity_view,
    answer_view,
    clarification_view,
    escape,
    render_answer,
    render_clarification,
    render_unverified,
    unverified_view,
)
from ai_cost_intelligence.analyst.source import SCENARIO_NOTE
from ai_cost_intelligence.analyst.tools import Analyst
from ai_cost_intelligence.reporting.published_run import CONSISTENCY_NOTE

from ._layout import (
    CITE,
    FIGURE,
    GOOD,
    LABEL,
    NARROW,
    NOTE,
    VALUE,
    WARN,
    badge,
    blank,
    bullet,
    explained,
    gap,
    joined,
    pairs,
    rows,
    text,
)
from .labels import condition_text, measure_label, reason_text, unavailable_text

__all__ = ["StyledConversation"]

_PROSE_HEADING = "Model explanation — meaning not verified"
_PROSE_NOTE = "Only its form was checked, and it holds no numbers in digits."
_GENERAL_SUBJECTS = ("period", "run")


class StyledConversation:
    """Prints a conversation's parts to one Rich console."""

    def __init__(self, console: Console, analyst: Analyst) -> None:
        self.console = console
        self.analyst = analyst

    @property
    def width(self) -> int:
        return self.console.width

    def note(self, message: str) -> None:
        """A message in the plain wording, printed through this console."""
        self.console.print(Text(message))

    # -- Header -----------------------------------------------------------------------------

    def banner(
        self,
        *,
        kind: str,
        location: str,
        synthetic: bool,
        note: str,
        version_line: str | None,
        choice: Any,
        session_line: str,
        stored: bool,
        thread: str,
        database: str | None,
        limits: Any,
        resumed_line: str | None,
        commands_line: str | None,
    ) -> None:
        if self.width < NARROW:
            self.console.print(
                _compact_banner(
                    kind=kind,
                    location=location,
                    synthetic=synthetic,
                    note=note,
                    version_line=version_line,
                    choice=choice,
                    thread=thread,
                    database=database,
                    resumed_line=resumed_line,
                    commands_line=commands_line,
                )
            )
            return
        grid, add = pairs(self.width)
        where = Text(location)
        if synthetic:
            where.append("  ")
            where.append_text(badge("DECLARED SYNTHETIC"))
        add("Published run" if kind == "published run" else "Scenario", where)
        if version_line is not None:
            add("Version", Text(version_line, WARN))
        add("Integrity" if note == CONSISTENCY_NOTE else "Checked", _integrity(note))
        add("Model", _model(choice))
        if stored:
            add("Session", Text(session_line, WARN))
        else:
            add("Session", Text("not stored; nothing is written"))
        add(
            "Limits",
            Text(
                f"per question {limits.question_requests} model requests, "
                f"{limits.question_tool_calls} tool calls · per conversation "
                f"{limits.conversation_requests} requests, "
                f"{limits.conversation_questions} questions",
                NOTE,
            ),
        )
        if resumed_line is not None:
            add("Resumed", Text(resumed_line))
        if commands_line is not None:
            add("", Text(commands_line, NOTE))
        self.console.print(grid)

    # -- Tool activity ----------------------------------------------------------------------

    def activity(self, entries: Iterable[dict[str, object]]) -> None:
        calls = []
        for view in activity_view(self.analyst, entries):
            call = text((view.question + " ", NOTE), " ".join([view.tool, *view.handles]))
            call.append(" ")
            call.append(view.status, GOOD if view.ok else WARN)
            if view.detail:
                call.append(f" {view.detail}", NOTE)
            calls.append(call)
        grid, add = pairs(self.width)
        add("Tools", joined(calls, (", ", NOTE)))
        self.console.print(grid)

    # -- Turns ------------------------------------------------------------------------------

    def turn(self, turn: Any, heading: str) -> None:
        """A question's outcome: `heading` is the plain heading that says how it ended.

        A turn is laid out only from what its plain text was rendered from: an answer only
        when the turn was answered, and an unverified turn only from the facts delivered for
        that question. Should those ever not reproduce the turn's text, the plain heading and
        text are printed instead, so this view can never add a fact or call a turn answered.
        """
        console = self.console
        console.print()
        if _styled_as(turn, self.analyst) == "answered":
            view = answer_view(self.analyst, turn.answer)
            console.print(self._answer(view, turn.question, heading))
        elif _styled_as(turn, self.analyst) == "clarification":
            asked = clarification_view(self.analyst, turn.clarification)
            body: list[RenderableType] = [
                Text(heading, WARN),
                blank(),
                Text("The analyst asks (the model's words, not verified):", LABEL),
                Padding(Text(asked.question), (0, 0, 0, 2)),
            ]
            if asked.options:
                body.append(Text("Options:", LABEL))
                body += [Padding(bullet(option), (0, 0, 0, 2)) for option in asked.options]
            console.print(rows(body))
        elif _styled_as(turn, self.analyst) == "unverified":
            view = unverified_view(self.analyst, turn.delivered, turn.reason)
            console.print(self._unverified(view, heading))
        else:
            style = LABEL if turn.status == "answered" else WARN
            console.print(rows([Text(heading, style), Text(turn.text)]))
        console.print()

    def _answer(self, view: AnswerView, number: int, heading: str) -> RenderableType:
        status, _, rest = heading.partition(". ")
        body: list[RenderableType] = [
            text((status.split(":")[0], LABEL), "  ", ("answered", GOOD), (f"  {rest}", NOTE)),
            gap(self._conditions(view.conditions)),
        ]
        for statement in view.statements:
            body.append(gap(self._statement(statement)))
        if view.prose:
            body.append(gap(text((_PROSE_HEADING, WARN))))
            body.append(Text(_PROSE_NOTE, NOTE))
            body += [
                Padding(Text(escape(line), "italic"), (0, 0, 0, 2))
                for line in view.prose.split("\n")
            ]
        return Group(
            Panel(rows(body), box=box.ROUNDED, padding=(1, 2)),
            Padding(self._statuses(view.statuses), (1, 1, 0, 1)),
            Padding(self._references(view), (1, 1, 0, 1)),
        )

    def _unverified(self, view: AnswerView, heading: str) -> RenderableType:
        body: list[RenderableType] = [
            Text(heading, WARN),
            gap(self._conditions(view.conditions)),
            gap(Text(f"No verified answer was produced ({view.outcome}).", WARN)),
            Text("Facts gathered so far, which no answer has stated:", LABEL),
        ]
        for fact in view.facts:
            body.append(gap(self._fact_lines(fact.id, fact, fact.evidence), top=0))
        return Group(
            Panel(rows(body), box=box.ROUNDED, padding=(1, 2)),
            Padding(self._statuses(view.statuses), (1, 1, 0, 1)),
            Padding(self._references(view), (1, 1, 0, 1)),
        )

    # -- Parts --------------------------------------------------------------------------------

    def _conditions(self, conditions: Sequence[str]) -> RenderableType:
        if not conditions:
            return text(("Reading conditions  ", LABEL), ("none", GOOD))
        return rows(
            [
                Text("Reading conditions", WARN),
                *(explained(code, condition_text) for code in conditions),
            ]
        )

    def _statement(self, statement: StatementView) -> RenderableType:
        number = f"S{statement.number}"
        fact = statement.fact
        if statement.kind == "unsupported" or fact is None:
            lines: list[RenderableType] = [
                text((f"{number}  ", NOTE), ("Not supported: ", WARN), f"{statement.request}.")
            ]
            if statement.closest:
                lines.append(Text("Closest available:", LABEL))
                lines += [
                    Padding(self._fact_lines(None, f, f.evidence), (0, 0, 0, 2))
                    for f in statement.closest
                ]
            return rows(lines)
        if statement.kind == "comparison":
            left, right = statement.operands
            relation = statement.relation or ""
            joiner = "to" if relation == "equal" else "than"
            return rows(
                [
                    text((f"{number}  ", NOTE), (_named(left), LABEL)),
                    Padding(
                        rows(
                            [
                                text(
                                    (left.value, VALUE),
                                    "  is ",
                                    (relation, LABEL),
                                    f" {joiner}  ",
                                    (right.value, VALUE),
                                ),
                                text(("of ", FIGURE), (_named(right), LABEL)),
                                # Both sides share one basis: facts on different bases
                                # are never compared.
                                _basis(left.labels, statement.citations),
                            ]
                        ),
                        (0, 0, 0, 4),
                    ),
                ]
            )
        title = _named(fact)
        if statement.kind == "status":
            title = f"{(statement.relation or '').capitalize()} status — {title}"
        detail: list[RenderableType] = [_value(fact)]
        if statement.kind == "difference":
            first, second = statement.operands
            detail.append(
                text(("which is ", FIGURE), first.value, (" minus ", FIGURE), second.value)
            )
        detail.append(_basis(fact.labels if fact.known else (), statement.citations))
        return rows(
            [
                text((f"{number}  ", NOTE), (title, LABEL)),
                Padding(rows(detail), (0, 0, 0, 4)),
            ]
        )

    def _fact_lines(
        self, fact_id: str | None, fact: FactView, citations: Sequence[str]
    ) -> RenderableType:
        head = text((f"{fact_id}  ", NOTE) if fact_id else "", (_named(fact), LABEL))
        return rows(
            [
                head,
                Padding(
                    rows([_value(fact), _basis(fact.labels if fact.known else (), citations)]),
                    (0, 0, 0, 4),
                ),
            ]
        )

    def _statuses(self, statuses: dict[str, Any]) -> RenderableType:
        review = statuses["financial_review"]
        ownership = statuses["ownership"]
        allocation = statuses["allocation"]
        grid, add = pairs(self.width - 2)
        review_rows: list[RenderableType] = [
            Text("REQUIRED", WARN) if review["required"] else Text("not required", GOOD)
        ]
        review_rows += [explained(code, reason_text) for code in review["reasons"]]
        add("Financial review", rows(review_rows))
        add(
            "Ownership",
            Text(
                f"{ownership['attributed']} of {ownership['requests']} attributed · "
                f"{ownership['unattributed']} unattributed · {ownership['conflict']} in conflict"
            ),
        )
        if allocation["available"]:
            fully = allocation["every_line_fully_allocated"]
            add(
                "Allocation",
                Text("every line fully allocated", GOOD)
                if fully
                else Text("not every line fully allocated", WARN),
            )
        else:
            add(
                "Allocation",
                text(
                    ("unavailable", WARN),
                    f" — {unavailable_text('no_complete_bill')}  ",
                    ("no_complete_bill", NOTE),
                ),
            )
        return grid

    def _references(self, view: AnswerView) -> RenderableType:
        if not view.references:
            return blank()
        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True, style=CITE)
        table.add_column(overflow="fold", ratio=1)
        for reference in view.references:
            table.add_row(reference.id, text((f"{reference.kind}: ", NOTE), reference.detail))
        return rows([Text("Evidence", LABEL), Padding(table, (0, 0, 0, 2))])


def _named(fact: FactView) -> str:
    """A fact's readable label, with its subject and qualifier when they say more."""
    label = measure_label(fact.measure)
    about = [] if fact.subject in _GENERAL_SUBJECTS else [fact.subject_text]
    if fact.qualifier_text:
        about.append(fact.qualifier_text)
    return label + (" — " + ", ".join(about) if about else "")


def _value(fact: FactView) -> Text:
    if fact.known:
        return Text(fact.value, VALUE)
    reason = fact.reason or ""
    readable = unavailable_text(reason)
    return text(
        ("unknown", WARN),
        (f" — {readable}  " if readable else "  ", ""),
        (reason, NOTE if readable else ""),
    )


def _basis(labels: Sequence[str], citations: Sequence[str]) -> Text:
    line = joined([Text(label, FIGURE) for label in labels])
    if citations:
        if labels:
            line.append("   ")
        line.append("[" + ", ".join(citations) + "]", CITE)
    return line


def _integrity(note: str) -> RenderableType:
    """The input's check, shortened only where its wording is this version's own."""
    if note == CONSISTENCY_NOTE:
        return rows(
            [
                text(
                    "Reports match the manifest (size, SHA-256): ",
                    ("consistency, not authenticity", LABEL),
                ),
                Text(
                    "Not shown: who wrote the files, or that the evidence behind them is "
                    "genuine. The original evidence was not opened.",
                    NOTE,
                ),
            ]
        )
    return Text(note)


def _styled_as(turn: Any, analyst: Analyst) -> str | None:
    """How `turn` may be laid out, or None when only its plain text may be printed."""
    if turn.status == "answered":
        if turn.answer is not None and render_answer(analyst, turn.answer) == turn.text:
            return "answered"
        return None
    if turn.status == "awaiting_clarification":
        clarification = turn.clarification
        if clarification is not None and render_clarification(analyst, clarification) == turn.text:
            return "clarification"
        return None
    if (
        turn.question is not None
        and render_unverified(analyst, turn.delivered, turn.reason) == turn.text
    ):
        return "unverified"
    return None


def _compact_banner(
    *,
    kind: str,
    location: str,
    synthetic: bool,
    note: str,
    version_line: str | None,
    choice: Any,
    thread: str,
    database: str | None,
    resumed_line: str | None,
    commands_line: str | None,
) -> RenderableType:
    """The header on a narrow terminal: what the input and the model are, whether the
    session is stored, and what the input's check shows. Nothing variable is dropped."""
    first = Text()
    if synthetic:
        first.append_text(badge("DECLARED SYNTHETIC"))
        first.append("  ")
    hosted = bool(getattr(choice, "hosted", False))
    source = getattr(choice, "source", None)
    if hosted:
        first.append_text(badge("HOSTED"))
        first.append("  ")
    elif source is not None:
        first.append_text(badge("SCRIPTED"))
        first.append("  ")
    if database is None:
        first.append("session not stored")
    else:
        first.append("session stored", WARN)
    lines: list[RenderableType] = [first]
    what = Text("Published run" if kind == "published run" else "Scenario", LABEL)
    if note == CONSISTENCY_NOTE:
        what.append_text(text("  checked: ", ("consistency, not authenticity", LABEL)))
        lines.append(what)
    elif note == SCENARIO_NOTE:
        what.append("  run in memory; nothing published")
        lines.append(what)
    else:
        lines += [what, Text(note)]
    lines.append(Text(location, NOTE))
    if version_line is not None:
        lines.append(Text(version_line, WARN))
    model = Text("Model  ", LABEL)
    model.append(escape(source) if source is not None and not hosted else choice.label)
    lines.append(model)
    if database is not None:
        lines.append(
            text(
                ("Session  ", LABEL),
                f"kept as {thread} in {database}",
                (" · private: it holds your questions and the tool results", WARN),
            )
        )
    if resumed_line is not None:
        lines.append(text(("Resumed  ", LABEL), resumed_line))
    if commands_line is not None:
        lines.append(Text(commands_line, NOTE))
    return rows(lines)


def _model(choice: Any) -> RenderableType:
    if getattr(choice, "hosted", False):
        return text(badge("HOSTED"), "  ", choice.label)
    source = getattr(choice, "source", None)
    if source is not None:
        return text(
            badge("SCRIPTED"),
            "  ",
            escape(source),
            (
                " · a fixed script; contacts no model service; answers checked like any model's",
                NOTE,
            ),
        )
    return Text(choice.label)
