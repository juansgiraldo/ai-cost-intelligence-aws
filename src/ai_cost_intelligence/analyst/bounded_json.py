"""JSON read and checked within fixed bounds, so nothing later can recurse or overflow on it.

Text that comes from outside the program, a script file or a model provider's response, is
read here before anything else touches it. Its nesting depth is measured over the raw text
in one linear pass, before any parser recurses into it. Numbers must be finite, and
integers must fit in 64 signed bits, the range a stored session can encode. A member that
appears twice in one object is refused, since which value counts would be a guess. Every
string and member name must be Unicode text: JSON's `\\uD800` escapes can spell a lone
UTF-16 surrogate, which no UTF-8 encoder accepts, so a session store would have to drop or
replace it and a stored tool call would no longer be the one that ran. Such text is refused,
never repaired. A surrogate pair escape, such as an emoji's, reads as its one character and
is accepted.

A value that is already parsed, such as a model response a library built, is checked by
`value_problem` without recursion. The same bounds hold, so whatever passes can be copied,
digested and stored.
"""

import json
import math
import re
from typing import Any

__all__ = [
    "MAX_DEPTH",
    "MAX_INTEGER",
    "MAX_TEXT",
    "MIN_INTEGER",
    "BoundsError",
    "check_depth",
    "loads",
    "surrogate_problem",
    "value_problem",
]

MAX_DEPTH = 32
"""The deepest nesting of objects and lists accepted, counting the outermost one.

It leaves ample room for any tool call's arguments, and keeps every copy, digest and stored
checkpoint of a value far from any recursion or encoder limit: copying fails near 490
levels and the session store's encoder at 256.
"""
MIN_INTEGER, MAX_INTEGER = -(2**63), 2**63 - 1
"""Integers accepted: those a stored session can encode."""
MAX_TEXT = 1024 * 1024
"""The most characters of text, summed over every string and key, one checked value holds."""

_SURROGATE = re.compile("[\ud800-\udfff]")
"""A UTF-16 surrogate code point. Read JSON holds one only where an escape left it unpaired."""


def surrogate_problem(text: str) -> str | None:
    """Why `text` is not Unicode text, if it holds a surrogate code point, or None."""
    found = _SURROGATE.search(text)
    if found is None:
        return None
    return f"an unpaired surrogate (U+{ord(found.group()):04X}), which is not a character"


# A string, to its closing quote or the end of the text, or a bracket: one pass, no
# backtracking, so an unterminated string cannot make the scan slow.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"?|[\[\]{}]', re.DOTALL)


class BoundsError(ValueError):
    """JSON text or a value outside the bounds, or not JSON at all."""


def check_depth(text: str, *, subject: str) -> None:
    """Refuse nesting deeper than MAX_DEPTH, before any parser recurses into it.

    Brackets inside strings do not count. An unterminated string runs to the end of the
    text, and the parser refuses such text anyway.
    """
    depth = 0
    for token in _TOKEN.finditer(text):
        found = token.group()
        if found in ("[", "{"):
            depth += 1
            if depth > MAX_DEPTH:
                raise BoundsError(
                    f"{subject} nests objects and lists deeper than {MAX_DEPTH} levels"
                )
        elif found in ("]", "}"):
            depth -= 1


def loads(text: str, *, subject: str, holder: str) -> Any:
    """The JSON value `text` holds, read within the bounds. Raises BoundsError.

    `subject` names the text in a message ("the script"), and `holder` what may hold a
    number ("a script").
    """
    check_depth(text, subject=subject)

    def integer(number: str) -> int:
        # Length first: converting a very long integer raises an unrelated ValueError.
        if len(number.lstrip("-")) > len(str(MAX_INTEGER)) or not (
            MIN_INTEGER <= (value := int(number)) <= MAX_INTEGER
        ):
            raise BoundsError(
                f"the integer {_shown(number)} is outside the range {holder} may hold, "
                f"{MIN_INTEGER} to {MAX_INTEGER}"
            )
        return value

    try:
        value = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
            parse_int=integer,
            parse_float=_finite,
        )
    except json.JSONDecodeError as error:
        raise BoundsError(f"{subject} is not valid JSON: {error}") from None
    problem = _text_problem(value)
    if problem is not None:
        raise BoundsError(f"{subject} holds {problem}")
    return value


def _text_problem(value: object) -> str | None:
    """The first string or member name of a parsed value that is not Unicode text."""
    pending = [value]
    while pending:
        item = pending.pop()
        if type(item) is str:
            problem = surrogate_problem(item)  # type: ignore[arg-type]
            if problem is not None:
                return f"text with {problem}"
        elif type(item) is list:
            pending += item  # type: ignore[arg-type]
        elif type(item) is dict:
            for key in item:  # type: ignore[union-attr]
                problem = surrogate_problem(key)
                if problem is not None:
                    return f"a member name with {problem}"
            pending += item.values()  # type: ignore[union-attr]
    return None


def value_problem(value: object, *, max_depth: int = MAX_DEPTH) -> str | None:
    """What keeps a parsed value from being plain, bounded JSON data, or None.

    Plain data is None, a bool, an integer in range, a finite float, a string of Unicode
    text, a list, or a dict whose keys are strings of Unicode text. The walk uses its own stack, so no depth of input can
    make it recurse, and it stops at the first problem.
    """
    text = 0
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        kind = type(item)
        if item is None or kind is bool:
            continue
        if kind is int:
            if not MIN_INTEGER <= item <= MAX_INTEGER:  # type: ignore[operator]
                return f"an integer outside {MIN_INTEGER} to {MAX_INTEGER}"
            continue
        if kind is float:
            if not math.isfinite(item):  # type: ignore[arg-type]
                return "a number that is not finite"
            continue
        if kind is str:
            text += len(item)  # type: ignore[arg-type]
            problem = surrogate_problem(item)  # type: ignore[arg-type]
            if problem is not None:
                return f"text with {problem}"
        elif kind is list or kind is dict:
            if depth > max_depth:
                return f"objects and lists nested deeper than {max_depth} levels"
            if kind is dict:
                keys = list(item)  # type: ignore[call-overload]
                if any(type(key) is not str for key in keys):
                    return "an object member whose name is not a string"
                for key in keys:
                    problem = surrogate_problem(key)
                    if problem is not None:
                        return f"a member name with {problem}"
                text += sum(len(key) for key in keys)
                children = list(item.values())  # type: ignore[union-attr]
            else:
                children = list(item)  # type: ignore[call-overload]
            pending += [(child, depth + 1) for child in children]
        else:
            return f"a {kind.__name__}, which is not JSON data"
        if text > MAX_TEXT:
            return f"more than {MAX_TEXT} characters of text"
    return None


def _shown(number: str) -> str:
    return number if len(number) <= 24 else f"{number[:12]}...({len(number)} characters)"


def _finite(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise BoundsError(f"the number {_shown(number)} is too large to be held as a number")
    return value


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise BoundsError(f"the member {key!r} appears twice")
        found[key] = value
    return found


def _refuse_constant(name: str) -> Any:
    raise BoundsError(f"{name} is not a JSON number")
