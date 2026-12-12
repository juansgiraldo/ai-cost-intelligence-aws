"""Bill differences, checked against `tests/expected/billing-differences.md`."""

import random
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_UP, Context, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.contracts.billing import ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.reconciliation.revision_difference import (
    AmountBasis,
    Bill,
    BilledCharge,
    ChargeKey,
    ChargePresence,
    NotComparableReason,
    amount_basis,
    compare_bills,
)
from ai_cost_intelligence.reporting.json_report import CHARGE_KEY_FIELDS

SCENARIOS = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
SYNTHETIC = "synthetic-cur2-bedrock/v1"
DELIVERED = "aws-cur2-bedrock/2026-11"

START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 11, 1, tzinfo=UTC)
PROVISIONAL_END = datetime(2026, 10, 31, tzinfo=UTC)
SCOPE = BillingScope(
    provider="aws",
    channel="bedrock",
    payer_account_id="210987654321",
    source_account_id="123456789012",
    billing_period_start=START,
    billing_period_end=END,
)

USAGE, FEE, CREDIT = ChargeType.VARIABLE_USAGE, ChargeType.FEE, ChargeType.CREDIT
NATIVE = {USAGE: "Usage", FEE: "Fee", CREDIT: "Credit"}


def charge(line_id, amount, kind=USAGE, usage="input", *, end=END, currency="USD", start=START):
    return BilledCharge(
        billing_line_id=line_id,
        charge_type=kind,
        key=ChargeKey(
            line_item_type=NATIVE[kind],
            currency=currency,
            usage_start=start,
            usage_end=end,
            usage_type=usage,
            operation="InvokeModel",
            resource_id=None,
            source_region="us-east-1",
            usage_unit="tokens",
        ),
        net_amount=Decimal(amount),
    )


def bill(*charges, revision="r1", currency="USD", basis=AmountBasis.NET_UNBLENDED_COST, done=True):
    return Bill(
        revision_id=revision,
        scope=SCOPE,
        currency=currency,
        basis=basis,
        is_complete=done,
        charges=charges,
    )


def demo_bills():
    amounts = [("si", "0.7920000000"), ("so", "0.8680000000"), ("li", "1.62"), ("lo", "0.840015")]
    fee = charge("fee", "0.75", FEE, "fee")
    earlier = bill(
        *(charge(f"p-{n}", a, usage=n, end=PROVISIONAL_END) for n, a in amounts), fee, revision="p"
    )
    later = bill(
        *(charge(f"f-{n}", a, usage=n) for n, a in amounts),
        fee,
        charge("credit", "-1.0000000000", CREDIT, None),
        revision="f",
    )
    return earlier, later


def by_type(result):
    return {row.charge_type: row for row in result.by_charge_type}


def by_usage(result):
    return {row.key.usage_type: row for row in result.by_charge_key}


def test_the_demo_difference_by_type_and_key():
    """W1 to W4."""
    result = compare_bills(*demo_bills())

    assert result.comparable
    assert result.earlier_total == Decimal("4.870015")
    assert result.later_total == Decimal("3.870015")
    assert result.difference == Decimal("-1.00")

    types = by_type(result)
    assert [row.charge_type for row in result.by_charge_type] == [CREDIT, FEE, USAGE]
    assert types[USAGE].earlier.total == types[USAGE].later.total == Decimal("4.120015")
    assert types[USAGE].difference == types[FEE].difference == 0
    assert types[CREDIT].difference == Decimal("-1.00")

    assert len(result.by_charge_key) == 10
    presences = [row.presence for row in result.by_charge_key]
    assert presences.count(ChargePresence.IN_BOTH) == 1
    assert presences.count(ChargePresence.ONLY_IN_EARLIER) == 4
    assert presences.count(ChargePresence.ONLY_IN_LATER) == 5
    earlier_only = {
        row.difference
        for row in result.by_charge_key
        if row.presence == ChargePresence.ONLY_IN_EARLIER
    }
    assert earlier_only == {
        Decimal("-0.792"),
        Decimal("-0.868"),
        Decimal("-1.62"),
        Decimal("-0.840015"),
    }


def _bill_of(revision, scope, currency):
    delivery = revision.parse.delivery
    stated = None if delivery is None or delivery.cost_basis is None else delivery.cost_basis.value
    return Bill(
        revision_id=revision.revision_id,
        scope=scope,
        currency=currency,
        basis=amount_basis(revision.declaration.profile, stated),
        is_complete=revision.complete,
        charges=tuple(
            BilledCharge(
                billing_line_id=line.billing_line_id,
                charge_type=line.charge_type,
                key=ChargeKey(**{name: getattr(line, name) for name in CHARGE_KEY_FIELDS}),
                net_amount=line.net_amount,
            )
            for line in revision.parse.lines
        ),
    )


