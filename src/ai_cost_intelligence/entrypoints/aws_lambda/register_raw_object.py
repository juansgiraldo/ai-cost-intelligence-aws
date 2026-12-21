"""The Lambda function that registers raw object versions from an SQS queue.

Lambda calls `handler` with a batch of SQS messages, each holding one EventBridge "Object
Created" event, and the function answers with an SQS partial batch response naming the
messages to retry; the event source mapping must report batch item failures for that
answer to be read. Each message is registered on its own by `ingestion.batch`, against the
S3 reader and the DynamoDB registry in `storage`.

The function is configured by its environment: `REGISTRATION_TABLE`, the registry table;
`REGISTRATION_ROUTES_FILE`, the route configuration packaged with the function, as a path
absolute or relative to the function's working directory; and `AWS_REGION`, which Lambda
sets. Importing this module builds nothing. The first invocation in an execution
environment reads the configuration and the routes and builds the clients, and later
invocations reuse them. A configuration that cannot be read fails the invocation, so its
whole batch is retried and, if the fault persists, dead-lettered; nothing is kept from the
failed attempt, so the next invocation tries again. A refusal names the setting at fault
and, for the routes, the kind of problem and the file's SHA-256, never a value from the
configuration, and no exception that quotes one is chained to it.

Each invocation's time budget is the time Lambda reports left. A message starts only while
more than `storage.timing.message_start_allowance()` remains, and never with less than
registration's own margin.

**Logging.** The function writes its own records to standard output, one JSON object per
line, and does not pass them to the Lambda runtime's log handler, so what reaches CloudWatch
does not depend on the function's log format: in the default plain-text format Lambda sends
standard output as it is written, and in the JSON format it sends standard output as plain
text. Every line has `timestamp` (ISO-8601 UTC), `level`, `request_id` when Lambda gives
one, and `event`: `registration_message`, `registration_batch`,
`registration_batch_refused` or `registration_configuration_refused`. A message line adds
`message_id`, `acknowledged`, `outcome` and, when they apply, `reason`, `object_id`,
`conflicts`, `error` and `receive_count`; a batch line adds its counts; a refusal adds
`reason` or `problem`. No line carries a message body, an object key or its bytes, a value
from the configuration, or the text of an error.
"""

import json
import logging
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Protocol

from ai_cost_intelligence.ingestion.batch import BatchRejected, process_batch
from ai_cost_intelligence.ingestion.protocols import ObjectReader, Registry
from ai_cost_intelligence.ingestion.registration import Services, Settings
from ai_cost_intelligence.ingestion.routes import RouteConfiguration, RoutesError, load_routes

DISTRIBUTION = "ai-cost-intelligence-aws"
TABLE_VARIABLE = "REGISTRATION_TABLE"
ROUTES_VARIABLE = "REGISTRATION_ROUTES_FILE"
REGION_VARIABLE = "AWS_REGION"

SCHEMA_PROBLEM = "does not satisfy the route configuration schema"


class ConfigurationError(Exception):
    """The function's configuration cannot be read; the text names what, never a value."""


class LambdaContext(Protocol):
    def get_remaining_time_in_millis(self) -> int: ...


class JsonLineFormatter(logging.Formatter):
    """One JSON object per record: the time, the level, the request id and the record's
    own fields, passed as `extra={"fields": ...}`."""

    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC)
        line: dict[str, object] = {
            "timestamp": moment.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
        }
        request_id = getattr(record, "request_id", None)
        if request_id is not None:
            line["request_id"] = request_id
        fields = getattr(record, "fields", {})
        line.update({name: value for name, value in fields.items() if name not in line})
        return json.dumps(line, separators=(",", ":"))


