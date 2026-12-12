"""Parse the synthetic CUR subset into one billing revision's lines and snapshot."""

import csv
import io
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    BillingRevisionDeclaration,
    InputError,
    RevisionFile,
    ScenarioInputs,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.billing import BillingStatus, ChargeType
from ai_cost_intelligence.normalization.billing_identity import (
    bedrock_billing_line_id,
    billing_snapshot_id,
)
from ai_cost_intelligence.normalization.parsers import (
    BillingParseResult,
    ExclusionReason,
    RejectionReason,
    parse_cur_revision,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import (
    SnapshotApplyStatus,
    apply_billing_snapshot,
)

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
PROFILE = "synthetic-cur2-bedrock/v1"
PROVISIONAL = "cur-2026-10-provisional"
FINAL = "cur-2026-10-final"
AS_OF = datetime(2026, 11, 5, tzinfo=UTC)
OCT_1 = datetime(2026, 10, 1, tzinfo=UTC)
NOV_1 = datetime(2026, 11, 1, tzinfo=UTC)

# The final bill's small-model input row, the base for rows altered by the tests below.
ROW = {
    "bill_bill_type": "Anniversary",
    "bill_billing_period_start_date": "2026-10-01T00:00:00Z",
    "bill_billing_period_end_date": "2026-11-01T00:00:00Z",
    "bill_invoice_id": "SYN-INV-2026-10-0001",
    "bill_payer_account_id": "210987654321",
    "line_item_usage_account_id": "123456789012",
    "line_item_line_item_type": "Usage",
    "line_item_usage_start_date": "2026-10-01T00:00:00Z",
    "line_item_usage_end_date": "2026-11-01T00:00:00Z",
    "line_item_product_code": "AmazonBedrock",
    "line_item_usage_type": "USE1-SyntheticTextSmall-input-tokens",
    "line_item_operation": "InvokeModel",
    "line_item_resource_id": "",
    "line_item_line_item_description": "Synthetic text small input tokens",
    "line_item_usage_amount": "990000",
    "pricing_unit": "tokens",
    "line_item_unblended_rate": "0.0000008000",
    "line_item_unblended_cost": "0.7920000000",
    "line_item_net_unblended_cost": "",
    "line_item_currency_code": "USD",
    "product_region_code": "us-east-1",
    "identity_line_item_id": "syn-f-0001",
    "resource_tags": "",
}
COLUMNS = tuple(ROW)


@pytest.fixture(scope="module")
def demo() -> ScenarioInputs:
    return load_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def _parse(
    demo: ScenarioInputs,
    data: bytes,
    revision: BillingRevisionDeclaration | str = FINAL,
    *,
    monetary_unit: Decimal | None = None,
) -> BillingParseResult:
    manifest = demo.manifest
    return parse_cur_revision(
        data,
        revision=manifest.revision(revision) if isinstance(revision, str) else revision,
        scope=manifest.scope,
        currency=manifest.currency,
        as_of=manifest.as_of,
        catalog=demo.model_catalog,
        monetary_unit=monetary_unit or demo.allocation_policy.monetary_unit,
    )


def _demo(demo: ScenarioInputs, revision_id: str) -> BillingParseResult:
    return _parse(demo, demo.evidence_bytes(demo.manifest.revision(revision_id).file), revision_id)


def _row(**changes: str) -> dict[str, str]:
    return {**ROW, **changes}


def _csv(*rows: dict[str, str], columns: tuple[str, ...] = COLUMNS) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _one(demo: ScenarioInputs, revision: BillingRevisionDeclaration | str = FINAL, **changes):
    result = _parse(demo, _csv(_row(**changes)), revision)
    assert result.records == 1
    return result


def _rejection(demo: ScenarioInputs, **changes):
    result = _one(demo, **changes)
    assert result.lines == () and result.excluded == ()
    assert not result.complete
    return result.rejections[0]


def _correction(demo: ScenarioInputs) -> BillingRevisionDeclaration:
    """A revision correcting the final bill, as the loader would declare it."""
    final = demo.manifest.revision(FINAL)
    return replace(
        final,
        revision_id="cur-2026-10-correction",
        source_version="cur2-2026-10-v3",
        files=(RevisionFile(path="sources/cur/cur2-2026-10-correction.csv", uri=None),),
        supersedes=FINAL,
        chain_position=3,
        snapshot_id=billing_snapshot_id(demo.manifest.scope, source_version="cur2-2026-10-v3"),
        adjusts_final_revision=True,
    )


# --- The demo against its hand-calculated expectations -----------------------------------------


@pytest.mark.parametrize("revision_id", [PROVISIONAL, FINAL])
def test_demo_revision_counts_match_the_worksheet(demo, expected, revision_id):
    result = _demo(demo, revision_id)
    figures = expected["billing"]["revisions"][revision_id]

    assert result.records == figures["records"]
    assert len(result.lines) == figures["accepted_lines"]
    assert len(result.excluded) == figures["excluded"]
    assert len(result.rejections) == figures["relevant_rejections"]
    assert result.complete is figures["complete"]
    assert sum((line.net_amount for line in result.lines), Decimal(0)) == Decimal(figures["total"])

    statuses: dict[str, int] = {}
    for line in result.lines:
        statuses[line.billing_status.value] = statuses.get(line.billing_status.value, 0) + 1
    assert statuses == figures["line_statuses"]


def test_demo_other_service_rows_are_excluded(demo, expected):
    claims = [
        claim
        for key, claim in expected["evidence"]["excluded"].items()
        if key.endswith("other-service")
    ]
    excluded = [
        (row.record.file, row.record.locator, row.reason.value)
        for revision_id in (PROVISIONAL, FINAL)
        for row in _demo(demo, revision_id).excluded
    ]

    assert sorted(excluded) == sorted((c["file"], c["locator"], c["reason"]) for c in claims)


def test_demo_final_lines_match_the_worksheet(demo, expected):
    by_row = {line.lineage.raw_record_locator: line for line in _demo(demo, FINAL).lines}

    for key, claim in expected["billing"]["lines"].items():
        line = by_row[claim["locator"]]
        assert line.line_item_type == claim["line_item_type"], key
        assert line.charge_type.value == claim["charge_type"], key
        assert line.billing_status.value == claim["billing_status"], key
        assert line.net_amount == Decimal(claim["net_amount"]), key
        quantity = claim["usage_quantity"]
        assert line.usage_quantity == (None if quantity is None else Decimal(quantity)), key


def test_amounts_keep_every_digit_and_credits_stay_negative(demo):
    by_row = {line.lineage.raw_record_locator: line for line in _demo(demo, FINAL).lines}
    large_output, credit = by_row["row:5"], by_row["row:7"]

    assert str(large_output.net_amount) == "0.8400150000"
    assert str(large_output.unblended_cost) == "0.8400150000"
    assert large_output.net_unblended_cost is None

    assert credit.charge_type == ChargeType.CREDIT
    assert str(credit.net_amount) == "-1.0000000000"
    assert credit.credit_amount == credit.net_amount
    assert credit.usage_quantity is None and credit.usage_type is None
    assert credit.billing_status == BillingStatus.FINAL


def test_line_fields_follow_the_profile(demo):
    final = demo.manifest.revision(FINAL)
    by_row = {line.lineage.raw_record_locator: line for line in _demo(demo, FINAL).lines}
    small_input, fee = by_row["row:1"], by_row["row:6"]

    assert (small_input.provider, small_input.channel) == ("aws", "bedrock")
    assert small_input.billing_period_start == OCT_1 and small_input.billing_period_end == NOV_1
    assert small_input.usage_start == OCT_1 and small_input.usage_end == NOV_1
    assert small_input.source_account_id == "123456789012"
    assert small_input.source_region == "us-east-1"
    assert small_input.operation == "InvokeModel"
    assert small_input.usage_type == "USE1-SyntheticTextSmall-input-tokens"
    assert small_input.resource_id is None
    assert small_input.usage_unit == "tokens"
    assert small_input.invoice_id == "SYN-INV-2026-10-0001"
    assert small_input.provider_line_item_id == "syn-f-0001"
    assert small_input.export_snapshot_id == final.snapshot_id
    assert small_input.canonical_model_id == "synthetic-text-small"
    assert small_input.model_channel_id == "aws-bedrock/synthetic-text-small"
    assert small_input.cost_allocation_tags_json is None
    assert small_input.credit_amount is None

    assert fee.charge_type == ChargeType.FEE
    assert fee.cost_allocation_tags_json == '{"user_application":"contract-analyzer"}'
    assert fee.canonical_model_id is None


def test_provisional_lines_have_no_invoice(demo):
    lines = _demo(demo, PROVISIONAL).lines

    assert {line.billing_status for line in lines} == {BillingStatus.PROVISIONAL}
    assert {line.invoice_id for line in lines} == {None}


def test_lineage_names_the_file_row_bytes_profile_and_as_of(demo):
    for revision_id in (PROVISIONAL, FINAL):
        revision = demo.manifest.revision(revision_id)
        rows = demo.evidence_bytes(revision.file).split(b"\n")[1:]

        for line in _demo(demo, revision_id).lines:
            lineage = line.lineage
            number = int(lineage.raw_record_locator.removeprefix("row:"))
            assert lineage.raw_batch_id == revision_id
            assert lineage.raw_object_uri == revision.file
            assert lineage.raw_record_hash == sha256(rows[number - 1]).hexdigest()
            assert lineage.source_schema_version == PROFILE
            assert lineage.ingested_at == line.normalized_at == AS_OF


def test_snapshot_carries_the_declared_identity(demo):
    for revision_id in (PROVISIONAL, FINAL):
        revision = demo.manifest.revision(revision_id)
        snapshot = _demo(demo, revision_id).snapshot

        assert snapshot.snapshot_id == revision.snapshot_id
        assert snapshot.source_version == revision.source_version
        assert snapshot.scope == demo.manifest.scope


def test_line_identity_follows_the_billing_grain(demo):
    scope = demo.manifest.scope
    fee = {line.line_item_type: line for line in _demo(demo, FINAL).lines}["Fee"]
    provisional = {line.line_item_type: line for line in _demo(demo, PROVISIONAL).lines}

    assert fee.billing_line_id == bedrock_billing_line_id(
        scope,
        line_item_type="Fee",
        currency="USD",
        usage_start=OCT_1,
        usage_end=NOV_1,
        native_dimensions={
            "product_code": "AmazonBedrock",
            "usage_type": "USE1-SyntheticCustomModelFee",
            "operation": "CustomModelFee",
            "resource_id": (
                "arn:aws:bedrock:us-east-1:123456789012:custom-model/synthetic-contract-clauses"
            ),
            "source_region": "us-east-1",
            "usage_unit": "Month",
        },
    )
    # The fee has the same grain in both revisions; invoice, status and row do not matter.
    assert provisional["Fee"].billing_line_id == fee.billing_line_id


def test_parsing_is_deterministic(demo):
    assert _demo(demo, FINAL) == _demo(demo, FINAL)


def test_demo_chain_replaces_the_provisional_lines(demo, expected):
    provisional, final = _demo(demo, PROVISIONAL), _demo(demo, FINAL)

    first = apply_billing_snapshot(None, provisional.snapshot, expected_current_snapshot_id=None)
    second = apply_billing_snapshot(
        first.active_snapshot,
        final.snapshot,
        expected_current_snapshot_id=provisional.snapshot.snapshot_id,
    )

    removed = {line.billing_line_id: line for line in provisional.lines}
    assert second.status == SnapshotApplyStatus.APPLIED
    assert [
        {
            "file": removed[line_id].lineage.raw_object_uri,
            "locator": removed[line_id].lineage.raw_record_locator,
        }
        for line_id in sorted(
            second.removed_line_ids, key=lambda i: removed[i].lineage.raw_record_locator
        )
    ] == expected["billing"]["revisions"][FINAL]["removed_lines"]


# --- Description, finality and the monetary unit -------------------------------------------------


def test_reworded_description_keeps_the_line_identity(demo):
    original = _demo(demo, FINAL)
    data = demo.evidence_bytes(demo.manifest.revision(FINAL).file).replace(
        b"Synthetic text small input tokens", b"Synthetic small text model - input tokens"
    )
    correction = _parse(demo, data, _correction(demo))

    before = {line.lineage.raw_record_locator: line for line in original.lines}["row:1"]
    after = {line.lineage.raw_record_locator: line for line in correction.lines}["row:1"]
    assert after.billing_line_id == before.billing_line_id
    assert after.lineage.raw_record_hash != before.lineage.raw_record_hash

    applied = apply_billing_snapshot(
        original.snapshot,
        correction.snapshot,
        expected_current_snapshot_id=original.snapshot.snapshot_id,
    )
    assert applied.status == SnapshotApplyStatus.APPLIED
    assert applied.removed_line_ids == ()


def test_correction_of_a_final_bill_marks_invoiced_lines_adjusted(demo):
    data = demo.evidence_bytes(demo.manifest.revision(FINAL).file)
    correction = _parse(demo, data, _correction(demo))

    assert {line.billing_status for line in correction.lines} == {BillingStatus.ADJUSTED}
    assert correction.complete


def test_provisional_row_in_a_revision_declared_final_stops_the_run(demo):
    data = _csv(_row(), _row(bill_invoice_id="", line_item_usage_type="USE1-Other"))

    with pytest.raises(InputError) as caught:
        _parse(demo, data, FINAL)

    error = caught.value
    assert (error.file, error.record, error.field) == (
        "sources/cur/cur2-2026-10-final.csv",
        "row:2",
        "billing_status",
    )


def test_invoiced_row_in_a_provisional_revision_is_final(demo):
    line = _one(demo, PROVISIONAL).lines[0]

    assert line.billing_status == BillingStatus.FINAL


def test_amount_finer_than_the_monetary_unit_stops_the_run(demo):
    data = _csv(_row(line_item_unblended_cost="0.0000005"))

    with pytest.raises(InputError) as caught:
        _parse(demo, data)

    assert (caught.value.record, caught.value.field) == ("row:1", "net_amount")


def test_monetary_unit_applies_only_to_accepted_lines(demo):
    result = _one(demo, line_item_product_code="AmazonS3", line_item_unblended_cost="0.0000005")

    assert result.excluded[0].reason == ExclusionReason.OTHER_SERVICE


def test_net_unblended_cost_is_the_billed_amount_when_present(demo):
    line = _one(
        demo, line_item_unblended_cost="0.7920000000", line_item_net_unblended_cost="0.7128"
    ).lines[0]

    assert line.net_amount == Decimal("0.7128")
    assert line.unblended_cost == Decimal("0.7920000000")
    assert line.net_unblended_cost == Decimal("0.7128")


def test_net_unblended_cost_alone_is_enough(demo):
    line = _one(demo, line_item_unblended_cost="", line_item_net_unblended_cost="0.7128").lines[0]

    assert line.net_amount == Decimal("0.7128") and line.unblended_cost is None


# --- Quantities, models and charge types --------------------------------------------------------


def test_empty_usage_amount_is_unknown(demo):
    assert _one(demo, line_item_usage_amount="").lines[0].usage_quantity is None


@pytest.mark.parametrize("amount", ["9.9e5", "990,000", " 990000", "+990000", "١٢"])
def test_unparseable_usage_amount_is_a_relevant_rejection(demo, amount):
    rejection = _rejection(demo, line_item_usage_amount=amount)

    assert (rejection.reason, rejection.field) == (
        RejectionReason.INVALID_FIELD,
        "line_item_usage_amount",
    )


def test_unknown_usage_type_leaves_the_model_unknown(demo):
    line = _one(demo, line_item_usage_type="USE1-SyntheticTextHuge-input-tokens").lines[0]

    assert line.canonical_model_id is None and line.model_channel_id is None
    assert line.charge_type == ChargeType.VARIABLE_USAGE


@pytest.mark.parametrize(
    ("line_item_type", "usage_type", "charge_type"),
    [
        ("DiscountedUsage", "USE1-SyntheticTextSmall-input-tokens", ChargeType.VARIABLE_USAGE),
        ("Usage", "USE1-ProvisionedThroughput-ModelUnits", ChargeType.PROVISIONED_CAPACITY),
        ("Fee", "USE1-ProvisionedThroughput-ModelUnits", ChargeType.FEE),
        ("SavingsPlanUpfrontFee", "", ChargeType.FEE),
        ("Tax", "", ChargeType.TAX),
        ("Refund", "", ChargeType.ADJUSTMENT),
        ("EdpDiscount", "", ChargeType.DISCOUNT),
        ("SavingsPlanNegation", "", ChargeType.DISCOUNT),
        ("BlendedSurcharge", "", ChargeType.OTHER),
    ],
)
def test_native_type_maps_to_a_charge_type_and_is_kept(
    demo, line_item_type, usage_type, charge_type
):
    line = _one(
        demo, line_item_line_item_type=line_item_type, line_item_usage_type=usage_type
    ).lines[0]

    assert line.charge_type == charge_type
    assert line.line_item_type == line_item_type


def test_only_credit_rows_repeat_the_amount_as_a_credit(demo):
    refund = _one(demo, line_item_line_item_type="Refund", line_item_unblended_cost="-0.5")

    assert refund.lines[0].net_amount == Decimal("-0.5")
    assert refund.lines[0].credit_amount is None


# --- Relevant rejections ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "reason", "field"),
    [
        ({"line_item_currency_code": "EUR"}, RejectionReason.CURRENCY_MISMATCH, None),
        ({"line_item_currency_code": "usd"}, RejectionReason.INVALID_FIELD, None),
        ({"line_item_currency_code": ""}, RejectionReason.MISSING_FIELD, None),
        ({"bill_payer_account_id": "999999999999"}, RejectionReason.PAYER_MISMATCH, None),
        ({"bill_payer_account_id": ""}, RejectionReason.MISSING_FIELD, None),
        ({"line_item_product_code": ""}, RejectionReason.MISSING_FIELD, None),
        ({"line_item_usage_account_id": "12345"}, RejectionReason.INVALID_FIELD, None),
        ({"bill_billing_period_start_date": "2026-10-01"}, RejectionReason.INVALID_FIELD, None),
        ({"bill_billing_period_end_date": ""}, RejectionReason.MISSING_FIELD, None),
        (
            {"line_item_unblended_cost": "", "line_item_net_unblended_cost": ""},
            RejectionReason.MISSING_BILLED_AMOUNT,
            "line_item_unblended_cost",
        ),
        ({"line_item_unblended_cost": "0.79 USD"}, RejectionReason.INVALID_FIELD, None),
        (
            {"line_item_unblended_cost": "0.792", "line_item_net_unblended_cost": "n/a"},
            RejectionReason.INVALID_FIELD,
            "line_item_net_unblended_cost",
        ),
        ({"line_item_line_item_type": ""}, RejectionReason.MISSING_FIELD, None),
        ({"line_item_usage_end_date": ""}, RejectionReason.MISSING_USAGE_WINDOW, None),
        (
            {"line_item_usage_start_date": "2026-09-30T00:00:00Z"},
            RejectionReason.USAGE_WINDOW_OUTSIDE_PERIOD,
            None,
        ),
        (
            {"line_item_usage_end_date": "2026-09-30T00:00:00Z"},
            RejectionReason.INVALID_FIELD,
            "line_item_usage_end_date",
        ),
        ({"resource_tags": "user_application=support"}, RejectionReason.INVALID_FIELD, None),
        ({"resource_tags": '{"user_application": 7}'}, RejectionReason.INVALID_FIELD, None),
        ({"line_item_operation": " InvokeModel"}, RejectionReason.INVALID_FIELD, None),
        ({"bill_invoice_id": "   "}, RejectionReason.INVALID_FIELD, None),
    ],
    ids=[
        "other-currency",
        "lowercase-currency",
        "missing-currency",
        "other-payer",
        "missing-payer",
        "missing-product",
        "invalid-account",
        "date-without-time",
        "missing-period-end",
        "missing-billed-amount",
        "amount-with-unit",
        "invalid-net-amount",
        "missing-line-item-type",
        "usage-without-window",
        "usage-window-before-period",
        "usage-window-reversed",
        "tags-not-json",
        "tags-not-strings",
        "cell-with-whitespace",
        "blank-invoice",
    ],
)
def test_malformed_in_scope_row_is_a_relevant_rejection(demo, changes, reason, field):
    rejection = _rejection(demo, **changes)

    assert rejection.reason == reason
    assert rejection.field == (field or next(iter(changes)))
    assert (rejection.record.batch_id, rejection.record.locator) == (FINAL, "row:1")
    assert rejection.detail


