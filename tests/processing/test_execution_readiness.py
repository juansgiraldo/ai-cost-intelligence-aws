"""Readiness of one CUR 2.0 export execution, judged from its own manifest and the
registrations of the versions it names.

Every registration here is made by the real registration logic, from events derived from
AWS's documented "Object Created" example, against in-memory stand-ins for S3 and the
registry. The export, its keys, its manifest and its bytes are synthetic.
"""

import copy
import dataclasses
import json
import random
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "ingestion"))
from registration_support import (
    CUR_BUCKET,
    EVIDENCE_BUCKET,
    OTHER_ACCOUNT,
    OWNER,
    PAYER,
    ROUTES,
    World,
    routes_document,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Item
from ai_cost_intelligence.ingestion.repair import complete_digest
from ai_cost_intelligence.ingestion.routes import RouteConfiguration, load_routes
from ai_cost_intelligence.processing.readiness import (
    _CLAIM_REASONS,
    _ROUTED_FIELDS,
    ACTIVE_ROUTE_DIFFERS,
    BUCKET_OWNER_DIFFERS,
    BUCKET_OWNER_NOT_CONFIGURED,
    BUCKET_OWNER_NOT_RECORDED,
    CLASSIFICATION_DIFFERS,
    CONTENT_DIGEST_DIFFERS,
    DIGEST_DEFERRED,
    DIGEST_NOT_VERIFIED,
    FILE_LISTED_TWICE,
    INVALID_URI,
    MANIFEST_UNREADABLE,
    NOT_IN_EXECUTION,
    NOT_REGISTERED,
    NOT_REGISTERED_STATE,
    OTHER_EXECUTION,
    REVIEW_HOLD,
    ROWS_WITHOUT_FILES,
    SEVERAL_VERSIONS,
    UNRECOGNIZED_OBJECT,
    ExecutionReadiness,
    Finding,
    Status,
    assess_execution,
)

PREFIX = "cur/ai-cost-export/"
PERIOD = "BILLING_PERIOD=2026-11"
EXECUTION_ID = "4f1c2a"
EXECUTION = f"20261103T101500Z-{EXECUTION_ID}"
OTHER_EXECUTION_ID = "7b3d9e"
OTHER_EXECUTION_FOLDER = f"20261104T090000Z-{OTHER_EXECUTION_ID}"
BATCH = f"cur-bedrock/ai-cost-export/{PERIOD}/{EXECUTION}"
OTHER_BATCH = f"cur-bedrock/ai-cost-export/{PERIOD}/{OTHER_EXECUTION_FOLDER}"


def data_key(number: int, execution: str = EXECUTION) -> str:
    return f"{PREFIX}data/{PERIOD}/{execution}/ai-cost-export-{number:05d}.csv.gz"


def manifest_key(execution: str = EXECUTION, name: str = "ai-cost-export-Manifest.json") -> str:
    return f"{PREFIX}metadata/{PERIOD}/{execution}/{name}"


FILE_1 = data_key(1)
FILE_2 = data_key(2)
MANIFEST = manifest_key()
LATEST_POINTER = f"{PREFIX}metadata/{PERIOD}/ai-cost-export-Manifest.json"


def uri(key: str, bucket: str = CUR_BUCKET) -> str:
    return f"s3://{bucket}/{key}"


def manifest_document(*keys: str, execution_id: str = EXECUTION_ID, **changes: Any) -> bytes:
    """A synthetic execution manifest in the shape AWS documents, listing `keys`."""
    document: dict[str, Any] = {
        "executionId": execution_id,
        "exportArn": "arn:aws:bcm-data-exports:us-east-1:444455556666:export/ai-cost-export",
        "columns": [
            {"name": "bill_billing_period_start_date", "type": "string"},
            {"name": "line_item_unblended_cost", "type": "string"},
        ],
        "dataFiles": [uri(key) for key in keys],
        "additionalOutputFiles": [],
        "additionalInfo": {"rowCount": 3},
    }
    document.update(changes)
    return json.dumps(document, indent=2).encode()


TWO_FILES = manifest_document(FILE_1, FILE_2)
NO_FILES = manifest_document(additionalInfo={"rowCount": 0})


def cur_routes(**changes: Any) -> RouteConfiguration:
    """The test routes with the CUR route changed, or removed with `removed=True`."""
    document = copy.deepcopy(ROUTES)
    (cur,) = [route for route in document["routes"] if route["route_id"] == "cur-bedrock"]
    if changes.pop("removed", False):
        document["routes"].remove(cur)
    cur.update(changes)
    return load_routes(routes_document(document))


OTHER_PAYER = cur_routes(scope={"kind": "payer_account", "account": OTHER_ACCOUNT})
WITHOUT_CUR = cur_routes(removed=True)
RENAMED_EXPORT = cur_routes(export_name="renamed-export")
"""An older configuration under which the execution manifest's file name was unrecognized."""


class Export:
    """One CUR export's bucket and registry, with every notification registered for real."""

    def __init__(self) -> None:
        self.world = World()
        self.locations: list[ObjectLocation] = []
        self.reads: list[ObjectLocation] = []

    def deliver(
        self,
        key: str,
        data: bytes,
        *,
        version: str = "v1",
        notifications: int = 1,
        **changes: Any,
    ) -> ObjectLocation:
        """Store a version of `key` and register each notification of it."""
        checksum = changes.pop("checksum", None)
        location = self.world.store(
            key, data, version_id=version, bucket=CUR_BUCKET, checksum=checksum
        )
        for _ in range(notifications):
            self.world.register(self.world.event(location), **changes)
        if location not in self.locations:
            self.locations.append(location)
        return location

    def deliver_when_owned_by(
        self, owner: str, routes: RouteConfiguration, key: str, data: bytes, *, version: str
    ) -> ObjectLocation:
        """Register a version as it was registered while `owner` owned the bucket and
        `routes` was the configuration, then hand the bucket back to its current owner."""
        location = self.world.store(key, data, version_id=version, bucket=CUR_BUCKET)
        self.world.reader.owners[CUR_BUCKET] = owner
        event = self.world.event(location)
        event["account"] = owner
        self.world.register(event, routes=routes)
        self.world.reader.owners[CUR_BUCKET] = OWNER
        self.locations.append(location)
        return location

    def deliver_missing(self, key: str, *, version: str = "v1") -> ObjectLocation:
        """Register a version that S3 reports missing by the time the handler reads it."""
        location = self.world.store(key, b"gone", version_id=version, bucket=CUR_BUCKET)
        event = self.world.event(location)
        del self.world.reader.objects[location]
        self.world.register(event)
        self.locations.append(location)
        return location

    def registrations(self) -> list[Item]:
        return [self.world.item(location) for location in self.locations]

    def read(self, location: ObjectLocation) -> bytes:
        self.reads.append(location)
        return self.world.reader.objects[location].data

    def assess(self, batch: str = BATCH) -> ExecutionReadiness:
        return assess_execution(batch, self.registrations(), self.world.routes, self.read)

    def object_id(self, location: ObjectLocation) -> str:
        return str(self.world.item(location)["object_id"])


def versions(readiness: ExecutionReadiness) -> list[tuple[str, str]]:
    return [(version.key, version.version_id) for version in readiness.selected]


def findings(readiness: ExecutionReadiness) -> list[tuple[str | None, Finding]]:
    return [(r.uri, r.finding) for r in readiness.data_files]


# --- The story: one file still missing --------------------------------------------------------


def test_one_file_arrives_twice_and_the_export_waits_for_the_other_until_it_arrives() -> None:
    export = Export()
    manifest = export.deliver(MANIFEST, TWO_FILES, version="manifest-v1")
    first = export.deliver(FILE_1, b"chunk one", version="file1-v1", notifications=2)

    item = export.world.item(first)
    assert item["duplicate_notifications"] == 1, "the second notification found the first"
    assert len(export.registrations()) == 2

    waiting = export.assess()
    assert waiting.status is Status.WAITING and not waiting.ready
    assert waiting.execution_id == EXECUTION_ID
    assert findings(waiting) == [(uri(FILE_1), Finding.SELECTED), (uri(FILE_2), Finding.MISSING)]
    assert [r.uri for r in waiting.missing] == [uri(FILE_2)]
    assert waiting.missing[0].reasons == (NOT_REGISTERED,)
    assert waiting.blocked == ()
    assert waiting.selected == ()

    second = export.deliver(FILE_2, b"chunk two", version="file2-v1")
    ready = export.assess()
    assert ready.status is Status.READY and ready.ready
    assert versions(ready) == [
        (MANIFEST, "manifest-v1"),
        (FILE_1, "file1-v1"),
        (FILE_2, "file2-v1"),
    ]
    assert [v.object_id for v in ready.selected] == [
        export.object_id(manifest),
        export.object_id(first),
        export.object_id(second),
    ]
    assert all(v.state_version == 0 and v.blockers == () for v in ready.selected)
    assert ready.missing == () and ready.blocked == ()
    assert export.reads == [manifest, manifest], "only the manifest is read, once per judgment"


def test_data_files_without_their_execution_manifest_are_waiting() -> None:
    export = Export()
    export.deliver(FILE_1, b"chunk one", version="file1-v1")
    export.deliver(FILE_2, b"chunk two", version="file2-v1")

    readiness = export.assess()
    assert readiness.status is Status.WAITING
    assert readiness.manifest.finding is Finding.MISSING
    assert readiness.data_files == () and readiness.execution_id is None
    assert export.reads == []


def test_the_latest_manifest_pointer_alone_is_not_enough() -> None:
    export = Export()
    pointer = export.deliver(LATEST_POINTER, TWO_FILES, version="pointer-v1")
    export.deliver(FILE_1, b"chunk one", version="file1-v1")
    export.deliver(FILE_2, b"chunk two", version="file2-v1")

    assert export.world.item(pointer)["object_role"] == "latest_manifest_pointer"
    readiness = export.assess()
    assert readiness.status is Status.WAITING
    assert readiness.manifest.finding is Finding.MISSING
    assert readiness.manifest.reasons == (NOT_REGISTERED,)
    assert export.reads == [], "the pointer's bytes are never read"

    export.deliver(MANIFEST, TWO_FILES, version="manifest-v1")
    assert export.assess().ready


def test_an_execution_stating_no_rows_and_no_data_files_is_ready_with_its_manifest_alone() -> None:
    export = Export()
    export.deliver(MANIFEST, NO_FILES, version="manifest-v1")
    readiness = export.assess()
    assert readiness.ready
    assert versions(readiness) == [(MANIFEST, "manifest-v1")]


# --- Manifests that contradict themselves ----------------------------------------------------


def test_a_manifest_stating_rows_but_listing_no_data_files_is_blocked() -> None:
    export = Export()
    manifest = export.deliver(MANIFEST, manifest_document(), version="manifest-v1")
    assert json.loads(manifest_document())["additionalInfo"]["rowCount"] == 3

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.BLOCKED
    assert readiness.manifest.reasons == (ROWS_WITHOUT_FILES,)
    assert readiness.manifest.manifest_field == "dataFiles"
    assert readiness.execution_id == EXECUTION_ID
    assert readiness.data_files == () and readiness.selected == ()
    assert export.reads == [manifest]


def test_a_manifest_listing_a_data_file_twice_is_blocked() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(FILE_1, FILE_1, FILE_2))
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (FILE_LISTED_TWICE,)
    assert readiness.manifest.manifest_field == "dataFiles"
    assert readiness.data_files == () and readiness.selected == ()


