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
failed attempt, so the next invocation tries again.

Each invocation's time budget is the time Lambda reports left. A message starts only while
more than `storage.timing.message_start_allowance()` remains, and never with less than
registration's own margin.

Every log line is one JSON object: one per message, one per batch, and one for a batch or a
configuration that is refused. None carries a message body, an object key or its bytes, or
the text of an error.
"""

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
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

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)


class ConfigurationError(Exception):
    """The function's configuration cannot be read; the text names what, never a value."""


class LambdaContext(Protocol):
    def get_remaining_time_in_millis(self) -> int: ...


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


def build(configuration: Configuration) -> Wiring:
    """Read the routes and build the clients. The SDK is imported here, not by the module."""
    from ai_cost_intelligence.storage import clients, timing

    try:
        routes = load_routes(configuration.routes_file.read_bytes())
    except OSError:
        raise ConfigurationError(f"{ROUTES_VARIABLE} cannot be read") from None
    except RoutesError as error:
        raise ConfigurationError(f"{ROUTES_VARIABLE} is not a route configuration") from error
    settings = Settings(handler_version=package_version())
    return Wiring(
        routes=routes,
        reader=clients.s3_reader(configuration.region),
        registry=clients.dynamodb_registry(configuration.table, configuration.region),
        settings=settings,
        start_margin_seconds=max(settings.time_margin_seconds, timing.message_start_allowance()),
    )


def package_version() -> str:
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        raise ConfigurationError(f"the {DISTRIBUTION} package metadata is missing") from None


def wiring() -> Wiring:
    """The execution environment's shared wiring, built on first use."""
    global _wiring
    if _wiring is None:
        try:
            _wiring = build(Configuration.from_environment(os.environ))
        except ConfigurationError as error:
            log({"event": "registration_configuration_refused", "problem": str(error)})
            raise
    return _wiring


def handler(event: object, context: LambdaContext) -> dict[str, list[dict[str, str]]]:
    """Register every message in the batch and name the messages to retry."""
    shared = wiring()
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
        log({"event": "registration_batch_refused", "reason": error.reason})
        raise
    return result.response()


def log(record: Mapping[str, object]) -> None:
    LOGGER.info(json.dumps(record, sort_keys=True, separators=(",", ":")))