@pytest.mark.parametrize(
    ("scenario", "positions", "expected"),
    [
        ("demo", (0, 1), ("4.870015", "3.870015", "-1.00")),
        ("correction-after-final", (0, 1), ("0.62", "0.60", "-0.02")),
        ("delivered-cur-export", (0, 1), ("0.56", "0.6000000003", "0.0400000003")),
        ("revisions-listed-out-of-order", (0, 2), ("0.20", "0.60", "0.40")),
        ("revisions-listed-out-of-order", (1, 2), ("0.60", "0.60", "0")),
    ],
)
def test_parsed_bills_give_the_worksheet_differences(scenario, positions, expected):
    """W1, W2 and W5 to W7, on the scenarios' own files."""
    result = run_scenario(demo_scenario_directory() if scenario == "demo" else SCENARIOS / scenario)
    earlier, later = (
        _bill_of(result.billing.revisions[n], result.scenario.scope, result.scenario.currency)
        for n in positions
    )

    compared = compare_bills(earlier, later)

    assert compared.comparable
    assert (compared.earlier_total, compared.later_total, compared.difference) == tuple(
        Decimal(text) for text in expected
    )


def test_delivered_rows_with_new_identities_stay_the_same_charges():
    """W6: every source row is replaced, and both charges are in both bills."""
    earlier = bill(charge("a1", "0.28"), charge("a2", "0.28", usage="output"))
    later = bill(charge("b1", "0.3000000000"), charge("b2", "0.3000000003", usage="output"))

    result = compare_bills(earlier, later)

    rows = by_usage(result)
    assert {row.presence for row in rows.values()} == {ChargePresence.IN_BOTH}
    assert rows["input"].difference == Decimal("0.02")
    assert rows["output"].difference == Decimal("0.0200000003")
    assert rows["input"].earlier.billing_line_ids == ("a1",)
    assert rows["input"].later.billing_line_ids == ("b1",)


def test_the_charge_key_has_the_reports_fields():
    assert tuple(field.name for field in fields(ChargeKey)) == CHARGE_KEY_FIELDS


# --- Amount basis ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "stated", "expected"),
    [
        (DELIVERED, "net_unblended_cost", AmountBasis.NET_UNBLENDED_COST),
        (DELIVERED, "unblended_cost", AmountBasis.UNBLENDED_COST),
        (DELIVERED, None, None),
        (SYNTHETIC, None, AmountBasis.NET_ELSE_UNBLENDED_PER_ROW),
        ("another-profile/v1", None, None),
        ("another-profile/v1", "net_unblended_cost", None),
    ],
)
def test_the_basis_comes_from_profile_and_stated_basis(profile, stated, expected):
    """W8 to W10."""
    assert amount_basis(profile, stated) == expected


@pytest.mark.parametrize(
    ("profile", "stated"),
    [
        (SYNTHETIC, "net_unblended_cost"),
        (DELIVERED, "net_else_unblended_per_row"),
        (DELIVERED, "list_price"),
    ],
)
def test_a_contradictory_or_unknown_basis_is_refused(profile, stated):
    with pytest.raises(ValueError):
        amount_basis(profile, stated)


NET, GROSS, PER_ROW = AmountBasis


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (NET, GROSS, NotComparableReason.BASIS_DIFFERS),
        (PER_ROW, NET, NotComparableReason.BASIS_DIFFERS),
        (None, None, NotComparableReason.BASIS_NOT_ESTABLISHED),
        (None, NET, NotComparableReason.BASIS_NOT_ESTABLISHED),
        (NET, None, NotComparableReason.BASIS_NOT_ESTABLISHED),
    ],
)
def test_an_unequal_or_unestablished_basis_keeps_totals_without_a_difference(before, after, reason):
    """W11 and W12."""
    result = compare_bills(
        bill(charge("a", "0.90"), basis=before), bill(charge("b", "1.00"), basis=after)
    )

    assert result.not_comparable_reasons == (reason,)
    assert (result.earlier_total, result.later_total) == (Decimal("0.90"), Decimal("1.00"))
    assert (result.earlier_basis, result.later_basis) == (before, after)
    assert result.difference is None
    assert result.by_charge_type and result.by_charge_key
    assert all(row.difference is None for row in (*result.by_charge_type, *result.by_charge_key))


@pytest.mark.parametrize("basis", list(AmountBasis))
def test_bills_on_the_same_established_basis_are_comparable(basis):
    result = compare_bills(
        bill(charge("a", "0.90"), basis=basis), bill(charge("b", "1.00"), basis=basis)
    )

    assert result.difference == Decimal("0.10")


