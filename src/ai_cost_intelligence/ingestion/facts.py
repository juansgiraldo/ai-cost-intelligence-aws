"""Comparing what a notification or repair found with what a registration records.

Known and equal is agreement. Known and different is a contradiction, and so a conflict.
Unknown on either side is never a conflict: an omitted field, a deferred digest and an
unreported checksum are unknown, not different. Operational and lifecycle fields are never
compared, and a changed route configuration digest alone is not a contradiction, while a
changed classification is.
"""

from dataclasses import dataclass

from ai_cost_intelligence.ingestion.checksums import S3Checksum, UnrecordedChecksum
from ai_cost_intelligence.ingestion.records import Conflict, Item, conflict

FACT_FIELDS = ("bucket", "key", "version_id", "size", "s3_etag", "s3_checksum", "content_sha256")
"""Each is compared on its own."""

CLASSIFICATION_FIELDS = (
    "route_id",
    "source_profile",
    "object_role",
    "scope_kind",
    "scope_value",
    "scope_basis",
    "batch_key",
)
"""Compared together: a classification that differs is one contradiction."""


@dataclass(frozen=True)
class Contradiction:
    fields: tuple[str, ...]
    stored: dict[str, object]
    observed: dict[str, object]

    def conflict(self, *, source: str, at: str) -> Conflict:
        return conflict(
            source=source, fields=self.fields, stored=self.stored, observed=self.observed, at=at
        )


def _known(item: Item, name: str) -> object | None:
    value = item.get(name)
    if name == "s3_checksum":
        checksum = S3Checksum.from_attribute(value)
        return checksum.identity() if checksum is not None else None
    return value


def compare_facts(observed: Item, stored: Item) -> list[Contradiction]:
    """Every contradiction between known values, in a fixed order."""
    found = []
    for name in FACT_FIELDS:
        old, new = _known(stored, name), _known(observed, name)
        if old is not None and new is not None and old != new:
            found.append(Contradiction((name,), {name: old}, {name: new}))
    differing = [
        name
        for name in CLASSIFICATION_FIELDS
        if (old := _known(stored, name)) is not None
        and (new := _known(observed, name)) is not None
        and old != new
    ]
    if differing:
        found.append(
            Contradiction(
                tuple(differing),
                {name: stored[name] for name in differing},
                {name: observed[name] for name in differing},
            )
        )
    return found


def mismatch(checksum: S3Checksum, computed: str, *, source: str, at: str) -> Conflict:
    """The conflict between the checksum S3 reports and the one computed from the bytes.

    Its fingerprint depends only on the algorithm and the two values, so the registration
    write, a candidate whose write failed, a repair and digest completion all record the
    same mismatch as one entry.
    """
    return conflict(
        source=source,
        fields=("s3_checksum",),
        stored={"algorithm": checksum.algorithm, "value": checksum.value},
        observed={"algorithm": checksum.algorithm, "value": computed},
        at=at,
    )


def ambiguity(reported: UnrecordedChecksum, *, source: str, at: str) -> Conflict:
    """The conflict S3 reports when it gives more than one checksum value for a version.

    Nothing stored is contradicted; the report contradicts itself, since a version has one
    checksum. Every value is kept as reported, and the fingerprint depends only on them and
    the type, so every operation that reads the same report records it once.
    """
    if not reported.ambiguous:
        raise ValueError("only an ambiguous report is a conflict")
    return conflict(
        source=source,
        fields=("s3_checksum",),
        stored=None,
        observed={"reported": dict(reported.reported), "type": reported.type},
        at=at,
    )