class StandardOutput(logging.Handler):
    """Writes each record as one line to whatever `sys.stdout` is at the time, and flushes
    it, so the line reaches the log whole."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stdout.write(self.format(record) + "\n")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001 - logging must never fail the invocation
            self.handleError(record)


LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False
if not LOGGER.handlers:
    _output = StandardOutput()
    _output.setFormatter(JsonLineFormatter())
    LOGGER.addHandler(_output)


@dataclass(frozen=True)
class Configuration:
    table: str
    routes_file: Path
    region: str

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "Configuration":
        values = {}
        for name in (TABLE_VARIABLE, ROUTES_VARIABLE, REGION_VARIABLE):
            value = environment.get(name, "").strip()
            if not value:
                raise ConfigurationError(f"{name} is not set")
            values[name] = value
        return cls(
            table=values[TABLE_VARIABLE],
            routes_file=Path(values[ROUTES_VARIABLE]),
            region=values[REGION_VARIABLE],
        )


@dataclass(frozen=True)
class Wiring:
    """What every invocation in an execution environment shares."""

    routes: RouteConfiguration
    reader: ObjectReader
    registry: Registry
    settings: Settings
    start_margin_seconds: float


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class InvocationBudget:
    """The time Lambda reports left in this invocation."""

    def __init__(self, context: LambdaContext) -> None:
        self._context = context

    def remaining_seconds(self) -> float:
        return self._context.get_remaining_time_in_millis() / 1000


_wiring: Wiring | None = None


def read_routes(path: Path) -> RouteConfiguration:
    """The packaged route configuration. A refusal says which kind of problem the file has
    and gives its SHA-256, so the reviewed file can be found and checked; the routes,
    buckets and accounts the loader would name stay out of the error, which is raised
    outside every handler so that nothing quoting them is chained to it."""
    try:
        document: bytes | None = path.read_bytes()
    except OSError:
        document = None
    if document is None:
        raise ConfigurationError(f"{ROUTES_VARIABLE} cannot be read")
    problem: str | None = None
    try:
        return load_routes(document)
    except RoutesError as error:
        problem = error.json_problem or SCHEMA_PROBLEM
    digest = sha256(document).hexdigest()
    raise ConfigurationError(f"{ROUTES_VARIABLE} {problem} (sha256 {digest})")


def build(configuration: Configuration) -> Wiring:
    """Read the routes and build the clients. The SDK is imported here, not by the module."""
    from ai_cost_intelligence.storage import clients, timing

    routes = read_routes(configuration.routes_file)
    settings = Settings(handler_version=package_version())
    return Wiring(
        routes=routes,
        reader=clients.s3_reader(configuration.region),
        registry=clients.dynamodb_registry(configuration.table, configuration.region),
        settings=settings,
        start_margin_seconds=max(settings.time_margin_seconds, timing.message_start_allowance()),
    )


def package_version() -> str:
    found: str | None = None
    try:
        found = version(DISTRIBUTION)
    except PackageNotFoundError:
        pass
    if found is None:
        raise ConfigurationError(f"the {DISTRIBUTION} package metadata is missing")
    return found


def wiring(log: Callable[..., None] | None = None) -> Wiring:
    """The execution environment's shared wiring, built on first use."""
    global _wiring
    if _wiring is None:
        try:
            _wiring = build(Configuration.from_environment(os.environ))
        except ConfigurationError as error:
            (log or logger(None))(
                {"event": "registration_configuration_refused", "problem": str(error)},
                level=logging.ERROR,
            )
            raise
    return _wiring


def logger(request_id: str | None) -> Callable[..., None]:
    """Write one record as one JSON line, with the invocation's request id."""

    def write(record: Mapping[str, object], *, level: int = logging.INFO) -> None:
        extra = {"fields": dict(record), "request_id": request_id}
        LOGGER.log(level, "%s", record.get("event"), extra=extra)

    return write


def handler(event: object, context: LambdaContext) -> dict[str, list[dict[str, str]]]:
    """Register every message in the batch and name the messages to retry."""
    request_id = getattr(context, "aws_request_id", None)
    log = logger(request_id if isinstance(request_id, str) else None)
    shared = wiring(log)
    services = Services(
        routes=shared.routes,
        reader=shared.reader,
        registry=shared.registry,
        clock=SystemClock(),
        budget=InvocationBudget(context),
        settings=shared.settings,
    )
    try:
        result = process_batch(
            event, services, start_margin_seconds=shared.start_margin_seconds, log=log
        )
    except BatchRejected as error:
        log({"event": "registration_batch_refused", "reason": error.reason}, level=logging.ERROR)
        raise
    return result.response()
