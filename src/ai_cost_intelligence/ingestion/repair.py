"""The two controlled operations that may fill in what a registration left unknown.

Both are invoked explicitly with an operation id, never by a notification, and both are
single conditional updates recorded in the item's `repairs` map. Neither ever writes the
identity fields or `discovered_at`, and both read only the stored bucket, key and version id.

Repair re-checks an `unreadable` registration. S3 reads are strongly consistent, so it
normally fails again and changes nothing; it cannot change which object a registration
describes, and it does not correct a key encoding. Digest completion hashes a registered
version whose digest was deferred, without the registration bounds, and records an S3
checksum that `HeadObject` reports only now. A report of more than one checksum, read by
either, is recorded as a conflict and sets the hold, as at registration.

An operation that loses its update to a concurrent one has still read the version, so what
it found is kept: its contradictions with the item as it now stands, and any checksum
mismatch it computed, are recorded through the conflict operation, which sets the hold and
leaves everything the winner wrote as it is. The operation id prevents the same operation
from applying twice; it does not discard what a concurrent run of it read differently.

An operation id names one operation on one item: the entry it keys in `repairs` records the
operation's kind and, for a repair, the operator's reason, exactly as given. A retry with
the same kind and reason returns `already_applied` at once, without reading the version or
writing. The same id sent for another kind of operation, or for a repair with another
reason, is a different operation under an id already taken: it is refused with
`operation_id_conflict` before anything is read, and a run that read the version before the
other operation took the id still records what it found and reports the same reason.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum, StrEnum

from ai_cost_intelligence.ingestion.checksums import Deferred, S3Checksum, agreement, hash_version
from ai_cost_intelligence.ingestion.facts import ambiguity, compare_facts, mismatch
from ai_cost_intelligence.ingestion.identity import identity_holds
from ai_cost_intelligence.ingestion.protocols import KeyNotFound, ObjectLocation, VersionNotFound
from ai_cost_intelligence.ingestion.records import (
    Absent,
    Agreement,
    Attribute,
    Condition,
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
    place_conflicts,
    reason_field,
    satisfied,
    text,
)
from ai_cost_intelligence.ingestion.registration import (
    ConflictOutcome,
    Read,
    Services,
    classification_fields,
    read_fields,
    read_version,
    record_conflicts,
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

REPAIR_KIND = "repair"
COMPLETION_KIND = "digest_completion"
OPERATION_ID_CONFLICT = "operation_id_conflict"
"""The reason an operation id already applied to the item for another operation."""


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
    conflicts: tuple[ConflictOutcome, ...] = ()
    """What became of each conflict the operation recorded, in the order it found them."""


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


class _Prior(Enum):
    """What the item's `repairs` holds under an operation id."""

    NONE = "none"
    SAME = "same"
    OTHER = "other"


def _prior(item: Item, operation_id: str, binding: dict[str, Attribute]) -> _Prior:
    """Whether the operation id is unused, already applied for this operation (its entry
    holds every field of `binding`, equal), or taken by another operation."""
    entry = (mapping(item, "repairs") or {}).get(operation_id)
    if entry is None:
        return _Prior.NONE
    if isinstance(entry, dict) and all(entry.get(name) == value for name, value in binding.items()):
        return _Prior.SAME
    return _Prior.OTHER


def _replayed(item: Item, operation_id: str, binding: dict[str, Attribute]) -> bool:
    """Whether this operation already applied under its id; refused when another did."""
    prior = _prior(item, operation_id, binding)
    if prior is _Prior.OTHER:
        raise RepairRefused(OPERATION_ID_CONFLICT)
    return prior is _Prior.SAME


def _record(
    found: Sequence[Conflict], object_id: str, services: Services, current: Item | None = None
) -> tuple[ConflictOutcome, ...]:
    attempts = services.settings.update_attempts
    return record_conflicts(services.registry, object_id, found, attempts, current)


def _findings(
    observed: Item, current: Item, found: Sequence[Conflict], *, source: str, at: str
) -> tuple[list[Conflict], bool]:
    """The conflicts between what an operation observed and the item as it now stands, with
    what it found about the checksum, and whether any of them contradicts a stored fact."""
    contradictions = [c.conflict(source=source, at=at) for c in compare_facts(observed, current)]
    return [*contradictions, *found], bool(contradictions)