def test_wrong_column_count_is_a_relevant_rejection(demo):
    data = _csv(_row()) + b"Anniversary,2026-10-01T00:00:00Z\n"
    result = _parse(demo, data)

    assert len(result.lines) == 1 and not result.complete
    rejection = result.rejections[0]
    assert (rejection.reason, rejection.record.locator) == (
        RejectionReason.WRONG_COLUMN_COUNT,
        "row:2",
    )
    assert rejection.record.record_hash == sha256(b"Anniversary,2026-10-01T00:00:00Z").hexdigest()


def test_invalid_utf8_and_broken_quoting_are_relevant_rejections(demo):
    data = _csv(_row()) + b"\xff\xfe,broken\n" + b'"unterminated,row\n'
    result = _parse(demo, data)

    assert [(r.reason, r.record.locator) for r in result.rejections] == [
        (RejectionReason.UNREADABLE_RECORD, "row:2"),
        (RejectionReason.UNREADABLE_RECORD, "row:3"),
    ]
    assert not result.complete


def test_duplicate_line_identity_rejects_every_copy(demo):
    data = _csv(_row(), _row(identity_line_item_id="syn-f-0099"), _row(line_item_operation="X"))
    result = _parse(demo, data)

    assert [line.lineage.raw_record_locator for line in result.lines] == ["row:3"]
    assert [(r.reason, r.record.locator) for r in result.rejections] == [
        (RejectionReason.DUPLICATE_LINE_IDENTITY, "row:1"),
        (RejectionReason.DUPLICATE_LINE_IDENTITY, "row:2"),
    ]
    assert "row:2" in result.rejections[0].detail
    assert not result.complete

    with pytest.raises(ValueError, match="only a complete snapshot"):
        apply_billing_snapshot(None, result.snapshot, expected_current_snapshot_id=None)