def test_a_manifest_stating_no_rows_with_listed_files_is_left_to_the_parser() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(FILE_1, additionalInfo={"rowCount": 0}))
    export.deliver(FILE_1, b"chunk one")
    assert export.assess().ready, "whether the files hold the rows stated is the parser's check"


# --- Versions a claim could not take ----------------------------------------------------------


def test_a_data_file_on_hold_cannot_satisfy_the_requirement() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    held = export.deliver(FILE_2, b"chunk two", checksum=wrong_checksum())
    assert export.world.item(held)["review_hold"] is True

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    blocked = readiness.blocked
    assert [(r.uri, r.finding, r.reasons) for r in blocked] == [
        (uri(FILE_2), Finding.BLOCKED, (REVIEW_HOLD,))
    ]
    assert blocked[0].candidates[0].object_id == export.object_id(held)
    assert blocked[0].selected is None and readiness.selected == ()


def test_a_data_file_with_a_deferred_digest_blocks_until_its_digest_is_completed() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    deferred = export.deliver(FILE_2, b"chunk two", budget=FixedBudget(remaining=0.0))
    assert export.world.item(deferred)["digest_state"] == "deferred"

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert [(r.uri, r.reasons) for r in readiness.blocked] == [(uri(FILE_2), (DIGEST_DEFERRED,))]

    complete_digest(export.object_id(deferred), "complete-1", export.world.services())
    assert export.assess().ready


