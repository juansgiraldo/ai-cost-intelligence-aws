"""Shared builders for the registration tests: events, routes, objects and registries.

Events derived from AWS's documented "Object Created" example are labeled as derived: each
starts from the committed example and changes only what the test names.

The registry is the in-memory one, unless `REGISTRY_UNDER_TEST` is `dynamodb`: then it is
the DynamoDB registry on the reference table in `tests/storage`, so every registration test
also checks that the DynamoDB translation of each update behaves as the in-memory registry.
"""

import base64
import copy
import hashlib
import json
import os
import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai_cost_intelligence.ingestion.checksums import S3Checksum
from ai_cost_intelligence.ingestion.memory import (
    FixedBudget,
    FixedClock,
    MemoryReader,
    MemoryRegistry,
    StoredObject,
)
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Item, Update
from ai_cost_intelligence.ingestion.registration import (
    Candidate,
    Dropped,
    Result,
    Services,
    Settings,
    commit,
    prepare,
    register,
)
from ai_cost_intelligence.ingestion.routes import RouteConfiguration, load_routes

SAMPLES = Path(__file__).parents[1] / "fixtures" / "source-samples" / "s3-eventbridge"
PUT_OBJECT_EVENT = SAMPLES / "aws-docs-object-created.json"
MULTIPART_EVENT = SAMPLES / "aws-docs-object-created-multipart-upload.json"

EVIDENCE_BUCKET = "amzn-s3-demo-bucket1"
CUR_BUCKET = "example-cur-bucket"
OWNER = "111122223333"
PAYER = "444455556666"
OTHER_ACCOUNT = "999988887777"

BEDROCK_KEY = (
    "bedrock/AWSLogs/111122223333/BedrockModelInvocationLogs/us-east-1/2026/11/03/10/"
    "20261103T1015Z_9f2c.json.gz"
)
CUR_DATA_KEY = (
    "cur/ai-cost-export/data/BILLING_PERIOD=2026-11/20261103T101500Z-4f1c2a/"
    "ai-cost-export-00001.csv.gz"
)
GATEWAY_KEY = "gateway/2026/11/03/payload-0001.json"
LIFECYCLE_FIELDS = ("duplicate_notifications", "last_notified_at")
"""The attributes a duplicate notification updates."""

ROUTES: dict[str, Any] = {
    "schema": "registration-routes/v1",
    "buckets": [
        {"name": EVIDENCE_BUCKET, "owner_account": OWNER},
        {"name": CUR_BUCKET, "owner_account": OWNER},
    ],
    "routes": [
        {
            "route_id": "bedrock-invocation-logs",
            "bucket": EVIDENCE_BUCKET,
            "key_prefix": "bedrock/",
            "source_profile": "bedrock-model-invocation-log/1.0",
            "layout": "bedrock-invocation-logs",
            "scope": {"kind": "usage_account", "allowed_accounts": [OWNER]},
        },
        {
            "route_id": "cur-bedrock",
            "bucket": CUR_BUCKET,
            "key_prefix": "cur/ai-cost-export/",
            "source_profile": "aws-cur2-bedrock/2026-11",
            "layout": "cur2-create-new",
            "export_name": "ai-cost-export",
            "scope": {"kind": "payer_account", "account": PAYER},
        },
        {
            "route_id": "gateway-payloads",
            "bucket": EVIDENCE_BUCKET,
            "key_prefix": "gateway/",
            "source_profile": "litellm-standard-logging-payload/1.111.1",
            "layout": "unbatched",
            "scope": {"kind": "gateway_namespace", "namespace": "gateway-production"},
        },
    ],
}


def routes_document(routes: dict[str, Any] | None = None) -> bytes:
    return json.dumps(routes if routes is not None else ROUTES, indent=2).encode()


def documented_event() -> dict[str, Any]:
    """AWS's documented PutObject "Object Created" example, unchanged."""
    loaded: dict[str, Any] = json.loads(PUT_OBJECT_EVENT.read_text("utf-8"))
    return loaded


