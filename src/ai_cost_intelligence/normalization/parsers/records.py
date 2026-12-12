"""Outcomes shared by the source parsers, and the record readers they have in common.

A parser gives every record of a file exactly one outcome. An accepted record becomes a
canonical usage observation or billing line. An excluded record is proved to lie outside
the scenario by its own valid fields, so it could never contribute to the scope's figures
and has no effect on completeness. A relevant rejection is a record that lies inside the
scope, or cannot be placed because the fields that decide its scope are missing or
unreadable, and cannot be accepted. A relevant rejection makes its usage source or
billing revision incomplete, whatever the manifest declared.

Parsing is a pure function of the bytes and the declarations passed in. Nothing here
reads files, consults the clock or knows where the scenario directory lives.
"""

import gzip
import json
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from re import fullmatch
from typing import TypeVar

from ai_cost_intelligence.contracts.billing import BillingLine
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import UsageObservation
from ai_cost_intelligence.scenario.declarations import UsageSourceDeclaration
from ai_cost_intelligence.scenario.json_input import (
    At,
    InputError,
    describe,
    parse_json,
    text,
    timestamp,
)

T = TypeVar("T")


class ExclusionReason(StrEnum):
    """Why a record's own valid fields place it outside the scenario."""

    OTHER_PROVIDER = "other_provider"
    OTHER_SERVICE = "other_service"
    OTHER_ACCOUNT = "other_account"
    OUTSIDE_BILLING_PERIOD = "outside_billing_period"
    STOPPED_BEFORE_DISPATCH = "stopped_before_dispatch"


class RejectionReason(StrEnum):
    """Why a record that is, or may be, in scope could not be accepted."""

    UNREADABLE_RECORD = "unreadable_record"
    UNREADABLE_FILE = "unreadable_file"
    INVALID_HEADER = "invalid_header"
    WRONG_COLUMN_COUNT = "wrong_column_count"
    WRONG_RECORD_TYPE = "wrong_record_type"
    UNSUPPORTED_FORMAT_VERSION = "unsupported_format_version"
    MISSING_FIELD = "missing_field"
    INVALID_FIELD = "invalid_field"
    INVALID_QUANTITY = "invalid_quantity"
    PAYER_MISMATCH = "payer_mismatch"
    CURRENCY_MISMATCH = "currency_mismatch"
    MISSING_BILLED_AMOUNT = "missing_billed_amount"
    BILLING_PERIOD_MISMATCH = "billing_period_mismatch"
    MISSING_USAGE_WINDOW = "missing_usage_window"
    USAGE_WINDOW_OUTSIDE_PERIOD = "usage_window_outside_period"
    DUPLICATE_LINE_IDENTITY = "duplicate_line_identity"
    FAILURE_WITHOUT_PROVIDER_REQUEST = "failure_without_provider_request"
    CONTRADICTORY_DISPATCH = "contradictory_dispatch"
    UNSUPPORTED_FAILURE_RECORD = "unsupported_failure_record"
    UNSUPPORTED_CACHED_INVOCATION = "unsupported_cached_invocation"
    INVALID_DELIVERY_MANIFEST = "invalid_delivery_manifest"
    DELIVERY_EXECUTION_MISMATCH = "delivery_execution_mismatch"
    DELIVERY_FILE_MISMATCH = "delivery_file_mismatch"
    DELIVERY_ROW_COUNT_MISMATCH = "delivery_row_count_mismatch"
    DELIVERY_COLUMN_MISMATCH = "delivery_column_mismatch"
    MISSING_NET_COST = "missing_net_cost"
    UNSUPPORTED_DISCOUNT_REPRESENTATION = "unsupported_discount_representation"
    UNSUPPORTED_LINE_ITEM_TYPE = "unsupported_line_item_type"
    UNSUPPORTED_MARKETPLACE_CHARGE = "unsupported_marketplace_charge"
    UNSUPPORTED_ROUTE = "unsupported_route"
    UNSUPPORTED_CALL_TYPE = "unsupported_call_type"
    UNSUPPORTED_STREAMING = "unsupported_streaming"
    UNSUPPORTED_RESPONSE_CACHE_HIT = "unsupported_response_cache_hit"
    INCONSISTENT_TOKEN_COUNTS = "inconsistent_token_counts"