def test_a_manifest_with_a_deferred_digest_is_blocked_and_not_read() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES, budget=FixedBudget(remaining=0.0))
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (DIGEST_DEFERRED,)
    assert readiness.data_files == ()
    assert export.reads == []


def test_a_manifest_on_hold_is_blocked_and_not_read() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES, checksum=wrong_checksum())
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (REVIEW_HOLD,)
    assert export.reads == []


def test_an_unreadable_data_file_registration_cannot_satisfy_the_requirement() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    export.deliver_missing(FILE_2)

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.blocked[0].reasons == (NOT_REGISTERED_STATE, DIGEST_NOT_VERIFIED)


def test_every_claim_condition_has_a_reason() -> None:
    names = {condition.name for condition in claim_conditions(0)}
    assert names == set(_CLAIM_REASONS)
    assert _CLAIM_REASONS["object_role"] == UNRECOGNIZED_OBJECT


# --- Other executions ------------------------------------------------------------------------


def test_a_file_from_another_execution_cannot_fill_the_gap() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    other = export.deliver(data_key(2, OTHER_EXECUTION_FOLDER), b"chunk two", version="other-v1")
    assert export.world.item(other)["batch_key"] == OTHER_BATCH

    readiness = export.assess()
    assert readiness.status is Status.WAITING
    assert [r.uri for r in readiness.missing] == [uri(FILE_2)]
    assert readiness.missing[0].candidates == ()


