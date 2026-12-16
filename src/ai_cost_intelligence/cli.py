"""Run a scenario from the terminal and publish its reports and run manifest.

The command line only coordinates. It picks the packaged demo or a scenario directory,
runs it once through the runner, builds the report document once, renders both reports
from that one document, builds the run manifest from the same run, publishes the three
files, and prints a short summary read from the document. It adds no financial rule,
calculation or ownership decision of its own.

Publication. Every output file is rendered in memory before anything is written. The
command then takes an exclusive lock file in the output directory, so a second run
writing to the same directory is refused rather than interleaved. Holding the lock, it
writes the new files into a private staging directory, moves any previous output files
into a private backup directory, and moves the new files into place, the run manifest
last. If an ordinary error interrupts any step, the files this run placed are withdrawn
and the previous files are moved back, so the directory again holds exactly what it held
before. Only the staging, backup and lock entries this run created are ever removed. A
crash or kill partway through is not covered: it can leave a mixed set, the lock and the
private directories behind, and the backup directory may then hold the only copy of the
previous output. A set is known to be complete when the digests in `run-manifest.json`
match `report.json` and `report.md`. Nothing here recovers from a crash automatically,
and a later run never deletes another run's backup: the lock message tells the user how
to recover by hand.

Without `--force` the output directory must be new or empty. With it, only this
program's output files are replaced and every other file is kept. The output directory
may never lie inside the scenario directory, so a run cannot touch its own inputs.

Exit status separates a process that failed from a report that has findings. A run whose
output was published exits 0 even when its financial result requires review; the report
explains why. Errors go to standard error, and an unexpected exception is reported as an
internal error with its traceback rather than as a problem with the user's input. When the
program reading standard output closes it early, as `head` does, the command stops quietly
with EXIT_OUTPUT_CLOSED: only a write or flush of standard output itself is taken as that
closure, so an exception from anywhere else, even a BrokenPipeError, is still a defect. That
holds for --help and --version too.

The `ask` command answers questions about one scenario or published run through the
analyst, and shows what a model could be given. Importing this module loads none of the
analyst: `ask` imports it when it runs, and imports the conversational agent only for a
conversation or a stored session, and the Bedrock adapter only for a Bedrock model, so
`--tool` and `--preview-data` need no optional package. Every option combination, and a
Bedrock model's configuration, is checked before any input is read or package imported,
and no model or Region is ever chosen for the user.

Styled output. With the optional `ui` extra installed, `demo` and `run` lay out their
summary, and `ask` its header, activity and answers, with Rich on a stream that is an
interactive terminal. `--plain`, `TERM=dumb`, a pipe or a file get the plain text byte for
byte. Rich is imported only once a stream qualifies, so importing this module, a piped
command and the base installation never load it, and the styled view reads the same
document, statuses and escaped texts as the plain one. Published files never depend on it.
"""

import argparse
import os
import re
import secrets
import shlex
import sys
import tempfile
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stdout
from importlib.metadata import PackageNotFoundError, version
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, TextIO

from ai_cost_intelligence.application.inputs import InputError, demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reporting import (
    build_report,
    build_run_manifest,
    display_amount,
    render_markdown,
    serialize_report,
    serialize_run_manifest,
)

__all__ = [
    "EXIT_CLARIFICATION",
    "EXIT_INPUT_ERROR",
    "EXIT_INTERNAL_ERROR",
    "EXIT_INTERRUPTED",
    "EXIT_MODEL_ERROR",
    "EXIT_NO_ANSWER",
    "EXIT_OK",
    "EXIT_OUTPUT_CLOSED",
    "EXIT_OUTPUT_ERROR",
    "EXIT_SESSION_ERROR",
    "EXIT_USAGE_ERROR",
    "LOCK_FILE",
    "OUTPUT_FILES",
    "OutputClosed",
    "OutputError",
    "main",
    "publish_outputs",
]

PROG = "ai-cost-intelligence"
DISTRIBUTION = "ai-cost-intelligence-aws"

REPORT_JSON = "report.json"
REPORT_MARKDOWN = "report.md"
RUN_MANIFEST = "run-manifest.json"
OUTPUT_FILES = (REPORT_JSON, REPORT_MARKDOWN, RUN_MANIFEST)
"""The files a run publishes, in the order they are moved into place."""

LOCK_FILE = ".ai-cost-intelligence.lock"
_STAGING_PREFIX = ".ai-cost-intelligence-staging-"
_PREVIOUS_PREFIX = ".ai-cost-intelligence-previous-"

EXIT_OK = 0
"""The output was published. The run may still require financial review."""
EXIT_INPUT_ERROR = 1
"""The scenario is missing, unreadable or invalid. Nothing was written."""
EXIT_USAGE_ERROR = 2
"""The command line itself is wrong. Nothing was run."""
EXIT_OUTPUT_ERROR = 3
"""The output could not be published, or publishing it was refused."""
EXIT_INTERNAL_ERROR = 4
"""An unexpected error, which is a defect in the program rather than in the input."""
EXIT_MODEL_ERROR = 5
"""ask: the model cannot be used, or a request to it failed or has an unknown outcome."""
EXIT_NO_ANSWER = 6
"""ask --question: the question ended without a verified answer."""
EXIT_CLARIFICATION = 7
"""ask --question: the model asked for a clarification, and nothing more was sent."""
EXIT_SESSION_ERROR = 8
"""ask: the session database or the stored conversation cannot be used."""
EXIT_INTERRUPTED = 130
"""ask: stopped by the user."""
EXIT_OUTPUT_CLOSED = 141
"""Standard output was closed by the program reading it, so the rest was not printed and
nothing more was done. 141 is the status a shell reports for a process ended by SIGPIPE."""