def test_rejections_are_reported_in_row_order(demo):
    data = _csv(_row(), _row(line_item_currency_code="EUR"), _row(identity_line_item_id="x"))
    result = _parse(demo, data)

    assert [r.record.locator for r in result.rejections] == ["row:1", "row:2", "row:3"]


def test_relevant_rejection_makes_a_declared_complete_revision_incomplete(demo):
    data = demo.evidence_bytes(demo.manifest.revision(FINAL).file).replace(
        b",USD,us-east-1,syn-f-0005,", b",EUR,us-east-1,syn-f-0005,"
    )
    result = _parse(demo, data)

    assert demo.manifest.revision(FINAL).declared_complete
    assert len(result.lines) == 5
    assert not result.complete and not result.snapshot.is_complete
    assert result.rejections[0].record.locator == "row:5"


def test_revision_declared_incomplete_stays_incomplete(demo):
    revision = replace(demo.manifest.revision(FINAL), declared_complete=False)

    assert not _parse(demo, demo.evidence_bytes(revision.file), revision).complete


# --- Header and file shape ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "detail"),
    [
        (b"", "no header row"),
        (
            _csv({k: v for k, v in ROW.items() if k != "resource_tags"}, columns=COLUMNS[:-1]),
            "tags",
        ),
        (_csv(_row()).replace(b"pricing_unit", b"line_item_operation"), "repeats"),
        (b"\xef\xbb\xbf" + _csv(_row()), "bill_bill_type"),
    ],
    ids=["empty-file", "missing-column", "repeated-column", "byte-order-mark"],
)
def test_unusable_header_makes_the_revision_incomplete(demo, data, detail):
    result = _parse(demo, data)

    assert result.lines == () and not result.complete
    (rejection,) = result.rejections
    assert (rejection.reason, rejection.record.locator) == (
        RejectionReason.INVALID_HEADER,
        "header",
    )
    assert detail in rejection.detail


