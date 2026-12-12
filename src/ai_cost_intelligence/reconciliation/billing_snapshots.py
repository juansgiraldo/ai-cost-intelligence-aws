"""Apply explicitly selected billing revisions with replacement safeguards."""

from dataclasses import dataclass, fields
from enum import StrEnum

from ai_cost_intelligence.contracts.billing import BillingLine
from ai_cost_intelligence.contracts.billing_snapshot import BillingSnapshot
from ai_cost_intelligence.normalization.billing_identity import billing_snapshot_id


class SnapshotHeadChangedError(ValueError):
    """The active snapshot differs from the version the caller expected."""


class SnapshotContentConflictError(ValueError):
    """One snapshot identity describes different canonical contents."""


class SnapshotApplyStatus(StrEnum):
    APPLIED = "applied"
    REPLAYED = "replayed"


@dataclass(frozen=True, kw_only=True)
class SnapshotReplacement:
    status: SnapshotApplyStatus
    active_snapshot: BillingSnapshot
    previous_snapshot_id: str | None
    removed_line_ids: tuple[str, ...] = ()


def _snapshot_payload(
    snapshot: BillingSnapshot,
) -> tuple[tuple[object, ...], ...]:
    """compare canonical contents independently of delivery metadata and order."""
    return tuple(
        tuple(
            getattr(line, field.name)
            for field in fields(BillingLine)
            if field.name
            not in {
                "lineage",
                "normalized_at",
                "source_lineage_ref",
            }
        )
        for line in sorted(
            snapshot.lines,
            key=lambda row: row.billing_line_id,
        )
    )


def _validate_snapshot_identity(snapshot: BillingSnapshot) -> None:
    expected = billing_snapshot_id(
        snapshot.scope,
        source_version=snapshot.source_version,
    )
    if snapshot.snapshot_id != expected:
        raise ValueError("snapshot identity does not match its scope and source_version")


def apply_billing_snapshot(
    current: BillingSnapshot | None,
    incoming: BillingSnapshot,
    *,
    expected_current_snapshot_id: str | None,
) -> SnapshotReplacement:
    """Replace one scope with a complete, explicitly selected snapshot."""
    if not incoming.is_complete:
        raise ValueError("only a complete snapshot can replace active billing")

    _validate_snapshot_identity(incoming)

    if current is not None:
        if current.scope != incoming.scope:
            raise ValueError("incoming snapshot must have the same billing scope")

        if not current.is_complete:
            raise ValueError("current active snapshot must be complete")

        _validate_snapshot_identity(current)

        if current.snapshot_id == incoming.snapshot_id:
            if _snapshot_payload(current) != _snapshot_payload(incoming):
                raise SnapshotContentConflictError(
                    "same snapshot identity contains conflicting canonical payloads"
                )

            return SnapshotReplacement(
                status=SnapshotApplyStatus.REPLAYED,
                active_snapshot=current,
                previous_snapshot_id=current.snapshot_id,
            )

    actual_head = None if current is None else current.snapshot_id

    if expected_current_snapshot_id != actual_head:
        raise SnapshotHeadChangedError("active snapshot head changed before applying")

    old_ids = set() if current is None else {line.billing_line_id for line in current.lines}
    new_ids = {line.billing_line_id for line in incoming.lines}

    return SnapshotReplacement(
        status=SnapshotApplyStatus.APPLIED,
        active_snapshot=incoming,
        previous_snapshot_id=actual_head,
        removed_line_ids=tuple(sorted(old_ids - new_ids)),
    )