def test_a_manifest_listing_another_executions_file_is_blocked_even_when_that_file_is_claimable() -> (
    None
):
    foreign = data_key(2, OTHER_EXECUTION_FOLDER)
    export = Export()
    export.deliver(MANIFEST, manifest_document(FILE_1, foreign))
    export.deliver(FILE_1, b"chunk one")
    other = export.deliver(foreign, b"chunk two", version="other-v1")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    (blocked,) = readiness.blocked
    assert (blocked.uri, blocked.reasons) == (uri(foreign), (NOT_IN_EXECUTION,))
    assert [v.object_id for v in blocked.candidates] == [export.object_id(other)]
    assert blocked.candidates[0].blockers == (CLASSIFICATION_DIFFERS,)


def test_a_listed_file_outside_any_data_folder_or_bucket_is_not_in_the_execution() -> None:
    stray = f"{PREFIX}tmp/ai-cost-export-00002.csv.gz"
    export = Export()
    export.deliver(
        MANIFEST,
        manifest_document(FILE_1, dataFiles=[uri(FILE_1), uri(stray), uri(FILE_2, "elsewhere")]),
    )
    export.deliver(FILE_1, b"chunk one")
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert [(r.uri, r.reasons) for r in readiness.blocked] == [
        (uri(stray), (NOT_IN_EXECUTION,)),
        (uri(FILE_2, "elsewhere"), (NOT_IN_EXECUTION,)),
    ]


def test_a_manifest_naming_another_execution_is_blocked() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(FILE_1, execution_id=OTHER_EXECUTION_ID))
    export.deliver(FILE_1, b"chunk one")
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (OTHER_EXECUTION,)
    assert readiness.execution_id == OTHER_EXECUTION_ID
    assert readiness.data_files == ()


# --- Ambiguity -------------------------------------------------------------------------------


def test_a_second_version_of_a_listed_file_is_ambiguous_and_nothing_is_chosen() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one", version="file1-v1")
    export.deliver(FILE_1, b"chunk one, rewritten", version="file1-v2")
    export.deliver(FILE_2, b"chunk two")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    (ambiguous,) = readiness.blocked
    assert (ambiguous.uri, ambiguous.finding, ambiguous.reasons) == (
        uri(FILE_1),
        Finding.AMBIGUOUS,
        (SEVERAL_VERSIONS,),
    )
    assert sorted(v.version_id for v in ambiguous.candidates) == ["file1-v1", "file1-v2"]
    assert all(v.blockers == () for v in ambiguous.candidates), "both could be claimed"
    assert ambiguous.selected is None and readiness.selected == ()


def identical_versions(order: tuple[str, ...]) -> ExecutionReadiness:
    """FILE_1 stored twice with the same bytes, each version notified twice, in `order`."""
    export = Export()
    export.deliver(MANIFEST, TWO_FILES, version="manifest-v1")
    for version in order:
        location = export.deliver(FILE_1, b"chunk one", version=version, notifications=2)
        item = export.world.item(location)
        assert item["duplicate_notifications"] == 1, "repeated notifications are one registration"
        assert item["digest_state"] == "verified"
    export.deliver(FILE_2, b"chunk two", version="file2-v1")
    assert len(export.registrations()) == 4, "one registration per version, not per notification"
    return export.assess()


