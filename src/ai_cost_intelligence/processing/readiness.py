"""Whether one CUR 2.0 export execution has the files it needs to be processed.

An execution of a "create new" export delivers its data files and a manifest under its own
folder, and registration records each object version with its batch, the execution. Arrival
is not readiness: this module judges one execution from two pieces of evidence only, the
execution's own manifest and the registrations of the versions it names. It writes nothing,
claims nothing and reads no data file.

**The execution's manifest decides what is required.** Only a version recorded as the
`execution_manifest` of the execution's batch, and still classified so by the active routes,
can say which data files the execution has.
The manifest directly under the billing period folder is overwritten by every refresh and
belongs to no execution, so its arrival alone makes nothing ready. The selected manifest's
bytes must hash to the digest registration verified for that version, and are read by the
CUR delivery parser's own reader, so readiness and parsing read one manifest the same way.
Its `executionId` must name the execution whose folder holds it. A manifest that
contradicts itself is blocked before any listed file is considered: one stating rows but
listing no data files, or listing a data file more than once, which the parser would refuse.
A manifest stating no rows and listing no files is consistent, and needs no data file.
Whether the files hold the rows stated is left to the parser.

**Each listed file must be a data file of this execution.** A `dataFiles` URI is matched to
registrations by its bucket and key exactly as listed, never decoded, and the route
configuration must classify that key as a data file of the same batch. A file of another
execution never fills the gap, even when the manifest lists it.

**A version is selected only when a claim could take it.** Each candidate is checked against
the conditions a claim requires (`ingestion.claims`): registered, without a hold, with a
verified digest and with a recognized role. Its identity must recompute, and its recorded
classification must place it in this execution in the role required. The active route
configuration must still give its location the classification recorded at registration:
the same route, source profile, role, scope and batch. Separately, the bucket owner account
recorded at registration must be the owner the configuration now gives the bucket; when
either is missing, or they differ, the version is not selected. Ownership says only who owns
the bucket: it is never compared with the payer scope, and it plays no part in the object's
identity. A version registered under a route since changed, such as a different payer
account, or removed, or under another bucket owner, is never selected, and a manifest
version is refused for any of these before its bytes are read.

**Nothing is guessed.** A requirement is met by exactly one registered version of its
location. Repeated notifications of one version are one registration, and the same
registration given twice counts once. When a location has two distinct registered versions,
which one the manifest meant is ambiguous, even when their verified digests match, so every
candidate is listed, none is chosen by time or order, and the result does not depend on the
order in which they were registered or given. The execution manifest's location is any
whose recorded or active classification makes it this execution's manifest. Every version
given at that bucket and key is a candidate, whatever role it was registered with, so a
version registered under an older configuration is counted rather than hidden, and neither
is read.

The answer is one of three. `ready`: the manifest and every listed file each have exactly
one claimable version, and the selected versions are given with the `state_version` a claim
must name. `waiting`: nothing is blocked, but the execution's manifest or a listed file has
not been registered, so further arrivals can make it ready. `blocked`: something other than
an arrival must happen first, such as a review of a hold or ambiguity, a digest completion,
or a corrected manifest.

Readiness describes the registrations it was given, read at one moment; it does not lock or
reserve them, and it cannot see a registration the caller's lookup missed. A claim must
still require each selected version's `state_version`, which a hold or any other state
change after this judgment makes fail. That per-file check alone does not catch a competing
version of a listed location: one the batch lookup did not return, such as one an
eventually consistent index had not yet shown, or one registered after the lookup. The
selected version's own state is unchanged, so its claim would succeed. A strongly
consistent read before the claim is not enough either, because a competing version can be
registered between that read and the claim's write. The claim's write must therefore be
conditional on the registered versions of each listed location remaining exactly those
selected, or be protected by an equivalent atomic guard, so that a competing version
registered at any point between selection and the claim makes the claim fail.

Ready does not mean complete: parsing still checks the delivery against the manifest and
judges every row, and a relevant rejection there makes the revision incomplete.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.identity import identity_holds
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import DigestState, Item, number, satisfied, text
from ai_cost_intelligence.ingestion.routes import (
    DATA_FILE,
    EXECUTION_MANIFEST,
    RouteConfiguration,
)
from ai_cost_intelligence.normalization.parsers.cur_delivery import (
    DeliveryManifestUnreadable,
    read_delivery_manifest,
)

ManifestReader = Callable[[ObjectLocation], bytes]
"""Returns the stored bytes of exactly the version named. Its errors are not caught."""


class Status(StrEnum):
    READY = "ready"
    WAITING = "waiting"
    BLOCKED = "blocked"


class Finding(StrEnum):
    """What became of one requirement."""

    SELECTED = "selected"
    MISSING = "missing"
    BLOCKED = "blocked"
    AMBIGUOUS = "ambiguous"


# Why a registered version cannot be selected.
NOT_REGISTERED_STATE = "not_registered_state"
STATE_VERSION_UNKNOWN = "state_version_unknown"
REVIEW_HOLD = "review_hold"
DIGEST_DEFERRED = "digest_deferred"
DIGEST_NOT_VERIFIED = "digest_not_verified"
UNRECOGNIZED_OBJECT = "unrecognized_object"
IDENTITY_MISMATCH = "identity_mismatch"
CLASSIFICATION_DIFFERS = "classification_differs"
ACTIVE_ROUTE_DIFFERS = "active_route_differs"
BUCKET_OWNER_NOT_RECORDED = "bucket_owner_not_recorded"
BUCKET_OWNER_NOT_CONFIGURED = "bucket_owner_not_configured"
BUCKET_OWNER_DIFFERS = "bucket_owner_differs"

# Why a requirement is not met.
NOT_REGISTERED = "not_registered"
SEVERAL_VERSIONS = "several_versions"
INVALID_URI = "invalid_uri"
NOT_IN_EXECUTION = "not_in_execution"
CONTENT_DIGEST_DIFFERS = "content_digest_differs"
MANIFEST_UNREADABLE = "manifest_unreadable"
OTHER_EXECUTION = "manifest_names_other_execution"
ROWS_WITHOUT_FILES = "manifest_states_rows_without_files"
FILE_LISTED_TWICE = "manifest_lists_a_file_twice"

_CLAIM_REASONS = {
    "processing_state": NOT_REGISTERED_STATE,
    "state_version": STATE_VERSION_UNKNOWN,
    "review_hold": REVIEW_HOLD,
    "digest_state": DIGEST_NOT_VERIFIED,
    "object_role": UNRECOGNIZED_OBJECT,
}
"""The reason each claim condition gives when a version does not meet it."""

_ROUTED_FIELDS = (
    "route_id",
    "source_profile",
    "object_role",
    "scope_kind",
    "scope_value",
    "scope_basis",
    "batch_key",
)
"""The classification a registration records, which the active routes must still give."""

_EXECUTION_FOLDER = re.compile(r"[0-9]{8}T[0-9]{6}Z-(?P<execution_id>[^/]+)")
"""`{timestamp}-{execution-id}`, the last segment of a CUR execution's batch key, in the
form registration recognizes."""

_S3_URI = re.compile(r"s3://(?P<bucket>[^/]+)/(?P<key>.+)")


@dataclass(frozen=True)
class Version:
    """One registered object version considered for a requirement. `blockers` says why a
    claim could not take it, and is empty when one could."""

    object_id: str
    bucket: str
    key: str
    version_id: str
    state_version: int | None
    content_sha256: str | None
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class Requirement:
    """The execution manifest (`uri` None) or one data file the manifest lists, with every
    registered version of its location, ordered by `object_id`."""

    role: str
    uri: str | None
    finding: Finding
    reasons: tuple[str, ...]
    candidates: tuple[Version, ...]
    manifest_field: str | None = None
    """For an unreadable manifest, the field the reader refused, when it names one."""

    @property
    def selected(self) -> Version | None:
        return self.candidates[0] if self.finding is Finding.SELECTED else None


@dataclass(frozen=True)
class ExecutionReadiness:
    batch_key: str
    status: Status
    manifest: Requirement
    execution_id: str | None
    """The manifest's `executionId`, once a manifest has been read."""
    data_files: tuple[Requirement, ...]
    """One per URI the manifest lists, in its order; empty until it is read and found
    consistent."""

    @property
    def ready(self) -> bool:
        return self.status is Status.READY

    @property
    def selected(self) -> tuple[Version, ...]:
        """The exact versions the execution is made of, manifest first, only when ready."""
        if not self.ready:
            return ()
        requirements = (self.manifest, *self.data_files)
        return tuple(v for r in requirements if (v := r.selected) is not None)

    @property
    def missing(self) -> tuple[Requirement, ...]:
        return self._with(Finding.MISSING)

    @property
    def blocked(self) -> tuple[Requirement, ...]:
        """Requirements that are blocked or ambiguous."""
        return self._with(Finding.BLOCKED, Finding.AMBIGUOUS)

    def _with(self, *findings: Finding) -> tuple[Requirement, ...]:
        return tuple(r for r in (self.manifest, *self.data_files) if r.finding in findings)