def derived_event(
    *,
    key: str | None = None,
    version_id: str | None = None,
    bucket: str | None = None,
    size: int | None = None,
    etag: str | None = None,
    event_id: str | None = None,
    sequencer: str | None = None,
) -> dict[str, Any]:
    """An event derived from the documented example, with the named fields changed."""
    event = copy.deepcopy(documented_event())
    target = event["detail"]["object"]
    if bucket is not None:
        event["detail"]["bucket"]["name"] = bucket
        event["resources"] = [f"arn:aws:s3:::{bucket}"]
    for name, value in (
        ("key", key),
        ("version-id", version_id),
        ("size", size),
        ("etag", etag),
        ("sequencer", sequencer),
    ):
        if value is not None:
            target[name] = value
    if event_id is not None:
        event["id"] = event_id
    return event


def sha256_checksum(data: bytes, *, kind: str = "FULL_OBJECT") -> S3Checksum:
    return S3Checksum("SHA256", kind, base64.b64encode(hashlib.sha256(data).digest()).decode())


def crc32_checksum(data: bytes) -> S3Checksum:
    value = base64.b64encode(zlib.crc32(data).to_bytes(4, "big")).decode()
    return S3Checksum("CRC32", "FULL_OBJECT", value)


def wrong_checksum() -> S3Checksum:
    """A full-object SHA-256 that matches no content these tests store."""
    return S3Checksum("SHA256", "FULL_OBJECT", base64.b64encode(b"\0" * 32).decode())


def registry_under_test() -> MemoryRegistry:
    """A fresh in-memory registry, or the DynamoDB registry on a reference table."""
    choice = os.environ.get("REGISTRY_UNDER_TEST", "memory")
    if choice == "memory":
        return MemoryRegistry()
    if choice != "dynamodb":
        raise ValueError(f"unknown REGISTRY_UNDER_TEST {choice!r}")
    sys.path.insert(0, str(Path(__file__).parents[1] / "storage"))
    from dynamodb_reference import ReferenceRegistry

    registry: Any = ReferenceRegistry()
    return registry


class ResponseLost(Exception):
    """The write was applied, but its response never arrived."""


class ScriptedRegistry:
    """A registry that applies every operation, and can then lose its response, or run a
    step just before an operation, to interleave writes deterministically. `lose` loses the
    next response of an operation, and `lose_applied` the next response of an update that
    was applied, so a failed conditional update is never the one lost. `replay_applied`
    sends the next applied write of an operation again and returns what the repeat returns,
    as a client's own retry does when an applied request's response was lost."""

    def __init__(self, inner: MemoryRegistry) -> None:
        self.inner = inner
        self.lose: list[str] = []
        self.lose_applied: list[str] = []
        self.replay_applied: list[str] = []
        self.lose_later: list[list[object]] = []
        self.before: list[tuple[str, Callable[[], None]]] = []

    def _step(self, operation: str) -> None:
        for index, (name, action) in enumerate(self.before):
            if name == operation:
                del self.before[index]
                action()
                return

    def _maybe_lose(self, operation: str) -> None:
        if operation in self.lose:
            self.lose.remove(operation)
            raise ResponseLost(operation)
        for entry in self.lose_later:
            if entry[0] == operation:
                if entry[1] == 0:
                    self.lose_later.remove(entry)
                    raise ResponseLost(operation)
                entry[1] = int(str(entry[1])) - 1
                return

    def lose_after(self, operation: str, calls: int) -> None:
        """Lose the response of the call to `operation` after the next `calls` of them."""
        self.lose_later.append([operation, calls])

    def _replay(self, operation: str, result: Item | None, repeat: Callable[[], Item | None]):
        if result is None and operation in self.replay_applied:
            self.replay_applied.remove(operation)
            return repeat()
        return result

    def put_new(self, item: Item) -> Item | None:
        self._step("put_new")
        result = self.inner.put_new(item)
        result = self._replay("put_new", result, lambda: self.inner.put_new(item))
        self._maybe_lose("put_new")
        return result

    def get(self, object_id: str) -> Item | None:
        return self.inner.get(object_id)

    def update(self, object_id: str, change: Update) -> Item | None:
        self._step("update")
        result = self.inner.update(object_id, change)
        result = self._replay("update", result, lambda: self.inner.update(object_id, change))
        if result is None and "update" in self.lose_applied:
            self.lose_applied.remove("update")
            raise ResponseLost("update")
        self._maybe_lose("update")
        return result