def _update(
    services: Services,
    object_id: str,
    item: Item,
    conditions: tuple[Condition, ...],
    change: Callable[[Item], Update],
) -> Item | None:
    """Apply the update `change` builds for the item as it stands, while `conditions` hold.
    A failure caused only by a concurrent change to the conflict map, which the update's
    conflict placement depends on, is retried; any other returns the item it failed on."""
    current = item
    for _ in range(services.settings.update_attempts):
        failed = services.registry.update(object_id, change(current))
        if failed is None:
            return None
        if not all(satisfied(failed, condition) for condition in conditions):
            return failed
        current = failed
    raise RuntimeError(f"could not update {object_id}")


def repair_registration(
    object_id: str, reason: str, operation_id: str, services: Services
) -> RepairResult:
    """Re-read an `unreadable` registration at its stored location and, if the version is
    now readable and agrees with every stored fact, register it.

    The update requires the item to be still `unreadable`, at the `state_version` read, without
    a hold, and without this operation id. A contradiction records a conflict and the hold
    and leaves the state as it is. A checksum mismatch the repair finds is recorded by the
    same update that applies it. A repair that loses to a concurrent change records what it
    found against the item as it now stands.
    """
    if not reason:
        raise RepairRefused("missing_reason")
    item, location, owner = _load(object_id, operation_id, services)
    binding: dict[str, Attribute] = {"kind": REPAIR_KIND, "reason": reason}
    if _replayed(item, operation_id, binding):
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
    findings, contradicted = _findings(observed, item, _listed(found), source="repair", at=now)
    if contradicted:
        return RepairResult(
            RepairOutcome.CONTRADICTION, conflicts=_record(findings, object_id, services)
        )

    state, state_reason = state_of(classification, observation)
    observed["processing_state"] = state.value
    observed["state_reason"] = state_reason
    observed["routes_digest"] = services.routes.digest
    record: dict[str, Attribute] = {
        **binding,
        "at": now,
        "previous_state_reason": text(item, "state_reason") or "unknown",
        "handler_version": services.settings.handler_version,
    }
    conditions: tuple[Condition, ...] = (
        Equals("processing_state", State.UNREADABLE.value),
        Equals("state_version", seen),
        Equals("review_hold", False),
        EntryAbsent("repairs", operation_id),
    )
    failed = _update(
        services,
        object_id,
        item,
        conditions,
        lambda current: _rewrite(current, observed, conditions, operation_id, record, found),
    )
    if failed is None:
        return RepairResult(RepairOutcome.REPAIRED)

    findings, contradicted = _findings(observed, failed, _listed(found), source="repair", at=now)
    recorded = _record(findings, object_id, services, failed)
    prior = _prior(failed, operation_id, binding)
    why = _why_not(failed, seen, prior)
    if contradicted:
        return RepairResult(RepairOutcome.CONTRADICTION, why, recorded)
    if prior is _Prior.SAME:
        return RepairResult(RepairOutcome.ALREADY_APPLIED, conflicts=recorded)
    return RepairResult(RepairOutcome.NOT_APPLIED, why, recorded)


