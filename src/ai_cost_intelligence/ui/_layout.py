"""Layout pieces shared by the styled views. Imported only once Rich is known to be present.

Every table column wraps with `fold` instead of shortening with an ellipsis, and no title
carries variable text, which Rich would crop. Below NARROW columns, a label is placed above
its value instead of beside it, so values keep the width they need.
"""

from collections.abc import Callable, Iterable
from typing import Any

from rich.console import RenderableType
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

NARROW = 80

WARN = "bold yellow"
GOOD = "bold green"
# Secondary text: paths, codes, ids and asides. Financial labels and cost bases are never
# dimmed: they are printed in the terminal's own foreground colour, as FIGURE.
NOTE = "dim"
FIGURE = "default"
LABEL = "bold"
VALUE = "bold cyan"
CITE = "cyan"
BADGE = "black on yellow"

Part = str | tuple[str, str] | Text


def text(*parts: Part) -> Text:
    """Text from plain strings, (string, style) pairs and Text. Never parses markup."""
    out = Text()
    for part in parts:
        if isinstance(part, Text):
            out.append_text(part)
        elif isinstance(part, tuple):
            out.append(part[0], part[1])
        else:
            out.append(part)
    return out


def column() -> Table:
    """A one-column grid of rows that wrap."""
    grid = Table.grid()
    grid.add_column(overflow="fold")
    return grid


def rows(items: Iterable[RenderableType]) -> Table:
    grid = column()
    for item in items:
        grid.add_row(item)
    return grid


def pairs(
    width: int, label_style: str = LABEL, narrow_below: int = NARROW
) -> tuple[Table, Callable[[str, RenderableType], None]]:
    """A label and value grid for `width` columns, and the function that adds a row to it.
    Below `narrow_below` columns each label is placed above its value."""
    narrow = width < narrow_below
    grid = Table.grid(padding=(0, 2))
    if narrow:
        grid.add_column(overflow="fold")
    else:
        # Labels keep one line while the value column has room; a value folds instead.
        grid.add_column(style=label_style, no_wrap=True, overflow="fold")
        grid.add_column(overflow="fold", ratio=1)

    def add(label: str, value: RenderableType) -> None:
        if narrow:
            if label:
                grid.add_row(Text(label, label_style))
                grid.add_row(Padding(value, (0, 0, 0, 2)))
            else:
                grid.add_row(value)
        else:
            grid.add_row(Text(label), value)

    return grid, add


def bullet(main: str | Text, code: str | None = None, style: str = "") -> Table:
    """A bullet with a readable explanation and, dimmed after it, its code. Wrapped lines
    hang under the text, not the bullet."""
    line = main if isinstance(main, Text) else Text(main, style)
    if code is not None:
        line.append("  ")
        line.append(code, NOTE)
    grid = Table.grid()
    grid.add_column(no_wrap=True)
    grid.add_column(overflow="fold", ratio=1)
    grid.add_row("• ", line)
    return grid


def explained(code: str, explain: Callable[[str], str | None], style: str = "") -> Table:
    """A code as a bullet: its explanation with the code dimmed, or the code alone."""
    readable = explain(code)
    return bullet(readable, code, style) if readable else bullet(code, None, style)


def blank() -> Text:
    return Text("")


def gap(renderable: RenderableType, top: int = 1) -> Padding:
    return Padding(renderable, (top, 0, 0, 0))


def badge(label: str) -> Text:
    return Text(f" {label} ", BADGE)


def joined(items: Iterable[Any], separator: Part = (" · ", NOTE)) -> Text:
    out = Text()
    for index, item in enumerate(items):
        if index:
            out.append_text(text(separator))
        out.append_text(item if isinstance(item, Text) else Text(str(item)))
    return out