@dataclass
class World:
    """One deployment's routes, object store, registry, clock and budget, all in memory."""

    routes: RouteConfiguration = field(default_factory=lambda: load_routes(routes_document()))
    reader: MemoryReader = field(default_factory=MemoryReader)
    memory: MemoryRegistry = field(default_factory=registry_under_test)
    clock: FixedClock = field(default_factory=FixedClock)
    budget: FixedBudget = field(default_factory=FixedBudget)
    settings: Settings = field(default_factory=lambda: Settings(handler_version="test"))
    registry: ScriptedRegistry = field(init=False)

    def __post_init__(self) -> None:
        self.registry = ScriptedRegistry(self.memory)

    def services(self, **changes: Any) -> Services:
        values: dict[str, Any] = {
            "routes": self.routes,
            "reader": self.reader,
            "registry": self.registry,
            "clock": self.clock,
            "budget": self.budget,
            "settings": self.settings,
        }
        values.update(changes)
        return Services(**values)

    def store(
        self,
        key: str,
        data: bytes = b"hello",
        *,
        version_id: str = "IYV3p45BT0ac8hjHg1houSdS1a.Mro8e",
        bucket: str = EVIDENCE_BUCKET,
        checksum: S3Checksum | None = None,
        etag: str = "b1946ac92492d2347c6235b4d2611184",
    ) -> ObjectLocation:
        location = ObjectLocation(bucket, key, version_id)
        self.reader.add(location, StoredObject(data, etag=etag, checksum=checksum), OWNER)
        return location

    def event(self, location: ObjectLocation, **changes: Any) -> dict[str, Any]:
        stored = self.reader.objects.get(location)
        values: dict[str, Any] = {
            "key": location.key,
            "version_id": location.version_id,
            "bucket": location.bucket,
        }
        if stored is not None:
            values["size"] = len(stored.data)
            values["etag"] = stored.etag
        values.update(changes)
        return derived_event(**values)

    def register(self, event: dict[str, Any], **changes: Any) -> Result:
        return register(event, self.services(**changes))

    def prepare(self, event: dict[str, Any], **changes: Any) -> Candidate:
        prepared = prepare(event, self.services(**changes))
        assert not isinstance(prepared, Dropped), prepared
        return prepared

    def commit(self, candidate: Candidate) -> Result:
        return commit(candidate, self.services())

    def item(self, location_or_id: ObjectLocation | str) -> Item:
        from ai_cost_intelligence.ingestion.identity import object_identity

        if isinstance(location_or_id, ObjectLocation):
            location = location_or_id
            object_id = object_identity(location.bucket, location.key, location.version_id)
        else:
            object_id = location_or_id
        item = self.memory.get(object_id)
        assert item is not None, f"no registration for {location_or_id}"
        return item


def without(item: Item, *names: str) -> Item:
    return {name: value for name, value in item.items() if name not in names}


def unreadable_registration(
    world: World,
    data: bytes,
    *,
    checksum: S3Checksum | None = None,
    **event: Any,
) -> tuple[ObjectLocation, str, StoredObject]:
    """Register a version that S3 reports missing, returning its bytes kept aside so a test
    can make it readable again by putting them back in `world.reader.objects`."""
    location = world.store(BEDROCK_KEY, data, checksum=checksum)
    notification = world.event(location, **event)
    hidden = world.reader.objects.pop(location)
    world.register(notification)
    item = world.item(location)
    assert item["processing_state"] == "unreadable"
    return location, str(item["object_id"]), hidden


def deferred_registration(
    world: World, data: bytes, *, checksum: S3Checksum | None = None
) -> tuple[ObjectLocation, str]:
    """Register a version whose time budget runs out before its digest is computed."""
    location = world.store(BEDROCK_KEY, data, checksum=checksum)
    world.register(world.event(location), budget=FixedBudget(remaining=0.0))
    item = world.item(location)
    assert item["processing_state"] == "registered" and item["digest_state"] == "deferred"
    return location, str(item["object_id"])


def fill_conflicts(world: World, object_id: str, count: int = 10) -> None:
    """Add `count` unrelated entries to the conflict map, ten filling it, leaving the hold as
    it is."""
    for n in range(count):
        world.memory.update(
            object_id,
            Update(
                entries=(("conflicts", f"{n:064x}", {"fields": "other"}),),
                add=(("conflict_count", 1),),
            ),
        )
