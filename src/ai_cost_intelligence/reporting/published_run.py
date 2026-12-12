"""Read a published run back into a validated report document.

A published run is the three files one run wrote: `report.json`, `report.md` and
`run-manifest.json`. They are accepted only together. The manifest must list exactly the two
reports with their sizes and SHA-256 digests, the report must be a well formed document of a
supported format, and the two must agree on the scenario, the references and the files the
run consumed. Each file is read once, and the bytes that are digested are the bytes parsed.

Matching digests show that the three files belong together. They do not show who wrote them,
or that the evidence behind them is genuine, because anyone who can change a report can also
change the digests. The scenario and its evidence are never opened.
"""

import os
import stat
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from typing import Any

from ai_cost_intelligence.application.inputs import InputRole
from ai_cost_intelligence.reporting.report_structure import (
    REFERENCES,
    Document,
    check_plain,
    code_of,
    list_of,
    object_of,
)
from ai_cost_intelligence.reporting.report_validation import validate_report
from ai_cost_intelligence.reporting.run_manifest import DISTRIBUTION, RUN_MANIFEST_FORMAT
from ai_cost_intelligence.scenario.declarations import MANIFEST_FILE
from ai_cost_intelligence.scenario.json_input import (
    At,
    InputError,
    describe,
    flag,
    parse_json_bytes,
    text,
    timestamp,
)

__all__ = ["CONSISTENCY_NOTE", "LOCK_FILE", "PublishedRun", "load_published_run"]

REPORT_JSON = "report.json"
REPORT_MARKDOWN = "report.md"
RUN_MANIFEST = "run-manifest.json"
LOCK_FILE = ".ai-cost-intelligence.lock"
"""The lock a run holds in its output directory while it publishes."""

CONSISTENCY_NOTE = (
    "The manifest and both reports match by size and SHA-256 digest, so these files belong "
    "together. That shows consistency, not authenticity: it does not show who wrote the files "
    "or that the evidence behind them is genuine. The original evidence was not opened."
)


@dataclass(frozen=True, kw_only=True)
class PublishedRun:
    """A published run that passed every check.

    `report` holds the documented members of the JSON report, as `build_report` gives them,
    and `manifest` those of the run manifest. `implementation_version` is the version that
    published the run, which may differ from the one reading it.
    """

    report: Document
    manifest: Document
    consistency_note: str = CONSISTENCY_NOTE

    @property
    def implementation_version(self) -> str:
        return self.manifest["implementation"]["version"]


# --- Reading -----------------------------------------------------------------------------


def _reason(error: OSError) -> str:
    return error.strerror or str(error)


def _refuse_lock(directory: Path) -> None:
    if os.path.lexists(directory / LOCK_FILE):
        raise InputError(
            LOCK_FILE,
            None,
            "a run is publishing here, or an earlier one was interrupted; the files may be a "
            "mixed set",
        )


def _read(directory: Path, name: str) -> bytes:
    """Read one regular file once. A link or any other kind of entry is refused."""
    path = directory / name
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise InputError(name, None, "is not a regular file")
        return path.read_bytes()
    except FileNotFoundError:
        raise InputError(name, None, "file not found in the published run") from None
    except OSError as error:
        raise InputError(name, None, f"file cannot be read: {_reason(error)}") from None


def _parse(data: bytes, name: str) -> object:
    try:
        return parse_json_bytes(data, name)
    except RecursionError:
        raise InputError(name, None, "is nested too deeply") from None


# --- The run manifest --------------------------------------------------------------------


def _size(value: object, at: At) -> int:
    if type(value) is not int or value < 0:
        raise at.error(f"must be a non-negative integer, not {describe(value)}")
    return value


def _digest(value: object, at: At) -> str:
    if not isinstance(value, str) or not fullmatch(r"[0-9a-f]{64}", value):
        raise at.error("must be a SHA-256 digest of 64 lowercase hexadecimal digits")
    return value


def _moment(value: object, at: At) -> str:
    timestamp(value, at)
    return str(value)


