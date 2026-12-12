"""Financial scopes and versioned collections of canonical billing lines."""

from dataclasses import dataclass
from datetime import datetime

from ai_cost_intelligence.contracts.billing import BillingLine


@dataclass(frozen=True, kw_only=True)
class BillingScope:
    provider: str
    channel: str
    payer_account_id: str
    source_account_id: str
    billing_period_start: datetime
    billing_period_end: datetime

    def __post_init__(self) -> None:
        for name in (
            "provider",
            "channel",
            "payer_account_id",
            "source_account_id",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        for name in ("billing_period_start", "billing_period_end"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware datetime")

        if self.billing_period_end <= self.billing_period_start:
            raise ValueError("billing_period_end must follow billing_period_start")


@dataclass(frozen=True, kw_only=True)
class BillingSnapshot:
    snapshot_id: str
    source_version: str
    scope: BillingScope
    is_complete: bool
    lines: tuple[BillingLine, ...]

    def __post_init__(self) -> None:
        for name in ("snapshot_id", "source_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        if not isinstance(self.scope, BillingScope):
            raise TypeError("scope must be a BillingScope")

        if not isinstance(self.is_complete, bool):
            raise TypeError("is_complete must be a boolean")

        if not isinstance(self.lines, tuple) or any(
            not isinstance(line, BillingLine) for line in self.lines
        ):
            raise ValueError("lines must be a tuple of BillingLine records")

        expected = (
            self.scope.provider,
            self.scope.channel,
            self.scope.source_account_id,
            self.scope.billing_period_start,
            self.scope.billing_period_end,
        )

        for line in self.lines:
            actual = (
                line.provider,
                line.channel,
                line.source_account_id,
                line.billing_period_start,
                line.billing_period_end,
            )
            if actual != expected:
                raise ValueError("billing line does not match snapshot scope")

            if line.export_snapshot_id != self.snapshot_id:
                raise ValueError("billing line export_snapshot_id must match snapshot_id")

        identifiers = [line.billing_line_id for line in self.lines]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("snapshot contains duplicate billing_line_id values")
