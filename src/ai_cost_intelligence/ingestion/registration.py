"""Registering one object version from an "Object Created" event.

Registration records what arrived, where it is stored, which source and scope it belongs to,
which batch it joins and which checksums describe it. It never records that anything is
ready, complete or final, and it never reads the records inside an object.

`prepare` reads the event and the version and builds the candidate item; `commit` writes it
with a conditional put and, when the version is already registered, compares it with the
stored item. Every write is a single-item conditional operation, so repeated, concurrent and
retried notifications need no lock. Keeping the two steps apart lets tests interleave
concurrent registrations deterministically.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC
from enum import StrEnum

from ai_cost_intelligence.ingestion.checksums import (
    NOT_REPORTED,
    Deferred,
    Digest,
    agreement,
    hash_version,
)
from ai_cost_intelligence.ingestion.events import (
    NOT_IN_EVENT,
    EventValue,
    ObjectCreated,
    bucket_arn,
    parse_event,
)
from ai_cost_intelligence.ingestion.facts import ambiguity, compare_facts, mismatch
from ai_cost_intelligence.ingestion.identity import object_identity
from ai_cost_intelligence.ingestion.protocols import (
    Budget,
    Clock,
    HeadFacts,
    KeyNotFound,
    ObjectLocation,
    ObjectReader,
    Registry,
    VersionNotFound,
)
from ai_cost_intelligence.ingestion.records import (
    SCHEMA,
    Agreement,
    Attribute,
    Conflict,
    DigestState,
    FactsSource,
    Item,
    State,
    Update,
    place_conflicts,
    put,
)
from ai_cost_intelligence.ingestion.routes import NO_ROUTE, Classification, RouteConfiguration

MIB = 1024 * 1024

VERSION_NOT_FOUND = "version_not_found"
KEY_NOT_FOUND = "key_not_found"
VERSION_NOT_READ = "version_not_read"
DIGEST_DEFERRED = "digest_deferred"
ROUTE_MATCHED = "route_matched"


@dataclass(frozen=True)
class Settings:
    """Registration's bounds. `time_margin_seconds` is the time kept in reserve: hashing
    stops, and the digest is deferred, once no more than this remains."""

    handler_version: str
    max_digest_bytes: int = 64 * MIB
    time_margin_seconds: float = 60.0
    chunk_size: int = MIB
    update_attempts: int = 5


@dataclass(frozen=True)
class Services:
    routes: RouteConfiguration
    reader: ObjectReader
    registry: Registry
    clock: Clock
    budget: Budget
    settings: Settings

    def timestamp(self) -> str:
        """The current time in ISO-8601 UTC, to the microsecond."""
        now = self.clock.now()
        if now.tzinfo is None:
            raise ValueError("the clock must return a timezone-aware time")
        return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Outcome(StrEnum):
    REGISTERED = "registered"
    ALREADY_REGISTERED = "already_registered"
    CONFLICT_RECORDED = "conflict_recorded"
    DROPPED = "dropped"


class ConflictOutcome(StrEnum):
    RECORDED = "recorded"
    ALREADY_RECORDED = "already_recorded"
    OVERFLOWED = "overflowed"


@dataclass(frozen=True)
class Result:
    """What happened to one notification. Every outcome is acknowledged; a notification
    that must be retried raises instead."""

    outcome: Outcome
    object_id: str | None = None
    reason: str | None = None
    conflicts: tuple[ConflictOutcome, ...] = ()


@dataclass(frozen=True)
class Dropped:
    """The event is not this deployment's evidence."""

    reason: str


@dataclass(frozen=True)
class Read:
    head: HeadFacts
    digest: Digest | Deferred


@dataclass(frozen=True)
class Unread:
    reason: str


@dataclass(frozen=True)
class Candidate:
    """The item a notification would register, and what it found about the stored version's
    checksum, if anything: a mismatch with the bytes, or an ambiguous report."""

    object_id: str
    item: Item
    finding: Conflict | None


def register(event: Mapping[str, object], services: Services) -> Result:
    prepared = prepare(event, services)
    if isinstance(prepared, Dropped):
        return Result(Outcome.DROPPED, reason=prepared.reason)
    return commit(prepared, services)


def envelope_problem(event: ObjectCreated, routes: RouteConfiguration) -> str | None:
    """Why an event is not this deployment's evidence, or None when it is."""
    owner = routes.owner(event.bucket)
    if owner is None:
        return "bucket_not_configured"
    if event.account != owner:
        return "account_not_bucket_owner"
    if bucket_arn(event.bucket) not in event.resources:
        return "bucket_not_in_resources"
    return None