_MANIFEST = object_of(
    {
        "manifest_format": code_of(RUN_MANIFEST_FORMAT),
        "implementation": object_of(
            {"distribution": code_of(DISTRIBUTION), "version": text, "report_format": text}
        ),
        "scenario": object_of(
            {"scenario_id": text, "synthetic": flag, "as_of": _moment, "currency": text}
        ),
        "references": REFERENCES,
        "inputs": list_of(
            object_of({"path": text, "role": code_of(InputRole), "size": _size, "sha256": _digest})
        ),
        "outputs": list_of(object_of({"path": text, "size": _size, "sha256": _digest})),
    }
)


def _parse_manifest(data: bytes) -> Document:
    at = At(RUN_MANIFEST)
    value = _parse(data, RUN_MANIFEST)
    check_plain(value, at)
    return _MANIFEST(value, at)


def _check_outputs(manifest: Document, reports: dict[str, bytes]) -> None:
    at = At(RUN_MANIFEST).child("outputs")
    if sorted(row["path"] for row in manifest["outputs"]) != sorted(reports):
        raise at.error(f"must list exactly {' and '.join(sorted(reports))}, each once")
    for index, row in enumerate(manifest["outputs"]):
        data = reports[row["path"]]
        for name, actual in (("size", len(data)), ("sha256", sha256(data).hexdigest())):
            if row[name] != actual:
                raise at.item(index).child(name).error(f"does not match {row['path']}")


# --- Agreement ---------------------------------------------------------------------------


def _evidence_files(report: Document) -> list[str]:
    paths = [file["file"] for row in report["evidence"]["usage_sources"] for file in row["files"]]
    for row in report["billing"]["revisions"]:
        if "file" in row:
            paths.append(row["file"])
            continue
        paths += [file["path"] for file in row["files"]]
        if row["delivery_manifest"] is not None:
            paths.append(row["delivery_manifest"])
    return paths


def _check_agreement(manifest: Document, report: Document) -> None:
    at = At(RUN_MANIFEST)

    def agree(name: str, stated: Any, expected: Any) -> None:
        if stated != expected:
            raise at.child(name).error(f"does not agree with {REPORT_JSON}")

    agree(
        "implementation.report_format",
        manifest["implementation"]["report_format"],
        report["report_format"],
    )
    for name, value in manifest["scenario"].items():
        agree(f"scenario.{name}", value, report["scenario"][name])
    for name, value in manifest["references"].items():
        agree(f"references.{name}", value, report["references"][name])

    # One path may serve in two roles, but never twice in the same one.
    expected = {
        InputRole.MANIFEST.value: [MANIFEST_FILE],
        InputRole.REFERENCE.value: list(report["references"]["files"].values()),
        InputRole.EVIDENCE.value: _evidence_files(report),
    }
    for role, paths in expected.items():
        listed = [row["path"] for row in manifest["inputs"] if row["role"] == role]
        agree(f"inputs ({role} files)", sorted(listed), sorted(paths))


# --- Entry point -------------------------------------------------------------------------


def load_published_run(directory: str | os.PathLike[str]) -> PublishedRun:
    """Read and check the published run in a directory, which is only ever read.

    Raises InputError, naming the file and where possible the field, for the first problem.
    """
    root = Path(directory)
    if not os.path.isdir(root):
        raise InputError(str(root), None, "is not a directory")

    # A run that publishes while the files are read is caught by the second look at the lock,
    # or, if it has already finished, by the digests.
    _refuse_lock(root)
    manifest_bytes, json_bytes, markdown_bytes = (
        _read(root, name) for name in (RUN_MANIFEST, REPORT_JSON, REPORT_MARKDOWN)
    )
    _refuse_lock(root)

    manifest = _parse_manifest(manifest_bytes)
    _check_outputs(manifest, {REPORT_JSON: json_bytes, REPORT_MARKDOWN: markdown_bytes})
    report = validate_report(_parse(json_bytes, REPORT_JSON), REPORT_JSON)
    _check_agreement(manifest, report)
    return PublishedRun(report=report, manifest=manifest)