@pytest.mark.parametrize(
    "order", [("file1-v1", "file1-v2"), ("file1-v2", "file1-v1")], ids=["v1-first", "v2-first"]
)
def test_two_versions_with_identical_verified_bytes_are_still_ambiguous(
    order: tuple[str, ...],
) -> None:
    readiness = identical_versions(order)

    assert readiness.status is Status.BLOCKED and not readiness.ready
    assert findings(readiness) == [
        (uri(FILE_1), Finding.AMBIGUOUS),
        (uri(FILE_2), Finding.SELECTED),
    ]
    (ambiguous,) = readiness.blocked
    assert ambiguous.reasons == (SEVERAL_VERSIONS,)
    assert sorted(v.version_id for v in ambiguous.candidates) == ["file1-v1", "file1-v2"]
    assert len({v.content_sha256 for v in ambiguous.candidates}) == 1, "the same verified bytes"
    assert all(v.blockers == () for v in ambiguous.candidates), "either could be claimed alone"
    assert ambiguous.selected is None and readiness.selected == ()


def test_reversing_the_registration_order_of_identical_versions_changes_nothing() -> None:
    assert identical_versions(("file1-v1", "file1-v2")) == identical_versions(
        ("file1-v2", "file1-v1")
    )


def test_two_execution_manifests_are_ambiguous_and_neither_is_read() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(manifest_key(name="Manifest.json"), TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.AMBIGUOUS
    assert len(readiness.manifest.candidates) == 2
    assert export.reads == []


# --- The manifest's bytes --------------------------------------------------------------------


def test_the_manifest_is_read_by_the_delivery_parsers_reader() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(FILE_1, additionalInfo={"rowCount": -1}))
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (MANIFEST_UNREADABLE,)
    assert readiness.manifest.manifest_field == "additionalInfo.rowCount"


def test_a_manifest_that_is_not_json_is_unreadable() -> None:
    export = Export()
    export.deliver(MANIFEST, b"{not json")
    readiness = export.assess()
    assert readiness.manifest.reasons == (MANIFEST_UNREADABLE,)
    assert readiness.manifest.manifest_field is None


def test_manifest_bytes_that_differ_from_the_verified_digest_are_refused() -> None:
    export = Export()
    manifest = export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")

    def other_bytes(location: ObjectLocation) -> bytes:
        assert location == manifest
        return manifest_document(FILE_1)

    readiness = assess_execution(BATCH, export.registrations(), export.world.routes, other_bytes)
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (CONTENT_DIGEST_DIFFERS,)


def test_a_listed_uri_that_is_not_an_s3_uri_is_blocked() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(dataFiles=[f"https://{CUR_BUCKET}/{FILE_1}"]))
    readiness = export.assess()
    assert [(r.uri, r.reasons) for r in readiness.blocked] == [
        (f"https://{CUR_BUCKET}/{FILE_1}", (INVALID_URI,))
    ]


def test_a_file_listed_twice_is_never_deduplicated() -> None:
    export = Export()
    export.deliver(MANIFEST, manifest_document(dataFiles=[uri(FILE_1), uri(FILE_1)]))
    export.deliver(FILE_1, b"chunk one")
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (FILE_LISTED_TWICE,)


# --- The active routes -----------------------------------------------------------------------


def ready_export(manifest: bytes = TWO_FILES) -> Export:
    export = Export()
    export.deliver(MANIFEST, manifest, version="manifest-v1")
    for key in json.loads(manifest)["dataFiles"]:
        export.deliver(key.removeprefix(f"s3://{CUR_BUCKET}/"), b"chunk")
    assert export.assess().ready
    export.reads.clear()
    return export


def test_a_changed_payer_refuses_the_manifest_before_reading_it() -> None:
    export = ready_export()
    export.world.routes = OTHER_PAYER
    assert OTHER_PAYER.classify(CUR_BUCKET, MANIFEST).batch_key == BATCH, "same batch key"

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.BLOCKED
    assert readiness.manifest.reasons == (ACTIVE_ROUTE_DIFFERS,)
    assert readiness.data_files == () and readiness.selected == ()
    assert export.reads == [], "a manifest whose route no longer matches is never read"