def test_extra_columns_are_tolerated(demo):
    row = {**_row(), "line_item_tax_type": ""}
    result = _parse(demo, _csv(row, columns=(*COLUMNS, "line_item_tax_type")))

    assert len(result.lines) == 1 and result.complete


def test_quoted_cell_spanning_lines_is_one_record(demo):
    data = _csv(
        _row(line_item_line_item_description="first line\nsecond line"),
        _row(line_item_usage_type="USE1-SyntheticTextSmall-output-tokens"),
    )
    result = _parse(demo, data)
    first_record = data.split(b"\n", 1)[1].rsplit(b"\n", 2)[0]

    assert [line.lineage.raw_record_locator for line in result.lines] == ["row:1", "row:2"]
    assert result.lines[0].lineage.raw_record_hash == sha256(first_record).hexdigest()


def test_crlf_rows_hash_without_their_terminator(demo):
    data = _csv(_row()).replace(b"\n", b"\r\n")
    line = _parse(demo, data).lines[0]
    expected_bytes = _csv(_row()).split(b"\n")[1]

    assert line.lineage.raw_record_hash == sha256(expected_bytes).hexdigest()


# --- Exclusions --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"line_item_product_code": "AmazonS3"}, ExclusionReason.OTHER_SERVICE),
        (
            {"line_item_product_code": "AmazonS3", "bill_payer_account_id": "", "pricing_unit": ""},
            ExclusionReason.OTHER_SERVICE,
        ),
        ({"line_item_usage_account_id": "999999999999"}, ExclusionReason.OTHER_ACCOUNT),
        (
            {
                "bill_billing_period_start_date": "2026-09-01T00:00:00Z",
                "bill_billing_period_end_date": "2026-10-01T00:00:00Z",
                "bill_invoice_id": "",
            },
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
        ),
        (
            {
                "bill_billing_period_start_date": "2026-11-01T00:00:00Z",
                "bill_billing_period_end_date": "2026-12-01T00:00:00Z",
            },
            ExclusionReason.OUTSIDE_BILLING_PERIOD,
        ),
        (
            {"line_item_usage_account_id": "999999999999", "line_item_currency_code": "EUR"},
            ExclusionReason.OTHER_ACCOUNT,
        ),
        (
            {
                "line_item_product_code": "AmazonS3",
                "bill_billing_period_end_date": "2026-10-01T00:00:00Z",
            },
            ExclusionReason.OTHER_SERVICE,
        ),
    ],
    ids=[
        "other-service",
        "other-service-malformed",
        "other-account",
        "previous-period",
        "next-period",
        "other-account-other-currency",
        "other-service-impossible-period",
    ],
)
def test_row_proved_out_of_scope_is_excluded(demo, changes, reason):
    result = _one(demo, **changes)

    assert result.lines == () and result.rejections == ()
    assert result.excluded[0].reason == reason
    assert result.complete


