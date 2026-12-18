"""Checksums, bounded hashing, and checksum mismatches at registration and from a candidate
whose conditional write failed."""

import base64
import hashlib
import zlib
from collections.abc import Iterator

import pytest
from registration_support import (
    BEDROCK_KEY,
    ResponseLost,
    World,
    crc32_checksum,
    sha256_checksum,
    wrong_checksum,
)

from ai_cost_intelligence.ingestion.checksums import (
    Deferred,
    Digest,
    IncompleteRead,
    S3Checksum,
    agreement,
    hash_version,
)
from ai_cost_intelligence.ingestion.claims import claim_conditions
from ai_cost_intelligence.ingestion.memory import FixedBudget
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.records import Agreement, Item, Update, satisfied
from ai_cost_intelligence.ingestion.registration import ConflictOutcome, Outcome
from ai_cost_intelligence.ingestion.repair import RepairOutcome, complete_digest

DATA = b"stored bytes of one version"
PRESERVED = (
    "object_id",
    "bucket",
    "key",
    "version_id",
    "discovered_at",
    "processing_state",
    "state_version",
    "digest_state",
    "digest_reason",
    "content_sha256_reason",
)


def _chunks(data: bytes, size: int = 4) -> Iterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


def _hash(data: bytes, *, size: int | None = None, **bounds: object) -> Digest | Deferred:
    values: dict[str, object] = {
        "checksum": None,
        "max_bytes": None,
        "remaining_seconds": None,
        "margin_seconds": 60.0,
    }
    values.update(bounds)
    return hash_version(lambda: _chunks(data), size=len(data) if size is None else size, **values)  # type: ignore[arg-type]


def _claimable(item: Item) -> bool:
    seen = item["state_version"]
    assert isinstance(seen, int)
    return all(satisfied(item, condition) for condition in claim_conditions(seen))


def test_a_checksum_records_what_s3_reported() -> None:
    checksum = S3Checksum("CRC64NVME", "FULL_OBJECT", "AAAAAAAAAAA=")
    assert checksum.attribute() == {
        "algorithm": "CRC64NVME",
        "type": "FULL_OBJECT",
        "value": "AAAAAAAAAAA=",
        "provenance": "s3:HeadObject",
    }
    assert S3Checksum.from_attribute(checksum.attribute()) == checksum
    for bad in (
        ("MD5", "FULL_OBJECT", "x"),
        ("SHA256", "PARTIAL", "x"),
        ("SHA256", "FULL_OBJECT", ""),
    ):
        with pytest.raises(ValueError):
            S3Checksum(*bad)


def test_only_full_object_checksums_the_standard_library_computes_are_comparable() -> None:
    assert sha256_checksum(DATA).comparable and crc32_checksum(DATA).comparable
    assert S3Checksum("SHA1", "FULL_OBJECT", "x").comparable
    assert not sha256_checksum(DATA, kind="COMPOSITE").comparable
    assert not S3Checksum("CRC32C", "FULL_OBJECT", "x").comparable
    assert not S3Checksum("CRC64NVME", "FULL_OBJECT", "x").comparable


@pytest.mark.parametrize(
    ("checksum", "expected"),
    [
        (
            S3Checksum(
                "SHA256", "FULL_OBJECT", base64.b64encode(hashlib.sha256(DATA).digest()).decode()
            ),
            Agreement.MATCH,
        ),
        (
            S3Checksum(
                "SHA1", "FULL_OBJECT", base64.b64encode(hashlib.sha1(DATA).digest()).decode()
            ),
            Agreement.MATCH,
        ),
        (
            S3Checksum(
                "CRC32",
                "FULL_OBJECT",
                base64.b64encode(zlib.crc32(DATA).to_bytes(4, "big")).decode(),
            ),
            Agreement.MATCH,
        ),
        (wrong_checksum(), Agreement.MISMATCH),
        (sha256_checksum(b"other", kind="COMPOSITE"), Agreement.NOT_COMPARABLE),
        (S3Checksum("CRC64NVME", "FULL_OBJECT", "AAAAAAAAAAA="), Agreement.NOT_COMPARABLE),
        (None, Agreement.NOT_COMPARABLE),
    ],
)
def test_the_computed_checksum_is_compared_in_s3s_encoding(
    checksum: S3Checksum | None, expected: Agreement
) -> None:
    digest = _hash(DATA, checksum=checksum)
    assert isinstance(digest, Digest)
    assert digest.sha256 == hashlib.sha256(DATA).hexdigest()
    assert agreement(checksum, digest) is expected


def test_the_digest_is_accepted_only_for_exactly_the_reported_length() -> None:
    assert isinstance(_hash(DATA), Digest)
    assert isinstance(_hash(b""), Digest)
    with pytest.raises(IncompleteRead, match="ended"):
        _hash(DATA, size=len(DATA) + 1)
    with pytest.raises(IncompleteRead, match="ran past"):
        _hash(DATA, size=len(DATA) - 1)


