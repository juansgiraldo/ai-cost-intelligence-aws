"""Running the installed ask command offline, and writing scripts for its scripted model.

Every command runs as the installed console script, from a working directory outside the
repository. A `sitecustomize` module placed first on the child's path blocks and records
any connection, send, non-loopback bind, name lookup or LangSmith tracer the child
attempts, with tracing switched on in its environment, so a test passes only if the
program keeps everything local by itself.
The same module can hide packages, as if they were not installed, and can make one
analytical tool call fail with a chosen built-in exception, to show how the command handles
a defect. A command can also be run with its standard output closed by its reader, before
it starts or after part of the output was read, as when it is piped to `head`. For diagnosis it
records how the child starts out handling SIGINT (its handler and whether the signal is
blocked) and dumps every thread's stack when sent SIGUSR1, so a child that does not stop
when interrupted can be examined before it is killed. Every child a test starts is killed
and reaped when the test ends, whatever its outcome.

A child started to be interrupted has SIGINT set, before the command runs, as Python sets
it up when started from a terminal: raising KeyboardInterrupt, and unblocked. A test runner
started as a background job ignores SIGINT, and a Python child keeps an ignored SIGINT, so
without this the command would never receive the interrupt the test sends. Before it sends
one, a test checks how the child records SIGINT as set, and fails at once if it is ignored.

For Bedrock it replaces botocore's transport, the step that would send a signed HTTP
request, with one that answers from a file of prepared HTTP responses and records each
request it is given, so the real SDK client, its retry handling and its response parsing
all run. The environment holds dummy credentials only, with instance metadata disabled and
the user's AWS configuration files out of reach.
"""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ai_cost_intelligence.analyst.facts import to_model
from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.source import ReportInput
from ai_cost_intelligence.analyst.tools import Analyst

COMMAND = str(Path(sys.executable).with_name("ai-cost-intelligence"))
PYTHON = str(Path(COMMAND).with_name("python"))
ENTRY_POINTS = {"command": [COMMAND], "module": [PYTHON, "-m", "ai_cost_intelligence"]}
"""The installed console command, and the same program run as `python -m`."""
SCRIPT_FORMAT = "ai-cost-intelligence-scripted-model/v1"
AGENT_PACKAGES = ("langgraph", "langchain_core", "langsmith", "ormsgpack", "pydantic")
BEDROCK_PACKAGES = ("langchain_aws", "boto3", "botocore")
AWS_TEST_ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIATESTNOTAREALKEY0",
    "AWS_SECRET_ACCESS_KEY": "test-secret-that-must-never-be-printed",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": "/nonexistent/aws-config",
    "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent/aws-credentials",
}
TRACING = {
    "LANGSMITH_TRACING": "true",
    "LANGCHAIN_TRACING_V2": "true",
    "LANGSMITH_API_KEY": "not-a-key",
    "LANGSMITH_ENDPOINT": "http://127.0.0.1:9",
}

