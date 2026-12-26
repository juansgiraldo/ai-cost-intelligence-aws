"""Parse one CUR 2.0 data export execution, as AWS delivers it, into one billing revision.

An export execution delivers one or more gzip-compressed CSV chunks and, once every chunk
has been delivered, a `Manifest.json` that lists them. The whole execution is one billing
revision and becomes one billing snapshot. Chunks are never applied on their own.

**The delivery is checked before any row counts.** The manifest must be readable and
must name the revision's execution. Its `dataFiles` must list each declared chunk's full
S3 URI exactly once and nothing else, every listed URI must carry the scope's
`BILLING_PERIOD=YYYY-MM` partition, every chunk's header must equal the manifest's
`columns`, and the number of data records across all chunks must equal its `rowCount`.
The count covers every record, before any is judged excluded or rejected, so it checks
the delivery, not the scope. Each failure is a relevant rejection, so the revision is
incomplete and cannot replace the active bill. A missing chunk file is not judged here:
the loader refuses a scenario that declares a file it does not contain.

**The cost basis is chosen once per revision, from the exported columns.** With the
`line_item_net_unblended_cost` column, each line's billed amount is that net cost, an
empty net cell is a relevant rejection with no fallback, and a discount row is accepted
only when its net cost is exactly zero. Without the column, each line's billed amount is
its unblended cost, and any visible discount evidence in scope, a discount row or a
non-zero discount column, is a relevant rejection. Reservation and Savings Plans rows,
and Bedrock rows billed through AWS Marketplace, are relevant rejections. Every amount
keeps its exported text and sign.

**Each row is identified by AWS's own `identity_line_item_id`**, scoped to the
execution and the chunk's partition. AWS documents that id as unique within a partition
only, so it is checked across every chunk of the execution: when an in-scope row shares
its id with any other row, every in-scope row of that id is rejected. Nothing is
deduplicated or combined.

The CSV form itself is not documented by AWS. The profile assumes that each chunk is
UTF-8 CSV as RFC 4180 describes, with its own header row, that an empty cell is unknown,
and that amounts and timestamps use the same text forms as the synthetic profile. A file
that breaks an assumption produces relevant rejections, never a misread amount.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from re import fullmatch

from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope, BillingSnapshot
from ai_cost_intelligence.normalization.billing_identity import (
    billing_snapshot_id,
    delivered_billing_line_id,
)
from ai_cost_intelligence.normalization.parsers.cur import (
    COLUMNS,
    HEADER_LOCATOR,
    _cell,
    _cell_decimal,
    _cell_timestamp,
    _csv_records,
    _CsvRecord,
    _required_cell,
    _required_timestamp,
    _tags,
)
from ai_cost_intelligence.normalization.parsers.records import (
    FILE_LOCATOR,
    BillingParseResult,
    CostBasis,
    DeliveryCheck,
    ExcludedRecord,
    ExclusionReason,
    FileUnreadable,
    RecordExcluded,
    RecordRejected,
    RejectedRecord,
    RejectionReason,
    SourceRecord,
    account_id,
    attempt,
    checked,
    gzip_content,
    known,
    lineage,
    record_hash,
    require_bedrock_scope,
)
from ai_cost_intelligence.scenario.catalog import ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    CUR_DELIVERY_PROFILE,
    BillingRevisionDeclaration,
    check_billing_revision_lines,
)
from ai_cost_intelligence.scenario.json_input import decimal, parse_json

PROFILE = CUR_DELIVERY_PROFILE

# AWS's own Bedrock cost queries select both product codes.
BEDROCK_PRODUCT_CODES = ("AmazonBedrock", "AmazonBedrockService")
MARKETPLACE_BILLING_ENTITY = "AWS Marketplace"

NET_COST = "line_item_net_unblended_cost"
UNBLENDED_COST = "line_item_unblended_cost"
SOURCE_ID = "identity_line_item_id"
RESOURCE_ID = "line_item_resource_id"
BILLING_ENTITY = "bill_billing_entity"

# The synthetic profile's columns, less the two that table configurations or the
# account's discounts decide. Every other exported column is optional and, when absent,
# simply unknown: an export's columns are whatever its query selects.
REQUIRED_COLUMNS = tuple(name for name in COLUMNS if name not in (RESOURCE_ID, NET_COST))

DISCOUNT_TYPES = (
    "Discount",
    "BundledDiscount",
    "EdpDiscount",
    "PrivateRateDiscount",
    "SppDiscount",
    "DistributorDiscount",
)

# Their amounts depend on amortization columns, and no Bedrock evidence for them exists.
UNSUPPORTED_TYPES = (
    "DiscountedUsage",
    "RIFee",
    "SavingsPlanCoveredUsage",
    "SavingsPlanNegation",
    "SavingsPlanRecurringFee",
    "SavingsPlanUpfrontFee",
)

CHARGE_TYPES: dict[str, ChargeType] = {
    "Usage": ChargeType.VARIABLE_USAGE,
    "Fee": ChargeType.FEE,
    "Tax": ChargeType.TAX,
    "Credit": ChargeType.CREDIT,
    "Refund": ChargeType.ADJUSTMENT,
    **{name: ChargeType.DISCOUNT for name in DISCOUNT_TYPES},
}

MANIFEST_LOCATOR = "manifest"
PARTITION_PREFIX = "BILLING_PERIOD="


def charge_type(line_item_type: str, usage_type: str | None) -> ChargeType:
    """Map a supported native line item type to a charge type; an unlisted one is `other`."""
    mapped = CHARGE_TYPES.get(line_item_type, ChargeType.OTHER)
    if (
        mapped == ChargeType.VARIABLE_USAGE
        and usage_type is not None
        and "ProvisionedThroughput" in usage_type
    ):
        return ChargeType.PROVISIONED_CAPACITY
    return mapped


def is_discount_column(name: str) -> bool:
    """Whether a column is one of CUR 2.0's discount columns."""
    return name == "discount" or name.startswith("discount_")


