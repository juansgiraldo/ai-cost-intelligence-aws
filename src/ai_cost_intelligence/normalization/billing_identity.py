"""Stable billing-scope identities and version-specific snapshot identities."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from re import fullmatch

from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.normalization.identity import stable_id

_NON_GRAIN_FIELDS = frozenset(
    [
        "net_amount",
        "gross_amount",
        "discount_amount",
        "credit_amount",
        "tax_amount",
        "unblended_cost",
        "net_unblended_cost",
        "usage_quantity",
        "line_item_usage_amount",
        "line_item_unblended_cost",
        "line_item_net_unblended_cost",
        "billing_line_id",
        "provider_line_item_id",
        "identity_line_item_id",
        "export_snapshot_id",
        "source_record_id",
        "source_lineage_ref",
        "source_schema_version",
        "raw_record_hash",
        "raw_batch_id",
        "raw_object_uri",
        "raw_object_version",
        "raw_record_locator",
        "billing_status",
        "charge_type",
        "invoice_id",
        "canonical_model_id",
        "model_channel_id",
        "ingested_at",
        "normalized_at",
        "is_complete",
        "source_version",
        "provider",
        "channel",
        "payer_account_id",
        "source_account_id",
        "billing_period_start",
        "billing_period_end",
        "line_item_type",
        "currency",
        "usage_start",
        "usage_end",
    ]
)


def billing_scope_id(scope: BillingScope) -> str:
    """Identify a financial scope independently of export revisions."""
    return stable_id(
        "billing.scope",
        provider=scope.provider,
        channel=scope.channel,
        payer_account_id=scope.payer_account_id,
        source_account_id=scope.source_account_id,
        billing_period_start=scope.billing_period_start.astimezone(UTC).isoformat(
            timespec="microseconds"
        ),
        billing_period_end=scope.billing_period_end.astimezone(UTC).isoformat(
            timespec="microseconds"
        ),
    )


def billing_snapshot_id(
    scope: BillingScope,
    *,
    source_version: str,
) -> str:
    """Identify one immutable export revision within a financial scope."""
    return stable_id(
        "billing.snapshot", billing_scope_id=billing_scope_id(scope), source_version=source_version
    )


def bedrock_billing_line_id(
    scope: BillingScope,
    *,
    line_item_type: str,
    currency: str,
    usage_start: datetime | None,
    usage_end: datetime | None,
    native_dimensions: Mapping[str, str | None],
) -> str:
    """Identify a declared Bedrock CUR billing grain independently of measures."""
    if scope.provider != "aws" or scope.channel != "bedrock":
        raise ValueError("this identity policy requires AWS Bedrock billing")

    if not isinstance(line_item_type, str) or not line_item_type.strip():
        raise ValueError("line_item_type must be a non-empty string")

    if not isinstance(currency, str) or not fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("currency must contain three uppercase ASCII letters")

    if not isinstance(native_dimensions, Mapping):
        raise TypeError("native_dimensions must be a mapping")

    dimensions = dict(native_dimensions)
    for name, value in dimensions.items():
        if not isinstance(name, str) or not name.strip() or name in _NON_GRAIN_FIELDS:
            raise ValueError(f"{name!r} is not allowed in native_dimensions")

        if value is not None and not isinstance(value, str):
            raise ValueError("native dimension values must be strings or None")

    timestamps: dict[str, str | None] = {}

    for timestamp_name, timestamp_value in (("usage_start", usage_start), ("usage_end", usage_end)):
        if timestamp_value is None:
            timestamps[timestamp_name] = None
            continue

        if not isinstance(timestamp_value, datetime) or timestamp_value.utcoffset() is None:
            raise ValueError(f"{timestamp_name} must be a timezone-aware datetime or None")

        timestamps[timestamp_name] = timestamp_value.astimezone(UTC).isoformat(
            timespec="microseconds"
        )

    if usage_start is not None and usage_end is not None and usage_end < usage_start:
        raise ValueError("usage_end must not precede usage_start")

    grain = {
        "line_item_type": line_item_type,
        "currency": currency,
        **timestamps,
        "dimensions": dimensions,
    }

    return stable_id(
        "aws.cur2.billing_line.v1",
        billing_scope_id=billing_scope_id(scope),
        grain=json.dumps(grain, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
    )


_PARTITION = r"BILLING_PERIOD=[0-9]{4}-(0[1-9]|1[0-2])"


def delivered_billing_line_id(
    scope: BillingScope,
    *,
    execution_id: str,
    partition: str,
    source_line_item_id: str,
) -> str:
    """Identify one source row of a delivered CUR 2.0 export execution.

    AWS documents `identity_line_item_id` as unique within a partition, and neither stable
    across reports nor unique across a whole delivery. The identity is therefore scoped to
    the export execution and to the partition, such as `BILLING_PERIOD=2026-10`, in which
    the row was delivered. It identifies a source row, never a charge across revisions: the
    same charge in another execution has a different identity.

    Uniqueness is AWS's statement, not this function's. The caller must confirm that no
    other row of the execution carries the same source id before relying on the identity.
    """
    if scope.provider != "aws" or scope.channel != "bedrock":
        raise ValueError("this identity policy requires AWS Bedrock billing")

    for name, value in (
        ("execution_id", execution_id),
        ("partition", partition),
        ("source_line_item_id", source_line_item_id),
    ):
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")

    if not fullmatch(_PARTITION, partition):
        raise ValueError("partition must have the form BILLING_PERIOD=YYYY-MM")

    return stable_id(
        "aws.cur2.delivered_billing_line.v1",
        billing_scope_id=billing_scope_id(scope),
        execution_id=execution_id,
        partition=partition,
        source_line_item_id=source_line_item_id,
    )
