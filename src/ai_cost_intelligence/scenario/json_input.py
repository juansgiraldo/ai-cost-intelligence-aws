"""Read scenario JSON strictly, naming the file and field behind every rejection.

Every number that carries money or a fraction is a decimal string parsed straight into
Decimal. A JSON number with a fraction or exponent never becomes a float: it is kept as
its source text and rejected wherever a value is read, with the field that held it.
"""

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import TypeVar

_DECIMAL_TEXT = re.compile(r"-?\d+(?:\.\d+)?", re.ASCII)
_TIMESTAMP_TEXT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})",
    re.ASCII,
)

E = TypeVar("E", bound=StrEnum)


class InputError(ValueError):
    """A scenario file is missing, malformed or inconsistent with the profiles."""

    def __init__(
        self,
        file: str,
        field: str | None,
        reason: str,
        *,
        record: str | None = None,
    ) -> None:
        self.file = file
        self.field = field
        self.reason = reason
        self.record = record

        location = file if record is None else f"{file} {record}"
        message = f"{location}: {reason}" if field is None else f"{location}: {field}: {reason}"
        super().__init__(message)


@dataclass(frozen=True)
class _JsonNumber:
    """A non-integer JSON number, kept as text so it can never act as a float."""

    text: str


def json_number_text(value: object) -> str | None:
    """The exact source text of a fractional or non-finite JSON number, else None.

    `parse_json` keeps such numbers as text so that they never act as floats. A reader
    that accepts one, such as an epoch timestamp, takes its digits from here.
    """
    return value.text if isinstance(value, _JsonNumber) else None