def test_two_currencies_keep_their_own_totals_without_a_difference():
    """W13."""
    result = compare_bills(
        bill(charge("a", "1.00")), bill(charge("b", "1.00", currency="EUR"), currency="EUR")
    )

    assert result.not_comparable_reasons == (NotComparableReason.CURRENCY_DIFFERS,)
    assert (result.earlier_currency, result.later_currency) == ("USD", "EUR")
    assert result.earlier_total == result.later_total == Decimal("1.00")
    assert result.difference is None
    assert all(row.difference is None for row in (*result.by_charge_type, *result.by_charge_key))


def test_one_bill_cannot_hold_two_currencies():
    with pytest.raises(ValueError, match="currency"):
        bill(charge("a", "1.00"), charge("b", "1.00", currency="EUR"))


# --- Presence, unknown bills and signs ---------------------------------------------------


def test_an_absent_group_of_a_complete_bill_is_a_known_zero():
    """W3 and W14: presence is separate from the amount."""
    result = compare_bills(*demo_bills())
    credit = by_type(result)[CREDIT]

    assert credit.earlier.present is False
    assert credit.earlier.total == 0
    assert credit.earlier.billing_line_ids == ()
    assert credit.later.present is True
    assert credit.presence == ChargePresence.ONLY_IN_LATER

    empty = compare_bills(bill(), bill(charge("a", "0.30"), charge("b", "0.20", usage="output")))
    assert (empty.earlier_total, empty.later_total) == (0, Decimal("0.50"))
    assert empty.difference == Decimal("0.50")
    assert by_type(empty)[USAGE].earlier.present is False
    assert by_type(empty)[USAGE].earlier.total == 0


def test_two_complete_empty_bills_differ_by_a_known_zero():
    """W15."""
    result = compare_bills(bill(), bill())

    assert result.comparable
    assert result.earlier_total == result.later_total == result.difference == 0
    assert result.by_charge_type == result.by_charge_key == ()


KNOWN = (charge("a", "0.30"), charge("b", "0.20", usage="output"))
PARTIAL = replace(bill(charge("x", "0.30")), is_complete=False)


@pytest.mark.parametrize(
    ("earlier", "later", "reason"),
    [
        (None, bill(*KNOWN), NotComparableReason.EARLIER_BILL_MISSING),
        (bill(*KNOWN), None, NotComparableReason.LATER_BILL_MISSING),
        (PARTIAL, bill(*KNOWN), NotComparableReason.EARLIER_BILL_INCOMPLETE),
        (bill(*KNOWN), PARTIAL, NotComparableReason.LATER_BILL_INCOMPLETE),
    ],
)
def test_a_missing_or_incomplete_bill_is_unknown_and_never_compared(earlier, later, reason):
    """W16."""
    result = compare_bills(earlier, later)

    assert result.not_comparable_reasons == (reason,)
    totals = (result.earlier_total, result.later_total)
    assert totals.count(None) == 1
    assert Decimal("0.50") in totals
    assert result.difference is None
    assert result.by_charge_type == result.by_charge_key == ()


def test_two_missing_bills_have_no_known_figure():
    result = compare_bills(None, None)

    assert result.not_comparable_reasons == (
        NotComparableReason.EARLIER_BILL_MISSING,
        NotComparableReason.LATER_BILL_MISSING,
    )
    assert result.earlier_total is result.later_total is result.difference is None


def test_a_present_group_that_totals_zero_is_not_absent():
    """W17."""
    result = compare_bills(bill(charge("a", "0.40"), charge("b", "-0.40", usage="output")), bill())
    usage = by_type(result)[USAGE]

    assert usage.earlier.present is True and usage.later.present is False
    assert usage.earlier.total == usage.later.total == 0
    assert usage.presence == ChargePresence.ONLY_IN_EARLIER

    zero = by_type(compare_bills(bill(charge("a", "0.00")), bill()))[USAGE]
    assert zero.earlier.present is True and zero.later.present is False
    assert zero.earlier.total == zero.difference == 0


def test_signed_credits_keep_their_signs():
    """W18 and W19."""
    result = compare_bills(
        bill(charge("u", "1.25"), charge("c", "-1.25", CREDIT, None)),
        bill(charge("u", "1.25"), charge("c", "-0.25", CREDIT, None)),
    )
    assert (result.earlier_total, result.later_total) == (0, Decimal("1.00"))
    assert result.difference == by_type(result)[CREDIT].difference == Decimal("1.00")
    assert by_type(result)[USAGE].difference == 0

    removed = compare_bills(
        bill(charge("u", "1.00"), charge("c", "-0.40", CREDIT, None)), bill(charge("u", "1.00"))
    )
    credit = by_type(removed)[CREDIT]
    assert removed.difference == credit.difference == Decimal("0.40")
    assert credit.earlier.total == Decimal("-0.40")
    assert credit.later.present is False and credit.later.total == 0


