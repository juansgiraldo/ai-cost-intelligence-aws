"""Open the one input every analyst tool reads: a JSON report document.

A scenario directory is run as the `run` command runs it, and its report is built and
checked in memory. Nothing is published and no file is written. A published run is read
with `load_published_run`, which accepts it only after its digests, structure, references
and agreement check out. Either way the tools receive the same kind of document, and they
never open the scenario's evidence again.
"""

from dataclasses import dataclass
from enum import StrEnum
from importlib.abc import Traversable
from importlib.metadata import PackageNotFoundError, version
from os import PathLike
from pathlib import Path

from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reporting import build_report
from ai_cost_intelligence.reporting.published_run import CONSISTENCY_NOTE, load_published_run
from ai_cost_intelligence.reporting.report_structure import Document
from ai_cost_intelligence.reporting.report_validation import validate_report
from ai_cost_intelligence.reporting.run_manifest import DISTRIBUTION

__all__ = ["InputKind", "ReportInput", "open_published_run", "open_scenario", "reader_version"]

SCENARIO_NOTE = (
    "The scenario's evidence was read and run in memory. Nothing was published, and the "
    "report document was checked as a published report would be."
)


class InputKind(StrEnum):
    SCENARIO = "scenario"
    PUBLISHED_RUN = "published_run"


@dataclass(frozen=True, kw_only=True)
class ReportInput:
    """The report document the tools read, with where it came from.

    `note` says what was checked and what was not. For a published run it is the loader's
    consistency note: matching digests show that the files belong together, not that they
    are authentic, and the original evidence was not opened. `implementation_version` is
    the version that published the run, and None for a scenario.
    """

    kind: InputKind
    location: str
    document: Document
    note: str
    implementation_version: str | None = None


def reader_version() -> str:
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        return "unknown"


def open_scenario(directory: Traversable | str | PathLike[str]) -> ReportInput:
    """Run a scenario in memory and check its report document. Raises InputError."""
    document = validate_report(build_report(run_scenario(directory)), "report.json")
    return ReportInput(
        kind=InputKind.SCENARIO,
        location=str(directory),
        document=document,
        note=SCENARIO_NOTE,
    )


def open_published_run(directory: str | PathLike[str]) -> ReportInput:
    """Read a published run after every check. Raises InputError naming the failed check."""
    run = load_published_run(Path(directory))
    return ReportInput(
        kind=InputKind.PUBLISHED_RUN,
        location=str(directory),
        document=run.report,
        note=CONSISTENCY_NOTE,
        implementation_version=run.implementation_version,
    )
