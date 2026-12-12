"""The delivered CUR 2.0 profile on small synthetic executions built in code.

Each test builds gzip chunks and a Manifest.json the way AWS documents them, and checks
the outcome derived by hand in `tests/expected/cur-delivery.md`, whose line it names. No
chunk or manifest here comes from a real export.
"""

import csv
import gzip
import io
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from ai_cost_intelligence.application.inputs import (
    CUR_DELIVERY_PROFILE,
    BillingRevisionDeclaration,
    RevisionFile,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.billing import BillingStatus, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.normalization.billing_identity import (
    bedrock_billing_line_id,
    billing_snapshot_id,
    delivered_billing_line_id,
)
from ai_cost_intelligence.normalization.parsers import (
    CostBasis,
    ExclusionReason,
    RejectionReason,
    parse_cur_delivery,
)
from ai_cost_intelligence.normalization.parsers.cur import COLUMNS

SCOPE = BillingScope(
    provider="aws",
    channel="bedrock",
    payer_account_id="210987654321",
    source_account_id="123456789012",
    billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
    billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
)
AS_OF = datetime(2026, 11, 20, tzinfo=UTC)
EXECUTION = "0f3c9a2e-5b71-4c1d-9e0a-000000000001"
PARTITION = "BILLING_PERIOD=2026-10"
FOLDER = f"s3://example-bucket/cur/bedrock-cur/data/{PARTITION}/20261015T040000Z-{EXECUTION}"
MANIFEST = "sources/cur/run-1/bedrock-cur-Manifest.json"
NET = "line_item_net_unblended_cost"
NET_COLUMNS = list(COLUMNS)
UNBLENDED_COLUMNS = [name for name in COLUMNS if name not in (NET, "line_item_resource_id")]
CATALOG = load_scenario(demo_scenario_directory()).model_catalog


def _path(n: int) -> str:
    return f"sources/cur/run-1/bedrock-cur-{n:05d}.csv.gz"


def _uri(n: int, folder: str = FOLDER) -> str:
    return f"{folder}/bedrock-cur-{n:05d}.csv.gz"


def _row(**changes: str) -> dict[str, str]:
    """An in-scope, invoiced Bedrock usage row; keyword arguments replace cells."""
    row = {
        "bill_bill_type": "Anniversary",
        "bill_billing_period_start_date": "2026-10-01T00:00:00Z",
        "bill_billing_period_end_date": "2026-11-01T00:00:00Z",
        "bill_invoice_id": "SYN-INV-1",
        "bill_payer_account_id": "210987654321",
        "line_item_usage_account_id": "123456789012",
        "line_item_line_item_type": "Usage",
        "line_item_usage_start_date": "2026-10-01T00:00:00Z",
        "line_item_usage_end_date": "2026-11-01T00:00:00Z",
        "line_item_product_code": "AmazonBedrock",
        "line_item_usage_type": "USE1-SyntheticTextSmall-input-tokens",
        "line_item_operation": "InvokeModel",
        "line_item_resource_id": "",
        "line_item_line_item_description": "Synthetic input tokens",
        "line_item_usage_amount": "1500000",
        "pricing_unit": "tokens",
        "line_item_unblended_rate": "0.0000008",
        "line_item_unblended_cost": "1.20",
        NET: "1.20",
        "line_item_currency_code": "USD",
        "product_region_code": "us-east-1",
        "identity_line_item_id": "line-1",
        "resource_tags": "",
    }
    row.update(changes)
    return row


def _csv(columns: list[str], rows: list[dict[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows([[row.get(name, "") for name in columns] for row in rows])
    return buffer.getvalue().encode("utf-8")


def _chunk(columns: list[str], rows: list[dict[str, str]]) -> bytes:
    return gzip.compress(_csv(columns, rows), mtime=0)


def _manifest(
    columns: list[str],
    uris: list[str],
    row_count: int,
    *,
    execution: str = EXECUTION,
) -> bytes:
    return json.dumps(
        {
            "executionId": execution,
            "exportArn": "arn:aws:bcm-data-exports:us-east-1:210987654321:export/bedrock-cur",
            "columns": [{"name": name, "type": "string"} for name in columns],
            "dataFiles": uris,
            "additionalOutputFiles": [],
            "additionalInfo": {"rowCount": row_count},
        }
    ).encode("utf-8")


def _revision(files: list[RevisionFile], **changes: object) -> BillingRevisionDeclaration:
    values: dict[str, object] = {
        "revision_id": "cur-run-1",
        "profile": CUR_DELIVERY_PROFILE,
        "source_version": EXECUTION,
        "files": tuple(files),
        "declared_complete": True,
        "declared_final": True,
        "supersedes": None,
        "chain_position": 1,
        "snapshot_id": billing_snapshot_id(SCOPE, source_version=EXECUTION),
        "adjusts_final_revision": False,
        "delivery_manifest": MANIFEST,
    }
    values.update(changes)
    return BillingRevisionDeclaration(**values)  # type: ignore[arg-type]


def _parse(
    chunks: list[list[dict[str, str]]],
    *,
    columns: list[str] = NET_COLUMNS,
    manifest: bytes | None = None,
    raw: dict[int, bytes] | None = None,
    uris: list[str] | None = None,
):
    """Parse an execution of the given chunks, numbered from 1, under a matching manifest."""
    declared = uris or [_uri(n) for n in range(1, len(chunks) + 1)]
    files = [RevisionFile(path=_path(n), uri=declared[n - 1]) for n in range(1, len(chunks) + 1)]
    data = {_path(n): _chunk(columns, rows) for n, rows in enumerate(chunks, start=1)}
    data.update({_path(n): content for n, content in (raw or {}).items()})
    rows = sum(len(rows) for rows in chunks)
    return parse_cur_delivery(
        data,
        manifest if manifest is not None else _manifest(columns, declared, rows),
        revision=_revision(files),
        scope=SCOPE,
        currency="USD",
        as_of=AS_OF,
        catalog=CATALOG,
        monetary_unit=Decimal("0.000001"),
    )


def _rejections(result) -> list[tuple[str, str, str, str | None]]:
    return [
        (row.record.file, row.record.locator, row.reason.value, row.field)
        for row in result.rejections
    ]


# --- The identity policy ---------------------------------------------------------------------


def test_delivered_identity_is_scoped_to_execution_and_partition() -> None:
    base = delivered_billing_line_id(
        SCOPE, execution_id=EXECUTION, partition=PARTITION, source_line_item_id="line-1"
    )
    assert base == delivered_billing_line_id(
        SCOPE, execution_id=EXECUTION, partition=PARTITION, source_line_item_id="line-1"
    )
    others = {
        delivered_billing_line_id(
            SCOPE, execution_id="another", partition=PARTITION, source_line_item_id="line-1"
        ),
        delivered_billing_line_id(
            SCOPE,
            execution_id=EXECUTION,
            partition="BILLING_PERIOD=2026-09",
            source_line_item_id="line-1",
        ),
        delivered_billing_line_id(
            SCOPE, execution_id=EXECUTION, partition=PARTITION, source_line_item_id="line-2"
        ),
    }
    assert base not in others and len(others) == 3


@pytest.mark.parametrize(
    "changes",
    [
        {"execution_id": ""},
        {"execution_id": " padded"},
        {"partition": "2026-10"},
        {"partition": "BILLING_PERIOD=2026-13"},
        {"source_line_item_id": ""},
    ],
)
def test_delivered_identity_refuses_unusable_components(changes) -> None:
    values = {"execution_id": EXECUTION, "partition": PARTITION, "source_line_item_id": "line-1"}
    values.update(changes)
    with pytest.raises(ValueError):
        delivered_billing_line_id(SCOPE, **values)


def test_the_grain_identity_still_refuses_source_line_ids() -> None:
    """The delivered policy is separate; the synthetic grain policy is not weakened."""
    for name in ("identity_line_item_id", "provider_line_item_id", "raw_object_uri"):
        with pytest.raises(ValueError, match="not allowed"):
            bedrock_billing_line_id(
                SCOPE,
                line_item_type="Usage",
                currency="USD",
                usage_start=None,
                usage_end=None,
                native_dimensions={name: "x"},
            )


# --- A multi-file execution ------------------------------------------------------------------


def test_one_execution_in_two_chunks_is_one_complete_snapshot() -> None:
    other = _row(line_item_product_code="AmazonS3", identity_line_item_id="s3-1")
    first = [_row(identity_line_item_id=f"a-{n}") for n in range(1, 4)] + [other]
    second = [_row(identity_line_item_id=f"b-{n}") for n in range(1, 4)]
    result = _parse([first, second])

    assert result.complete and result.rejections == ()
    assert len(result.lines) == 6
    assert [(row.record.file, row.record.locator) for row in result.excluded] == [
        (_path(1), "row:4")
    ]
    assert result.excluded[0].reason == ExclusionReason.OTHER_SERVICE
    assert result.files == (_path(1), _path(2), MANIFEST)
    lineage = {
        (line.lineage.raw_object_uri, line.lineage.raw_record_locator) for line in result.lines
    }
    assert lineage == {(_path(c), f"row:{n}") for c in (1, 2) for n in (1, 2, 3)}

    check = result.delivery
    assert check is not None
    assert (check.declared_row_count, check.counted_rows) == (7, 7)
    assert check.cost_basis == CostBasis.NET_UNBLENDED_COST
    assert (
        check.execution_matches,
        check.files_match,
        check.partition_matches,
        check.row_count_matches,
        check.columns_match,
    ) == (True, True, True, True, True)

    line = next(line for line in result.lines if line.provider_line_item_id == "b-2")
    assert line.billing_line_id == delivered_billing_line_id(
        SCOPE, execution_id=EXECUTION, partition=PARTITION, source_line_item_id="b-2"
    )
    assert line.billing_status == BillingStatus.FINAL
    assert line.lineage.source_schema_version == CUR_DELIVERY_PROFILE


def test_the_order_of_declared_files_and_listed_uris_changes_nothing() -> None:
    """W9."""
    chunks = {
        _path(1): _chunk(NET_COLUMNS, [_row(identity_line_item_id="a")]),
        _path(2): _chunk(NET_COLUMNS, [_row(identity_line_item_id="b")]),
    }
    files = [RevisionFile(path=_path(n), uri=_uri(n)) for n in (1, 2)]

    def parse(declared, listed):
        return parse_cur_delivery(
            chunks,
            _manifest(NET_COLUMNS, listed, 2),
            revision=_revision(declared),
            scope=SCOPE,
            currency="USD",
            as_of=AS_OF,
            catalog=CATALOG,
            monetary_unit=Decimal("0.000001"),
        )

    forward = parse(files, [_uri(1), _uri(2)])
    backward = parse(files[::-1], [_uri(2), _uri(1)])
    assert forward.complete and backward.complete
    assert forward.lines == backward.lines


# --- Delivery checks -------------------------------------------------------------------------


def _two_chunks() -> list[list[dict[str, str]]]:
    return [[_row(identity_line_item_id="a")], [_row(identity_line_item_id="b")]]


@pytest.mark.parametrize(
    ("listed", "row_count", "execution", "expected"),
    [
        (  # W10
            [_uri(1), _uri(2), _uri(3)],
            2,
            EXECUTION,
            [("delivery_file_mismatch", "dataFiles")],
        ),
        (  # W11
            [_uri(1)],
            2,
            EXECUTION,
            [("delivery_file_mismatch", "dataFiles")],
        ),
        (  # W12
            [_uri(1), _uri(2), _uri(2)],
            2,
            EXECUTION,
            [("delivery_file_mismatch", "dataFiles")],
        ),
        (
            [_uri(1), _uri(2)],
            3,
            EXECUTION,
            [("delivery_row_count_mismatch", "additionalInfo.rowCount")],
        ),  # W14
        (
            [_uri(1), _uri(2)],
            2,
            "another-execution",
            [("delivery_execution_mismatch", "executionId")],
        ),  # W16
    ],
)
def test_a_delivery_mismatch_is_a_relevant_rejection_at_the_manifest(
    listed, row_count, execution, expected
) -> None:
    result = _parse(
        _two_chunks(), manifest=_manifest(NET_COLUMNS, listed, row_count, execution=execution)
    )
    assert not result.complete
    assert [(r.record.file, r.record.locator) for r in result.rejections] == [
        (MANIFEST, "manifest")
    ] * len(expected)
    assert [(r.reason.value, r.field) for r in result.rejections] == expected
    # The rows themselves are still read and reported.
    assert len(result.lines) == 2


def test_uris_are_matched_whole_never_by_basename() -> None:
    """W13, W22."""
    elsewhere = FOLDER.replace("20261015T040000Z", "20261016T040000Z")
    result = _parse(
        _two_chunks(),
        uris=[_uri(1, elsewhere), _uri(2, elsewhere)],
        manifest=_manifest(NET_COLUMNS, [_uri(1), _uri(2)], 2),
    )
    assert not result.complete
    assert [(r.reason.value, r.field) for r in result.rejections] == [
        ("delivery_file_mismatch", "dataFiles")
    ] * 4
    assert result.delivery is not None and result.delivery.files_match is False


def test_the_row_count_covers_rows_before_scope_is_judged() -> None:
    """W15, W21: the out-of-scope row is excluded, yet it counts."""
    other = _row(line_item_product_code="AmazonS3", identity_line_item_id="s3")
    result = _parse(
        [[_row(identity_line_item_id="a"), other]],
        manifest=_manifest(NET_COLUMNS, [_uri(1)], 1),
    )
    assert [r.reason for r in result.excluded] == [ExclusionReason.OTHER_SERVICE]
    assert _rejections(result) == [
        (MANIFEST, "manifest", "delivery_row_count_mismatch", "additionalInfo.rowCount")
    ]
    assert result.delivery is not None and result.delivery.counted_rows == 2


def test_a_partition_for_another_month_is_a_billing_period_mismatch() -> None:
    """W17."""
    september = FOLDER.replace("2026-10", "2026-09")
    uris = [_uri(1, september), _uri(2, september)]
    result = _parse(_two_chunks(), uris=uris)
    assert [(r.reason.value, r.field) for r in result.rejections] == [
        ("billing_period_mismatch", "dataFiles")
    ] * 2
    assert result.delivery is not None and result.delivery.partition_matches is False


def test_a_truncated_chunk_is_unreadable_and_leaves_the_count_unconfirmed() -> None:
    """W18."""
    whole = _chunk(NET_COLUMNS, [_row(identity_line_item_id="b")])
    result = _parse(_two_chunks(), raw={2: whole[:-12]})
    assert _rejections(result) == [
        (MANIFEST, "manifest", "delivery_row_count_mismatch", "additionalInfo.rowCount"),
        (_path(2), "file", "unreadable_file", None),
    ]
    assert len(result.lines) == 1
    assert result.delivery is not None and result.delivery.counted_rows is None


def test_an_uncompressed_chunk_is_unreadable() -> None:
    result = _parse(_two_chunks(), raw={1: _csv(NET_COLUMNS, [_row(identity_line_item_id="a")])})
    unreadable = [r for r in result.rejections if r.reason == RejectionReason.UNREADABLE_FILE]
    assert [(r.record.file, r.record.locator) for r in unreadable] == [(_path(1), "file")]
    assert "not gzip-compressed" in unreadable[0].detail


def test_a_header_unlike_the_manifest_columns_rejects_its_chunk() -> None:
    """W19."""
    reordered = [NET_COLUMNS[1], NET_COLUMNS[0], *NET_COLUMNS[2:]]
    result = _parse(_two_chunks(), raw={2: _chunk(reordered, [_row(identity_line_item_id="b")])})
    assert _rejections(result) == [(_path(2), "header", "delivery_column_mismatch", None)]
    assert len(result.lines) == 1
    assert result.delivery is not None and result.delivery.columns_match is False


def test_an_unreadable_manifest_leaves_every_chunk_unread() -> None:
    """W20."""
    result = _parse(_two_chunks(), manifest=b"{not json")
    assert _rejections(result) == [
        (MANIFEST, "manifest", "invalid_delivery_manifest", None),
        (_path(1), "file", "invalid_delivery_manifest", None),
        (_path(2), "file", "invalid_delivery_manifest", None),
    ]
    assert result.lines == () and not result.complete
    assert result.delivery is not None and result.delivery.cost_basis is None


@pytest.mark.parametrize(
    ("document", "field"),
    [
        ({"columns": [], "dataFiles": [], "additionalInfo": {"rowCount": 0}}, "executionId"),
        ({"executionId": EXECUTION, "dataFiles": [], "additionalInfo": {"rowCount": 0}}, "columns"),
        (
            {"executionId": EXECUTION, "columns": [{"name": "a"}], "additionalInfo": {}},
            "dataFiles",
        ),
        (
            {"executionId": EXECUTION, "columns": [{"name": "a"}], "dataFiles": []},
            "additionalInfo.rowCount",
        ),
        (
            {
                "executionId": EXECUTION,
                "columns": [{"name": "a"}],
                "dataFiles": [],
                "additionalInfo": {"rowCount": 1.5},
            },
            "additionalInfo.rowCount",
        ),
    ],
)
def test_a_manifest_without_the_fields_it_needs_is_invalid(document, field) -> None:
    result = _parse(_two_chunks(), manifest=json.dumps(document).encode())
    assert (result.rejections[0].reason, result.rejections[0].field) == (
        RejectionReason.INVALID_DELIVERY_MANIFEST,
        field,
    )


def test_an_incomplete_declaration_stays_incomplete_without_rejections() -> None:
    files = [RevisionFile(path=_path(1), uri=_uri(1))]
    result = parse_cur_delivery(
        {_path(1): _chunk(NET_COLUMNS, [_row()])},
        _manifest(NET_COLUMNS, [_uri(1)], 1),
        revision=_revision(files, declared_complete=False),
        scope=SCOPE,
        currency="USD",
        as_of=AS_OF,
        catalog=CATALOG,
        monetary_unit=Decimal("0.000001"),
    )
    assert result.rejections == () and not result.complete


# --- Columns and cost basis ------------------------------------------------------------------


def test_without_net_cost_and_discounts_the_basis_is_unblended() -> None:
    """W27."""
    result = _parse([[_row()]], columns=UNBLENDED_COLUMNS)
    assert result.complete
    (line,) = result.lines
    assert result.delivery is not None
    assert result.delivery.cost_basis == CostBasis.UNBLENDED_COST
    assert line.net_amount == Decimal("1.20")
    assert line.net_unblended_cost is None and line.resource_id is None


def test_with_the_net_cost_column_the_basis_is_net() -> None:
    """W28."""
    result = _parse([[_row(**{NET: "1.08"})]])
    (line,) = result.lines
    assert result.delivery is not None
    assert result.delivery.cost_basis == CostBasis.NET_UNBLENDED_COST
    assert (line.net_amount, line.unblended_cost, line.net_unblended_cost) == (
        Decimal("1.08"),
        Decimal("1.20"),
        Decimal("1.08"),
    )


def test_an_empty_net_cell_is_rejected_without_fallback() -> None:
    """W29."""
    result = _parse([[_row(**{NET: ""})]])
    assert _rejections(result) == [(_path(1), "row:1", "missing_net_cost", NET)]
    assert result.lines == ()


def test_a_missing_required_column_rejects_the_chunk_header() -> None:
    columns = [name for name in UNBLENDED_COLUMNS if name != "identity_line_item_id"]
    result = _parse([[_row()]], columns=columns)
    assert _rejections(result) == [(_path(1), "header", "invalid_header", None)]
    assert "identity_line_item_id" in result.rejections[0].detail


# --- Discounts and unsupported types ---------------------------------------------------------


def _discount(**changes: str) -> dict[str, str]:
    values = {
        "line_item_line_item_type": "Discount",
        "line_item_usage_type": "",
        "line_item_operation": "",
        "line_item_usage_amount": "",
        "pricing_unit": "",
        "line_item_unblended_rate": "",
        "line_item_unblended_cost": "-0.12",
        NET: "0",
        "identity_line_item_id": "discount-1",
    }
    values.update(changes)
    return _row(**values)


def test_a_zero_net_discount_row_is_accepted_with_its_signed_costs_kept() -> None:
    """W30."""
    result = _parse([[_row(**{NET: "1.08"}), _discount()]])
    assert result.complete
    usage, discount = sorted(result.lines, key=lambda line: line.lineage.raw_record_locator or "")
    assert discount.charge_type == ChargeType.DISCOUNT
    assert discount.line_item_type == "Discount"
    assert (discount.net_amount, discount.unblended_cost) == (Decimal(0), Decimal("-0.12"))
    assert usage.net_amount + discount.net_amount == Decimal("1.08")


def test_a_discount_row_with_a_non_zero_net_cost_is_rejected() -> None:
    """W31."""
    result = _parse([[_row(**{NET: "1.08"}), _discount(**{NET: "-0.12"})]])
    assert _rejections(result) == [(_path(1), "row:2", "unsupported_discount_representation", NET)]


def test_a_discount_row_without_net_cost_is_rejected() -> None:
    """W32."""
    result = _parse([[_row(), _discount()]], columns=UNBLENDED_COLUMNS)
    assert _rejections(result) == [
        (_path(1), "row:2", "unsupported_discount_representation", "line_item_line_item_type")
    ]


@pytest.mark.parametrize(("value", "accepted"), [("-0.12", False), ("0", True), ("", True)])
def test_a_discount_column_without_net_cost_must_show_no_discount(value, accepted) -> None:
    """W33."""
    columns = [*UNBLENDED_COLUMNS, "discount_total_discount"]
    result = _parse([[_row(discount_total_discount=value)]], columns=columns)
    if accepted:
        assert result.complete and len(result.lines) == 1
    else:
        assert _rejections(result) == [
            (_path(1), "row:1", "unsupported_discount_representation", "discount_total_discount")
        ]


@pytest.mark.parametrize(
    ("value", "accepted"), [('{"bundled_discount":"-0.1"}', False), ("{}", True)]
)
def test_the_discount_map_column_must_be_empty_without_net_cost(value, accepted) -> None:
    result = _parse([[_row(discount=value)]], columns=[*UNBLENDED_COLUMNS, "discount"])
    assert result.complete is accepted


@pytest.mark.parametrize(
    "line_item_type",
    [
        "DiscountedUsage",
        "RIFee",
        "SavingsPlanCoveredUsage",
        "SavingsPlanNegation",
        "SavingsPlanRecurringFee",
        "SavingsPlanUpfrontFee",
    ],
)
def test_reservation_and_savings_plans_rows_are_rejected(line_item_type) -> None:
    """W34."""
    result = _parse([[_row(line_item_line_item_type=line_item_type)]])
    assert _rejections(result) == [
        (_path(1), "row:1", "unsupported_line_item_type", "line_item_line_item_type")
    ]


# --- Charge classification -------------------------------------------------------------------


def test_both_bedrock_product_codes_are_in_scope() -> None:
    """W35."""
    result = _parse(
        [
            [
                _row(identity_line_item_id="a"),
                _row(line_item_product_code="AmazonBedrockService", identity_line_item_id="b"),
            ]
        ]
    )
    assert result.complete and len(result.lines) == 2


def test_native_types_keep_their_signs_and_classify() -> None:
    """W36, W37."""
    rows = [
        _row(
            line_item_line_item_type="Tax",
            line_item_unblended_cost="0.10",
            identity_line_item_id="t",
            **{NET: "0.10"},
        ),
        _row(
            line_item_line_item_type="Credit",
            line_item_unblended_cost="-0.50",
            identity_line_item_id="c",
            **{NET: "-0.50"},
        ),
        _row(
            line_item_line_item_type="Refund",
            line_item_unblended_cost="-0.20",
            identity_line_item_id="r",
            **{NET: "-0.20"},
        ),
        _row(line_item_line_item_type="SomethingNew", identity_line_item_id="n"),
    ]
    result = _parse([rows])
    by_type = {line.line_item_type: line for line in result.lines}
    assert {name: line.charge_type for name, line in by_type.items()} == {
        "Tax": ChargeType.TAX,
        "Credit": ChargeType.CREDIT,
        "Refund": ChargeType.ADJUSTMENT,
        "SomethingNew": ChargeType.OTHER,
    }
    assert by_type["Credit"].credit_amount == Decimal("-0.50")
    assert by_type["Refund"].net_amount == Decimal("-0.20")


def test_marketplace_bedrock_rows_are_rejected_and_other_marketplace_rows_excluded() -> None:
    """W38."""
    columns = [*NET_COLUMNS, "bill_billing_entity"]
    rows = [
        _row(bill_billing_entity="AWS Marketplace", identity_line_item_id="m"),
        _row(
            bill_billing_entity="AWS Marketplace",
            line_item_product_code="prod-abc123",
            identity_line_item_id="x",
        ),
        _row(bill_billing_entity="AWS", identity_line_item_id="a"),
    ]
    result = _parse([rows], columns=columns)
    assert _rejections(result) == [
        (_path(1), "row:1", "unsupported_marketplace_charge", "bill_billing_entity")
    ]
    assert [r.reason for r in result.excluded] == [ExclusionReason.OTHER_SERVICE]
    assert len(result.lines) == 1


def test_a_non_json_tag_value_is_rejected() -> None:
    result = _parse([[_row(resource_tags="team=a")]])
    assert _rejections(result) == [(_path(1), "row:1", "invalid_field", "resource_tags")]


# --- Repeated identities ---------------------------------------------------------------------


def test_rows_differing_only_by_source_id_are_two_lines() -> None:
    """W39."""
    result = _parse([[_row(identity_line_item_id="p-1"), _row(identity_line_item_id="p-2")]])
    assert result.complete and len(result.lines) == 2
    assert sum(line.net_amount for line in result.lines) == Decimal("2.40")


def test_a_source_id_repeated_across_chunks_rejects_both_rows() -> None:
    """W40."""
    result = _parse([[_row(identity_line_item_id="same")], [_row(identity_line_item_id="same")]])
    assert _rejections(result) == [
        (_path(1), "row:1", "duplicate_line_identity", "identity_line_item_id"),
        (_path(2), "row:1", "duplicate_line_identity", "identity_line_item_id"),
    ]
    assert result.lines == ()
    assert _path(2) in result.rejections[0].detail


def test_a_source_id_shared_with_an_excluded_row_rejects_the_in_scope_row() -> None:
    """W41."""
    other = _row(line_item_product_code="AmazonS3", identity_line_item_id="same")
    result = _parse([[_row(identity_line_item_id="same"), other]])
    assert _rejections(result) == [
        (_path(1), "row:1", "duplicate_line_identity", "identity_line_item_id")
    ]
    assert [r.record.locator for r in result.excluded] == ["row:2"]


def test_an_empty_source_id_is_rejected() -> None:
    result = _parse([[_row(identity_line_item_id="")]])
    assert _rejections(result) == [(_path(1), "row:1", "missing_field", "identity_line_item_id")]