def test_a_removed_route_refuses_an_empty_manifest_before_reading_it() -> None:
    export = ready_export(NO_FILES)
    export.world.routes = WITHOUT_CUR

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.reasons == (ACTIVE_ROUTE_DIFFERS,)
    assert export.reads == []


def test_a_data_file_registered_under_another_payer_cannot_be_selected() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one", routes=OTHER_PAYER)
    export.deliver(FILE_2, b"chunk two")

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert findings(readiness) == [(uri(FILE_1), Finding.BLOCKED), (uri(FILE_2), Finding.SELECTED)]
    assert readiness.data_files[0].reasons == (ACTIVE_ROUTE_DIFFERS,)


@pytest.mark.parametrize("name", _ROUTED_FIELDS)
def test_every_recorded_classification_field_must_match_the_active_routes(name: str) -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")
    items = export.registrations()
    (file_1,) = [item for item in items if item["key"] == FILE_1]
    changed = [item for item in items if item is not file_1] + [{**file_1, name: "other"}]

    readiness = assess_execution(BATCH, changed, export.world.routes, export.read)
    assert not readiness.ready
    assert ACTIVE_ROUTE_DIFFERS in readiness.data_files[0].reasons


# --- Bucket ownership -------------------------------------------------------------------------


def with_owner(bucket: str, owner: str) -> RouteConfiguration:
    """The test routes with only `bucket`'s configured owner changed."""
    document = copy.deepcopy(ROUTES)
    for entry in document["buckets"]:
        if entry["name"] == bucket:
            entry["owner_account"] = owner
    return load_routes(routes_document(document))


def test_a_changed_bucket_owner_refuses_the_manifest_before_reading_it() -> None:
    export = ready_export()
    before = export.world.routes
    after = with_owner(CUR_BUCKET, OTHER_ACCOUNT)
    assert after.routes == before.routes, "the routes and the payer are unchanged"
    for key in (MANIFEST, FILE_1, FILE_2):
        assert after.classify(CUR_BUCKET, key) == before.classify(CUR_BUCKET, key)
    export.world.routes = after

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.BLOCKED
    assert readiness.manifest.reasons == (BUCKET_OWNER_DIFFERS,), "ownership alone"
    assert readiness.data_files == () and readiness.selected == ()
    assert export.reads == [], "a manifest with another owner is never read"


def test_a_stale_owner_chunk_under_a_valid_manifest_is_blocked() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES, version="manifest-v1")
    earlier = with_owner(CUR_BUCKET, OTHER_ACCOUNT)
    stale = export.deliver_when_owned_by(
        OTHER_ACCOUNT, earlier, FILE_1, b"chunk one", version="file1-v1"
    )
    export.deliver(FILE_2, b"chunk two", version="file2-v1")
    item = export.world.item(stale)
    assert (item["processing_state"], item["bucket_owner_account"]) == ("registered", OTHER_ACCOUNT)
    assert item["scope_value"] == PAYER, "the payer scope is the same"

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.SELECTED
    assert findings(readiness) == [(uri(FILE_1), Finding.BLOCKED), (uri(FILE_2), Finding.SELECTED)]
    assert readiness.data_files[0].reasons == (BUCKET_OWNER_DIFFERS,)
    assert readiness.selected == ()


def test_a_change_to_an_unrelated_buckets_owner_changes_nothing() -> None:
    export = ready_export()
    before = export.assess()
    export.world.routes = with_owner(EVIDENCE_BUCKET, OTHER_ACCOUNT)
    after = export.assess()
    assert after.ready and after == before


def test_a_registration_without_its_bucket_owner_is_not_selected() -> None:
    export = ready_export()
    items = [
        {k: v for k, v in item.items() if k != "bucket_owner_account"}
        if item["key"] == MANIFEST
        else item
        for item in export.registrations()
    ]
    readiness = assess_execution(BATCH, items, export.world.routes, export.read)
    assert readiness.manifest.reasons == (BUCKET_OWNER_NOT_RECORDED,)
    assert export.reads == []


def test_a_bucket_without_a_configured_owner_is_not_selected() -> None:
    export = ready_export()
    owners = {b: o for b, o in export.world.routes.owners.items() if b != CUR_BUCKET}
    export.world.routes = dataclasses.replace(export.world.routes, owners=owners)
    readiness = export.assess()
    assert readiness.manifest.reasons == (BUCKET_OWNER_NOT_CONFIGURED,)
    assert export.reads == []


