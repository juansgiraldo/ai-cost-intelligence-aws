"""The two controlled operations that may fill in what a registration left unknown.

Both are invoked explicitly with an operation id, never by a notification, and both are
single conditional updates recorded in the item's `repairs` map. Neither ever writes the
identity fields or `discovered_at`, and both read only the stored bucket, key and version id.

Repair re-checks an `unreadable` registration. S3 reads are strongly consistent, so it
normally fails again and changes nothing; it cannot change which object a registration
describes, and it does not correct a key encoding. Digest completion hashes a registered
version whose digest was deferred, without the registration bounds.
"""

from dataclasses import dataclass
from enum import StrEnum

from ai_cost_intelligence.ingestion.checksums import Deferred, S3Checksum, agreement, hash_version
from ai_cost_intelligence.ingestion.facts import compare_facts, mismatch
from ai_cost_intelligence.ingestion.identity import identity_holds
from ai_cost_intelligence.ingestion.protocols import KeyNotFound, ObjectLocation, VersionNotFound
from ai_cost_intelligence.ingestion.records import (
    Absent,
    Agreement,
    Attribute,
    Conflict,
    DigestState,
    EntryAbsent,
    Equals,
    Item,
    State,
    Update,
    mapping,
    number,
    place_conflict,
    reason_field,
    text,
)
from ai_cost_intelligence.ingestion.registration import (
    ConflictOutcome,
    Read,
    Services,
    classification_fields,
    read_fields,
    read_version,
    record_conflict,
    state_of,
)

REPAIR_FIELDS = (
    "size",
    "s3_etag",
    "s3_last_modified",
    "facts_source",
    "s3_checksum",
    "content_sha256",
    "digest_state",
    "digest_reason",
    "s3_checksum_agreement",
    "route_id",
    "source_profile",
    "object_role",
    "scope_kind",
    "scope_value",
    "scope_basis",
    "batch_key",
    "processing_state",
    "state_reason",
    "routes_digest",
)
"""The attributes a repair rewrites, with their companion reasons."""