class CostBasis(StrEnum):
    """Which exported cost a delivered revision's billed amounts are.

    `net_unblended_cost` is AWS's after-discount cost. `unblended_cost` is used only when
    the export carries no net-cost column and shows no discount, so discounts the export
    does not show cannot be ruled out.
    """

    NET_UNBLENDED_COST = "net_unblended_cost"
    UNBLENDED_COST = "unblended_cost"


@dataclass(frozen=True, kw_only=True)
class SourceRecord:
    """Where a record came from: its batch, scenario-relative file, locator and hash."""

    batch_id: str
    file: str
    locator: str
    record_hash: str


@dataclass(frozen=True, kw_only=True)
class ExcludedRecord:
    record: SourceRecord
    reason: ExclusionReason
    detail: str


@dataclass(frozen=True, kw_only=True)
class RejectedRecord:
    """A relevant rejection. `field` names the offending field, when one is to blame."""

    record: SourceRecord
    reason: RejectionReason
    field: str | None
    detail: str


@dataclass(frozen=True, kw_only=True)
class UsageParseResult:
    """The outcome of parsing one evidence file of a usage source."""

    source_id: str
    profile: str
    file: str
    observations: tuple[UsageObservation, ...]
    excluded: tuple[ExcludedRecord, ...]
    rejections: tuple[RejectedRecord, ...]

    @property
    def records(self) -> int:
        return len(self.observations) + len(self.excluded) + len(self.rejections)


@dataclass(frozen=True, kw_only=True)
class DeliveryCheck:
    """What a delivered revision's AWS manifest states, and how the delivery compared.

    The stated values are None when the manifest could not be read. Each comparison is
    True when it passed, False when it failed, and None when it could not be made. Every
    failure is also a relevant rejection of the revision. `cost_basis` is None when no
    chunk's columns could be read.
    """

    manifest_file: str
    execution_id: str | None
    export_arn: str | None
    columns: tuple[str, ...] | None
    data_files: tuple[str, ...] | None
    declared_row_count: int | None
    counted_rows: int | None
    cost_basis: CostBasis | None
    execution_matches: bool | None
    files_match: bool | None
    partition_matches: bool | None
    row_count_matches: bool | None
    columns_match: bool | None


@dataclass(frozen=True, kw_only=True)
class BillingParseResult:
    """The outcome of parsing one billing revision's files.

    `snapshot` holds the accepted lines. It is complete only when the revision is declared
    complete and no record was rejected as relevant, so an incomplete revision can never
    replace the active bill. `files` are the revision's evidence files: its chunks in path
    order, then any delivery manifest. `delivery` is present for a delivered revision only.
    """

    revision_id: str
    profile: str
    files: tuple[str, ...]
    snapshot: BillingSnapshot
    excluded: tuple[ExcludedRecord, ...]
    rejections: tuple[RejectedRecord, ...]
    delivery: DeliveryCheck | None = None

    @property
    def lines(self) -> tuple[BillingLine, ...]:
        return self.snapshot.lines

    @property
    def complete(self) -> bool:
        return self.snapshot.is_complete

    @property
    def records(self) -> int:
        return len(self.lines) + len(self.excluded) + len(self.rejections)


def usage_source_complete(
    source: UsageSourceDeclaration, results: Iterable[UsageParseResult]
) -> bool:
    """Whether a usage source is complete: declared complete, with no relevant rejection.

    The results must cover every file the source declares, each exactly once, so a file
    that was never parsed cannot leave the source looking complete.
    """
    rows = tuple(results)
    if any(row.source_id != source.source_id for row in rows):
        raise ValueError(f"every result must belong to usage source {source.source_id!r}")
    if sorted(row.file for row in rows) != sorted(source.files):
        raise ValueError(
            f"results must cover each file of usage source {source.source_id!r} exactly once"
        )
    return source.declared_complete and not any(row.rejections for row in rows)


# --- Outcomes raised while reading one record ------------------------------------------------