_AGENT_MODULES = frozenset(
    ["langgraph", "langchain_core", "langsmith", "ormsgpack", "pydantic", "sqlite_vec"]
)
_BEDROCK_MODULES = _AGENT_MODULES | frozenset(
    ["langchain_aws", "boto3", "botocore", "jmespath", "s3transfer", "dateutil", "numpy"]
)
_PROVIDERS = ("scripted", "bedrock", "openrouter")
_PROVIDERS_LATER = ("openrouter",)
_BEDROCK_ONLY = ("region", "base_model", "yes")
_THREAD = re.compile(r"[0-9a-f]{32}")

_EPILOG = """\
output:
  report.json, report.md and run-manifest.json are published together into the
  output directory. Without --force the directory must be new or empty. With
  --force, only those three files are replaced and other files are kept.

terminal:
  With the optional ui extra installed, the summary is laid out with Rich when
  standard output is a terminal. --plain, or output to a pipe or a file, always
  prints plain text. The ui extra does not change what is published.

exit status:
  0  output published; the run may still require financial review
  1  the scenario is missing, unreadable or invalid; nothing was written
  2  the command line is invalid; nothing was run
  3  the output could not be published, or publishing it was refused
  4  internal error (a defect in this program); a traceback is printed
  141 standard output was closed before the whole summary was printed, as by
     head; the output was published
"""

_TOP_EPILOG = (
    _EPILOG + "\nThe ask command reads a scenario or a published run, publishes nothing, and has "
    "\nits own exit statuses: see ask --help.\n"
)

_ASK_EPILOG = """\
modes:
  conversation  --input DIR or --published DIR, with --model MODEL; questions
                are read from standard input, one per line, until :quit or end
                of input. Commands: :evidence E3, :activity, :sent, :quit
  one question  the same with --question TEXT; it never waits for input
  stored        --session-db PATH keeps the conversation, and --resume THREAD
                continues it on the input it began with
  sessions      --session-db PATH with --list-sessions or --forget THREAD
  no model      --tool NAME [--arg K=V ...] prints one tool's result, and
                --preview-data every fact and row a model could be given, as a
                model receives them; no model, network or optional package

models:
  scripted:FILE plays the JSON script in FILE and contacts no service.
  bedrock:PROFILE --region REGION sends requests to Amazon Bedrock, for an
  input declared synthetic only, after showing what they may carry and asking
  you to agree (--yes agrees in advance, and --question requires it). PROFILE
  is an allowlisted inference profile, such as us.anthropic.claude-sonnet-4-6,
  or an application inference profile ARN with --base-model. Credentials come
  from the standard AWS chain. Requests may be charged to your AWS account.
  There is no default model or Region. Conversations need the agent extra, and
  Bedrock the bedrock extra, which includes it. This program is not published
  on a package index, so install them from a checkout of its source at the same
  version as this command ({version}). In the checkout's top directory, run:
    python -m pip install -c constraints/agent.txt ".[agent]"
    python -m pip install -c constraints/bedrock.txt ".[bedrock]"

terminal:
  With the optional ui extra installed, a conversation's header, tool activity
  and answers are laid out with Rich on standard output or standard error where
  that stream is a terminal. The hosted-model disclosure and agreement, the
  commands, --tool, --preview-data and the session listing stay plain text, as
  does everything with --plain or sent to a pipe or a file. Below 80 columns the
  styled header keeps only the input, the model, the session and what the
  integrity check shows; --plain prints the header in full, limits included.

exit status:
  0  answered; or the conversation ended with :quit or end of input; or you
     did not agree to send requests to a hosted model, so nothing was sent; or
     the tool, preview, listing or forgetting finished
  1  the scenario or published run is missing, unreadable or invalid
  2  the command line is invalid; nothing was read or run
  4  internal error (a defect in this program); a traceback is printed
  5  the model cannot be used (provider unavailable, optional dependencies not
     installed, invalid script, input not declared synthetic for a hosted
     model, no AWS credentials), or a request failed or has an unknown outcome
  6  --question ended without a verified answer: unverified, refused, or a
     limit reached
  7  --question needs a clarification; nothing more was sent
  8  the session database or the stored conversation cannot be used
  130 stopped by the user; nothing more was asked or sent
  141 standard output was closed by the program reading it, as by head; the
     rest was not printed, and nothing more was read, asked or sent
"""


class OutputError(Exception):
    """The output could not be published, or publishing it was refused."""


class OutputClosed(Exception):
    """Standard output was closed by the program reading it. Raised only by a write or
    flush of standard output, never by anything that output reports on."""


class _StandardOutput:
    """Standard output, whose closure by its reader is raised as OutputClosed.

    Only an EPIPE from this stream's own write or flush is translated, so a
    BrokenPipeError raised by anything else, such as a tool, stays a defect. Every other
    failure to write, such as a full disk, is raised unchanged.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        try:
            return self._stream.write(text)
        except BrokenPipeError:
            raise OutputClosed from None

    def flush(self) -> None:
        try:
            self._stream.flush()
        except BrokenPipeError:
            raise OutputClosed from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _WriteFailed(Exception):
    """Carries a failure to write standard output past argparse, which ignores an OSError
    from writing help or the version. `main` raises the original error again."""

    def __init__(self, error: OSError) -> None:
        super().__init__(error)
        self.error = error


class _ArgumentOutput:
    """Standard output as argparse is given it: a write that fails is raised as
    _WriteFailed, which argparse lets through, instead of being ignored."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        try:
            return self._stream.write(text)
        except OSError as error:
            raise _WriteFailed(error) from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _silence(stream: TextIO) -> None:
    """Point a closed standard output at the null device, so that the interpreter's own
    flush at exit finds somewhere to put what is still buffered and reports nothing."""
    try:
        descriptor = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
    except (OSError, ValueError, AttributeError):
        return  # Not a file descriptor, or no null device: the closure stays quiet anyway.
    try:
        os.dup2(null, descriptor)
    except OSError:
        pass
    finally:
        os.close(null)