# --- Every version at the manifest's location ------------------------------------------------


def older_and_current_manifests(order: tuple[str, ...]) -> Export:
    """Two versions at the manifest's key: one registered under the current routes, the
    other under an older configuration that did not recognize the file as a manifest."""
    export = Export()
    routes = {"older": RENAMED_EXPORT, "current": export.world.routes}
    for name in order:
        export.deliver(MANIFEST, TWO_FILES, version=f"manifest-{name}", routes=routes[name])
    export.deliver(FILE_1, b"chunk one")
    export.deliver(FILE_2, b"chunk two")
    return export


@pytest.mark.parametrize(
    "order", [("older", "current"), ("current", "older")], ids=["older-first", "current-first"]
)
def test_a_manifest_version_registered_under_an_older_configuration_is_counted(
    order: tuple[str, ...],
) -> None:
    export = older_and_current_manifests(order)
    older = export.world.item(ObjectLocation(CUR_BUCKET, MANIFEST, "manifest-older"))
    assert (older["object_role"], older.get("batch_key")) == ("unrecognized_object", None)

    readiness = export.assess()
    assert readiness.status is Status.BLOCKED
    assert readiness.manifest.finding is Finding.AMBIGUOUS
    assert readiness.manifest.reasons == (SEVERAL_VERSIONS,)
    candidates = {v.version_id: v.blockers for v in readiness.manifest.candidates}
    assert candidates["manifest-current"] == ()
    assert CLASSIFICATION_DIFFERS in candidates["manifest-older"]
    assert ACTIVE_ROUTE_DIFFERS in candidates["manifest-older"]
    assert readiness.data_files == () and readiness.selected == ()
    assert export.reads == [], "neither version is read"


def test_the_manifest_versions_judgment_does_not_depend_on_registration_order() -> None:
    first = older_and_current_manifests(("older", "current")).assess()
    second = older_and_current_manifests(("current", "older")).assess()
    assert first == second


def test_a_manifest_version_whose_recorded_role_is_stale_is_found_by_the_active_routes() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES, version="manifest-older", routes=RENAMED_EXPORT)
    readiness = export.assess()
    assert readiness.status is Status.BLOCKED, "counted, not hidden as if nothing had arrived"
    (candidate,) = readiness.manifest.candidates
    assert candidate.version_id == "manifest-older"
    assert export.reads == []


# --- Determinism and inputs ------------------------------------------------------------------


def test_the_judgment_does_not_depend_on_the_order_of_the_registrations() -> None:
    export = Export()
    export.deliver(MANIFEST, TWO_FILES)
    export.deliver(FILE_1, b"chunk one", version="file1-v1")
    export.deliver(FILE_1, b"chunk one again", version="file1-v2")
    export.deliver(FILE_2, b"chunk two", checksum=wrong_checksum())
    export.deliver(data_key(2, OTHER_EXECUTION_FOLDER), b"other")

    items = export.registrations()
    expected = assess_execution(BATCH, items, export.world.routes, export.read)
    for seed in range(5):
        shuffled = list(items)
        random.Random(seed).shuffle(shuffled)
        repeated = assess_execution(BATCH, shuffled + shuffled, export.world.routes, export.read)
        assert repeated == expected


def test_a_batch_key_that_is_not_a_cur_execution_is_refused() -> None:
    export = Export()
    for batch in ("", EXECUTION, "bedrock-invocation-logs/111122223333/us-east-1/2026-11-03"):
        with pytest.raises(ValueError, match="does not name a CUR export execution"):
            export.assess(batch)


def test_two_different_items_with_one_object_id_are_refused() -> None:
    export = Export()
    location = export.deliver(FILE_1, b"chunk one")
    item = export.world.item(location)
    changed = {**item, "review_hold": True}
    with pytest.raises(ValueError, match="two different registrations"):
        assess_execution(BATCH, [item, changed], export.world.routes, export.read)


def test_an_item_without_its_identity_fields_is_refused() -> None:
    export = Export()
    item = export.world.item(export.deliver(FILE_1, b"chunk one"))
    del item["version_id"]
    with pytest.raises(ValueError, match="must carry its object_id"):
        assess_execution(BATCH, [item], export.world.routes, export.read)