_GUARD = '''\
import builtins
import faulthandler
import importlib.abc
import importlib.util
import os
import signal
import socket
import sys


def _sigint():
    blocked = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, [])
    return f"handler {signal.getsignal(signal.SIGINT)!r}, blocked {blocked}"


# A stack dump on SIGUSR1, for diagnosis. A child to be interrupted gets SIGINT as Python
# sets it up under a terminal; how it was inherited and how it is now are recorded.
faulthandler.register(signal.SIGUSR1, all_threads=True)
if os.environ.get("ASK_TEST_SIGNALS"):
    _inherited = _sigint()
    if os.environ.get("ASK_TEST_INTERRUPTIBLE"):
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGINT])
    with open(os.environ["ASK_TEST_SIGNALS"], "a", encoding="utf-8") as _log:
        _log.write(f"pid {os.getpid()}: SIGINT inherited {_inherited}; now {_sigint()}\\n")

_LOG = os.environ.get("ASK_TEST_ATTEMPTS")
_HIDDEN = {name for name in os.environ.get("ASK_TEST_HIDE", "").split(",") if name}
_BREAK = os.environ.get("ASK_TEST_BREAK_TOOL")
_BREAK_WITH = getattr(builtins, os.environ.get("ASK_TEST_BREAK_WITH", "RuntimeError"))
_BEDROCK = os.environ.get("ASK_TEST_BEDROCK")


def _record(what):
    if _LOG:
        with open(_LOG, "a", encoding="utf-8") as log:
            log.write(what + "\\n")


_LOOPBACK = ("127.0.0.1", "::1")


def _refuse(what):
    _record(what)
    raise OSError("network access is blocked during command-line tests")


class _GuardedSocket(socket.socket):
    """A socket that may exist, and bind to the loopback address only, but never connect
    or send. A library may probe for IPv6 by binding to ::1 when it is imported."""

    def connect(self, address):
        _refuse(f"connect{address!r}")

    def connect_ex(self, address):
        _refuse(f"connect_ex{address!r}")

    def sendto(self, *args):
        _refuse("sendto")

    def bind(self, address):
        if not (isinstance(address, tuple) and address[0] in _LOOPBACK):
            _refuse(f"bind{address!r}")
        return super().bind(address)


def _no_lookup(*args, **kwargs):
    _refuse(f"getaddrinfo{args[:2]}")


socket.socket = _GuardedSocket
socket.getaddrinfo = _no_lookup
socket.create_connection = lambda *args, **kwargs: _refuse(f"create_connection{args[:1]}")


def _refuse_tracer(self, *args, **kwargs):
    _record("LangChainTracer")
    raise RuntimeError("tracing was attempted")


def _broken(original):
    def call(self, tool, *args, **kwargs):
        if tool == _BREAK:
            raise _BREAK_WITH("a tool failed unexpectedly")
        return original(self, tool, *args, **kwargs)

    return call


def _transport(module):
    """botocore's send step, answering from ASK_TEST_BEDROCK. Request n gets response n,
    counted over every process from the requests recorded beside the file."""
    import json

    def send(self, request):
        import botocore.awsrequest
        import botocore.exceptions

        if not _BEDROCK:
            _refuse(f"botocore send to {request.url}")
        with open(_BEDROCK, encoding="utf-8") as plan:
            responses = json.load(plan)
        log = _BEDROCK + ".sent"
        sent = open(log, encoding="utf-8").read().splitlines() if os.path.exists(log) else []
        body = request.body.decode("utf-8") if isinstance(request.body, bytes) else request.body
        with open(log, "a", encoding="utf-8") as record:
            record.write(json.dumps({"url": request.url, "body": json.loads(body)}) + "\\n")
        if len(sent) >= len(responses):
            raise AssertionError(f"no prepared response for Bedrock request {len(sent) + 1}")
        planned = responses[len(sent)]
        if planned.get("raise") == "KeyboardInterrupt":
            raise KeyboardInterrupt
        if "raise" in planned:
            raise getattr(botocore.exceptions, planned["raise"])(endpoint_url=request.url)

        class Raw:
            def stream(self, **_):
                yield planned["body"].encode("utf-8")

        headers = {"content-type": "application/json", **planned.get("headers", {})}
        return botocore.awsrequest.AWSResponse(request.url, planned["status"], headers, Raw())

    module.Endpoint._send = send


_AFTER_LOAD = {
    "langchain_core.tracers.langchain": lambda m: setattr(
        m.LangChainTracer, "__init__", _refuse_tracer
    ),
    "ai_cost_intelligence.analyst.tools": lambda m: _BREAK
    and setattr(m.Analyst, "call", _broken(m.Analyst.call)),
    "botocore.endpoint": _transport,
}


class _Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in _HIDDEN:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        patch = _AFTER_LOAD.get(name)
        if patch is None:
            return None
        sys.meta_path.remove(self)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            sys.meta_path.insert(0, self)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            patch(module)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _Guard())
'''


DECODINGS: dict[str, tuple[dict[str, str], tuple[str, ...], str]] = {
    # The C locale: Python reads standard input as UTF-8 and keeps bytes it cannot decode
    # as lone surrogates.
    "c-locale": (
        {"LC_ALL": "C"},
        ("PYTHONIOENCODING", "PYTHONUTF8", "LANG", "LC_CTYPE"),
        "surrogateescape",
    ),
    # Strict UTF-8: Python fails on bytes it cannot decode.
    "strict-utf-8": ({"PYTHONIOENCODING": "utf-8:strict"}, ("PYTHONUTF8",), "strict"),
}
"""How standard input is decoded: the settings that make it so, the variables removed, and
the error handler Python then gives standard input."""