@pytest.mark.parametrize(
    ("changes", "reason", "field"),
    [
        (
            {"bill_billing_period_end_date": "2026-10-01T00:00:00Z"},
            RejectionReason.INVALID_FIELD,
            "bill_billing_period_end_date",
        ),
        (
            {
                "bill_billing_period_start_date": "2026-11-01T00:00:00Z",
                "bill_billing_period_end_date": "2026-10-01T00:00:00Z",
            },
            RejectionReason.INVALID_FIELD,
            "bill_billing_period_end_date",
        ),
        (
            {
                "bill_billing_period_start_date": "2026-12-01T00:00:00Z",
                "bill_billing_period_end_date": "2026-11-01T00:00:00Z",
            },
            RejectionReason.INVALID_FIELD,
            "bill_billing_period_end_date",
        ),
        (
            {"bill_billing_period_end_date": "2026-11-02T00:00:00Z"},
            RejectionReason.BILLING_PERIOD_MISMATCH,
            "bill_billing_period_end_date",
        ),
        (
            {"bill_billing_period_start_date": "2026-09-15T00:00:00Z"},
            RejectionReason.BILLING_PERIOD_MISMATCH,
            "bill_billing_period_start_date",
        ),
        (
            {
                "bill_billing_period_start_date": "2026-09-01T00:00:00Z",
                "bill_billing_period_end_date": "not a date",
            },
            RejectionReason.INVALID_FIELD,
            "bill_billing_period_end_date",
        ),
    ],
    ids=[
        "period-of-no-length",
        "period-reversed-across-the-scope",
        "period-reversed-after-the-scope",
        "period-overlapping-with-another-end",
        "period-overlapping-with-another-start",
        "other-start-but-unreadable-end",
    ],
)
def test_period_that_cannot_prove_exclusion_is_a_relevant_rejection(demo, changes, reason, field):
    result = _one(demo, **changes)

    assert result.lines == () and result.excluded == ()
    (rejection,) = result.rejections
    assert (rejection.reason, rejection.field) == (reason, field)
    assert not result.complete and not result.snapshot.is_complete