def expected_partition(scope: BillingScope) -> str:
    """The `BILLING_PERIOD=YYYY-MM` partition of the scope's billing month."""
    return f"{PARTITION_PREFIX}{scope.billing_period_start.astimezone(UTC):%Y-%m}"


def uri_partition(uri: str) -> str | None:
    """The one `BILLING_PERIOD=YYYY-MM` folder of an S3 URI, or None without exactly one."""
    folders = [part for part in uri.split("/")[:-1] if part.startswith(PARTITION_PREFIX)]
    if len(folders) != 1 or not fullmatch(r"BILLING_PERIOD=[0-9]{4}-(0[1-9]|1[0-2])", folders[0]):
        return None
    return folders[0]


# --- The delivery manifest -----------------------------------------------------------------


@dataclass(frozen=True)
class DeliveryManifest:
    """The fields of an execution's Manifest.json that this profile reads."""

    execution_id: str
    export_arn: str | None
    columns: tuple[str, ...]
    data_files: tuple[str, ...]
    row_count: int


class DeliveryManifestUnreadable(Exception):
    """The manifest cannot be read. `field` names the field at fault, or is None when the
    document as a whole cannot be read."""

    def __init__(self, field: str | None, detail: str) -> None:
        super().__init__(detail)
        self.field = field
        self.detail = detail