class RepairRefused(Exception):
    """The operation does not apply to this item; nothing was read or written."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RepairOutcome(StrEnum):
    REPAIRED = "repaired"
    COMPLETED = "completed"
    ALREADY_APPLIED = "already_applied"
    ALREADY_COMPLETED = "already_completed"
    CONTRADICTION = "contradiction"
    READ_FAILED_AGAIN = "read_failed_again"
    NOT_APPLIED = "not_applied"


@dataclass(frozen=True)
class RepairResult:
    outcome: RepairOutcome
    reason: str | None = None


def _load(
    object_id: str, operation_id: str, services: Services
) -> tuple[Item, ObjectLocation, str]:
    if not operation_id:
        raise RepairRefused("missing_operation_id")
    item = services.registry.get(object_id)
    if item is None:
        raise RepairRefused("not_registered")
    if not identity_holds(item) or text(item, "object_id") != object_id:
        raise RepairRefused("identity_mismatch")
    bucket, key, version_id = text(item, "bucket"), text(item, "key"), text(item, "version_id")
    owner = text(item, "bucket_owner_account")
    assert bucket is not None and key is not None and version_id is not None
    if owner is None:
        raise RepairRefused("owner_unknown")
    return item, ObjectLocation(bucket, key, version_id), owner


def _record_all(
    found: list[Conflict], object_id: str, services: Services
) -> tuple[ConflictOutcome, ...]:
    attempts = services.settings.update_attempts
    return tuple(record_conflict(services.registry, object_id, c, attempts) for c in found)


def repair_registration(
    object_id: str, reason: str, operation_id: str, services: Services
) -> RepairResult:
    """Re-read an `unreadable` registration at its stored location and, if the version is
    now readable and agrees with every stored fact, register it.

    The update requires the item to be still `unreadable`, at the `state_version` read, without
    a hold, and without this operation id. A contradiction records a conflict and the hold
    and leaves the state as it is. A checksum mismatch the repair finds is recorded by the
    same update that applies it.
    """
    if not reason:
        raise RepairRefused("missing_reason")
    item, location, owner = _load(object_id, operation_id, services)
    if operation_id in (mapping(item, "repairs") or {}):
        return RepairResult(RepairOutcome.ALREADY_APPLIED)
    if text(item, "processing_state") != State.UNREADABLE:
        raise RepairRefused("not_unreadable")
    if item.get("review_hold") is True:
        raise RepairRefused("held")
    seen = number(item, "state_version")
    assert seen is not None

    observation = read_version(location, owner, services, bounded=True)
    if not isinstance(observation, Read):
        return RepairResult(RepairOutcome.READ_FAILED_AGAIN, observation.reason)
    now = services.timestamp()
    observed, found = read_fields(observation, source="repair", at=now)
    classification = services.routes.classify(location.bucket, location.key)
    observed.update(classification_fields(classification))
    contradictions = compare_facts(observed, item)
    if contradictions:
        conflicts = [c.conflict(source="repair", at=now) for c in contradictions]
        _record_all([*conflicts, *([found] if found else [])], object_id, services)
        return RepairResult(RepairOutcome.CONTRADICTION)

    state, state_reason = state_of(classification, observation)
    observed["processing_state"] = state.value
    observed["state_reason"] = state_reason
    observed["routes_digest"] = services.routes.digest
    record: dict[str, Attribute] = {
        "kind": "repair",
        "at": now,
        "reason": reason,
        "previous_state_reason": text(item, "state_reason") or "unknown",
        "handler_version": services.settings.handler_version,
    }
    conditions = (
        Equals("processing_state", State.UNREADABLE.value),
        Equals("state_version", seen),
        Equals("review_hold", False),
        EntryAbsent("repairs", operation_id),
    )
    change = _rewrite(item, observed, conditions, operation_id, record, found)
    failed = services.registry.update(object_id, change)
    if failed is None:
        return RepairResult(RepairOutcome.REPAIRED)
    if operation_id in (mapping(failed, "repairs") or {}):
        return RepairResult(RepairOutcome.ALREADY_APPLIED)
    return RepairResult(RepairOutcome.NOT_APPLIED, _why_not(failed, seen))


def _rewrite(
    item: Item,
    observed: Item,
    conditions: tuple[Equals | EntryAbsent, ...],
    operation_id: str,
    record: dict[str, Attribute],
    found: Conflict | None,
) -> Update:
    """Set every repaired attribute, remove each one now absent, and carry any mismatch."""
    names = {name for field in REPAIR_FIELDS for name in (field, reason_field(field))}
    removed = sorted(name for name in names if name in item and name not in observed)
    placement = place_conflict(found, item) if found else None
    return Update(
        conditions=conditions + (placement.conditions if placement else ()),
        set=tuple(sorted(observed.items())) + (placement.set if placement else ()),
        entries=(("repairs", operation_id, record),) + (placement.entries if placement else ()),
        remove=tuple(removed),
        add=(("state_version", 1),) + (placement.add if placement else ()),
    )


def _why_not(item: Item, seen: int) -> str:
    if text(item, "processing_state") != State.UNREADABLE:
        return "not_unreadable"
    if number(item, "state_version") != seen:
        return "stale_state_version"
    if item.get("review_hold") is True:
        return "held"
    return "conflicts_changed"


def complete_digest(object_id: str, operation_id: str, services: Services) -> RepairResult:
    """Hash a registered version whose digest was deferred, whole and without time bounds,
    and record the digest.

    One update writes the digest, its state and the checksum agreement, records the
    operation, and, when the checksums disagree, records the mismatch and sets the hold, so
    the digest never becomes verified without its hold. It requires the digest to be still
    deferred and absent, the operation id to be new and the conflict map to be as it was
    read. It never changes the processing state or `state_version`.
    """
    item, location, owner = _load(object_id, operation_id, services)
    if operation_id in (mapping(item, "repairs") or {}):
        return RepairResult(RepairOutcome.ALREADY_APPLIED)
    if text(item, "processing_state") != State.REGISTERED:
        raise RepairRefused("not_registered_state")
    if text(item, "digest_state") != DigestState.DEFERRED:
        raise RepairRefused("digest_not_deferred")

    try:
        head = services.reader.head(location, owner)
    except (VersionNotFound, KeyNotFound) as error:
        reason = "version_not_found" if isinstance(error, VersionNotFound) else "key_not_found"
        return RepairResult(RepairOutcome.READ_FAILED_AGAIN, reason)
    now = services.timestamp()
    stated: Item = {"size": head.size, "s3_etag": head.etag}
    if head.checksum is not None:
        stated["s3_checksum"] = head.checksum.attribute()
    contradictions = compare_facts(stated, item)
    if contradictions:
        found = [c.conflict(source="digest_completion", at=now) for c in contradictions]
        _record_all(found, object_id, services)
        return RepairResult(RepairOutcome.CONTRADICTION)

    checksum = S3Checksum.from_attribute(item.get("s3_checksum"))
    digest = hash_version(
        lambda: services.reader.stream(location, owner, services.settings.chunk_size),
        size=head.size,
        checksum=checksum,
        max_bytes=None,
        remaining_seconds=None,
        margin_seconds=0.0,
    )
    assert not isinstance(digest, Deferred)
    agreed = agreement(checksum, digest)
    found_mismatch = None
    if agreed is Agreement.MISMATCH:
        assert checksum is not None and digest.computed_checksum is not None
        found_mismatch = mismatch(
            checksum, digest.computed_checksum, source="digest_completion", at=now
        )
    record: dict[str, Attribute] = {
        "kind": "digest_completion",
        "at": now,
        "handler_version": services.settings.handler_version,
    }

    current = item
    for _ in range(services.settings.update_attempts):
        placement = place_conflict(found_mismatch, current) if found_mismatch else None
        change = Update(
            conditions=(
                Equals("digest_state", DigestState.DEFERRED.value),
                Absent("content_sha256"),
                EntryAbsent("repairs", operation_id),
                *(placement.conditions if placement else ()),
            ),
            set=(
                ("content_sha256", digest.sha256),
                ("digest_state", DigestState.VERIFIED.value),
                ("s3_checksum_agreement", agreed.value),
                *(placement.set if placement else ()),
            ),
            entries=(("repairs", operation_id, record), *(placement.entries if placement else ())),
            remove=(
                reason_field("content_sha256"),
                "digest_reason",
                reason_field("s3_checksum_agreement"),
            ),
            add=placement.add if placement else (),
        )
        failed = services.registry.update(object_id, change)
        if failed is None:
            return RepairResult(RepairOutcome.COMPLETED)
        if operation_id in (mapping(failed, "repairs") or {}):
            return RepairResult(RepairOutcome.ALREADY_APPLIED)
        stored = text(failed, "content_sha256")
        if stored is not None or text(failed, "digest_state") != DigestState.DEFERRED:
            if stored == digest.sha256:
                return RepairResult(RepairOutcome.ALREADY_COMPLETED)
            observed: Item = {"content_sha256": digest.sha256}
            found = [
                c.conflict(source="digest_completion", at=now)
                for c in compare_facts(observed, failed)
            ]
            _record_all(found, object_id, services)
            return RepairResult(RepairOutcome.CONTRADICTION)
        current = failed
    raise RuntimeError(f"could not complete the digest of {object_id}")
