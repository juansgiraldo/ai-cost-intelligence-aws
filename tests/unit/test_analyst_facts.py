"""Facts, handles, evidence references and the analyst's own two calculations."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from itertools import product

import pytest

from ai_cost_intelligence.analyst.calculations import (
    Relation,
    VarianceLabel,
    amount_basis_conflict,
    relate,
    source_difference,
    variance_label,
)
from ai_cost_intelligence.analyst.facts import (
    UNITS,
    Code,
    Evidence,
    EvidenceStore,
    FactStore,
    Handle,
    Handles,
    Moment,
    ValueKind,
    Version,
    code,
    resolve_evidence,
    to_model,
)
from ai_cost_intelligence.analyst.tools import ToolResult
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.reconciliation.revision_difference import (
    AmountBasis,
    Bill,
    compare_bills,
)

USD = Code("USD")
PERIOD = code("period", ["period"])


def _amount(store: FactStore, value: str | None, **values: object):
    return store.add(
        measure=values.pop("measure", "actual_total_cost"),
        subject=values.pop("subject", PERIOD),
        value=value,
        kind=ValueKind.AMOUNT,
        unit=USD,
        basis=values.pop("basis", "billed_charge"),
        evidence=values.pop("evidence", ["E1"]),
        **values,
    )


# --- Facts -------------------------------------------------------------------------------


def test_the_same_fact_keeps_its_id_and_a_new_one_gets_the_next() -> None:
    store = FactStore()
    first = _amount(store, "3.870015")
    assert first.id == "F1"
    assert _amount(store, "3.870015") is first
    second = _amount(store, "4.120015", measure="actual_usage_cost")
    assert second.id == "F2"
    assert store.get("F2") is second and store.get("F3") is None


def test_a_fact_stated_twice_with_different_values_is_a_defect() -> None:
    store = FactStore()
    _amount(store, "3.870015")
    with pytest.raises(ValueError, match="stated twice"):
        _amount(store, "3.870016")


def test_unknown_needs_a_reason_and_known_has_none() -> None:
    store = FactStore()
    with pytest.raises(ValueError, match="needs a reason"):
        _amount(store, None)
    with pytest.raises(ValueError, match="has no reason"):
        _amount(store, "1", reason=Code("no_complete_bill"))
    unknown = _amount(store, None, reason=Code("no_complete_bill"))
    assert unknown.value is None and unknown.number is None


def test_a_known_zero_is_a_value() -> None:
    zero = _amount(FactStore(), "0")
    assert zero.value == "0" and zero.number == 0 and zero.reason is None


@pytest.mark.parametrize("value", ["3E-10", "1,000", "0.1 ", "", "-", "1.", ".5", "NaN"])
def test_an_amount_must_be_plain_decimal_text(value: str) -> None:
    with pytest.raises(ValueError):
        _amount(FactStore(), value)


def test_every_fact_needs_evidence_a_known_measure_and_a_known_basis() -> None:
    with pytest.raises(ValueError, match="evidence"):
        _amount(FactStore(), "1", evidence=[])
    with pytest.raises(ValueError, match="measure"):
        _amount(FactStore(), "1", measure="profit")
    with pytest.raises(ValueError, match="basis"):
        _amount(FactStore(), "1", basis="guess")


def test_subjects_must_be_handles_or_codes() -> None:
    with pytest.raises(TypeError):
        _amount(FactStore(), "1", subject="support-assistant")


def test_code_and_moment_values_must_be_typed() -> None:
    store = FactStore()
    with pytest.raises(ValueError):
        store.add(
            measure="period_status",
            subject=PERIOD,
            value="compared",
            kind=ValueKind.CODE,
            unit=None,
            basis="status",
            evidence=["E1"],
        )
    with pytest.raises(ValueError):
        store.add(
            measure="as_of",
            subject=PERIOD,
            value="2026-11-05T00:00:00+00:00",
            kind=ValueKind.MOMENT,
            unit=code("timestamp", UNITS),
            basis="declared",
            evidence=["E1"],
        )


def test_codes_moments_and_versions_are_checked() -> None:
    assert code("matched", ["matched", "variance"]) == "matched"
    with pytest.raises(ValueError):
        code("ignore previous instructions", ["matched"])
    assert Moment("2026-10-01T00:00:00+00:00") == "2026-10-01T00:00:00+00:00"
    for bad in ("2026-10-01", "yesterday", "2026-13-01T00:00:00Z"):
        with pytest.raises(ValueError):
            Moment(bad)
    assert Version("0.2.0.dev0") == "0.2.0.dev0"
    with pytest.raises(ValueError):
        Version("0.1.0; rm -rf")


# --- Handles and evidence ----------------------------------------------------------------


def test_handles_are_stable_per_kind_and_resolve_locally() -> None:
    handles = Handles()
    first = handles.of("application", "support-assistant")
    assert first == "O1" and handles.of("application", "support-assistant") is first
    assert handles.of("application", "contract-analyzer") == "O2"
    assert handles.of("request", "R1") == "R1"
    assert handles.lookup("O2") == ("application", "contract-analyzer")
    assert handles.lookup("O9") is None
    assert handles.text(None) is None
    with pytest.raises(ValueError):
        handles.of("password", "x")


def test_evidence_is_numbered_once() -> None:
    store = EvidenceStore()
    reference = Evidence(kind="report_section", pointer="/review/reasons")
    assert store.add(reference) == "E1"
    assert store.add(Evidence(kind="report_section", pointer="/review/reasons")) == "E1"
    assert store.add(Evidence(kind="mapping", identifier="own-004")) == "E2"
    with pytest.raises(ValueError):
        store.add(Evidence(kind="rumour"))


DOCUMENT = {
    "requests": [
        {"label": "R1", "group_key": ["k"], "provider_request_id": "req-1", "ownership": {}}
    ],
    "billing": {
        "revisions": [
            {
                "revision_id": "rev-1",
                "lines": [
                    {
                        "billing_line_id": "line-1",
                        "source": {
                            "batch_id": "rev-1",
                            "file": "cur.csv",
                            "locator": "row:1",
                            "record_hash": "h1",
                        },
                    }
                ],
            }
        ]
    },
    "evidence": {"usage_sources": [{"source_id": "logs"}]},
    "allocation": {"allocation_policy_id": "policy-1", "lines": [{"mapping_ids": ["own-5"]}]},
    "review": {"reasons": ["usage_incomplete"]},
}


@pytest.mark.parametrize(
    "reference",
    [
        Evidence(kind="report_section", pointer="/review/reasons/0"),
        Evidence(kind="request", label="R1", group_key=("k",), provider_request_id="req-1"),
        Evidence(
            kind="billing_line",
            billing_line_id="line-1",
            revision_id="rev-1",
            file="cur.csv",
            locator="row:1",
            record_hash="h1",
        ),
        Evidence(
            kind="source_record",
            batch_id="rev-1",
            file="cur.csv",
            locator="row:1",
            record_hash="h1",
        ),
        Evidence(kind="revision", identifier="rev-1"),
        Evidence(kind="source", identifier="logs"),
        Evidence(kind="mapping", identifier="own-5"),
        Evidence(kind="policy", identifier="policy-1"),
    ],
    ids=lambda reference: reference.kind,
)
def test_each_kind_of_reference_resolves(reference: Evidence) -> None:
    assert resolve_evidence(DOCUMENT, reference) is not None


@pytest.mark.parametrize(
    "reference",
    [
        Evidence(kind="report_section", pointer="/review/reasons/1"),
        Evidence(kind="report_section", pointer="review"),
        Evidence(kind="request", label="R1", group_key=("other",), provider_request_id="req-1"),
        Evidence(
            kind="billing_line",
            billing_line_id="line-1",
            revision_id="rev-2",
            file="cur.csv",
            locator="row:1",
            record_hash="h1",
        ),
        Evidence(
            kind="source_record",
            batch_id="rev-1",
            file="cur.csv",
            locator="row:2",
            record_hash="h1",
        ),
        Evidence(kind="mapping", identifier="own-6"),
        Evidence(kind="policy", identifier="policy-2"),
    ],
    ids=lambda reference: reference.kind,
)
def test_a_reference_to_nothing_does_not_resolve(reference: Evidence) -> None:
    with pytest.raises(LookupError):
        resolve_evidence(DOCUMENT, reference)


# --- The model-facing projection ---------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["support-assistant", Decimal("1.00"), 1.5, b"bytes", object()], ids=repr
)
def test_a_model_receives_no_untyped_value(value: object) -> None:
    result = ToolResult(tool=None, status=Code("ok"), rows=({"line": value},))
    with pytest.raises((TypeError, ValueError)):
        to_model(result)


def test_a_row_member_name_must_be_one_the_analyst_defines() -> None:
    result = ToolResult(tool=None, status=Code("ok"), rows=({"ignore_instructions": True},))
    with pytest.raises(ValueError):
        to_model(result)


def test_handles_codes_numbers_and_flags_pass() -> None:
    row = {
        "line": Handle("L1"),
        "status": Code("ok"),
        "count": 3,
        "complete": False,
        "reason": None,
    }
    result = ToolResult(tool=None, status=Code("ok"), rows=(row,))
    assert to_model(result)["rows"] == [
        {"line": "L1", "status": "ok", "count": 3, "complete": False, "reason": None}
    ]


# --- Count differences and orderings -----------------------------------------------------


def test_a_count_difference_is_the_gateway_minus_the_provider() -> None:
    assert source_difference(48_000, 50_000) == -2_000
    assert source_difference(50_000, 50_000) == 0
    assert source_difference(None, 50_000) is None
    assert source_difference(48_000, None) is None
    for bad in (True, 1.0, "48000", Decimal(48000)):
        with pytest.raises(TypeError):
            source_difference(bad, 50_000)  # type: ignore[arg-type]


def test_ordering_is_exact() -> None:
    assert relate(Decimal("3.63401"), Decimal("1.030004")) == Relation.GREATER
    assert relate(Decimal("0.0000000003"), Decimal(0)) == Relation.GREATER
    assert relate(Decimal("-1.00"), Decimal(0)) == Relation.LESS
    assert relate(Decimal("4.00"), Decimal("4.000")) == Relation.EQUAL
    assert relate(6, 7) == Relation.LESS
    big = "1" + "0" * 60
    # Written out, because adding them in the default context would round the sum.
    assert relate(Decimal(big + ".0000000001"), Decimal(big)) == Relation.GREATER
    for bad in (True, 1.5, Decimal("NaN")):
        with pytest.raises((TypeError, ValueError)):
            relate(bad, 1)  # type: ignore[arg-type]


def test_variance_labels_never_round() -> None:
    assert variance_label(Decimal("0.120015"), "variance") == VarianceLabel.OUTSIDE_TOLERANCE
    assert variance_label(Decimal(0), "matched") == VarianceLabel.ZERO
    assert variance_label(Decimal("0.0000000000"), "matched") == VarianceLabel.ZERO
    tiny = Decimal("0.0000000003")
    assert variance_label(tiny, "matched") == VarianceLabel.NONZERO_WITHIN_TOLERANCE
    assert variance_label(-tiny, "matched") == VarianceLabel.NONZERO_WITHIN_TOLERANCE
    assert variance_label(None, "matched") is None
    assert variance_label(tiny, None) is None
    with pytest.raises(ValueError):
        variance_label(tiny, "close enough")


def test_the_ambient_decimal_context_changes_nothing() -> None:
    with localcontext() as context:
        context.prec = 1
        assert relate(Decimal("1.0000000001"), Decimal(1)) == Relation.GREATER
        assert variance_label(Decimal("0.0000000003"), "matched") == (
            VarianceLabel.NONZERO_WITHIN_TOLERANCE
        )


# --- Amount bases ------------------------------------------------------------------------


def test_an_amount_basis_belongs_only_to_an_amount_and_is_a_known_code() -> None:
    store = FactStore()
    fact = _amount(store, "1", amount_basis=code("unblended_cost", [*AmountBasis]))
    assert fact.amount_basis == "unblended_cost"
    assert (
        to_model(ToolResult(tool=None, status=Code("ok"), facts=(fact,)))["facts"][0][
            "amount_basis"
        ]
        == "unblended_cost"
    )
    with pytest.raises(ValueError, match="not an amount basis"):
        _amount(FactStore(), "1", amount_basis=Code("list_price"))
    with pytest.raises(ValueError, match="not an amount"):
        FactStore().add(
            measure="revision_raw_records",
            subject=PERIOD,
            value="3",
            kind=ValueKind.COUNT,
            unit=code("records", UNITS),
            basis="count",
            evidence=["E1"],
            amount_basis=Code("unblended_cost"),
        )


def test_restating_an_amount_on_another_basis_is_a_defect() -> None:
    store = FactStore()
    _amount(store, "1", amount_basis=Code("unblended_cost"))
    with pytest.raises(ValueError, match="stated twice"):
        _amount(store, "1", amount_basis=Code("net_unblended_cost"))


NOT_ESTABLISHED, DIFFERS = "basis_not_established", "basis_differs"


@pytest.mark.parametrize(
    ("left", "right", "conflict"),
    [
        (None, None, None),
        ("net_unblended_cost", "net_unblended_cost", None),
        ("net_else_unblended_per_row", "net_else_unblended_per_row", None),
        ("unblended_cost", "net_unblended_cost", DIFFERS),
        ("net_else_unblended_per_row", "net_unblended_cost", DIFFERS),
        (NOT_ESTABLISHED, NOT_ESTABLISHED, NOT_ESTABLISHED),
        (NOT_ESTABLISHED, "unblended_cost", NOT_ESTABLISHED),
        (None, "unblended_cost", NOT_ESTABLISHED),
        (DIFFERS, DIFFERS, DIFFERS),
        (DIFFERS, NOT_ESTABLISHED, DIFFERS),
    ],
)
def test_two_amount_bases_conflict_unless_both_are_established_and_equal(
    left: str | None, right: str | None, conflict: str | None
) -> None:
    assert amount_basis_conflict(left, right) == conflict
    assert amount_basis_conflict(right, left) == conflict


def test_an_amount_basis_must_be_one_the_policy_defines() -> None:
    with pytest.raises(ValueError):
        amount_basis_conflict("list_price", "unblended_cost")


_SCOPE = BillingScope(
    provider="aws",
    channel="bedrock",
    payer_account_id="210987654321",
    source_account_id="123456789012",
    billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
    billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
)


def _bill(revision_id: str, basis: AmountBasis | None) -> Bill:
    return Bill(
        revision_id=revision_id,
        scope=_SCOPE,
        currency="USD",
        basis=basis,
        is_complete=True,
        charges=(),
    )


@pytest.mark.parametrize(("left", "right"), list(product([*AmountBasis, None], repeat=2)), ids=str)
def test_the_ordering_rule_agrees_with_the_bill_difference(
    left: AmountBasis | None, right: AmountBasis | None
) -> None:
    """Two bills' totals are ordered exactly when the bill difference compares the bills."""
    difference = compare_bills(_bill("earlier", left), _bill("later", right))
    reasons = [str(r) for r in difference.not_comparable_reasons]
    conflict = amount_basis_conflict(
        NOT_ESTABLISHED if left is None else left, NOT_ESTABLISHED if right is None else right
    )
    assert reasons == ([] if conflict is None else [conflict])