def assess_execution(
    batch_key: str,
    registrations: Iterable[Item],
    routes: RouteConfiguration,
    read_manifest: ManifestReader,
) -> ExecutionReadiness:
    """Judge whether the CUR export execution `batch_key` has the files it needs.

    `registrations` are registry items, normally the members of the execution's batch; any
    others are considered only where their location is the execution manifest's or one the
    manifest lists. Their order does not matter. `routes` is the active route
    configuration, which every selected version's recorded classification must still match.
    `read_manifest` is called at most once, for the one manifest version selected. Raises
    ValueError for a batch key that does not end in an execution folder,
    an item without its identity fields, or two different items with one `object_id`.
    """
    execution = _EXECUTION_FOLDER.fullmatch(batch_key.rpartition("/")[2])
    if "/" not in batch_key or execution is None:
        raise ValueError("the batch key does not name a CUR export execution")
    items = _distinct(registrations)

    locations = {
        _location(item)
        for item in items
        if _is_manifest((text(item, "object_role"), text(item, "batch_key")), batch_key)
        or _is_manifest(_active(routes, item), batch_key)
    }
    manifests = [item for item in items if _location(item) in locations]
    manifest = _requirement(EXECUTION_MANIFEST, None, manifests, batch_key, routes)
    if manifest.finding is not Finding.SELECTED:
        status = Status.WAITING if manifest.finding is Finding.MISSING else Status.BLOCKED
        return ExecutionReadiness(batch_key, status, manifest, None, ())

    chosen = manifest.candidates[0]
    data = read_manifest(ObjectLocation(chosen.bucket, chosen.key, chosen.version_id))
    if sha256(data).hexdigest() != chosen.content_sha256:
        return _blocked_manifest(batch_key, manifest, CONTENT_DIGEST_DIFFERS)
    try:
        contents = read_delivery_manifest(data)
    except DeliveryManifestUnreadable as error:
        return _blocked_manifest(batch_key, manifest, MANIFEST_UNREADABLE, field=error.field)
    if contents.execution_id != execution.group("execution_id"):
        return _blocked_manifest(
            batch_key, manifest, OTHER_EXECUTION, execution_id=contents.execution_id
        )
    if not contents.data_files and contents.row_count > 0:
        return _blocked_manifest(
            batch_key,
            manifest,
            ROWS_WITHOUT_FILES,
            field="dataFiles",
            execution_id=contents.execution_id,
        )
    if len(set(contents.data_files)) != len(contents.data_files):
        return _blocked_manifest(
            batch_key,
            manifest,
            FILE_LISTED_TWICE,
            field="dataFiles",
            execution_id=contents.execution_id,
        )

    files = tuple(_data_file(uri, items, batch_key, routes) for uri in contents.data_files)
    findings = {requirement.finding for requirement in files}
    if findings & {Finding.BLOCKED, Finding.AMBIGUOUS}:
        status = Status.BLOCKED
    elif Finding.MISSING in findings:
        status = Status.WAITING
    else:
        status = Status.READY
    return ExecutionReadiness(batch_key, status, manifest, contents.execution_id, files)