def test_revision_of_impossible_periods_cannot_replace_the_active_bill(demo):
    # Were these rows excluded, the revision would be a complete, empty snapshot that
    # removes every charge of the bill it replaces.
    provisional, final = (
        _parse(demo, demo.evidence_bytes(revision.file), revision)
        for revision in demo.manifest.billing_revisions
    )
    broken = demo.evidence_bytes(demo.manifest.revision(FINAL).file).replace(
        b"Anniversary,2026-10-01T00:00:00Z,2026-11-01T00:00:00Z,",
        b"Anniversary,2026-10-01T00:00:00Z,2026-10-01T00:00:00Z,",
    )
    result = _parse(demo, broken)

    # The S3 row is still excluded by its valid product code; every Bedrock row is rejected.
    assert result.lines == ()
    assert [e.record.locator for e in result.excluded] == [e.record.locator for e in final.excluded]
    assert len(result.rejections) == len(final.lines)
    assert not result.complete
    with pytest.raises(ValueError, match="only a complete snapshot"):
        apply_billing_snapshot(
            provisional.snapshot,
            result.snapshot,
            expected_current_snapshot_id=provisional.snapshot.snapshot_id,
        )


def test_period_written_with_another_offset_is_the_same_period(demo):
    result = _one(demo, bill_billing_period_start_date="2026-09-30T20:00:00-04:00")

    assert len(result.lines) == 1


# --- Arguments ------------------------------------------------------------------------------


def test_revision_must_belong_to_the_scope(demo):
    revision = replace(demo.manifest.revision(FINAL), snapshot_id="not-this-scope")

    with pytest.raises(ValueError, match="does not belong to this scope"):
        _parse(demo, _csv(_row()), revision)