def _rewrite(
    item: Item,
    observed: Item,
    conditions: tuple[Condition, ...],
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


def _listed(found: Conflict | None) -> list[Conflict]:
    return [found] if found is not None else []


def _why_not(item: Item, seen: int, prior: _Prior) -> str:
    if prior is _Prior.SAME:
        return RepairOutcome.ALREADY_APPLIED.value
    if prior is _Prior.OTHER:
        return OPERATION_ID_CONFLICT
    if text(item, "processing_state") != State.UNREADABLE:
        return "not_unreadable"
    if number(item, "state_version") != seen:
        return "stale_state_version"
    return "held"


def complete_digest(object_id: str, operation_id: str, services: Services) -> RepairResult:
    """Hash a registered version whose digest was deferred, whole and without time bounds,
    and record the digest.

    One update writes the digest, its state and the checksum agreement, records the
    operation, and, when the checksums disagree or `HeadObject` now reports more than one
    checksum, records each finding and sets the hold, so the digest never becomes verified
    without its hold. A checksum already recorded is never replaced or removed. When the
    registration recorded no S3 checksum and `HeadObject` now reports one, the same update
    records it, with provenance `s3:HeadObject`, and the digest is compared with it. Other
    checksum metadata `HeadObject` now reports is noted, by its reason, in the operation's
    record only; the item's own reason stays as registration recorded it.

    A size, ETag or checksum that contradicts the item is recorded as a conflict with the
    hold, together with any ambiguous checksum report read with it, in one conflict update,
    and nothing is hashed or written. The update requires the digest to be
    still deferred and absent, the checksum still absent when it records one, the operation
    id to be new and the conflict map to be as it was read. It never changes the processing
    state or `state_version`. A completion that loses to a concurrent one records what it
    found against the item as it now stands.
    """
    item, location, owner = _load(object_id, operation_id, services)
    binding: dict[str, Attribute] = {"kind": COMPLETION_KIND}
    if _replayed(item, operation_id, binding):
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
    found: list[Conflict] = []
    if head.unrecorded is not None and head.unrecorded.ambiguous:
        found.append(ambiguity(head.unrecorded, source="digest_completion", at=now))
    findings, contradicted = _findings(stated, item, found, source="digest_completion", at=now)
    if contradicted:
        return RepairResult(
            RepairOutcome.CONTRADICTION, conflicts=_record(findings, object_id, services)
        )

    recorded_checksum = S3Checksum.from_attribute(item.get("s3_checksum"))
    newly_reported = head.checksum if recorded_checksum is None else None
    checksum = recorded_checksum or newly_reported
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
    if agreed is Agreement.MISMATCH:
        assert checksum is not None and digest.computed_checksum is not None
        found.insert(
            0, mismatch(checksum, digest.computed_checksum, source="digest_completion", at=now)
        )
    record: dict[str, Attribute] = {
        **binding,
        "at": now,
        "handler_version": services.settings.handler_version,
    }
    if head.unrecorded is not None:
        record["observed_checksum_reason"] = head.unrecorded.reason
    conditions: tuple[Condition, ...] = (
        Equals("digest_state", DigestState.DEFERRED.value),
        Absent("content_sha256"),
        EntryAbsent("repairs", operation_id),
    )
    changes: tuple[tuple[str, Attribute], ...] = (
        ("content_sha256", digest.sha256),
        ("digest_state", DigestState.VERIFIED.value),
        ("s3_checksum_agreement", agreed.value),
    )
    removed: tuple[str, ...] = (
        reason_field("content_sha256"),
        "digest_reason",
        reason_field("s3_checksum_agreement"),
    )
    if newly_reported is not None:
        record["s3_checksum_recorded"] = True
        conditions += (Absent("s3_checksum"),)
        changes += (("s3_checksum", newly_reported.attribute()),)
        removed += (reason_field("s3_checksum"),)

    def completing(current: Item) -> Update:
        placement = place_conflicts(found, current) if found else None
        return Update(
            conditions=conditions + (placement.conditions if placement else ()),
            set=changes + (placement.set if placement else ()),
            entries=(("repairs", operation_id, record), *(placement.entries if placement else ())),
            remove=removed,
            add=placement.add if placement else (),
        )

    failed = _update(services, object_id, item, conditions, completing)
    if failed is None:
        return RepairResult(RepairOutcome.COMPLETED)

    observed: Item = {**stated, "content_sha256": digest.sha256}
    findings, contradicted = _findings(observed, failed, found, source="digest_completion", at=now)
    recorded = _record(findings, object_id, services, failed)
    prior = _prior(failed, operation_id, binding)
    taken = OPERATION_ID_CONFLICT if prior is _Prior.OTHER else None
    if contradicted:
        return RepairResult(RepairOutcome.CONTRADICTION, taken, recorded)
    if prior is _Prior.SAME:
        return RepairResult(RepairOutcome.ALREADY_APPLIED, conflicts=recorded)
    if prior is _Prior.OTHER:
        return RepairResult(RepairOutcome.NOT_APPLIED, taken, recorded)
    return RepairResult(RepairOutcome.ALREADY_COMPLETED, conflicts=recorded)
