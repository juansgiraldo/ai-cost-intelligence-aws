"""Parse a synthetic Cost and Usage Report subset into one billing revision's lines.

A revision file covers every service of an account, so rows for other services, accounts
or billing periods are expected and excluded. Each accepted row becomes one billing line
at the CUR grain, and the accepted lines form the revision's billing snapshot.

A line's status comes from its invoice evidence: a row without an invoice id is
provisional, and a row with one takes its revision's invoiced status, which is `adjusted`
when the revision corrects a final bill. The accepted lines are then checked against the
revision's declarations, and a contradiction stops the run as an input error.
"""

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from re import fullmatch

from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.normalization.billing_identity import (
    bedrock_billing_line_id,
    billing_snapshot_id,
)
from ai_cost_intelligence.normalization.parsers.records import (
    BillingParseResult,
    ExcludedRecord,
    ExclusionReason,
    RecordExcluded,
    RecordRejected,
    RejectedRecord,
    RejectionReason,
    SourceRecord,
    account_id,
    attempt,
    checked,
    compact_json,
    known,
    lineage,
    record_hash,
    require_bedrock_scope,
    string_map,
)
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    CUR_BEDROCK_PROFILE,
    BillingRevisionDeclaration,
    check_billing_revision_lines,
)
from ai_cost_intelligence.scenario.json_input import decimal, parse_json, text, timestamp

PROFILE = CUR_BEDROCK_PROFILE
BEDROCK_PRODUCT_CODE = "AmazonBedrock"

COLUMNS = (
    "bill_bill_type",
    "bill_billing_period_start_date",
    "bill_billing_period_end_date",
    "bill_invoice_id",
    "bill_payer_account_id",
    "line_item_usage_account_id",
    "line_item_line_item_type",
    "line_item_usage_start_date",
    "line_item_usage_end_date",
    "line_item_product_code",
    "line_item_usage_type",
    "line_item_operation",
    "line_item_resource_id",
    "line_item_line_item_description",
    "line_item_usage_amount",
    "pricing_unit",
    "line_item_unblended_rate",
    "line_item_unblended_cost",
    "line_item_net_unblended_cost",
    "line_item_currency_code",
    "product_region_code",
    "identity_line_item_id",
    "resource_tags",
)

_USAGE_TYPES = ("Usage", "DiscountedUsage", "SavingsPlanCoveredUsage")

CHARGE_TYPES: dict[str, ChargeType] = {
    **{name: ChargeType.VARIABLE_USAGE for name in _USAGE_TYPES},
    "Fee": ChargeType.FEE,
    "RIFee": ChargeType.FEE,
    "SavingsPlanRecurringFee": ChargeType.FEE,
    "SavingsPlanUpfrontFee": ChargeType.FEE,
    "Tax": ChargeType.TAX,
    "Credit": ChargeType.CREDIT,
    "Refund": ChargeType.ADJUSTMENT,
    "BundledDiscount": ChargeType.DISCOUNT,
    "EdpDiscount": ChargeType.DISCOUNT,
    "PrivateRateDiscount": ChargeType.DISCOUNT,
    "SppDiscount": ChargeType.DISCOUNT,
    "DistributorDiscount": ChargeType.DISCOUNT,
    "SavingsPlanNegation": ChargeType.DISCOUNT,
}

HEADER_LOCATOR = "header"


def charge_type(line_item_type: str, usage_type: str | None) -> ChargeType:
    """Map a native line item type to a charge type; an unlisted type is `other`."""
    mapped = CHARGE_TYPES.get(line_item_type, ChargeType.OTHER)
    if (
        mapped == ChargeType.VARIABLE_USAGE
        and usage_type is not None
        and "ProvisionedThroughput" in usage_type
    ):
        return ChargeType.PROVISIONED_CAPACITY
    return mapped