def test_rows_sharing_one_key_are_one_group():
    """W20."""
    result = compare_bills(
        bill(charge("a2", "0.20"), charge("a1", "0.10")), bill(charge("b", "0.30"))
    )

    (row,) = result.by_charge_key
    assert row.earlier.billing_line_ids == ("a1", "a2")
    assert row.later.billing_line_ids == ("b",)
    assert row.difference == 0
    assert row.presence == ChargePresence.IN_BOTH


def test_one_instant_spelled_with_two_offsets_is_one_key():
    """W21."""
    other = datetime(2026, 10, 1, 2, tzinfo=timezone(timedelta(hours=2)))
    result = compare_bills(bill(charge("a", "0.10")), bill(charge("b", "0.10", start=other)))

    (row,) = result.by_charge_key
    assert row.presence == ChargePresence.IN_BOTH
    assert row.key.usage_start == START


# --- Precision, conservation and order ---------------------------------------------------

BIG = "1" + "0" * 60


@pytest.mark.parametrize(
    ("earlier", "later", "expected"),
    [
        (["0.3000000000"], ["0.3000000003"], "0.0000000003"),
        (
            ["123456789012345678901234567890.0000000001"],
            ["123456789012345678901234567890.0000000003"],
            "0.0000000002",
        ),
        ([BIG, "0.0000000001"], [BIG], "-0.0000000001"),
        (["0.0000000001", "-0.0000000001"], [], "0"),
    ],
)
def test_tiny_differences_are_exact(earlier, later, expected):
    """W22 to W25."""
    result = compare_bills(
        bill(*(charge(f"a{n}", a) for n, a in enumerate(earlier))),
        bill(*(charge(f"b{n}", a) for n, a in enumerate(later))),
    )

    assert result.difference == Decimal(expected)
    assert bool(result.difference) is (expected != "0")


def test_every_grouping_conserves_totals_and_difference():
    result = compare_bills(*demo_bills())

    for groups in (result.by_charge_type, result.by_charge_key):
        assert sum(row.earlier.total for row in groups) == result.earlier_total
        assert sum(row.later.total for row in groups) == result.later_total
        assert sum(row.difference for row in groups) == result.difference
        assert all(row.difference == row.later.total - row.earlier.total for row in groups)


def test_the_order_of_charges_changes_nothing():
    earlier, later = demo_bills()
    baseline = compare_bills(earlier, later)
    shuffler = random.Random(7)

    for _ in range(10):
        mixed = [
            replace(side, charges=tuple(shuffler.sample(side.charges, len(side.charges))))
            for side in (earlier, later)
        ]
        assert compare_bills(*mixed) == baseline


@pytest.mark.parametrize(
    "context",
    [
        Context(prec=1, rounding=ROUND_UP),
        Context(prec=2, rounding=ROUND_UP, traps=[Inexact, Rounded]),
        Context(prec=3, Emax=1, Emin=-1),
    ],
)
def test_the_ambient_decimal_context_changes_nothing(context):
    bills = demo_bills()
    tiny = (bill(charge("a", BIG), charge("c", "0.0000000001")), bill(charge("b", BIG)))
    baseline = [repr(compare_bills(*bills)), repr(compare_bills(*tiny))]

    with localcontext(context) as active:
        hostile = [repr(compare_bills(*bills)), repr(compare_bills(*tiny))]
        assert not active.flags[Inexact]

    assert hostile == baseline


# --- Refused input -----------------------------------------------------------------------


def test_bills_of_different_scopes_are_refused():
    other = replace(bill(), scope=replace(SCOPE, source_account_id="999999999999"))

    with pytest.raises(ValueError, match="scope"):
        compare_bills(bill(), other)


def test_a_repeated_line_id_in_one_bill_is_refused():
    with pytest.raises(ValueError, match="duplicate"):
        bill(charge("a", "0.10"), charge("a", "0.10"))


@pytest.mark.parametrize("amount", [0.1, 1, "0.10", None, Decimal("NaN"), Decimal("Infinity")])
def test_an_amount_that_is_not_a_finite_decimal_is_refused(amount):
    with pytest.raises(ValueError, match="net_amount"):
        replace(charge("a", "0.10"), net_amount=amount)


def test_a_naive_usage_time_is_refused():
    with pytest.raises(ValueError, match="usage_start"):
        charge("a", "0.10", start=datetime(2026, 10, 1))
