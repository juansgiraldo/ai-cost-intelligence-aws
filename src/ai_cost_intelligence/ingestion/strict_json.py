"""JSON read so that a document can mean only one thing.

The standard library keeps the last of two values for the same key, reads `NaN` and
`Infinity`, and turns a number too large for a float, such as `1e999`, into infinity. A
document read here is refused instead when any object at any depth repeats a key, when any
number is not finite, whether written as a constant or overflowing as a float, and when an
integer has more digits than Python converts. Each refusal names its problem in fixed words
and never quotes the document, so it can be logged without exposing what the document holds.
"""

import json
import math
import sys

NOT_JSON = "is not valid JSON"
REPEATED_KEY = "repeats a key"
NOT_FINITE = "has a number that is not finite"
NUMBER_TOO_LONG = "has an integer too long to read"
TOO_DEEP = "nests too deeply"


class StrictJsonError(ValueError):
    """The document is refused. `problem` is one of the fixed descriptions above."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


def loads(document: str | bytes) -> object:
    """The value a JSON document holds, refusing one that could be read two ways."""
    refused: str | None = None
    try:
        return json.loads(
            document,
            object_pairs_hook=_unique,
            parse_constant=_constant,
            parse_float=_finite,
            parse_int=_integer,
        )
    except StrictJsonError as error:
        refused = error.problem
    except RecursionError:
        refused = TOO_DEEP
    except ValueError:
        refused = NOT_JSON
    # Raised outside the handler, so no exception that quotes the document is chained to it.
    raise StrictJsonError(refused)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    decoded: dict[str, object] = {}
    for name, value in pairs:
        if name in decoded:
            raise StrictJsonError(REPEATED_KEY)
        decoded[name] = value
    return decoded


def _constant(_: str) -> object:
    raise StrictJsonError(NOT_FINITE)


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise StrictJsonError(NOT_FINITE)
    return value


def _integer(text: str) -> int:
    limit = sys.get_int_max_str_digits()
    if limit and len(text.lstrip("-")) > limit:
        raise StrictJsonError(NUMBER_TOO_LONG)
    return int(text)