def parse_cur_revision(
    data: bytes,
    *,
    revision: BillingRevisionDeclaration,
    scope: BillingScope,
    currency: str,
    as_of: datetime,
    catalog: ModelCatalog,
    monetary_unit: Decimal,
) -> BillingParseResult:
    """Parse one billing revision's CSV file into its billing snapshot.

    `as_of` becomes every line's ingestion and normalization time. Usage types resolve to
    canonical models through the catalog, and an unlisted one leaves the model unknown.
    Once the in-scope lines are accepted, they are checked against the revision's
    declarations and the allocation policy's monetary unit. Raises InputError, naming the
    file and row, for the first line that contradicts them.
    """
    if revision.profile != PROFILE:
        raise ValueError(f"revision {revision.revision_id!r} has profile {revision.profile!r}")
    require_bedrock_scope(scope)
    if revision.snapshot_id != billing_snapshot_id(scope, source_version=revision.source_version):
        raise ValueError(f"revision {revision.revision_id!r} does not belong to this scope")

    excluded: list[ExcludedRecord] = []
    rejections: list[tuple[int, RejectedRecord]] = []
    candidates: list[tuple[int, SourceRecord, BillingLine]] = []

    def reference(locator: str, raw: bytes) -> SourceRecord:
        return SourceRecord(
            batch_id=revision.revision_id,
            file=revision.file,
            locator=locator,
            record_hash=record_hash(raw),
        )

    records = _csv_records(data)
    header = next(records, None)
    if header is None:
        problem: str | None = "the file has no header row"
    elif header.problem is not None:
        problem = header.problem
    else:
        problem = _header_problem(header.cells or [])

    if header is None or problem is not None:
        rejections.append(
            (
                0,
                RejectedRecord(
                    record=reference(HEADER_LOCATOR, b"" if header is None else header.raw),
                    reason=RejectionReason.INVALID_HEADER,
                    field=None,
                    detail=f"{problem}; no row of the file can be read",
                ),
            )
        )
    else:
        names = header.cells or []
        for number, row in enumerate(records, start=1):
            record = reference(f"row:{number}", row.raw)
            try:
                if row.problem is not None:
                    raise RecordRejected(RejectionReason.UNREADABLE_RECORD, None, row.problem)
                cells = row.cells or []
                if len(cells) != len(names):
                    raise RecordRejected(
                        RejectionReason.WRONG_COLUMN_COUNT,
                        None,
                        f"the row has {len(cells)} columns, but the header has {len(names)}",
                    )
                line = _line(
                    dict(zip(names, cells, strict=True)),
                    record,
                    revision=revision,
                    scope=scope,
                    currency=currency,
                    as_of=as_of,
                    catalog=catalog,
                )
                candidates.append((number, record, line))
            except RecordExcluded as outcome:
                excluded.append(
                    ExcludedRecord(record=record, reason=outcome.reason, detail=outcome.detail)
                )
            except RecordRejected as outcome:
                rejections.append(
                    (
                        number,
                        RejectedRecord(
                            record=record,
                            reason=outcome.reason,
                            field=outcome.field,
                            detail=outcome.detail,
                        ),
                    )
                )

    # Two rows of one revision with the same grain could be one charge delivered twice or
    # two distinct charges. Neither can be accepted on the evidence alone.
    sharing: dict[str, list[SourceRecord]] = {}
    for _, record, line in candidates:
        sharing.setdefault(line.billing_line_id, []).append(record)

    accepted: list[BillingLine] = []
    for number, record, line in candidates:
        records_sharing = sharing[line.billing_line_id]
        if len(records_sharing) == 1:
            accepted.append(line)
            continue
        others = ", ".join(r.locator for r in records_sharing if r is not record)
        rejections.append(
            (
                number,
                RejectedRecord(
                    record=record,
                    reason=RejectionReason.DUPLICATE_LINE_IDENTITY,
                    field=None,
                    detail=f"the row has the same billing line identity as {others}",
                ),
            )
        )

    check_billing_revision_lines(revision, accepted, monetary_unit=monetary_unit)

    return BillingParseResult(
        revision_id=revision.revision_id,
        profile=PROFILE,
        files=(revision.file,),
        snapshot=BillingSnapshot(
            snapshot_id=revision.snapshot_id,
            source_version=revision.source_version,
            scope=scope,
            is_complete=revision.declared_complete and not rejections,
            lines=tuple(accepted),
        ),
        excluded=tuple(excluded),
        rejections=tuple(row for _, row in sorted(rejections, key=lambda item: item[0])),
    )


# --- Reading CSV records -----------------------------------------------------------------------


@dataclass(frozen=True)
class _CsvRecord:
    """One CSV record with its exact bytes, without the final line terminator."""

    raw: bytes
    cells: list[str] | None
    problem: str | None


def _physical_lines(data: bytes) -> Iterator[bytes]:
    start = 0
    while start < len(data):
        end = data.find(b"\n", start)
        end = len(data) if end == -1 else end + 1
        yield data[start:end]
        start = end


def _without_terminator(raw: bytes) -> bytes:
    if raw.endswith(b"\r\n"):
        return raw[:-2]
    if raw.endswith(b"\n"):
        return raw[:-1]
    return raw