class _DuplicateKeyError(ValueError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(key)
        result[key] = value
    return result


def describe(value: object) -> str:
    """Name a JSON value in an error message without echoing large structures."""
    if isinstance(value, _JsonNumber):
        return f"the JSON number {value.text}"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"the JSON integer {value}"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "an array"
    return "an object"


@dataclass(frozen=True)
class At:
    """The file and dotted field path of a value being read."""

    file: str
    field: str | None = None

    def child(self, name: str) -> "At":
        return At(self.file, name if self.field is None else f"{self.field}.{name}")

    def item(self, index: int) -> "At":
        return At(self.file, f"{self.field}[{index}]")

    def error(self, reason: str) -> InputError:
        return InputError(self.file, self.field, reason)


def _resource(root: Traversable, relative: str) -> Traversable:
    node = root
    for part in relative.split("/"):
        node = node / part
    return node


def _file_problem(root: Traversable, relative: str) -> str | None:
    """Say why a scenario-relative path cannot be used as a scenario file, if it cannot.

    On a filesystem, the path must still lie inside the scenario directory once every
    symbolic link along it is resolved, so the directory alone reproduces the run. Packaged
    resources cannot contain links and need only exist.
    """
    node = _resource(root, relative)
    try:
        if (
            isinstance(root, Path)
            and isinstance(node, Path)
            and not node.resolve().is_relative_to(root.resolve())
        ):
            return "file resolves outside the scenario directory through a symbolic link"
        if not node.is_file():
            return "file not found in the scenario directory"
    except (OSError, RuntimeError) as error:
        return f"file cannot be accessed: {_os_reason(error)}"
    return None


def _os_reason(error: Exception) -> str:
    return error.strerror if isinstance(error, OSError) and error.strerror else str(error)


def read_bytes(root: Traversable, relative: str) -> bytes:
    """Read one scenario file, reporting any failure against its scenario-relative path."""
    problem = _file_problem(root, relative)
    if problem is not None:
        raise InputError(relative, None, problem)

    try:
        return _resource(root, relative).read_bytes()
    except OSError as error:
        raise InputError(relative, None, f"file cannot be read: {_os_reason(error)}") from None


def parse_json(text: str) -> object:
    """Parse JSON text, keeping fractional numbers out of binary floating point.

    Raises ValueError, with a reason fit for an error message, when the text is not valid
    JSON or repeats a key within one object.
    """
    try:
        return json.loads(
            text,
            parse_float=_JsonNumber,
            parse_constant=_JsonNumber,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except _DuplicateKeyError as error:
        raise ValueError(f"key {error.key!r} appears twice in one object") from None
    except json.JSONDecodeError as error:
        raise ValueError(
            f"invalid JSON at line {error.lineno} column {error.colno}: {error.msg}"
        ) from None


def read_json(root: Traversable, relative: str) -> object:
    """Parse one scenario file, keeping fractional numbers out of binary floating point."""
    return parse_json_bytes(read_bytes(root, relative), relative)


def parse_json_bytes(data: bytes, relative: str) -> object:
    """Parse the bytes of one scenario file, reporting failures against its relative path."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InputError(relative, None, "file is not valid UTF-8") from error

    try:
        return parse_json(text)
    except ValueError as error:
        raise InputError(relative, None, str(error)) from None


def fields(
    value: object,
    at: At,
    *,
    required: Collection[str],
    optional: Collection[str] = (),
) -> dict[str, object]:
    """Accept an object whose keys are exactly the profile's fields."""
    if not isinstance(value, dict):
        raise at.error(f"must be a JSON object, not {describe(value)}")

    for name in required:
        if name not in value:
            raise at.child(name).error("is required")

    allowed = set(required) | set(optional)
    for name in sorted(value):
        if name not in allowed:
            raise at.child(name).error("is not a field of this profile")

    return value


def mapping(value: object, at: At) -> dict[str, object]:
    """Accept an object used as a lookup table, with non-empty keys."""
    if not isinstance(value, dict):
        raise at.error(f"must be a JSON object, not {describe(value)}")

    for name in value:
        if not name.strip() or name != name.strip():
            raise at.child(name).error("keys must be non-empty with no surrounding whitespace")

    return value


def items(value: object, at: At, *, non_empty: bool) -> list[tuple[At, object]]:
    if not isinstance(value, list):
        raise at.error(f"must be a JSON array, not {describe(value)}")

    if non_empty and not value:
        raise at.error("must not be empty")

    return [(at.item(index), row) for index, row in enumerate(value)]


def text(value: object, at: At) -> str:
    """Accept an identifier-like string: non-empty, without surrounding whitespace."""
    if not isinstance(value, str):
        raise at.error(f"must be a string, not {describe(value)}")

    if not value.strip():
        raise at.error("must not be empty")

    if value != value.strip():
        raise at.error("must not start or end with whitespace")

    return value


def optional_text(value: object, at: At) -> str | None:
    return None if value is None else text(value, at)


def free_text(value: object, at: At) -> str:
    """Accept any string, including an empty one, for text meant only for readers."""
    if not isinstance(value, str):
        raise at.error(f"must be a string, not {describe(value)}")
    return value


def text_list(value: object, at: At, *, non_empty: bool) -> tuple[str, ...]:
    """Accept a list of distinct identifier-like strings, keeping its order."""
    result: list[str] = []
    for item_at, row in items(value, at, non_empty=non_empty):
        entry = text(row, item_at)
        if entry in result:
            raise item_at.error(f"repeats {entry!r}")
        result.append(entry)
    return tuple(result)


def flag(value: object, at: At) -> bool:
    if not isinstance(value, bool):
        raise at.error(f"must be true or false, not {describe(value)}")
    return value


def decimal(value: object, at: At) -> Decimal:
    """Parse a decimal string such as "0.80" exactly, rejecting every other spelling."""
    if not isinstance(value, str):
        raise at.error(
            f'must be a decimal string such as "0.80", not {describe(value)}; '
            "JSON numbers are not accepted for decimal values"
        )

    if not _DECIMAL_TEXT.fullmatch(value):
        raise at.error(
            f"{json.dumps(value)} is not a plain decimal string; use digits with an optional "
            "leading minus and decimal point, without exponents, signs or spaces"
        )

    return Decimal(value)


def timestamp(value: object, at: At) -> datetime:
    """Parse an ISO 8601 timestamp that states its offset or Z explicitly."""
    if not isinstance(value, str):
        raise at.error(f"must be an ISO 8601 timestamp string, not {describe(value)}")

    if not _TIMESTAMP_TEXT.fullmatch(value):
        raise at.error(
            f"{json.dumps(value)} is not an ISO 8601 timestamp with an explicit offset or Z"
        )

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise at.error(f"{json.dumps(value)} is not a valid timestamp: {error}") from None

    if parsed.utcoffset() is None:
        raise at.error(f"{json.dumps(value)} has no timezone offset")

    return parsed


def optional_timestamp(value: object, at: At) -> datetime | None:
    return None if value is None else timestamp(value, at)


def choice(value: object, at: At, kind: type[E]) -> E:
    """Accept one member of a closed vocabulary by its exact value."""
    if not isinstance(value, str):
        raise at.error(f"must be a string, not {describe(value)}")

    try:
        return kind(value)
    except ValueError:
        allowed = ", ".join(member.value for member in kind)
        raise at.error(f"{json.dumps(value)} is not one of: {allowed}") from None


def scenario_path(value: object, at: At, root: Traversable) -> str:
    """Accept a scenario-relative path to a usable scenario file, exactly as written."""
    relative = text(value, at)

    if "\\" in relative or relative.startswith("/") or re.match(r"[A-Za-z]:", relative):
        raise at.error(
            f"{json.dumps(relative)} must be a path relative to the scenario directory, "
            "written with forward slashes"
        )

    if any(part in ("", ".", "..") for part in relative.split("/")):
        raise at.error(f"{json.dumps(relative)} must not contain empty, '.' or '..' segments")

    problem = _file_problem(root, relative)
    if problem is not None:
        raise at.error(f"{json.dumps(relative)}: {problem}")

    return relative