class RecordExcluded(Exception):
    def __init__(self, reason: ExclusionReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class RecordRejected(Exception):
    def __init__(self, reason: RejectionReason, field: str | None, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.field = field
        self.detail = detail


def attempt(read: Callable[[], T]) -> T | RecordRejected:
    """Read a field that decides scope, keeping a failure until exclusion has been judged."""
    try:
        return read()
    except RecordRejected as rejected:
        return rejected


def known(value: T | RecordRejected) -> T:
    """The value read by `attempt`, or its rejection raised now."""
    if isinstance(value, RecordRejected):
        raise value
    return value


def exclude_outside_scope(
    scope: BillingScope,
    *,
    account: object,
    event_time: object,
) -> None:
    """Exclude a record whose valid account or event time places it outside the scope.

    Values that failed to read are not evidence and never exclude a record.
    """
    if isinstance(account, str) and account != scope.source_account_id:
        raise RecordExcluded(
            ExclusionReason.OTHER_ACCOUNT,
            f"account {account} is not the scope's source account {scope.source_account_id}",
        )
    if isinstance(event_time, datetime) and not (
        scope.billing_period_start <= event_time < scope.billing_period_end
    ):
        raise RecordExcluded(
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
            f"{event_time.isoformat()} lies outside the billing period",
        )


# --- Field readers ---------------------------------------------------------------------------


def checked(read: Callable[[object, At], T], value: object, field: str) -> T:
    """Apply one of the strict scenario readers, turning its failure into a rejection."""
    try:
        return read(value, At("record", field))
    except InputError as error:
        raise RecordRejected(RejectionReason.INVALID_FIELD, field, error.reason) from None


def account_id(value: object, field: str) -> str:
    account = checked(text, value, field)
    if not fullmatch(r"[0-9]{12}", account):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD, field, f"{account!r} is not a twelve-digit account id"
        )
    return account


def member(record: dict[str, object], path: str) -> object:
    """The value at a dotted path, or None when it, or an object above it, is absent or null."""
    node: object = record
    walked: list[str] = []
    for part in path.split("."):
        if node is None:
            return None
        if not isinstance(node, dict):
            raise RecordRejected(
                RejectionReason.INVALID_FIELD,
                ".".join(walked),
                f"must be a JSON object, not {describe(node)}",
            )
        node = node.get(part)
        walked.append(part)
    return node


def required(record: dict[str, object], path: str) -> object:
    value = member(record, path)
    if value is None:
        raise RecordRejected(RejectionReason.MISSING_FIELD, path, "is required")
    return value


def required_text(record: dict[str, object], path: str) -> str:
    return checked(text, required(record, path), path)


def optional_text(record: dict[str, object], path: str) -> str | None:
    value = member(record, path)
    return None if value is None else checked(text, value, path)


def required_timestamp(record: dict[str, object], path: str) -> datetime:
    return checked(timestamp, required(record, path), path)


def required_account(record: dict[str, object], path: str) -> str:
    return account_id(required(record, path), path)


def optional_account(record: dict[str, object], path: str) -> str | None:
    value = member(record, path)
    return None if value is None else account_id(value, path)


def token_count(record: dict[str, object], path: str) -> int | None:
    """A token count: absent or null is unknown, anything but a non-negative integer is invalid."""
    value = member(record, path)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise RecordRejected(
            RejectionReason.INVALID_QUANTITY,
            path,
            f"must be a non-negative integer token count, not {describe(value)}",
        )
    return value


def string_map(value: object, field: str) -> dict[str, str]:
    if not isinstance(value, dict) or any(not isinstance(v, str) for v in value.values()):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD, field, "must be a JSON object whose values are strings"
        )
    return value


