"""Optional styled terminal output, used only when the `ui` extra (Rich) is installed.

A stream is styled only when all of these hold: it is an interactive terminal, `--plain`
was not given, `TERM` is not `dumb`, and Rich can be imported. Otherwise every command
prints the plain text it always has, byte for byte, so redirected and piped output,
machine-readable results and anything that parses the output see no difference. Importing
this package does not import Rich: `terminal_console` imports it only for a stream that
qualifies, and the modules that lay out styled output are imported only after that.

A styled view is built from the same report document, statuses and escaped texts as the
plain output. Styled summaries also show the report's period figures, and analyst answers
keep the same facts, values, statuses and evidence references. Figures are the report's
exact decimal texts. Report-derived and model text is escaped first and handed to Rich
only as plain `Text`, which never interprets markup or emoji codes, and no column, cell or
title is ever shortened with an ellipsis: a long value wraps instead. Colour follows Rich's
own handling of `NO_COLOR`.
"""

import os
from typing import Any, TextIO

__all__ = ["make_console", "terminal_console"]


def terminal_console(stream: TextIO, *, plain: bool = False) -> Any | None:
    """A Rich console writing to `stream`, or None when plain text is to be printed."""
    if plain or os.environ.get("TERM") == "dumb":
        return None
    try:
        if not stream.isatty():
            return None
    except (AttributeError, OSError, ValueError):
        return None
    try:
        import rich  # noqa: F401
    except ImportError:
        return None
    return make_console(stream)


def make_console(
    stream: TextIO,
    *,
    width: int | None = None,
    force_terminal: bool | None = None,
    color_system: str | None = "auto",
) -> Any:
    """A Rich console for `stream` that never interprets text as markup, emoji or
    highlighting. Rich must be installed. `width`, `force_terminal` and `color_system`
    are for tests and previews; a real terminal's are detected."""
    from rich.console import Console

    return Console(
        file=stream,
        width=width,
        force_terminal=force_terminal,
        color_system=color_system,  # type: ignore[arg-type]
        markup=False,
        emoji=False,
        highlight=False,
        soft_wrap=False,
    )