def _csv_records(data: bytes) -> Iterator[_CsvRecord]:
    """Each CSV record in order, including the header. Blank lines are skipped.

    A quoted cell may span lines, so a record's bytes are the physical lines the CSV
    reader consumed for it.
    """
    consumed: list[bytes] = []
    undecodable = False

    def lines() -> Iterator[str]:
        nonlocal undecodable
        for raw in _physical_lines(data):
            consumed.append(raw)
            try:
                yield raw.decode("utf-8")
            except UnicodeDecodeError:
                undecodable = True
                yield raw.decode("utf-8", errors="replace")

    reader = csv.reader(lines(), strict=True)
    while True:
        consumed.clear()
        undecodable = False
        cells: list[str] | None
        problem: str | None = None
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error as error:
            cells, problem = None, f"the record is not valid CSV: {error}"

        if undecodable:
            cells, problem = None, "the record is not valid UTF-8"
        if cells == []:
            continue
        yield _CsvRecord(raw=_without_terminator(b"".join(consumed)), cells=cells, problem=problem)


def _header_problem(names: list[str]) -> str | None:
    for name in names:
        if names.count(name) > 1:
            return f"the header repeats column {name!r}"
    missing = [name for name in COLUMNS if name not in names]
    if missing:
        return f"the header lacks the column(s) {', '.join(missing)}"
    return None


# --- Reading one row ---------------------------------------------------------------------------


def _cell(row: dict[str, str], name: str) -> str | None:
    """A cell's text, or None for an empty cell, which means unknown."""
    value = row[name]
    return None if value == "" else checked(text, value, name)


def _required_cell(row: dict[str, str], name: str) -> str:
    value = _cell(row, name)
    if value is None:
        raise RecordRejected(RejectionReason.MISSING_FIELD, name, "is empty")
    return value


def _cell_timestamp(row: dict[str, str], name: str) -> datetime | None:
    value = row[name]
    return None if value == "" else checked(timestamp, value, name)


def _required_timestamp(row: dict[str, str], name: str) -> datetime:
    value = _cell_timestamp(row, name)
    if value is None:
        raise RecordRejected(RejectionReason.MISSING_FIELD, name, "is empty")
    return value


def _cell_decimal(row: dict[str, str], name: str) -> Decimal | None:
    value = row[name]
    return None if value == "" else checked(decimal, value, name)


def _tags(row: dict[str, str]) -> str | None:
    value = row["resource_tags"]
    if value == "":
        return None
    try:
        tags = parse_json(value)
    except ValueError as error:
        raise RecordRejected(RejectionReason.INVALID_FIELD, "resource_tags", str(error)) from None
    return compact_json(string_map(tags, "resource_tags"))