def _distinct(registrations: Iterable[Item]) -> list[Item]:
    """The items by `object_id`, in its order, refusing two different items with one id."""
    found: dict[str, Item] = {}
    for item in registrations:
        object_id = text(item, "object_id")
        if object_id is None or any(
            text(item, name) is None for name in ("bucket", "key", "version_id")
        ):
            raise ValueError("a registration must carry its object_id, bucket, key and version")
        if found.setdefault(object_id, item) != item:
            raise ValueError(f"two different registrations have object_id {object_id}")
    return [found[object_id] for object_id in sorted(found)]


def _data_file(
    uri: str, items: list[Item], batch_key: str, routes: RouteConfiguration
) -> Requirement:
    location = _S3_URI.fullmatch(uri)
    if location is None:
        return Requirement(DATA_FILE, uri, Finding.BLOCKED, (INVALID_URI,), ())
    bucket, key = location.group("bucket"), location.group("key")
    found = [item for item in items if _location(item) == (bucket, key)]
    classification = routes.classify(bucket, key)
    if (classification.object_role, classification.batch_key) != (DATA_FILE, batch_key):
        candidates = tuple(_version(item, DATA_FILE, batch_key, routes) for item in found)
        return Requirement(DATA_FILE, uri, Finding.BLOCKED, (NOT_IN_EXECUTION,), candidates)
    return _requirement(DATA_FILE, uri, found, batch_key, routes)