def read_delivery_manifest(data: bytes) -> DeliveryManifest:
    """The fields of a Manifest.json this profile reads. Other fields are ignored."""
    try:
        value = parse_json(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise DeliveryManifestUnreadable(None, "the manifest is not valid UTF-8") from None
    except ValueError as error:
        raise DeliveryManifestUnreadable(None, f"the manifest is not valid JSON: {error}") from None
    if not isinstance(value, dict):
        raise DeliveryManifestUnreadable(None, "the manifest is not a JSON object")

    def string(name: str, item: object) -> str:
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise DeliveryManifestUnreadable(
                name, "must be a non-empty string without surrounding space"
            )
        return item

    if "executionId" not in value:
        raise DeliveryManifestUnreadable("executionId", "is required")
    execution_id = string("executionId", value["executionId"])

    export_arn = value.get("exportArn")
    if export_arn is not None:
        export_arn = string("exportArn", export_arn)

    columns = value.get("columns")
    if not isinstance(columns, list) or not columns:
        raise DeliveryManifestUnreadable("columns", "must be a non-empty list")
    names = []
    for index, column in enumerate(columns):
        if not isinstance(column, dict) or "name" not in column:
            raise DeliveryManifestUnreadable(f"columns[{index}]", "must be an object with a name")
        names.append(string(f"columns[{index}].name", column["name"]))

    data_files = value.get("dataFiles")
    if not isinstance(data_files, list):
        raise DeliveryManifestUnreadable("dataFiles", "must be a list")
    uris = [string(f"dataFiles[{index}]", uri) for index, uri in enumerate(data_files)]

    info = value.get("additionalInfo")
    row_count = info.get("rowCount") if isinstance(info, dict) else None
    if type(row_count) is not int or row_count < 0:
        raise DeliveryManifestUnreadable(
            "additionalInfo.rowCount", "must be a non-negative integer"
        )

    return DeliveryManifest(
        execution_id=execution_id,
        export_arn=export_arn,
        columns=tuple(names),
        data_files=tuple(uris),
        row_count=row_count,
    )


# --- Parsing an execution ------------------------------------------------------------------


def parse_cur_delivery(
    chunks: Mapping[str, bytes],
    manifest: bytes,
    *,
    revision: BillingRevisionDeclaration,
    scope: BillingScope,
    currency: str,
    as_of: datetime,
    catalog: ModelCatalog,
    monetary_unit: Decimal,
) -> BillingParseResult:
    """Parse one export execution's chunks and manifest into its billing snapshot.

    `chunks` maps each declared chunk path to its exact bytes, and `manifest` holds the
    delivery manifest's bytes. `as_of` becomes every line's ingestion and normalization
    time. Once the in-scope lines are accepted, they are checked against the revision's
    declarations and the allocation policy's monetary unit. Raises InputError, naming the
    file and row, for the first line that contradicts them.
    """
    if revision.profile != PROFILE:
        raise ValueError(f"revision {revision.revision_id!r} has profile {revision.profile!r}")
    require_bedrock_scope(scope)
    if revision.snapshot_id != billing_snapshot_id(scope, source_version=revision.source_version):
        raise ValueError(f"revision {revision.revision_id!r} does not belong to this scope")
    if revision.delivery_manifest is None:
        raise ValueError(f"revision {revision.revision_id!r} declares no delivery manifest")
    if sorted(chunks) != sorted(row.path for row in revision.files):
        raise ValueError(f"chunks must cover each file of revision {revision.revision_id!r}")

    return _Execution(revision, scope, currency, as_of, catalog).parse(
        chunks, manifest, monetary_unit
    )


class _Execution:
    """The state of parsing one execution: outcomes in order, and every row's source id."""

    def __init__(
        self,
        revision: BillingRevisionDeclaration,
        scope: BillingScope,
        currency: str,
        as_of: datetime,
        catalog: ModelCatalog,
    ) -> None:
        self.revision = revision
        self.scope = scope
        self.currency = currency
        self.as_of = as_of
        self.catalog = catalog
        self.excluded: list[ExcludedRecord] = []
        self.rejections: list[tuple[tuple[int, int, int], RejectedRecord]] = []
        self.candidates: list[tuple[tuple[int, int, int], SourceRecord, BillingLine]] = []
        self.source_ids: dict[str, list[SourceRecord]] = {}

    def record(self, file: str, locator: str, raw: bytes) -> SourceRecord:
        return SourceRecord(
            batch_id=self.revision.revision_id,
            file=file,
            locator=locator,
            record_hash=record_hash(raw),
        )

    def reject(
        self,
        order: tuple[int, int, int],
        record: SourceRecord,
        reason: RejectionReason,
        field: str | None,
        detail: str,
    ) -> None:
        self.rejections.append(
            (order, RejectedRecord(record=record, reason=reason, field=field, detail=detail))
        )

    def parse(
        self, chunks: Mapping[str, bytes], manifest_bytes: bytes, monetary_unit: Decimal
    ) -> BillingParseResult:
        revision = self.revision
        manifest_file = revision.delivery_manifest or ""
        at_manifest = self.record(manifest_file, MANIFEST_LOCATOR, manifest_bytes)
        paths = sorted(chunks)
        uris = {row.path: row.uri or "" for row in revision.files}
        steps = count()

        def manifest_problem(reason: RejectionReason, field: str | None, detail: str) -> None:
            self.reject((0, next(steps), 0), at_manifest, reason, field, detail)

        try:
            manifest = read_delivery_manifest(manifest_bytes)
        except DeliveryManifestUnreadable as error:
            manifest_problem(
                RejectionReason.INVALID_DELIVERY_MANIFEST,
                error.field,
                f"{error.detail}; the delivery cannot be checked",
            )
            for index, path in enumerate(paths, start=1):
                self.reject(
                    (index, 0, 0),
                    self.record(path, FILE_LOCATOR, chunks[path]),
                    RejectionReason.INVALID_DELIVERY_MANIFEST,
                    None,
                    "the chunk was not read, because its delivery manifest cannot be read",
                )
            return self.result(paths, _unchecked(manifest_file), monetary_unit)

        # The execution.
        execution_matches = manifest.execution_id == revision.source_version
        if not execution_matches:
            manifest_problem(
                RejectionReason.DELIVERY_EXECUTION_MISMATCH,
                "executionId",
                f"the manifest describes execution {manifest.execution_id!r}, but the revision "
                f"declares source version {revision.source_version!r}",
            )

        # The files: each listed URI exactly once, matched one to one with a declared chunk.
        files_match = True
        seen: set[str] = set()
        for uri in manifest.data_files:
            if uri in seen:
                continue
            seen.add(uri)
            listed = manifest.data_files.count(uri)
            if listed > 1:
                files_match = False
                manifest_problem(
                    RejectionReason.DELIVERY_FILE_MISMATCH,
                    "dataFiles",
                    f"the manifest lists {uri} {listed} times",
                )
        declared = {uri: path for path, uri in uris.items()}
        for uri in sorted(seen - declared.keys(), key=manifest.data_files.index):
            files_match = False
            manifest_problem(
                RejectionReason.DELIVERY_FILE_MISMATCH,
                "dataFiles",
                f"the manifest lists {uri}, but the scenario declares no chunk for it, so the "
                "delivery is incomplete",
            )
        for path in paths:
            if uris[path] not in seen:
                files_match = False
                manifest_problem(
                    RejectionReason.DELIVERY_FILE_MISMATCH,
                    "dataFiles",
                    f"the scenario declares {path} as {uris[path]}, which the manifest does not "
                    "list",
                )

        # The partition: every listed file must belong to the scope's billing month.
        expected = expected_partition(self.scope)
        partition_matches = True
        for uri in sorted(seen, key=manifest.data_files.index):
            found = uri_partition(uri)
            if found == expected:
                continue
            partition_matches = False
            manifest_problem(
                RejectionReason.BILLING_PERIOD_MISMATCH
                if found is not None
                else RejectionReason.DELIVERY_FILE_MISMATCH,
                "dataFiles",
                f"{uri} is in partition {found}, not {expected}"
                if found is not None
                else f"{uri} has no {PARTITION_PREFIX}YYYY-MM partition folder",
            )

        # The chunks, in path order.
        basis = (
            CostBasis.NET_UNBLENDED_COST
            if NET_COST in manifest.columns
            else CostBasis.UNBLENDED_COST
        )
        counted: int | None = 0
        columns_match = True
        for index, path in enumerate(paths, start=1):
            rows, header_matches = self.chunk(
                index, path, chunks[path], uris[path], manifest.columns, basis
            )
            columns_match = columns_match and header_matches
            counted = None if counted is None or rows is None else counted + rows

        # The rows, counted before any was judged.
        if counted is None:
            row_count_matches: bool | None = None
            manifest_problem(
                RejectionReason.DELIVERY_ROW_COUNT_MISMATCH,
                "additionalInfo.rowCount",
                f"the manifest states {manifest.row_count} rows, but a chunk cannot be read, so "
                "the count cannot be confirmed",
            )
        else:
            row_count_matches = counted == manifest.row_count
            if not row_count_matches:
                manifest_problem(
                    RejectionReason.DELIVERY_ROW_COUNT_MISMATCH,
                    "additionalInfo.rowCount",
                    f"the manifest states {manifest.row_count} rows, but the chunks hold "
                    f"{counted} data records",
                )

        check = DeliveryCheck(
            manifest_file=manifest_file,
            execution_id=manifest.execution_id,
            export_arn=manifest.export_arn,
            columns=manifest.columns,
            data_files=manifest.data_files,
            declared_row_count=manifest.row_count,
            counted_rows=counted,
            cost_basis=basis,
            execution_matches=execution_matches,
            files_match=files_match,
            partition_matches=partition_matches,
            row_count_matches=row_count_matches,
            columns_match=columns_match,
        )
        return self.result(paths, check, monetary_unit)

    def chunk(
        self,
        index: int,
        path: str,
        data: bytes,
        uri: str,
        columns: tuple[str, ...],
        basis: CostBasis,
    ) -> tuple[int | None, bool]:
        """Read one chunk. Returns its number of data records, None when it cannot be
        decompressed, and whether its header equals the manifest's columns."""
        try:
            content = gzip_content(data)
        except FileUnreadable as error:
            self.reject(
                (index, 0, 0),
                self.record(path, FILE_LOCATOR, data),
                RejectionReason.UNREADABLE_FILE,
                None,
                f"{error.detail}; no row of the chunk can be read",
            )
            return None, False

        records = list(_csv_records(content))
        if not records:
            self.reject(
                (index, 0, 0),
                self.record(path, HEADER_LOCATOR, b""),
                RejectionReason.INVALID_HEADER,
                None,
                "the chunk has no header row, contrary to the assumed CSV form; no row of the "
                "chunk can be read",
            )
            return 0, False

        header, rows = records[0], records[1:]
        at_header = self.record(path, HEADER_LOCATOR, header.raw)
        names = header.cells or []
        if header.problem is not None:
            problem: str | None = f"{header.problem}, contrary to the assumed CSV form"
        elif tuple(names) != columns:
            self.reject(
                (index, 0, 0),
                at_header,
                RejectionReason.DELIVERY_COLUMN_MISMATCH,
                None,
                "the header differs from the manifest's columns; no row of the chunk is read",
            )
            return len(rows), False
        else:
            problem = _header_problem(names)
        if problem is not None:
            self.reject(
                (index, 0, 0),
                at_header,
                RejectionReason.INVALID_HEADER,
                None,
                f"{problem}; no row of the chunk can be read",
            )
            return len(rows), header.problem is None

        partition = uri_partition(uri)
        for number, row in enumerate(rows, start=1):
            self.row(index, number, path, row, names, partition, basis)
        return len(rows), True

    def row(
        self,
        index: int,
        number: int,
        path: str,
        row: _CsvRecord,
        names: list[str],
        partition: str | None,
        basis: CostBasis,
    ) -> None:
        record = self.record(path, f"row:{number}", row.raw)
        order = (index, number, 0)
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
            values = dict(zip(names, cells, strict=True))
            if values[SOURCE_ID] != "":
                self.source_ids.setdefault(values[SOURCE_ID], []).append(record)
            line = self.line(values, record, partition, basis)
            self.candidates.append((order, record, line))
        except RecordExcluded as outcome:
            self.excluded.append(
                ExcludedRecord(record=record, reason=outcome.reason, detail=outcome.detail)
            )
        except RecordRejected as outcome:
            self.reject(order, record, outcome.reason, outcome.field, outcome.detail)

    def line(
        self,
        row: dict[str, str],
        record: SourceRecord,
        partition: str | None,
        basis: CostBasis,
    ) -> BillingLine:
        scope = self.scope
        revision = self.revision

        # Valid scope fields can prove the row out of scope even when others are unreadable.
        product_code = attempt(lambda: _required_cell(row, "line_item_product_code"))
        account = attempt(
            lambda: account_id(
                _required_cell(row, "line_item_usage_account_id"), "line_item_usage_account_id"
            )
        )
        period_start = attempt(lambda: _required_timestamp(row, "bill_billing_period_start_date"))
        period_end = attempt(lambda: _required_timestamp(row, "bill_billing_period_end_date"))

        if isinstance(product_code, str) and product_code not in BEDROCK_PRODUCT_CODES:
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

        if _optional_cell(row, BILLING_ENTITY) == MARKETPLACE_BILLING_ENTITY:
            raise RecordRejected(
                RejectionReason.UNSUPPORTED_MARKETPLACE_CHARGE,
                BILLING_ENTITY,
                "a Bedrock charge billed through AWS Marketplace; the shape of such rows is "
                "undocumented",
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
        if line_currency != self.currency:
            raise RecordRejected(
                RejectionReason.CURRENCY_MISMATCH,
                "line_item_currency_code",
                f"{line_currency} is not the scenario currency {self.currency}",
            )

        line_item_type = _required_cell(row, "line_item_line_item_type")
        if line_item_type in UNSUPPORTED_TYPES:
            raise RecordRejected(
                RejectionReason.UNSUPPORTED_LINE_ITEM_TYPE,
                "line_item_line_item_type",
                f"{line_item_type} rows depend on reservation or Savings Plans amortization, "
                "which this profile does not read",
            )
        discount_row = line_item_type in DISCOUNT_TYPES

        unblended_cost = _cell_decimal(row, UNBLENDED_COST)
        net_unblended_cost: Decimal | None = None
        if basis == CostBasis.NET_UNBLENDED_COST:
            net_unblended_cost = _cell_decimal(row, NET_COST)
            if net_unblended_cost is None:
                raise RecordRejected(
                    RejectionReason.MISSING_NET_COST,
                    NET_COST,
                    "is empty although the export has the column; this profile neither falls "
                    "back to the unblended cost nor assumes zero",
                )
            if discount_row and net_unblended_cost != 0:
                raise RecordRejected(
                    RejectionReason.UNSUPPORTED_DISCOUNT_REPRESENTATION,
                    NET_COST,
                    f"a {line_item_type} row with a non-zero net cost; whether its discount is "
                    "already in other rows' net cost is undocumented",
                )
            net_amount = net_unblended_cost
        else:
            if discount_row:
                raise RecordRejected(
                    RejectionReason.UNSUPPORTED_DISCOUNT_REPRESENTATION,
                    "line_item_line_item_type",
                    f"a {line_item_type} row in an export without {NET_COST}; how it relates "
                    "to the unblended costs is undocumented",
                )
            for name in row:
                if is_discount_column(name):
                    _require_no_discount(row, name)
            if unblended_cost is None:
                raise RecordRejected(
                    RejectionReason.MISSING_BILLED_AMOUNT,
                    UNBLENDED_COST,
                    f"is empty, and the export has no {NET_COST} column",
                )
            net_amount = unblended_cost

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
                    "line_item_usage_start_date"
                    if usage_start is None
                    else "line_item_usage_end_date",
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

        source_line_item_id = _cell(row, SOURCE_ID)
        if source_line_item_id is None:
            raise RecordRejected(
                RejectionReason.MISSING_FIELD,
                SOURCE_ID,
                "is empty; a delivered row is identified by AWS's line item id",
            )
        if partition is None:
            raise RecordRejected(
                RejectionReason.DELIVERY_FILE_MISMATCH,
                None,
                f"the chunk's S3 URI has no {PARTITION_PREFIX}YYYY-MM partition folder, so the "
                "row cannot be identified",
            )

        operation = _cell(row, "line_item_operation")
        resource_id = _optional_cell(row, RESOURCE_ID)
        source_region = _cell(row, "product_region_code")
        usage_unit = _cell(row, "pricing_unit")
        invoice_id = _cell(row, "bill_invoice_id")
        usage_quantity = _cell_decimal(row, "line_item_usage_amount")
        tags = _tags(row)

        resolved = None if usage_type is None else self.catalog.for_billing_usage_type(usage_type)
        model = None if resolved is None else resolved[0]

        return BillingLine(
            billing_line_id=delivered_billing_line_id(
                scope,
                execution_id=revision.source_version,
                partition=partition,
                source_line_item_id=source_line_item_id,
            ),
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
            lineage=lineage(record, profile=PROFILE, as_of=self.as_of),
            normalized_at=self.as_of,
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
            provider_line_item_id=source_line_item_id,
            canonical_model_id=None if model is None else model.canonical_model_id,
            model_channel_id=None if model is None else model.model_channel_id,
            usage_quantity=usage_quantity,
            usage_unit=usage_unit,
            unblended_cost=unblended_cost,
            net_unblended_cost=net_unblended_cost,
            cost_allocation_tags_json=tags,
            credit_amount=net_amount if kind == ChargeType.CREDIT else None,
        )

    def result(
        self, paths: list[str], check: DeliveryCheck, monetary_unit: Decimal
    ) -> BillingParseResult:
        revision = self.revision

        # AWS's id is unique only within a partition, so it is confirmed across the whole
        # execution. A shared id leaves every in-scope row of it unidentified.
        accepted: list[BillingLine] = []
        for order, record, line in self.candidates:
            sharing = self.source_ids[line.provider_line_item_id or ""]
            if len(sharing) == 1:
                accepted.append(line)
                continue
            others = ", ".join(f"{r.file} {r.locator}" for r in sharing if r is not record)
            self.reject(
                order,
                record,
                RejectionReason.DUPLICATE_LINE_IDENTITY,
                SOURCE_ID,
                f"the row shares its {SOURCE_ID} with {others}; nothing is deduplicated or "
                "combined",
            )

        check_billing_revision_lines(revision, accepted, monetary_unit=monetary_unit)

        rejections = tuple(row for _, row in sorted(self.rejections, key=lambda item: item[0]))
        return BillingParseResult(
            revision_id=revision.revision_id,
            profile=PROFILE,
            files=(*paths, revision.delivery_manifest or ""),
            snapshot=BillingSnapshot(
                snapshot_id=revision.snapshot_id,
                source_version=revision.source_version,
                scope=self.scope,
                is_complete=revision.declared_complete and not rejections,
                lines=tuple(accepted),
            ),
            excluded=tuple(self.excluded),
            rejections=rejections,
            delivery=check,
        )


def _unchecked(manifest_file: str) -> DeliveryCheck:
    return DeliveryCheck(
        manifest_file=manifest_file,
        execution_id=None,
        export_arn=None,
        columns=None,
        data_files=None,
        declared_row_count=None,
        counted_rows=None,
        cost_basis=None,
        execution_matches=None,
        files_match=None,
        partition_matches=None,
        row_count_matches=None,
        columns_match=None,
    )


def _header_problem(names: list[str]) -> str | None:
    for name in names:
        if names.count(name) > 1:
            return f"the header repeats column {name!r}"
    missing = [name for name in REQUIRED_COLUMNS if name not in names]
    if missing:
        return f"the header lacks the required column(s) {', '.join(missing)}"
    return None


def _optional_cell(row: dict[str, str], name: str) -> str | None:
    """A cell of a column the export may not carry; absent and empty are both unknown."""
    return _cell(row, name) if name in row else None


def _require_no_discount(row: dict[str, str], name: str) -> None:
    """Reject visible discount evidence in a discount column of an export without net cost.

    An empty cell shows nothing. A scalar column must read as zero. The `discount` map
    column must be empty or an empty JSON object, because its CSV form is undocumented.
    """
    value = row[name]
    if value == "":
        return
    if name == "discount":
        try:
            empty = parse_json(value) == {}
        except ValueError:
            empty = False
        if empty:
            return
        detail = "holds discount detail, whose CSV form is undocumented"
    else:
        if checked(decimal, value, name) == 0:
            return
        detail = f"holds the non-zero discount {value}"
    raise RecordRejected(
        RejectionReason.UNSUPPORTED_DISCOUNT_REPRESENTATION,
        name,
        f"{detail}, in an export without {NET_COST}; the unblended cost is then not the "
        "amount paid",
    )