def test_a_version_above_the_size_limit_is_deferred_before_any_byte_is_read() -> None:
    opened = []

    def stream() -> Iterator[bytes]:
        opened.append(True)
        return _chunks(DATA)

    result = hash_version(
        stream,
        size=len(DATA),
        checksum=None,
        max_bytes=len(DATA) - 1,
        remaining_seconds=None,
        margin_seconds=60.0,
    )
    assert result == Deferred("exceeds_digest_limit") and not opened
    assert isinstance(_hash(DATA, max_bytes=len(DATA)), Digest)


def test_an_exhausted_time_budget_defers_and_keeps_no_partial_digest() -> None:
    assert _hash(DATA, remaining_seconds=lambda: 60.0) == Deferred("time_budget_exhausted")
    budget = FixedBudget(remaining=62.0, cost=1.0)
    result = _hash(DATA, remaining_seconds=budget.remaining_seconds)
    assert result == Deferred("time_budget_exhausted")


def test_registration_hashing_is_bounded_and_completion_is_not() -> None:
    world = World()
    world.settings = type(world.settings)(handler_version="test", max_digest_bytes=4)
    location = world.store(BEDROCK_KEY, DATA)
    world.register(world.event(location))
    item = world.item(location)
    assert (item["digest_state"], item["digest_reason"]) == ("deferred", "exceeds_digest_limit")
    assert (
        item["content_sha256_reason"] == item["s3_checksum_agreement_reason"] == "digest_deferred"
    )
    assert world.reader.streams == 0
    assert not _claimable(item)


def test_the_etag_is_never_treated_as_a_checksum() -> None:
    world = World()
    md5 = hashlib.md5(DATA).hexdigest()
    location = world.store(BEDROCK_KEY, DATA, etag=md5)
    world.register(world.event(location))
    item = world.item(location)
    assert item["s3_etag"] == md5
    assert "s3_checksum" not in item and item["s3_checksum_reason"] == "not_reported"
    assert item["s3_checksum_agreement"] == "not_comparable"


def test_a_composite_checksum_is_recorded_but_never_compared() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=sha256_checksum(b"x", kind="COMPOSITE"))
    world.register(world.event(location))
    item = world.item(location)
    assert item["s3_checksum_agreement"] == "not_comparable" and item["review_hold"] is False


def test_a_mismatch_at_registration_is_written_with_the_registration_itself() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=wrong_checksum())
    world.registry.lose.append("put_new")
    with pytest.raises(ResponseLost):
        world.register(world.event(location))
    item = world.item(location)
    assert world.memory.writes == 1
    assert item["s3_checksum_agreement"] == "mismatch" and item["review_hold"] is True
    assert item["conflict_count"] == 1 and len(item["conflicts"]) == 1  # type: ignore[arg-type]
    (entry,) = item["conflicts"].values()  # type: ignore[union-attr]
    assert entry["fields"] == "s3_checksum" and entry["source"] == "registration"  # type: ignore[index]
    assert not _claimable(item)

    retried = world.register(world.event(location))
    assert retried.conflicts == (ConflictOutcome.ALREADY_RECORDED,)
    assert world.item(location) == item


def _deferred_winner_and_mismatching_loser(world: World) -> tuple[ObjectLocation, Item]:
    """A registration whose time budget ran out wins the write; a concurrent candidate hashed
    the version whole, found a mismatch with S3's checksum, and lost."""
    location = world.store(BEDROCK_KEY, DATA, checksum=wrong_checksum())
    winner = world.prepare(world.event(location), budget=FixedBudget(remaining=0.0))
    loser = world.prepare(world.event(location))
    assert winner.mismatch is None and winner.item["digest_state"] == "deferred"
    assert loser.mismatch is not None
    assert world.commit(winner).outcome is Outcome.REGISTERED
    stored = world.item(location)
    world.pending_loser = loser  # type: ignore[attr-defined]
    return location, stored


def _unchanged(stored: Item, now: Item) -> None:
    for name in PRESERVED:
        assert now.get(name) == stored.get(name), name
    assert "content_sha256" not in now


def test_a_mismatch_found_by_a_candidate_that_lost_to_a_deferred_registration_holds_it() -> None:
    world = World()
    location, stored = _deferred_winner_and_mismatching_loser(world)
    assert _claimable({**stored, "digest_state": "verified"})

    result = world.commit(world.pending_loser)  # type: ignore[attr-defined]
    assert (result.outcome, result.conflicts) == (
        Outcome.CONFLICT_RECORDED,
        (ConflictOutcome.RECORDED,),
    )
    held = world.item(location)
    _unchanged(stored, held)
    assert held["review_hold"] is True and held["conflict_count"] == 1
    (entry,) = held["conflicts"].values()  # type: ignore[union-attr]
    assert entry["fields"] == "s3_checksum"  # type: ignore[index]
    assert not _claimable({**held, "digest_state": "verified"})

    world.registry.lose.append("update")
    with pytest.raises(ResponseLost):
        world.commit(world.pending_loser)  # type: ignore[attr-defined]
    assert world.item(location) == held
    redelivered = world.register(world.event(location))
    assert redelivered.conflicts == (ConflictOutcome.ALREADY_RECORDED,)
    assert world.item(location) == held

    completed = complete_digest(str(held["object_id"]), "complete-1", world.services())
    assert completed.outcome is RepairOutcome.COMPLETED
    done = world.item(location)
    assert done["digest_state"] == "verified" and done["s3_checksum_agreement"] == "mismatch"
    assert done["conflicts"] == held["conflicts"] and done["conflict_count"] == 1
    assert done["review_hold"] is True and not _claimable(done)