def prepare(event: Mapping[str, object], services: Services) -> Candidate | Dropped:
    """Read the event and the version, and build the candidate item.

    Raises `InvalidEvent` for an event that cannot identify a version, and lets the reader's
    `ReadDenied` and `ReadUnavailable` and the hash's `IncompleteRead` propagate, so the
    notification is retried.
    """
    parsed = parse_event(event)
    problem = envelope_problem(parsed, services.routes)
    if problem is not None:
        return Dropped(problem)
    owner = parsed.account
    assert owner is not None
    location = ObjectLocation(parsed.bucket, parsed.key, parsed.version_id)
    observation = read_version(location, owner, services, bounded=True)
    classification = services.routes.classify(parsed.bucket, parsed.key)
    return build_registration(parsed, classification, observation, services)


def read_version(
    location: ObjectLocation, owner: str, services: Services, *, bounded: bool
) -> Read | Unread:
    """Read a version's facts and, within the registration bounds when `bounded`, its digest."""
    reader = services.reader
    try:
        head = reader.head(location, owner)
    except VersionNotFound:
        return Unread(VERSION_NOT_FOUND)
    except KeyNotFound:
        return Unread(KEY_NOT_FOUND)
    settings = services.settings
    digest = hash_version(
        lambda: reader.stream(location, owner, settings.chunk_size),
        size=head.size,
        checksum=head.checksum,
        max_bytes=settings.max_digest_bytes if bounded else None,
        remaining_seconds=services.budget.remaining_seconds if bounded else None,
        margin_seconds=settings.time_margin_seconds,
    )
    return Read(head, digest)


def _put_event_value(item: Item, name: str, value: EventValue) -> None:
    put(item, name, value.value, value.reason or NOT_IN_EVENT)


def unread_fields(event: ObjectCreated) -> Item:
    """The facts of a version that could not be read: its size and ETag come from the event,
    and nothing read from S3 or computed from the bytes is known."""
    fields: Item = {}
    _put_event_value(fields, "size", event.size)
    _put_event_value(fields, "s3_etag", event.etag)
    fields["facts_source"] = FactsSource.EVENT.value
    for name in (
        "s3_last_modified",
        "s3_checksum",
        "content_sha256",
        "digest_state",
        "s3_checksum_agreement",
    ):
        put(fields, name, None, VERSION_NOT_READ)
    return fields


def read_fields(observation: Read, *, source: str, at: str) -> tuple[Item, Conflict | None]:
    """The fact and digest attributes a read establishes, with absent ones given a reason,
    and what it found about the checksum, if anything: a mismatch between the reported
    checksum and the bytes, or a report of more than one checksum. Only one can occur, since
    an ambiguous report records no checksum to compare."""
    fields: Item = {}
    head, digest = observation.head, observation.digest
    fields["size"] = head.size
    fields["s3_etag"] = head.etag
    fields["s3_last_modified"] = head.last_modified
    fields["facts_source"] = FactsSource.HEAD.value
    checksum = head.checksum
    put(
        fields,
        "s3_checksum",
        checksum.attribute() if checksum else None,
        head.checksum_reason or NOT_REPORTED,
    )
    reported = head.unrecorded
    ambiguous = (
        ambiguity(reported, source=source, at=at) if reported and reported.ambiguous else None
    )
    if isinstance(digest, Deferred):
        put(fields, "content_sha256", None, DIGEST_DEFERRED)
        fields["digest_state"] = DigestState.DEFERRED.value
        fields["digest_reason"] = digest.reason
        put(fields, "s3_checksum_agreement", None, DIGEST_DEFERRED)
        return fields, ambiguous
    fields["content_sha256"] = digest.sha256
    fields["digest_state"] = DigestState.VERIFIED.value
    agreed = agreement(checksum, digest)
    fields["s3_checksum_agreement"] = agreed.value
    found = ambiguous
    if agreed is Agreement.MISMATCH:
        assert checksum is not None and digest.computed_checksum is not None
        found = mismatch(checksum, digest.computed_checksum, source=source, at=at)
    return fields, found


def classification_fields(classification: Classification) -> Item:
    fields: Item = {}
    route_reason = classification.route_reason or NO_ROUTE
    put(fields, "route_id", classification.route_id, route_reason)
    put(fields, "source_profile", classification.source_profile, route_reason)
    put(fields, "object_role", classification.object_role, route_reason)
    put(fields, "scope_kind", classification.scope_kind, route_reason)
    scope_reason = classification.scope_reason or route_reason
    put(fields, "scope_value", classification.scope_value, scope_reason)
    put(fields, "scope_basis", classification.scope_basis, scope_reason)
    put(fields, "batch_key", classification.batch_key, classification.batch_reason or NO_ROUTE)
    return fields


def state_of(classification: Classification, observation: Read | Unread) -> tuple[State, str]:
    if isinstance(observation, Unread):
        return State.UNREADABLE, observation.reason
    if classification.route_id is None:
        return State.UNROUTED, classification.route_reason or NO_ROUTE
    if classification.scope_value is None:
        return State.UNROUTED, classification.scope_reason or NO_ROUTE
    return State.REGISTERED, ROUTE_MATCHED