def _location(item: Item) -> tuple[str | None, str | None]:
    return text(item, "bucket"), text(item, "key")


def _active(routes: RouteConfiguration, item: Item) -> tuple[str | None, str | None]:
    """The role and batch the active routes give the item's location."""
    classification = routes.classify(str(text(item, "bucket")), str(text(item, "key")))
    return classification.object_role, classification.batch_key


def _is_manifest(role_and_batch: tuple[str | None, str | None], batch_key: str) -> bool:
    return role_and_batch == (EXECUTION_MANIFEST, batch_key)


def _requirement(
    role: str, uri: str | None, found: list[Item], batch_key: str, routes: RouteConfiguration
) -> Requirement:
    candidates = tuple(_version(item, role, batch_key, routes) for item in found)
    if not candidates:
        return Requirement(role, uri, Finding.MISSING, (NOT_REGISTERED,), ())
    if len(candidates) > 1:
        return Requirement(role, uri, Finding.AMBIGUOUS, (SEVERAL_VERSIONS,), candidates)
    blockers = candidates[0].blockers
    if blockers:
        return Requirement(role, uri, Finding.BLOCKED, blockers, candidates)
    return Requirement(role, uri, Finding.SELECTED, (), candidates)


def _version(item: Item, role: str, batch_key: str, routes: RouteConfiguration) -> Version:
    state_version = number(item, "state_version")
    blockers = [
        _claim_reason(item, condition.name)
        for condition in claim_conditions(state_version if state_version is not None else 0)
        if not satisfied(item, condition)
    ]
    if not identity_holds(item):
        blockers.append(IDENTITY_MISMATCH)
    if (text(item, "object_role"), text(item, "batch_key")) != (role, batch_key):
        blockers.append(CLASSIFICATION_DIFFERS)
    active = routes.classify(str(text(item, "bucket")), str(text(item, "key")))
    if any(text(item, name) != getattr(active, name) for name in _ROUTED_FIELDS):
        blockers.append(ACTIVE_ROUTE_DIFFERS)
    if (owner := _owner_problem(item, routes)) is not None:
        blockers.append(owner)
    return Version(
        object_id=str(text(item, "object_id")),
        bucket=str(text(item, "bucket")),
        key=str(text(item, "key")),
        version_id=str(text(item, "version_id")),
        state_version=state_version,
        content_sha256=text(item, "content_sha256"),
        blockers=tuple(blockers),
    )


def _owner_problem(item: Item, routes: RouteConfiguration) -> str | None:
    """Why the recorded bucket owner is not the one configured for the bucket, if it is not.
    Ownership is its own fact: it is compared with nothing but the configured owner."""
    recorded = text(item, "bucket_owner_account")
    configured = routes.owner(str(text(item, "bucket")))
    if recorded is None:
        return BUCKET_OWNER_NOT_RECORDED
    if configured is None:
        return BUCKET_OWNER_NOT_CONFIGURED
    if recorded != configured:
        return BUCKET_OWNER_DIFFERS
    return None


def _claim_reason(item: Item, condition: str) -> str:
    if condition == "digest_state" and text(item, "digest_state") == DigestState.DEFERRED:
        return DIGEST_DEFERRED
    return _CLAIM_REASONS[condition]


def _blocked_manifest(
    batch_key: str,
    manifest: Requirement,
    reason: str,
    *,
    field: str | None = None,
    execution_id: str | None = None,
) -> ExecutionReadiness:
    blocked = Requirement(
        manifest.role, None, Finding.BLOCKED, (reason,), manifest.candidates, manifest_field=field
    )
    return ExecutionReadiness(batch_key, Status.BLOCKED, blocked, execution_id, ())