def _line(
    row: dict[str, str],
    record: SourceRecord,
    *,
    revision: BillingRevisionDeclaration,
    scope: BillingScope,
    currency: str,
    as_of: datetime,
    catalog: ModelCatalog,
) -> BillingLine:
    # Valid scope fields can prove the row out of scope even when others are unreadable.
    product_code = attempt(lambda: _required_cell(row, "line_item_product_code"))
    account = attempt(
        lambda: account_id(
            _required_cell(row, "line_item_usage_account_id"), "line_item_usage_account_id"
        )
    )
    period_start = attempt(lambda: _required_timestamp(row, "bill_billing_period_start_date"))
    period_end = attempt(lambda: _required_timestamp(row, "bill_billing_period_end_date"))

    if isinstance(product_code, str) and product_code != BEDROCK_PRODUCT_CODE:
        raise RecordExcluded(
            ExclusionReason.OTHER_SERVICE, f"product {product_code!r} is not Amazon Bedrock"
        )
    if isinstance(account, str) and account != scope.source_account_id:
        raise RecordExcluded(
            ExclusionReason.OTHER_ACCOUNT,
            f"account {account} is not the scope's source account {scope.source_account_id}",
        )

    known(product_code)
    source_account_id = known(account)
    # A billing period is evidence only as a whole: both ends valid and in order. Only
    # then can it exclude the row, and only when it shares no time with the scope's
    # period. Any other period that differs contradicts the row's own scope.
    billing_period_start = known(period_start)
    billing_period_end = known(period_end)
    if billing_period_end <= billing_period_start:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            "bill_billing_period_end_date",
            "the billing period does not end after it starts",
        )
    if (
        billing_period_end <= scope.billing_period_start
        or billing_period_start >= scope.billing_period_end
    ):
        raise RecordExcluded(
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
            "the row's billing period does not overlap the scope's billing period",
        )
    if (billing_period_start, billing_period_end) != (
        scope.billing_period_start,
        scope.billing_period_end,
    ):
        raise RecordRejected(
            RejectionReason.BILLING_PERIOD_MISMATCH,
            "bill_billing_period_start_date"
            if billing_period_start != scope.billing_period_start
            else "bill_billing_period_end_date",
            "the row's billing period overlaps the scope's billing period without matching it",
        )

    payer = account_id(_required_cell(row, "bill_payer_account_id"), "bill_payer_account_id")
    if payer != scope.payer_account_id:
        raise RecordRejected(
            RejectionReason.PAYER_MISMATCH,
            "bill_payer_account_id",
            f"payer {payer} is not the scope's payer {scope.payer_account_id}",
        )

    line_currency = _required_cell(row, "line_item_currency_code")
    if not fullmatch(r"[A-Z]{3}", line_currency):
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            "line_item_currency_code",
            f"{line_currency!r} is not three uppercase letters",
        )
    if line_currency != currency:
        raise RecordRejected(
            RejectionReason.CURRENCY_MISMATCH,
            "line_item_currency_code",
            f"{line_currency} is not the scenario currency {currency}",
        )

    unblended_cost = _cell_decimal(row, "line_item_unblended_cost")
    net_unblended_cost = _cell_decimal(row, "line_item_net_unblended_cost")
    net_amount = net_unblended_cost if net_unblended_cost is not None else unblended_cost
    if net_amount is None:
        raise RecordRejected(
            RejectionReason.MISSING_BILLED_AMOUNT,
            "line_item_unblended_cost",
            "both line_item_net_unblended_cost and line_item_unblended_cost are empty",
        )

    line_item_type = _required_cell(row, "line_item_line_item_type")
    usage_type = _cell(row, "line_item_usage_type")
    kind = charge_type(line_item_type, usage_type)

    usage_start = _cell_timestamp(row, "line_item_usage_start_date")
    usage_end = _cell_timestamp(row, "line_item_usage_end_date")
    if usage_start is not None and usage_end is not None and usage_end < usage_start:
        raise RecordRejected(
            RejectionReason.INVALID_FIELD,
            "line_item_usage_end_date",
            "the usage window ends before it starts",
        )
    if kind == ChargeType.VARIABLE_USAGE:
        if usage_start is None or usage_end is None:
            raise RecordRejected(
                RejectionReason.MISSING_USAGE_WINDOW,
                "line_item_usage_start_date" if usage_start is None else "line_item_usage_end_date",
                "a usage charge requires its usage window",
            )
        if not (
            scope.billing_period_start <= usage_start < scope.billing_period_end
            and usage_end <= scope.billing_period_end
        ):
            raise RecordRejected(
                RejectionReason.USAGE_WINDOW_OUTSIDE_PERIOD,
                "line_item_usage_start_date",
                "the usage window of a usage charge must lie within its billing period",
            )

    operation = _cell(row, "line_item_operation")
    resource_id = _cell(row, "line_item_resource_id")
    source_region = _cell(row, "product_region_code")
    usage_unit = _cell(row, "pricing_unit")
    invoice_id = _cell(row, "bill_invoice_id")
    usage_quantity = _cell_decimal(row, "line_item_usage_amount")
    provider_line_item_id = _cell(row, "identity_line_item_id")
    tags = _tags(row)

    resolved = None if usage_type is None else catalog.for_billing_usage_type(usage_type)
    model = None if resolved is None else resolved[0]

    billing_line_id = bedrock_billing_line_id(
        scope,
        line_item_type=line_item_type,
        currency=line_currency,
        usage_start=usage_start,
        usage_end=usage_end,
        native_dimensions={
            "product_code": BEDROCK_PRODUCT_CODE,
            "usage_type": usage_type,
            "operation": operation,
            "resource_id": resource_id,
            "source_region": source_region,
            "usage_unit": usage_unit,
        },
    )

    return BillingLine(
        billing_line_id=billing_line_id,
        billing_period_start=billing_period_start,
        billing_period_end=billing_period_end,
        provider="aws",
        channel="bedrock",
        charge_type=kind,
        net_amount=net_amount,
        currency=line_currency,
        billing_status=(
            BillingStatus.PROVISIONAL if invoice_id is None else revision.invoiced_line_status
        ),
        lineage=lineage(record, profile=PROFILE, as_of=as_of),
        normalized_at=as_of,
        export_snapshot_id=revision.snapshot_id,
        usage_start=usage_start,
        usage_end=usage_end,
        source_account_id=source_account_id,
        source_region=source_region,
        resource_id=resource_id,
        operation=operation,
        usage_type=usage_type,
        line_item_type=line_item_type,
        invoice_id=invoice_id,
        provider_line_item_id=provider_line_item_id,
        canonical_model_id=None if model is None else model.canonical_model_id,
        model_channel_id=None if model is None else model.model_channel_id,
        usage_quantity=usage_quantity,
        usage_unit=usage_unit,
        unblended_cost=unblended_cost,
        net_unblended_cost=net_unblended_cost,
        cost_allocation_tags_json=tags,
        credit_amount=net_amount if kind == ChargeType.CREDIT else None,
    )