def build_registration(
    event: ObjectCreated,
    classification: Classification,
    observation: Read | Unread,
    services: Services,
) -> Candidate:
    now = services.timestamp()
    object_id = object_identity(event.bucket, event.key, event.version_id)
    if isinstance(observation, Unread):
        observed, found = unread_fields(event), None
    else:
        observed, found = read_fields(observation, source="registration", at=now)
    state, state_reason = state_of(classification, observation)
    item: Item = {
        "object_id": object_id,
        "schema": SCHEMA,
        "bucket": event.bucket,
        "key": event.key,
        "version_id": event.version_id,
        "bucket_owner_account": services.routes.owners[event.bucket],
        "event_version": event.event_version,
    }
    for name, value in (
        ("event_time", event.time),
        ("sequencer", event.sequencer),
        ("requester", event.requester),
        ("create_reason", event.reason),
    ):
        _put_event_value(item, name, value)
    item.update(observed)
    item.update(classification_fields(classification))
    conflicts: dict[str, Attribute] = {found.fingerprint: found.record} if found else {}
    item.update(
        {
            "routes_digest": services.routes.digest,
            "handler_version": services.settings.handler_version,
            "discovered_at": now,
            "processing_state": state.value,
            "state_reason": state_reason,
            "state_version": 0,
            "review_hold": found is not None,
            "conflicts": conflicts,
            "conflict_count": len(conflicts),
            "conflicts_overflow": False,
            "repairs": {},
            "duplicate_notifications": 0,
            "last_notified_at": now,
        }
    )
    return Candidate(object_id, item, found)


def commit(candidate: Candidate, services: Services) -> Result:
    """Write the candidate if the version is new; otherwise reconcile it with what is stored."""
    existing = services.registry.put_new(candidate.item)
    if existing is None:
        return Result(Outcome.REGISTERED, candidate.object_id)
    return reconcile(candidate, existing, services)


def reconcile(candidate: Candidate, existing: Item, services: Services) -> Result:
    """Handle a notification for a version that is already registered.

    Agreement records a duplicate and changes nothing else. A contradiction is recorded as a
    conflict and sets the hold. A checksum mismatch or an ambiguous checksum report the
    candidate found is recorded even when nothing stored contradicts it, as when the stored
    digest is deferred or a checksum is already recorded: it is a fact about the stored
    version. Every finding is recorded by one conditional update, so a lost response
    leaves all of them recorded or none. Recording writes only the conflict fields and the
    hold, never the candidate's facts or digest.
    """
    now = services.timestamp()
    found = [
        c.conflict(source="notification", at=now) for c in compare_facts(candidate.item, existing)
    ]
    if candidate.finding is not None:
        found.append(candidate.finding)
    registry = services.registry
    if not found:
        registry.update(
            candidate.object_id,
            Update(set=(("last_notified_at", now),), add=(("duplicate_notifications", 1),)),
        )
        return Result(Outcome.ALREADY_REGISTERED, candidate.object_id)
    outcomes = record_conflicts(
        registry, candidate.object_id, found, services.settings.update_attempts
    )
    return Result(Outcome.CONFLICT_RECORDED, candidate.object_id, conflicts=outcomes)


def record_conflict(
    registry: Registry, object_id: str, found: Conflict, attempts: int
) -> ConflictOutcome:
    """Record a conflict and set the hold, idempotently and within the map's bound."""
    (outcome,) = record_conflicts(registry, object_id, (found,), attempts)
    return outcome


def record_conflicts(
    registry: Registry,
    object_id: str,
    found: Sequence[Conflict],
    attempts: int,
    current: Item | None = None,
) -> tuple[ConflictOutcome, ...]:
    """Record conflicts and set the hold in one conditional update, idempotently and within
    the map's bound, so that a lost response leaves either all of them recorded or none.

    The first attempt places them in `current`, the item last read, or, without one, assumes
    an empty map. When its conditions fail, the item they failed on shows why, and the next
    attempt places them in it: fingerprints already recorded are left as they are, new ones
    are added while there is room, and those that do not fit set the overflow flag and the
    hold. When every fingerprint is already recorded nothing is written. Repeating the same
    conflicts therefore leaves the item unchanged.
    """
    if not found:
        return ()
    known: Item = current if current is not None else {"conflicts": {}}
    for _ in range(attempts):
        placement = place_conflicts(found, known)
        if placement.recorded or placement.overflowed:
            change = Update(
                conditions=placement.conditions,
                set=placement.set,
                entries=placement.entries,
                add=placement.add,
            )
            failed = registry.update(object_id, change)
            if failed is not None:
                known = failed
                continue
        return tuple(
            ConflictOutcome.RECORDED
            if conflict.fingerprint in placement.recorded
            else ConflictOutcome.OVERFLOWED
            if conflict.fingerprint in placement.overflowed
            else ConflictOutcome.ALREADY_RECORDED
            for conflict in found
        )
    raise RuntimeError(f"could not record {len(found)} conflicts after {attempts} attempts")