def test_a_losing_candidates_mismatch_against_a_full_map_sets_overflow_and_the_hold() -> None:
    world = World()
    location, stored = _deferred_winner_and_mismatching_loser(world)
    object_id = str(stored["object_id"])
    for n in range(10):
        world.memory.update(
            object_id,
            Update(
                entries=(("conflicts", f"{n:064x}", {"fields": "other"}),),
                add=(("conflict_count", 1),),
            ),
        )
    full = world.item(location)

    result = world.commit(world.pending_loser)  # type: ignore[attr-defined]
    assert result.conflicts == (ConflictOutcome.OVERFLOWED,)
    held = world.item(location)
    _unchanged(stored, held)
    assert held["conflicts"] == full["conflicts"] and held["conflict_count"] == 10
    assert held["conflicts_overflow"] is True and held["review_hold"] is True

    world.registry.lose_after("update", 1)
    with pytest.raises(ResponseLost):
        world.commit(world.pending_loser)  # type: ignore[attr-defined]
    world.register(world.event(location))
    assert world.item(location) == held

    assert (
        complete_digest(object_id, "complete-1", world.services()).outcome
        is RepairOutcome.COMPLETED
    )
    done = world.item(location)
    assert done["conflicts"] == full["conflicts"] and done["conflicts_overflow"] is True
    assert done["review_hold"] is True and not _claimable(done)


def test_the_registration_write_and_a_losing_candidate_share_the_mismatch_fingerprint() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=wrong_checksum())
    first = world.prepare(world.event(location))
    second = world.prepare(world.event(location))
    assert first.mismatch is not None and second.mismatch is not None
    assert first.mismatch.fingerprint == second.mismatch.fingerprint
    world.commit(first)
    assert world.commit(second).conflicts == (ConflictOutcome.ALREADY_RECORDED,)
    assert world.item(location)["conflict_count"] == 1


def test_crc32_mismatches_are_detected_too() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA, checksum=crc32_checksum(b"different"))
    world.register(world.event(location))
    item = world.item(location)
    assert item["s3_checksum_agreement"] == "mismatch" and item["review_hold"] is True


def test_reads_use_only_the_stored_location() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    requested: list[ObjectLocation] = []
    original = world.reader.head

    def head(where: ObjectLocation, owner: str) -> object:
        requested.append(where)
        return original(where, owner)

    world.reader.head = head  # type: ignore[method-assign]
    world.register(world.event(location))
    assert requested == [location]


class _Budget:
    """A time budget a test sets directly."""

    def __init__(self, remaining: float) -> None:
        self.remaining = remaining

    def remaining_seconds(self) -> float:
        return self.remaining


class _Stream:
    """A stream that counts the chunks read from it and whether it was closed."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.reads = 0
        self.closed = False

    def __iter__(self) -> "_Stream":
        return self

    def __next__(self) -> bytes:
        self.reads += 1
        if not self._chunks:
            raise StopIteration
        return self._chunks.pop(0)

    def close(self) -> None:
        self.closed = True


def test_opening_the_stream_can_use_up_the_margin_before_the_first_chunk() -> None:
    budget = _Budget(120.0)
    stream = _Stream([DATA])

    def open_stream() -> _Stream:
        budget.remaining = 60.0
        return stream

    result = hash_version(
        open_stream,
        size=len(DATA),
        checksum=None,
        max_bytes=None,
        remaining_seconds=budget.remaining_seconds,
        margin_seconds=60.0,
    )
    assert result == Deferred("time_budget_exhausted")
    assert stream.reads == 0 and stream.closed


def test_a_registration_whose_stream_opening_uses_up_the_margin_reads_no_chunk() -> None:
    world = World()
    location = world.store(BEDROCK_KEY, DATA)
    budget = _Budget(120.0)
    opened = world.reader.stream

    def stream(where: ObjectLocation, owner: str, chunk_size: int) -> Iterator[bytes]:
        budget.remaining = 30.0
        return opened(where, owner, chunk_size)

    world.reader.stream = stream  # type: ignore[method-assign]
    world.register(world.event(location), budget=budget)
    item = world.item(location)
    assert (item["digest_state"], item["digest_reason"]) == ("deferred", "time_budget_exhausted")
    assert world.reader.streams == 1 and world.reader.chunks_read == 0