class Ask:
    """The installed command, run offline from one working directory."""

    def __init__(self, cwd: Path, guard: Path, attempts: Path) -> None:
        self.cwd = cwd
        self.attempts = attempts
        self.signals = attempts.with_name("signals.log")
        self.started: list[subprocess.Popen[str]] = []
        guard.mkdir(parents=True, exist_ok=True)
        (guard / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LANGSMITH", "LANGCHAIN", "AWS_"))
        }
        env.update(TRACING)
        env.update(AWS_TEST_ENVIRONMENT)
        env["PYTHONPATH"] = str(guard)
        env["PYTHONIOENCODING"] = "utf-8"
        env["ASK_TEST_ATTEMPTS"] = str(attempts)
        env["ASK_TEST_SIGNALS"] = str(self.signals)
        env.pop("PYTHONSAFEPATH", None)
        self.env = env

    def environment(
        self,
        hide: Sequence[str] = (),
        break_tool: str | None = None,
        bedrock: Path | None = None,
        unset: Sequence[str] = (),
        settings: Mapping[str, str] | None = None,
        break_with: str | None = None,
    ) -> dict:
        env = dict(self.env)
        if hide:
            env["ASK_TEST_HIDE"] = ",".join(hide)
        if break_tool:
            env["ASK_TEST_BREAK_TOOL"] = break_tool
        if break_with:
            env["ASK_TEST_BREAK_WITH"] = break_with
        if bedrock is not None:
            env["ASK_TEST_BEDROCK"] = str(bedrock)
        for name in unset:
            env.pop(name, None)
        env.update(settings or {})
        return env

    def __call__(
        self,
        *args: str,
        stdin: str | bytes | None = None,
        hide: Sequence[str] = (),
        break_tool: str | None = None,
        bedrock: Path | None = None,
        unset: Sequence[str] = (),
        settings: Mapping[str, str] | None = None,
        timeout: float = 120,
        break_with: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """The command run to its end. Standard input given as bytes is sent unchanged,
        so a test can send bytes that are not text; output is always read as UTF-8."""
        raw = stdin if isinstance(stdin, bytes) else (stdin or "").encode("utf-8")
        completed = subprocess.run(
            [COMMAND, *args],
            cwd=self.cwd,
            env=self.environment(hide, break_tool, bedrock, unset, settings, break_with),
            input=raw,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        self.check_offline()
        return subprocess.CompletedProcess(
            completed.args,
            completed.returncode,
            completed.stdout.decode("utf-8"),
            completed.stderr.decode("utf-8"),
        )

    def closed(
        self,
        *args: str,
        entry: str = "command",
        stdin: str | bytes | None = None,
        hide: Sequence[str] = (),
        break_tool: str | None = None,
        break_with: str | None = None,
        bedrock: Path | None = None,
        timeout: float = 120,
    ) -> subprocess.CompletedProcess[str]:
        """The command run with its standard output a pipe whose reader has already gone,
        as when piped to a program that exited, through the console command or, with
        `entry="module"`, `python -m`. Its standard output is returned as ""."""
        raw = stdin if isinstance(stdin, bytes) else (stdin or "").encode("utf-8")
        reader, writer = os.pipe()
        os.close(reader)
        try:
            completed = subprocess.run(
                [*ENTRY_POINTS[entry], *args],
                cwd=self.cwd,
                env=self.environment(hide, break_tool, bedrock, break_with=break_with),
                input=raw,
                stdout=writer,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        finally:
            os.close(writer)
        self.check_offline()
        return subprocess.CompletedProcess(
            completed.args, completed.returncode, "", completed.stderr.decode("utf-8")
        )

    def head(
        self, *args: str, keep: int, entry: str = "command", timeout: float = 120
    ) -> tuple[subprocess.CompletedProcess[str], bytes]:
        """The command run until `keep` bytes of its standard output have been read, after
        which the reader closes the pipe, as `head -c` does. Returns how the command ended,
        with "" as its standard output, and the bytes read."""
        process = subprocess.Popen(
            [*ENTRY_POINTS[entry], *args],
            cwd=self.cwd,
            env=self.environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert process.stdout is not None and process.stderr is not None
            kept = process.stdout.read(keep)
            process.stdout.close()
            error = process.stderr.read()
            status = process.wait(timeout=timeout)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)
            if process.stderr is not None:
                process.stderr.close()
        self.check_offline()
        return subprocess.CompletedProcess(process.args, status, "", error.decode("utf-8")), kept

    def start(
        self, *args: str, hide: Sequence[str] = (), bedrock: Path | None = None
    ) -> subprocess.Popen[str]:
        """The command running, with its standard input left open and SIGINT at its
        default, so it can be interrupted as from a terminal."""
        env = self.environment(hide, bedrock=bedrock)
        env["ASK_TEST_INTERRUPTIBLE"] = "1"
        process = subprocess.Popen(
            [COMMAND, *args],
            cwd=self.cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.started.append(process)
        return process

    def interrupt(self, process: subprocess.Popen[str], timeout: float = 60) -> int:
        """Send SIGINT and wait for the command to end. If it does not end in time, its
        threads' stacks are dumped, it is killed, and the test fails with what it printed,
        how it was handling SIGINT and the machine's load."""
        handling = self._handling(process.pid)
        now = handling.partition("; now ")[2]
        assert "default_int_handler" in now and "blocked False" in now, (
            f"the command cannot receive SIGINT, so interrupting it shows nothing: {handling}"
        )
        process.send_signal(signal.SIGINT)
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        process.send_signal(signal.SIGUSR1)
        time.sleep(2)
        process.kill()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                os.set_blocking(stream.fileno(), True)
        out, err = process.communicate(timeout=30)
        raise AssertionError(
            f"the command did not end within {timeout} s of SIGINT; load average "
            f"{os.getloadavg()}\nSIGINT at start: {handling}\nstdout:\n{out[-4000:]}\n"
            f"stderr, with each thread's stack:\n{err[-12000:]}"
        )

    def _handling(self, pid: int) -> str:
        """How the child with `pid` handled SIGINT when it started, as it recorded it."""
        recorded = self.signals.read_text("utf-8") if self.signals.exists() else ""
        mine = [line for line in recorded.splitlines() if line.startswith(f"pid {pid}:")]
        return mine[-1] if mine else f"pid {pid}: not recorded"

    def stop_all(self) -> None:
        """Kill and reap every child still running, and close its pipes."""
        for process in self.started:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=30)
            finally:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    def decoding(self, name: str) -> dict[str, Any]:
        """The settings for one of DECODINGS, to pass to a call, checked first: the
        command's interpreter is asked how it decodes standard input under them."""
        settings, unset, errors = DECODINGS[name]
        env = self.environment(unset=unset, settings=settings)
        shown = subprocess.run(
            [PYTHON, "-c", "import sys; print(sys.stdin.encoding, sys.stdin.errors)"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert shown == ["utf-8", errors], (name, shown)
        return {"settings": settings, "unset": unset}

    def check_offline(self) -> None:
        attempted = self.attempts.read_text("utf-8") if self.attempts.exists() else ""
        assert attempted == "", f"network or tracing was attempted: {attempted}"


# --- Scripts for the scripted model ------------------------------------------------------


def write_script(path: Path, steps: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"format": SCRIPT_FORMAT, "steps": steps}), encoding="utf-8")
    return path


def call(name: str, arguments: Any = None, **extra: Any) -> dict[str, Any]:
    made: dict[str, Any] = {"name": name, **extra}
    if arguments is not None:
        made["arguments"] = arguments
    return made


def calls(*made: dict[str, Any], **step: Any) -> dict[str, Any]:
    return {"calls": list(made), **step}


class Facts:
    """The facts a conversation's tool calls deliver, numbered as the conversation numbers
    them: calls are made here in the order the conversation will make them."""

    def __init__(self, report: ReportInput) -> None:
        self.analyst = Analyst(report, page_bytes=LIMITS.result_bytes)

    def read(self, tool: str, arguments: dict[str, str] | None = None) -> list[dict[str, Any]]:
        return to_model(self.analyst.call(tool, arguments or {}))["facts"]

    @staticmethod
    def find(facts: list[dict[str, Any]], measure: str, **where: Any) -> dict[str, Any]:
        found = [
            f for f in facts if f["measure"] == measure and all(f[k] == v for k, v in where.items())
        ]
        assert len(found) == 1, (measure, where, len(found))
        return found[0]


def value(fact: dict[str, Any], **changed: Any) -> dict[str, Any]:
    statement = {"type": "value", "fact": fact["id"]}
    for name in ("subject", "measure", "qualifier", "unit", "basis", "amount_basis"):
        statement[name] = fact[name]
    return {**statement, **changed}


def submit(*statements: dict[str, Any], prose: str | None = None) -> dict[str, Any]:
    arguments: dict[str, Any] = {"statements": list(statements)}
    if prose is not None:
        arguments["prose"] = prose
    return call("submit_answer", arguments)