def compact_json(value: dict[str, str]) -> str:
    """Store a string map as compact JSON with sorted keys, so equal maps store equally."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# --- Records and lineage -----------------------------------------------------------------------


# The locator of a rejection that concerns a whole file, because no record could be read.
FILE_LOCATOR = "file"

GZIP_SIGNATURE = b"\x1f\x8b"


class FileUnreadable(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def gzip_content(data: bytes) -> bytes:
    """The decompressed content of a complete, intact gzip file.

    The file must begin with the gzip signature and hold one or more complete gzip
    members, as RFC 1952 allows; their contents are concatenated, and zero bytes after
    the last member are ignored, as gzip tools do. A file that is empty, is not gzip, ends
    before a member is complete, fails a member's CRC or length check, or holds anything
    else after its members raises FileUnreadable. No partial content is ever returned, so
    the records of a damaged file are never read from the part that happens to decompress.
    The details are fixed texts, so a report does not depend on the library's messages.
    """
    if not data.startswith(GZIP_SIGNATURE):
        raise FileUnreadable(
            "the file is not gzip-compressed: it does not begin with the gzip signature"
        )
    try:
        return gzip.decompress(data)
    except EOFError:
        raise FileUnreadable(
            "the gzip stream ends before its end marker, so the file is truncated"
        ) from None
    except (OSError, zlib.error):
        raise FileUnreadable(
            "the gzip stream is corrupt: it fails decompression or its integrity check, "
            "or holds bytes that are not a gzip member"
        ) from None


def record_hash(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def lineage(record: SourceRecord, *, profile: str, as_of: datetime) -> RawLineage:
    return RawLineage(
        raw_batch_id=record.batch_id,
        raw_object_uri=record.file,
        ingested_at=as_of,
        raw_record_locator=record.locator,
        raw_record_hash=record.record_hash,
        source_schema_version=profile,
    )


def json_lines(data: bytes) -> Iterator[tuple[str, bytes]]:
    """Each non-blank line with its `line:N` locator, counting physical lines from 1.

    Lines end at a newline, and a carriage return before it is part of the terminator.
    A line holding only whitespace carries no evidence and is skipped, but still counted.
    """
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    for number, line in enumerate(lines, start=1):
        if line.endswith(b"\r"):
            line = line[:-1]
        if line.strip():
            yield f"line:{number}", line


def require_bedrock_scope(scope: BillingScope) -> None:
    if scope.provider != "aws" or scope.channel != "bedrock":
        raise ValueError("these source profiles require an AWS Bedrock billing scope")


def parse_usage_lines(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    profile: str,
    scope: BillingScope,
    as_of: datetime,
    read: Callable[[dict[str, object], RawLineage], UsageObservation],
) -> UsageParseResult:
    """Parse a JSON Lines usage file, giving every record exactly one outcome."""
    _check_usage_file(source, file=file, profile=profile, scope=scope)

    observations: list[UsageObservation] = []
    excluded: list[ExcludedRecord] = []
    rejections: list[RejectedRecord] = []

    for locator, raw in json_lines(data):
        record = SourceRecord(
            batch_id=source.source_id, file=file, locator=locator, record_hash=record_hash(raw)
        )
        try:
            fields = _json_object(raw)
            observations.append(read(fields, lineage(record, profile=profile, as_of=as_of)))
        except RecordExcluded as outcome:
            excluded.append(
                ExcludedRecord(record=record, reason=outcome.reason, detail=outcome.detail)
            )
        except RecordRejected as outcome:
            rejections.append(
                RejectedRecord(
                    record=record, reason=outcome.reason, field=outcome.field, detail=outcome.detail
                )
            )

    return UsageParseResult(
        source_id=source.source_id,
        profile=profile,
        file=file,
        observations=tuple(observations),
        excluded=tuple(excluded),
        rejections=tuple(rejections),
    )


def unreadable_usage_file(
    data: bytes,
    *,
    source: UsageSourceDeclaration,
    file: str,
    profile: str,
    scope: BillingScope,
    detail: str,
) -> UsageParseResult:
    """The outcome of a usage file none of whose records can be read.

    The whole file becomes one relevant rejection, located at `file` and hashed over the
    file's exact bytes, so the source is incomplete and nothing from the file is accepted.
    """
    _check_usage_file(source, file=file, profile=profile, scope=scope)
    record = SourceRecord(
        batch_id=source.source_id, file=file, locator=FILE_LOCATOR, record_hash=record_hash(data)
    )
    return UsageParseResult(
        source_id=source.source_id,
        profile=profile,
        file=file,
        observations=(),
        excluded=(),
        rejections=(
            RejectedRecord(
                record=record,
                reason=RejectionReason.UNREADABLE_FILE,
                field=None,
                detail=f"{detail}; no record of the file can be read",
            ),
        ),
    )


def _check_usage_file(
    source: UsageSourceDeclaration, *, file: str, profile: str, scope: BillingScope
) -> None:
    if source.profile != profile:
        raise ValueError(f"usage source {source.source_id!r} has profile {source.profile!r}")
    if file not in source.files:
        raise ValueError(f"{file!r} is not a file of usage source {source.source_id!r}")
    require_bedrock_scope(scope)


def _json_object(raw: bytes) -> dict[str, object]:
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RecordRejected(
            RejectionReason.UNREADABLE_RECORD, None, "the line is not valid UTF-8"
        ) from None

    try:
        value = parse_json(decoded)
    except ValueError as error:
        raise RecordRejected(RejectionReason.UNREADABLE_RECORD, None, str(error)) from None

    if not isinstance(value, dict):
        raise RecordRejected(
            RejectionReason.UNREADABLE_RECORD, None, f"must be a JSON object, not {describe(value)}"
        )
    return value