def _install_guidance(extra: str) -> str:
    """How to install an optional extra: from a checkout, never from a package index."""
    return (
        "This program is not published on a package index, so install them from a checkout "
        f"of its source at the same version as this command ({_version()}). In the "
        "checkout's top directory, run:\n"
        f'  python -m pip install -c constraints/{extra}.txt ".[{extra}]"'
    )


# --- Arguments ---------------------------------------------------------------------------


def _version() -> str:
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        return "unknown"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Reconcile AI usage, ownership and provider billing for one scenario directory, "
            "and publish a JSON report, a Markdown report and a run manifest. Everything "
            "runs locally: no AWS account, credentials or network access is used."
        ),
        epilog=_TOP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    output_help = (
        "directory to publish report.json, report.md and run-manifest.json into; it is "
        "created if it does not exist, must be empty unless --force is given, and may not "
        "lie inside the scenario directory"
    )
    force_help = (
        "allow a non-empty output directory: replace report.json, report.md and "
        "run-manifest.json there and keep every other file"
    )
    plain_help = (
        "print plain text even when standard output is a terminal; output to a pipe or a "
        "file is always plain"
    )

    demo = commands.add_parser(
        "demo",
        help="run the packaged synthetic demonstration scenario",
        description=(
            "Run the demonstration scenario that ships inside the package. Its data is "
            "synthetic, and it deliberately contains findings that require financial "
            "review, so a successful run still reports review as required."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    demo.add_argument("--output", required=True, metavar="DIR", help=output_help)
    demo.add_argument("--force", action="store_true", help=force_help)
    demo.add_argument("--plain", action="store_true", help=plain_help)

    run = commands.add_parser(
        "run",
        help="run a scenario directory that follows the documented input profiles",
        description=(
            "Run a scenario directory: a scenario.json manifest with the reference and "
            "evidence files it declares. The scenario files are only read."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run.add_argument("--input", required=True, metavar="DIR", help="the scenario directory to run")
    run.add_argument("--output", required=True, metavar="DIR", help=output_help)
    run.add_argument("--force", action="store_true", help=force_help)
    run.add_argument("--plain", action="store_true", help=plain_help)

    ask = commands.add_parser(
        "ask",
        help="ask questions about a scenario or a published run, or see what a model could "
        "be given",
        description=(
            "Ask questions about one scenario or published run. Every figure in an answer is "
            "written by this program from facts the analytical tools returned, and checked; "
            "the model only chooses the tools and the facts. Nothing is published, and "
            "nothing is written unless --session-db names a session database."
        ),
        epilog=_ASK_EPILOG.format(version=_version()),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = ask.add_mutually_exclusive_group()
    source.add_argument(
        "--input", metavar="DIR", help="a scenario directory, run in memory; nothing is published"
    )
    source.add_argument(
        "--published",
        metavar="DIR",
        help="a directory published by demo or run, read only after its digests check out",
    )
    ask.add_argument(
        "--model",
        metavar="MODEL",
        help="the model a conversation uses: scripted:FILE plays a JSON script and contacts "
        "no service; bedrock:PROFILE sends requests to Amazon Bedrock; there is no default",
    )
    ask.add_argument(
        "--region",
        metavar="REGION",
        help="the AWS Region a Bedrock model is called in, such as us-east-1; required for "
        "bedrock:, never taken from the environment",
    )
    ask.add_argument(
        "--base-model",
        metavar="MODEL-ID",
        help="the foundation model an application inference profile was made from, such as "
        "anthropic.claude-sonnet-4-6; it is not looked up through AWS",
    )
    ask.add_argument(
        "--yes",
        action="store_true",
        help="agree in advance to send requests to a hosted model; required with --question",
    )
    ask.add_argument(
        "--question",
        metavar="TEXT",
        help="ask one question, print how it ended and exit, without reading standard input",
    )
    ask.add_argument(
        "--session-db",
        metavar="PATH",
        help="store the conversation in this SQLite file, created owner-only, outside the "
        "input directory; without it nothing is written",
    )
    mode = ask.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume", metavar="THREAD", help="continue a conversation stored in --session-db"
    )
    mode.add_argument(
        "--list-sessions",
        action="store_true",
        help="list the conversations stored in --session-db, without writing to it",
    )
    mode.add_argument(
        "--forget", metavar="THREAD", help="delete one stored conversation from --session-db"
    )
    mode.add_argument(
        "--tool", metavar="NAME", help="print one analytical tool's result as a model receives it"
    )
    mode.add_argument(
        "--preview-data",
        action="store_true",
        help="print every fact and row of this input a model could be given (an upper bound)",
    )
    ask.add_argument(
        "--arg",
        metavar="K=V",
        action="append",
        default=[],
        help="an argument for --tool, such as request=R3 or after=rows:50; may be repeated",
    )
    ask.add_argument(
        "--plain",
        action="store_true",
        help="print plain text even when standard output or standard error is a terminal; "
        "output to a pipe or a file is always plain",
    )
    parser.set_defaults(ask_parser=ask)

    return parser


# --- Entry point -------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit status.

    Invalid arguments make argparse print usage to standard error and raise SystemExit
    with status 2, and --help and --version print to standard output and raise SystemExit
    with status 0, unless the reader of standard output has closed it, when
    EXIT_OUTPUT_CLOSED is returned instead, or writing it failed otherwise, which is an
    internal error.
    """
    real = sys.stdout
    stdout: Any = _StandardOutput(real)
    try:
        try:
            # argparse writes help and the version to sys.stdout and ignores an OSError
            # from that write, so it is given wrappers whose OutputClosed and _WriteFailed
            # it lets through. What it left buffered is flushed here, before the
            # interpreter's own flush at exit could find the reader gone.
            with redirect_stdout(_ArgumentOutput(stdout)):
                args = _parser().parse_args(argv)
                if args.command == "ask":
                    problem = _ask_problem(args)
                    if problem is not None:
                        args.ask_parser.error(problem)
        except _WriteFailed as failed:
            raise failed.error from None  # reported below as an internal error
        except SystemExit as stopped:
            if not stopped.code:  # --help or --version; a usage error printed nothing here
                stdout.flush()
            raise
        if args.command == "ask":
            try:
                status = _ask(args, stdin=sys.stdin, stdout=stdout, stderr=sys.stderr)
            except KeyboardInterrupt:
                print(f"\n{PROG}: stopped. Nothing more was asked or sent.", file=sys.stderr)
                status = EXIT_INTERRUPTED
        else:
            status = _execute(args, stdout=stdout, stderr=sys.stderr)
        stdout.flush()
        return status
    except OutputClosed:
        # The reader has gone, as `head` does: stop quietly. Whatever was open has been
        # released on the way out, and nothing more is read, asked or sent.
        _silence(real)
        return EXIT_OUTPUT_CLOSED
    except Exception:  # noqa: BLE001 - reported as a defect with its traceback, never hidden
        print(
            f"{PROG}: internal error: an unexpected exception occurred. This is a defect in "
            "the program, not a problem with the scenario or the output directory.",
            file=sys.stderr,
        )
        traceback.print_exc(file=sys.stderr)
        return EXIT_INTERNAL_ERROR


def _execute(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    def fail(status: int, message: str) -> int:
        print(f"{PROG}: error: {message}", file=stderr)
        return status

    scenario: Traversable | Path
    if args.command == "demo":
        scenario = demo_scenario_directory()
        scenario_label = "the packaged demo scenario"
    else:
        scenario = Path(args.input)
        scenario_label = f"scenario {args.input}"
        if not scenario.exists():
            return fail(EXIT_INPUT_ERROR, f"scenario directory not found: {args.input}")
        if not scenario.is_dir():
            return fail(EXIT_INPUT_ERROR, f"scenario path is not a directory: {args.input}")

    # Refuse early what would be refused at publication, before spending time on the run.
    output = Path(args.output)
    try:
        _check_output(output, scenario, force=args.force)
    except OutputError as error:
        return fail(EXIT_OUTPUT_ERROR, f"{error}\nNothing was changed.")

    # One run, one document; every output rendered from them before anything is written.
    try:
        result = run_scenario(scenario)
    except InputError as error:
        return fail(
            EXIT_INPUT_ERROR,
            f"invalid input in {scenario_label}:\n  {error}\nNothing was written.",
        )
    document = build_report(result)
    reports = {
        REPORT_JSON: serialize_report(document).encode("utf-8"),
        REPORT_MARKDOWN: render_markdown(document).encode("utf-8"),
    }
    manifest = build_run_manifest(
        result, report_document=document, outputs=reports, implementation_version=_version()
    )
    contents = {**reports, RUN_MANIFEST: serialize_run_manifest(manifest).encode("utf-8")}

    try:
        published, notes = publish_outputs(output, contents, force=args.force)
    except OutputError as error:
        return fail(EXIT_OUTPUT_ERROR, str(error))

    try:
        _print_summary(document, published, stdout, plain=args.plain)
    finally:
        # Notes about leftovers are given even when standard output has been closed.
        for note in notes:
            print(f"{PROG}: note: {note}", file=stderr)
    return EXIT_OK


# --- Checking the output directory -------------------------------------------------------


def _reason(error: OSError) -> str:
    return error.strerror or str(error)


def _check_output(directory: Path, scenario: Traversable | Path, *, force: bool) -> None:
    """Refuse an output directory that cannot or must not receive the output."""
    try:
        inside = isinstance(scenario, Path) and directory.resolve().is_relative_to(
            scenario.resolve()
        )
    except (OSError, RuntimeError) as error:
        raise OutputError(f"cannot resolve the output directory {directory}: {error}") from None
    if inside:
        raise OutputError(
            f"the output directory {directory} lies inside the scenario directory; choose a "
            "directory outside it so the scenario files are never touched"
        )
    if os.path.lexists(directory) and not directory.is_dir():
        raise OutputError(f"the output path {directory} exists and is not a directory")
    if directory.is_dir():
        _check_occupancy(directory, force=force, holding_lock=False)


def _in_use(directory: Path) -> str:
    """Explain a held lock without ever advising the deletion of an unrecovered backup."""
    lock = directory / LOCK_FILE
    try:
        backups = sorted(
            entry.name for entry in directory.iterdir() if entry.name.startswith(_PREVIOUS_PREFIX)
        )
    except OSError:
        backups = []
    found = f" Backup directories here: {', '.join(backups)}." if backups else ""
    return "\n".join(
        [
            (
                f"the output directory {directory} is in use by another {PROG} run, or an earlier "
                f"run was interrupted: {lock} exists."
            ),
            (
                f"1. Before touching the lock, confirm that no {PROG} run is still writing to this "
                "directory. If one is, wait for it to finish."
            ),
            (
                f"2. If none is, publication may have been interrupted.{found} Keep every "
                f"{_PREVIOUS_PREFIX}* directory: after an interrupted replacement it may hold the "
                "only copy of the previous output."
            ),
            (
                "3. Check the published files against their run manifest: the set is complete only "
                'when run-manifest.json is present and its "outputs" digests match report.json and '
                "report.md."
            ),
            (
                "4. If the set is incomplete, assemble a complete matching set (a run-manifest.json "
                "and the reports its digests describe) from the backup directory and the files "
                "beside it, and put it in place, or copy the backup's files somewhere safe."
            ),
            (
                "5. Only then remove the lock and any "
                f"{_STAGING_PREFIX}* directory, which holds only unpublished output that running "
                "again reproduces. Remove a backup directory only after its output has been "
                "restored or copied elsewhere."
            ),
        ]
    )


def _check_occupancy(directory: Path, *, force: bool, holding_lock: bool) -> None:
    """Without --force, require an empty directory; with it, refuse to replace a directory."""
    if not holding_lock and os.path.lexists(directory / LOCK_FILE):
        raise OutputError(_in_use(directory))
    try:
        entries = sorted(
            entry.name
            for entry in directory.iterdir()
            if not (holding_lock and entry.name == LOCK_FILE)
        )
    except OSError as error:
        raise OutputError(
            f"cannot list the output directory {directory}: {_reason(error)}"
        ) from None

    if entries and not force:
        shown = ", ".join(entries[:3]) + (", ..." if len(entries) > 3 else "")
        raise OutputError(
            f"the output directory {directory} is not empty ({shown}). Choose a new or empty "
            f"directory, or pass --force to replace {', '.join(OUTPUT_FILES)} there and keep "
            "every other file"
        )
    for name in OUTPUT_FILES:
        target = directory / name
        if target.is_dir() and not target.is_symlink():
            raise OutputError(f"{target} is a directory and will not be replaced")


# --- Publishing --------------------------------------------------------------------------


def publish_outputs(
    directory: Path, contents: Mapping[str, bytes], *, force: bool
) -> tuple[tuple[Path, ...], list[str]]:
    """Publish every file in `contents` into `directory` together, or leave it as it was.

    Returns the published paths and notes about anything left over after a successful
    publication. Raises OutputError when publication is refused or fails, after restoring
    the directory; the message says what it holds.
    """
    if os.path.lexists(directory) and not directory.is_dir():
        raise OutputError(
            f"the output path {directory} exists and is not a directory\nNothing was changed."
        )
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise OutputError(
            f"cannot create the output directory {directory}: {_reason(error)}\n"
            "Nothing was written."
        ) from None

    names = tuple(contents)
    with _exclusive_lock(directory):
        try:
            _check_occupancy(directory, force=force, holding_lock=True)
        except OutputError as error:
            raise OutputError(f"{error}\nNothing was changed.") from None

        staging = _private_directory(directory, _STAGING_PREFIX)
        try:
            _stage(staging, contents, directory)
            notes = _swap_in(directory, staging, names)
        except BaseException as error:
            removed = _discard(staging, names)
            if isinstance(error, OutputError) and not removed:
                raise OutputError(
                    f"{error}\nCould not remove {staging}, which holds only this run's "
                    "unpublished output; it may be deleted."
                ) from None
            raise
        if not _discard(staging, names):
            notes.append(f"could not remove the empty staging directory {staging}")

    return tuple((directory / name).resolve() for name in names), notes


@contextmanager
def _exclusive_lock(directory: Path) -> Iterator[None]:
    """Hold the output directory's lock file, created exclusively, for one publication."""
    lock = directory / LOCK_FILE
    token = f"{os.getpid()} {secrets.token_hex(16)}\n"
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise OutputError(f"{_in_use(directory)}\nNothing was changed.") from None
    except OSError as error:
        raise OutputError(
            f"cannot write in the output directory {directory}: {_reason(error)}\n"
            "Nothing was changed."
        ) from None
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(token)
    except OSError as error:
        _release(lock, token)
        raise OutputError(
            f"cannot write in the output directory {directory}: {_reason(error)}\n"
            "Nothing was changed."
        ) from None
    try:
        yield
    finally:
        _release(lock, token)


def _release(lock: Path, token: str) -> None:
    """Remove the lock only if it is still the one this run created."""
    try:
        if lock.read_text(encoding="utf-8") == token:
            lock.unlink()
    except OSError:
        pass


def _private_directory(directory: Path, prefix: str) -> Path:
    try:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=directory))
    except OSError as error:
        raise OutputError(
            f"cannot write in the output directory {directory}: {_reason(error)}\n"
            "Nothing was changed."
        ) from None


def _stage(staging: Path, contents: Mapping[str, bytes], directory: Path) -> None:
    for name, data in contents.items():
        path = staging / name
        try:
            with path.open("xb") as handle:
                handle.write(data)
        except OSError as error:
            raise OutputError(
                f"cannot write the new {name}: {_reason(error)}\n"
                f"Nothing in {directory} was changed."
            ) from None


def _swap_in(directory: Path, staging: Path, names: Sequence[str]) -> list[str]:
    """Move previous files aside and the staged files in; on failure, undo both."""
    existing = [name for name in reversed(names) if os.path.lexists(directory / name)]
    previous: Path | None = None
    moved: list[str] = []
    placed: list[str] = []
    current = directory
    try:
        if existing:
            previous = _private_directory(directory, _PREVIOUS_PREFIX)
            for name in existing:
                current = directory / name
                os.replace(current, previous / name)
                moved.append(name)
        for name in names:
            current = directory / name
            os.replace(staging / name, current)
            placed.append(name)
    except BaseException as error:
        problems = _roll_back(directory, previous, moved, placed)
        if not isinstance(error, OSError):
            raise
        lines = [f"cannot publish {current}: {_reason(error)}"]
        if problems:
            lines.append(f"The output directory {directory} could not be fully restored:")
            lines += [f"  - {problem}" for problem in problems]
        elif moved:
            lines.append(
                f"The previous output in {directory} was restored unchanged; nothing from "
                "this run remains."
            )
        else:
            lines.append(f"Nothing from this run remains in {directory}; it is as it was.")
        raise OutputError("\n".join(lines)) from None

    notes: list[str] = []
    if previous is not None and not _discard(previous, moved):
        notes.append(f"the replaced output could not be removed and remains in {previous}")
    return notes


def _roll_back(
    directory: Path, previous: Path | None, moved: Sequence[str], placed: Sequence[str]
) -> list[str]:
    """Withdraw this run's placed files and move the previous files back."""
    problems: list[str] = []
    restorable = set(moved)
    for name in reversed(placed):
        if name in restorable:
            continue  # Moving the previous file back replaces this run's file.
        try:
            (directory / name).unlink()
        except OSError as error:
            problems.append(
                f"{directory / name} is incomplete output from this run and could not be "
                f"removed ({_reason(error)}); delete it"
            )
    for name in reversed(moved):
        assert previous is not None
        try:
            os.replace(previous / name, directory / name)
        except OSError as error:
            still = (
                f", and this run's incomplete {name} is still in {directory}; delete it"
                if name in placed
                else ""
            )
            problems.append(
                f"the previous {name} could not be put back ({_reason(error)}); it is kept "
                f"at {previous / name}{still}"
            )
    if previous is not None and not problems:
        try:
            previous.rmdir()
        except OSError as error:
            problems.append(f"could not remove the empty {previous} ({_reason(error)})")
    return problems


def _discard(private: Path, names: Sequence[str]) -> bool:
    """Remove the named files and then a private directory this run created."""
    try:
        for name in names:
            (private / name).unlink(missing_ok=True)
        private.rmdir()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# --- Summary -----------------------------------------------------------------------------


def _print_summary(
    document: dict[str, Any], published: Sequence[Path], stdout: TextIO, *, plain: bool
) -> None:
    """The summary, laid out with Rich on a terminal when the ui extra is installed, and
    otherwise the plain text below."""
    from ai_cost_intelligence.ui import terminal_console

    console = terminal_console(stdout, plain=plain)
    if console is None:
        print(_summary(document, published), file=stdout)
        return
    from ai_cost_intelligence.ui.summary import print_summary

    print_summary(console, document, published, _billing_summary(document["billing"]))


def _summary(document: dict[str, Any], published: Sequence[Path]) -> str:
    """A short account of the run, read entirely from the report document."""
    scenario = document["scenario"]
    flags = document["flags"]
    review = document["review"]
    billing = document["billing"]
    ownership = document["ownership"]
    allocation = document["allocation"]
    currency = scenario["currency"]

    synthetic = " (synthetic data)" if scenario["synthetic"] else ""
    lines = [f"Run complete for scenario {scenario['scenario_id']}{synthetic}.", "Output:"]
    lines += [f"  {path}" for path in published]
    lines.append("")

    if review["requires_review"]:
        lines.append(f"Financial review: REQUIRED ({', '.join(review['reasons'])})")
    else:
        lines.append("Financial review: not required")
    lines.append(
        "  This status covers the financial reconciliation only. Ownership and allocation "
        "are reported separately below."
    )

    usage = "complete" if flags["usage_complete"] else "INCOMPLETE"
    usage_rejections = document["evidence"]["usage_records"]["relevant_rejections"]
    lines.append(f"Usage evidence: {usage}; {usage_rejections} relevant rejected usage record(s)")

    billing_rejections = sum(row["relevant_rejections"] for row in billing["revisions"])
    lines.append(f"Billing: {_billing_summary(billing)}")
    basis = billing.get("active_cost_basis")
    if basis == "unblended_cost":
        lines.append(
            "  Cost basis: UNBLENDED cost; the export has no net-cost column, so discounts it "
            "does not show cannot be ruled out"
        )
    elif basis is not None:
        lines.append("  Cost basis: net unblended cost, after discounts")
    lines.append(
        f"Billing evidence: {billing_rejections} relevant rejected billing row(s) across "
        f"{len(billing['revisions'])} revision(s)"
    )

    resolved = "all attributed" if flags["every_request_attributed"] else "NOT fully resolved"
    lines.append(
        f"Ownership: {ownership['attributed']} of {ownership['requests']} request(s) "
        f"attributed, {ownership['unattributed']} unattributed, {ownership['conflict']} in "
        f"conflict ({resolved})"
    )

    if allocation is None:
        lines.append("Allocation: not available, because there is no complete bill")
    else:
        stale = " of the STALE active bill" if allocation["stale"] else ""
        complete = (
            "every line fully allocated"
            if flags["every_line_fully_allocated"]
            else "NOT every line fully allocated"
        )
        lines.append(
            f"Allocation{stale}: {display_amount(allocation['allocated_total'])} {currency} "
            f"allocated, {display_amount(allocation['unallocated_total'])} {currency} "
            f"unallocated, of {display_amount(allocation['total_amount'])} {currency} "
            f"({complete})"
        )

    if document["warnings"]:
        lines.append(f"Configuration warnings: {len(document['warnings'])} (listed in the reports)")

    return "\n".join(lines)


def _billing_summary(billing: dict[str, Any]) -> str:
    revision = billing["active_revision_id"]
    if not billing["complete"]:
        return "NO COMPLETE BILL; nothing was compared or allocated"
    described = {
        "final": f"final bill {revision}",
        "provisional": f"PROVISIONAL bill {revision}",
        "adjusted": f"adjusted bill {revision} (corrects a final bill)",
    }[billing["state"]]
    if billing["stale"]:
        later = ", ".join(billing["stale_because"])
        return f"STALE: reporting {described}; later revision(s) not applied: {later}"
    return described


# --- ask ---------------------------------------------------------------------------------


def _ask_mode(args: argparse.Namespace) -> str:
    for mode in ("resume", "list_sessions", "forget", "tool", "preview_data"):
        if getattr(args, mode) not in (None, False):
            return mode
    return "conversation"


def _flag(mode: str) -> str:
    return "--" + mode.replace("_", "-")


def _given(args: argparse.Namespace, *names: str) -> str | None:
    """The first of the named options that was given, as written on the command line."""
    for name in names:
        if getattr(args, name) not in (None, False, []):
            return _flag(name)
    return None


def _ask_problem(args: argparse.Namespace) -> str | None:
    """What is wrong with an ask command line, before anything is read or run."""
    mode = _ask_mode(args)
    source = args.input if args.input is not None else args.published
    if args.arg and mode != "tool":
        return "--arg is used only with --tool"
    if mode in ("tool", "preview_data"):
        if source is None:
            return f"{_flag(mode)} needs --input DIR or --published DIR"
        extra = _given(args, "model", "question", "session_db", *_BEDROCK_ONLY)
        if extra is not None:
            return (
                f"{_flag(mode)} reads the report itself and uses no model or session: drop {extra}"
            )
    elif mode in ("list_sessions", "forget"):
        if args.session_db is None:
            return f"{_flag(mode)} needs --session-db PATH"
        extra = _given(args, "input", "published", "model", "question", *_BEDROCK_ONLY)
        if extra is not None:
            return f"{_flag(mode)} works on the session database alone: drop {extra}"
    elif mode == "resume":
        if args.session_db is None:
            return "--resume needs --session-db PATH"
        if source is not None:
            return (
                "a stored conversation stays bound to the input it began with, and --resume "
                "reads that input again itself: drop --input or --published"
            )
        if args.model is None:
            return "--resume needs --model MODEL; no model is chosen for you"
    else:
        if source is None:
            return (
                "ask needs --input DIR or --published DIR, or one of --resume, "
                "--list-sessions or --forget with --session-db PATH"
            )
        if args.model is None:
            return (
                "a conversation needs --model MODEL, such as scripted:FILE; no model is chosen "
                "for you. --tool and --preview-data need no model"
            )
    if args.question is not None and not args.question.strip():
        return "--question needs text"
    if args.question is not None:
        problem = _argument_text_problem(args.question)
        if problem is not None:
            return f"--question was not used, because {problem}; nothing was read or sent"
    for thread in (args.resume, args.forget):
        if thread is not None and not _THREAD.fullmatch(thread):
            return "a thread is the 32 lowercase hexadecimal digits --list-sessions shows"
    if args.model is not None:
        provider, colon, target = args.model.partition(":")
        if not colon or not target or provider not in _PROVIDERS:
            return f"--model must be scripted:FILE or bedrock:PROFILE, not {args.model!r}"
        if provider == "bedrock":
            return _bedrock_problem(args, target)
        extra = _given(args, *_BEDROCK_ONLY)
        if extra is not None:
            return f"{extra} is used only with a bedrock: model"
    if mode == "tool":
        return _tool_problem(args.tool, args.arg)
    return None


def _argument_text_problem(value: str) -> str | None:
    """Why a command-line argument is not text, or None.

    Python decodes arguments leniently, keeping bytes it cannot decode as lone surrogates,
    so the original bytes are recovered and decoded strictly to say which byte failed. The
    argument is refused, never repaired.
    """
    from ai_cost_intelligence.analyst.bounded_json import surrogate_problem

    problem = surrogate_problem(value)
    if problem is None:
        return None
    encoding = sys.getfilesystemencoding()
    try:
        os.fsencode(value).decode(encoding)
    except UnicodeDecodeError as error:
        data = os.fsencode(value)
        return (
            f"it is not {encoding} text (byte {error.start + 1}, "
            f"0x{data[error.start]:02x}, cannot be decoded)"
        )
    except UnicodeEncodeError:
        pass
    return f"it holds {problem}"


def _bedrock_problem(args: argparse.Namespace, target: str) -> str | None:
    """What is wrong with a Bedrock model's configuration, checked offline."""
    from ai_cost_intelligence.analyst.providers.bedrock_config import ConfigError, configure

    try:
        configure(target, args.region, args.base_model)
    except ConfigError as error:
        return str(error)
    if args.question is not None and not args.yes:
        return (
            "a one-shot question to a hosted model needs --yes, which agrees to send it; it "
            "never waits for you to agree"
        )
    return None


def _tool_problem(tool: str, given: Sequence[str]) -> str | None:
    from ai_cost_intelligence.analyst.preview import tool_arguments
    from ai_cost_intelligence.analyst.tools import TOOLS

    try:
        accepted = tool_arguments(tool)
    except KeyError:
        return f"unknown tool {tool!r}; the tools are {', '.join(TOOLS)}"
    seen = set()
    for item in given:
        name, equals, _ = item.partition("=")
        if not equals or not name:
            return f"--arg takes NAME=VALUE, not {item!r}"
        if name in seen:
            return f"--arg {name} is given twice"
        seen.add(name)
        if name not in accepted:
            takes = ", ".join(accepted) or "no arguments"
            return f"{tool} takes {takes}, not {name}"
    return None


def _ask(args: argparse.Namespace, *, stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    def fail(status: int, message: str) -> int:
        print(f"{PROG}: error: {message}", file=stderr)
        return status

    mode = _ask_mode(args)
    if mode in ("tool", "preview_data"):
        from ai_cost_intelligence.analyst import preview

        try:
            report = _open_report(args)
        except InputError as error:
            return fail(EXIT_INPUT_ERROR, f"invalid input:\n  {error}")
        if mode == "tool":
            arguments = dict(item.split("=", 1) for item in args.arg)
            print(preview.tool_output(report, args.tool, arguments), file=stdout)
        else:
            print(preview.preview_data(report), file=stdout)
        return EXIT_OK

    provider, _, target = (args.model or "").partition(":")
    if provider in _PROVIDERS_LATER:
        return fail(
            EXIT_MODEL_ERROR,
            f"the {provider} provider is not available in this version, and no service was "
            "contacted. Use scripted:FILE to run a conversation offline.",
        )
    try:
        from ai_cost_intelligence.analyst.agent import terminal

        if provider == "bedrock":
            from ai_cost_intelligence.analyst.providers import bedrock
    except ModuleNotFoundError as error:
        missing = (error.name or "").split(".")[0]
        if provider == "bedrock" and missing in _BEDROCK_MODULES:
            return fail(
                EXIT_MODEL_ERROR,
                "Bedrock models need the optional bedrock dependencies, which are not "
                f"installed ({error.name} is missing). Nothing was read or sent. "
                f"{_install_guidance('bedrock')}\n"
                "--tool and --preview-data work without them.",
            )
        if missing not in _AGENT_MODULES:
            raise
        need = (
            "Conversations and session databases"
            if mode == "conversation"
            else ("Stored conversations")
        )
        return fail(
            EXIT_MODEL_ERROR,
            f"{need} need the optional agent dependencies, which are not installed "
            f"({error.name} is missing). Nothing was read or sent. "
            f"{_install_guidance('agent')}\n"
            "--tool and --preview-data work without them.",
        )

    database = args.session_db
    try:
        if mode == "list_sessions":
            print(terminal.list_threads(database), file=stdout)
            return EXIT_OK
        if mode == "forget":
            print(terminal.forget(database, args.forget), file=stdout)
            return EXIT_OK
    except terminal.SessionError as error:
        return fail(EXIT_SESSION_ERROR, f"session database {database}: {error}")

    if provider == "bedrock":
        from ai_cost_intelligence.analyst.providers.bedrock_config import configure

        choice = bedrock.BedrockChoice(configure(target, args.region, args.base_model))
    else:
        try:
            choice = terminal.load_model(target)
        except terminal.ScriptError as error:
            return fail(EXIT_MODEL_ERROR, f"invalid scripted model {target}: {error}")
    report = None
    try:
        if mode == "conversation":
            if database is not None:
                terminal.check_location(database, os.path.abspath(args.input or args.published))
            try:
                report = _open_report(args)
            except InputError as error:
                return fail(EXIT_INPUT_ERROR, f"invalid input:\n  {error}")
        ending = terminal.converse(
            report=report,
            choice=choice,
            database=database,
            thread=args.resume,
            question=args.question,
            confirmed=args.yes,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            continue_with=lambda thread: _continue_command(database, thread, args),
            styled=not args.plain,
        )
    except terminal.SessionError as error:
        return fail(EXIT_SESSION_ERROR, f"session database {database}: {error}")
    except (terminal.HostedInputRefused, terminal.ProviderUnavailable) as error:
        return fail(EXIT_MODEL_ERROR, str(error))
    return {
        terminal.ANSWERED: EXIT_OK,
        terminal.ENDED: EXIT_OK,
        terminal.NO_ANSWER: EXIT_NO_ANSWER,
        terminal.MODEL_ERROR: EXIT_MODEL_ERROR,
        terminal.CLARIFICATION: EXIT_CLARIFICATION,
        terminal.INTERRUPTED: EXIT_INTERRUPTED,
    }[ending]


def _continue_command(database: str | None, thread: str, args: argparse.Namespace) -> str:
    """The command that continues a stored conversation with the same model. A hosted
    model's agreement is not carried over: it is given again each time."""
    assert database is not None
    command = [PROG, "ask", "--session-db", database, "--resume", thread, "--model", args.model]
    for name in ("region", "base_model"):
        if getattr(args, name) is not None:
            command += [_flag(name), getattr(args, name)]
    return shlex.join(command)


def _open_report(args: argparse.Namespace) -> Any:
    """The input the analyst reads, at its absolute location. Raises InputError."""
    from ai_cost_intelligence.analyst.source import open_published_run, open_scenario

    if args.input is not None:
        location = os.path.abspath(args.input)
        if not os.path.isdir(location):
            missing = not os.path.lexists(location)
            raise InputError(
                args.input,
                None,
                "scenario directory not found" if missing else "is not a directory",
            )
        return open_scenario(location)
    return open_published_run(os.path.abspath(args.published))
