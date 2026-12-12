"""Deduplicate usage observations while preserving replay and conflict evidence."""

import json
from collections.abc import Iterable
from dataclasses import dataclass, fields
from datetime import UTC, datetime

from ai_cost_intelligence.contracts.usage import UsageObservation


@dataclass(frozen=True, kw_only=True)
class UsageConflict:
    usage_observation_id: str
    observations: tuple[UsageObservation, ...]


@dataclass(frozen=True, kw_only=True)
class UsageDeduplication:
    accepted: tuple[UsageObservation, ...]
    replays: tuple[UsageObservation, ...]
    conflicts: tuple[UsageConflict, ...]


def _payload(observation: UsageObservation) -> tuple[object, ...]:
    """Exclude delivery metadata from normalized payload comparison"""
    return tuple(
        getattr(observation, field.name)
        for field in fields(observation)
        if field.name not in {"lineage", "normalized_at"}
    )


def _payload_order_key(observation: UsageObservation) -> str:
    """Break delivery-metadata ties using canonical payload contents."""
    values = tuple(
        value.astimezone(UTC).isoformat(timespec="microseconds")
        if isinstance(value, datetime)
        else value
        for value in _payload(observation)
    )
    return json.dumps(
        values,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def deduplicate_usage(
    observations: Iterable[UsageObservation],
) -> UsageDeduplication:
    """Accept equivalent observations once; isolate conflicting groups."""
    grouped: dict[str, list[UsageObservation]] = {}

    for observation in observations:
        grouped.setdefault(observation.usage_observation_id, []).append(observation)

    accepted: list[UsageObservation] = []
    replays: list[UsageObservation] = []
    conflicts: list[UsageConflict] = []

    for observation_id in sorted(grouped):
        candidates = sorted(
            grouped[observation_id],
            key=lambda record: (
                record.lineage.ingested_at,
                record.lineage.raw_object_uri,
                record.lineage.raw_object_version or "",
                record.lineage.raw_record_locator or "",
                record.lineage.raw_batch_id,
                record.lineage.raw_record_hash or "",
                record.lineage.source_schema_version or "",
                record.normalized_at,
                _payload_order_key(record),
            ),
        )

        representative = candidates[0]
        expected_payload = _payload(representative)

        if any(_payload(candidate) != expected_payload for candidate in candidates[1:]):
            conflicts.append(
                UsageConflict(usage_observation_id=observation_id, observations=tuple(candidates))
            )
            continue

        accepted.append(representative)
        replays.extend(candidates[1:])

    return UsageDeduplication(
        accepted=tuple(accepted), replays=tuple(replays), conflicts=tuple(conflicts)
    )
