"""Run whole scenarios from their files to the structured result.

The demo is checked against the hand-calculated expectations in `tests/expected/`. The
other scenarios are writable copies of the demo with one deliberate change each. Their
expected figures are derived in the test that makes the change, from the demo worksheet's
lines, never from running the code.
"""

import hashlib
import json
import shutil
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_DOWN, Context, Decimal, localcontext
from importlib.resources import as_file
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    InputError,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.application.runner import (
    BillingState,
    IncompleteReason,
    ReviewReason,
    RunResult,
    run_inputs,
    run_scenario,
)
from ai_cost_intelligence.attribution.allocation_policy import (
    AllocationKind,
    AllocationMethod,
    AllocationRule,
    LineAllocation,
    UnallocatedReason,
)
from ai_cost_intelligence.attribution.ownership import OwnershipReason, OwnershipStatus
from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.pricing import EstimateStatus, RequestEstimateStatus
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.normalization.parsers import RejectionReason
from ai_cost_intelligence.reconciliation.billing_snapshots import SnapshotApplyStatus
from ai_cost_intelligence.reconciliation.consolidation import ConsolidationStatus
from ai_cost_intelligence.reconciliation.period import PeriodStatus

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
MANIFEST = "scenario.json"
RATE_CARD = "reference/rate-card.json"
OWNERSHIP = "reference/ownership.json"
POLICY = "reference/allocation-policy.json"
BEDROCK_B = "sources/bedrock/invocations-2026-10-b.jsonl"
FINAL_CSV = "sources/cur/cur2-2026-10-final.csv"
PROVISIONAL = "cur-2026-10-provisional"
FINAL = "cur-2026-10-final"
CORRECTION = "cur-2026-10-correction"


# --- Fixtures and helpers ----------------------------------------------------------------


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def demo() -> RunResult:
    return run_scenario(demo_scenario_directory())


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    """A writable copy of the packaged demo scenario."""
    target = tmp_path / "scenario"
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    return target


def _edit(directory: Path, relative: str, change: Callable[[dict], object]) -> None:
    path = directory / relative
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _replace_text(directory: Path, relative: str, old: str, new: str) -> None:
    path = directory / relative
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _revision_row(manifest: dict, revision_id: str) -> dict:
    return next(row for row in manifest["billing_revisions"] if row["revision_id"] == revision_id)


def _declare(revision_id: str, **changes: object) -> Callable[[dict], None]:
    def change(manifest: dict) -> None:
        _revision_row(manifest, revision_id).update(changes)

    return change


def _place(lineage_holder) -> dict[str, str]:
    lineage = lineage_holder.lineage
    return {"file": lineage.raw_object_uri, "locator": lineage.raw_record_locator}


def _by_request_id(result: RunResult) -> dict[str, object]:
    return {
        row.consolidation.primary.provider_request_id: row
        for row in result.ownership
        if row.consolidation.primary is not None
    }


def _estimates_by_request_id(result: RunResult) -> dict[str, object]:
    primaries = {
        group.primary.usage_observation_id: group.primary.provider_request_id
        for group in result.consolidation.groups
        if group.primary is not None
    }
    return {primaries[row.usage_observation_id]: row for row in result.request_estimates}


def _owners(result: RunResult) -> dict[str | None, int]:
    counts: dict[str | None, int] = {}
    for row in result.ownership:
        counts[row.resolution.application_id] = counts.get(row.resolution.application_id, 0) + 1
    return counts


def _reasons(*reasons: ReviewReason) -> tuple[ReviewReason, ...]:
    return tuple(sorted(reasons, key=lambda reason: reason.value))


def _active_lines(result: RunResult) -> dict[str, BillingLine]:
    return {line.lineage.raw_record_locator: line for line in result.billing.active_snapshot.lines}


# --- The demo against its hand-calculated expectations ------------------------------------


def test_demo_identifies_the_scenario_and_its_references(demo):
    scenario = demo.scenario
    assert scenario.scenario_id == "demo-bedrock-2026-10"
    assert scenario.synthetic is True
    assert scenario.as_of.isoformat() == "2026-11-05T00:00:00+00:00"
    assert scenario.currency == "USD"
    assert scenario.scope.source_account_id == "123456789012"
    assert scenario.scope.payer_account_id == "210987654321"
    assert demo.references.pricing_policy_id == "demo-bedrock-text-v1"
    assert demo.references.allocation_policy_id == "demo-allocation-2026-10"
    assert demo.references.rate_card_version == "demo-rate-card-2026-10"
    assert demo.references.ownership_version == "demo-ownership-2026-10"
    assert demo.warnings == ()


def test_demo_parses_every_record_as_the_worksheet_says(demo, expected):
    evidence = expected["evidence"]
    for source in demo.usage_sources:
        claim = evidence["usage_sources"][source.source_id]
        assert sum(result.records for result in source.results) == claim["records"]
        assert len(source.observations) == claim["accepted"]
        assert len(source.excluded) == claim["excluded"]
        assert len(source.rejections) == claim["relevant_rejections"]
        assert source.complete is claim["complete"]
        assert source.incomplete_reasons == ()
    assert demo.usage_complete is evidence["usage_complete"]

    excluded = {
        (row.record.file, row.record.locator): row.reason.value for row in demo.excluded_records
    }
    assert excluded == {
        (claim["file"], claim["locator"]): claim["reason"]
        for claim in evidence["excluded"].values()
    }
    assert demo.relevant_rejections == ()


def test_demo_keeps_the_replay_and_finds_no_conflict(demo, expected):
    figures = expected["evidence"]["deduplication"]
    deduplication = demo.deduplication
    assert len(deduplication.accepted) == figures["accepted"]
    assert len(deduplication.replays) == figures["replays"]
    assert len(deduplication.conflicts) == figures["conflicts"]

    (replay,) = deduplication.replays
    kept = next(
        o for o in deduplication.accepted if o.usage_observation_id == replay.usage_observation_id
    )
    claim = expected["evidence"]["replays"]["R2"]
    assert (_place(kept), _place(replay)) == (claim["kept"], claim["replay"])


def test_demo_consolidates_and_prices_each_request_as_the_worksheet_says(demo, expected):
    groups = {
        group.primary.provider_request_id: group
        for group in demo.consolidation.groups
        if group.primary is not None
    }
    estimates = _estimates_by_request_id(demo)
    assert len(demo.consolidation.groups) == expected["consolidation"]["groups"]
    assert demo.consolidation.has_unresolved is expected["consolidation"]["has_unresolved"]

    for name, request in expected["requests"].items():
        request_id = request["provider_request_id"]
        group = groups[request_id]
        assert group.status.value == request["consolidation_status"], name
        assert list(group.differing_fields) == request["differing_fields"], name
        assert _place(group.primary) == request["provider_record"], name

        estimate = estimates[request_id]
        assert estimate.status.value == request["estimate_status"], name
        assert estimate.total_amount == Decimal(request["estimate_total"]), name
        components = {c.pricing_metric.value: c for c in estimate.components}
        assert components["input_tokens"].rate_card_id == request["input_rate_id"], name
        assert components["output_tokens"].rate_card_id == request["output_rate_id"], name

    # The provider and gateway disagree on R3's output tokens, and the provider's count is
    # the one priced.
    r3 = groups[expected["requests"]["R3"]["provider_request_id"]]
    gateway = next(o for o in r3.evidence if o is not r3.primary)
    assert gateway.output_tokens == expected["requests"]["R3"]["gateway_output_tokens"]
    assert r3.primary.output_tokens == expected["requests"]["R3"]["output_tokens"]


def test_demo_resolves_ownership_as_the_worksheet_says(demo, expected):
    ownership = _by_request_id(demo)
    assert len(ownership) == 7
    for name, request in expected["requests"].items():
        resolution = ownership[request["provider_request_id"]].resolution
        assert resolution.application_id == request["owner"], name
        assert resolution.status.value == request["attribution_status"], name
        assert (
            None if resolution.evidence_class is None else resolution.evidence_class.value
        ) == request["attribution_class"], name
        assert resolution.mapping_id == request["mapping_id"], name

    assert _owners(demo) == {"support-assistant": 3, "contract-analyzer": 3, None: 1}
    figures = expected["attribution"]
    assert demo.ownership_count(OwnershipStatus.ATTRIBUTED) == figures["attributed"]
    assert demo.ownership_count(OwnershipStatus.UNATTRIBUTED) == figures["unattributed"]
    assert demo.ownership_count(OwnershipStatus.CONFLICT) == figures["conflict"]


def test_demo_billing_history_matches_the_worksheet(demo, expected):
    billing = demo.billing
    claims = expected["billing"]["revisions"]
    assert [row.revision_id for row in billing.revisions] == [PROVISIONAL, FINAL]

    for revision in billing.revisions:
        claim = claims[revision.revision_id]
        assert revision.declaration.chain_position == claim["chain_position"]
        assert revision.parse.records == claim["records"]
        assert len(revision.parse.lines) == claim["accepted_lines"]
        assert len(revision.parse.excluded) == claim["excluded"]
        assert len(revision.parse.rejections) == claim["relevant_rejections"]
        assert revision.complete is claim["complete"]
        assert revision.declaration.declared_final is claim["final"]
        assert revision.applied is claim["applied"]
        assert revision.replacement.status == SnapshotApplyStatus.APPLIED
        assert revision.previous_revision_id == claim["previous_revision"]
        assert revision.replaced_by_revision_id == claim["superseded_by"]
        assert sorted(
            (_place(line) for line in revision.removed_lines), key=lambda p: p["locator"]
        ) == sorted(claim["removed_lines"], key=lambda p: p["locator"])
        assert set(revision.replacement.removed_line_ids) == {
            line.billing_line_id for line in revision.removed_lines
        }
        statuses: dict[str, int] = {}
        for line in revision.parse.lines:
            statuses[line.billing_status.value] = statuses.get(line.billing_status.value, 0) + 1
        assert statuses == claim["line_statuses"]

    assert billing.active_revision_id == expected["billing"]["active_revision"]
    assert billing.is_final is expected["billing"]["is_final"]
    assert billing.provisional is expected["billing"]["provisional_billing"]
    assert billing.adjusts_final_revision is expected["billing"]["adjusts_final_revision"]
    assert billing.stale is expected["billing"]["stale_active_revision"]
    assert billing.state == BillingState.FINAL

    lines = _active_lines(demo)
    for name, claim in expected["billing"]["lines"].items():
        line = lines[claim["locator"]]
        assert line.charge_type.value == claim["charge_type"], name
        assert line.billing_status.value == claim["billing_status"], name
        assert line.net_amount == Decimal(claim["net_amount"]), name


def test_demo_reconciles_and_bridges_to_the_worksheet_figures(demo, expected):
    period = demo.period
    figures = expected["period"]
    assert period.status == PeriodStatus(figures["status"])
    assert period.usage_complete is figures["usage_complete"]
    assert period.is_final is figures["is_final"]
    assert period.estimated_cost == Decimal("4.00") == Decimal(figures["estimated_cost"])
    assert period.actual_usage_cost == Decimal("4.120015") == Decimal(figures["actual_usage_cost"])
    assert period.actual_total_cost == Decimal("3.870015") == Decimal(figures["actual_total_cost"])
    assert period.comparison.status == ComparisonStatus(figures["comparison_status"])
    assert period.comparison.variance_amount == Decimal("0.120015")
    assert period.comparison.variance_percent == Decimal(figures["variance_percent"])
    assert period.snapshot_id == demo.billing.active_snapshot.snapshot_id

    # The run reuses the period's own consolidation and estimates.
    assert demo.consolidation is period.consolidation
    assert demo.request_estimates is period.request_estimates

    bridge = demo.bridge
    claim = expected["bridge"]
    lines = expected["billing"]["lines"]
    assert sorted(line.lineage.raw_record_locator for line in bridge.identified_charges) == sorted(
        lines[name]["locator"] for name in claim["identified_lines"]
    )
    assert bridge.unclassified_charges == ()
    assert bridge.identified_amount == Decimal(claim["identified_amount"])
    assert bridge.unclassified_amount == Decimal(claim["unclassified_amount"])
    assert bridge.usage_difference == Decimal(claim["usage_difference"])
    assert bridge.total_difference == Decimal(claim["total_difference"])
    assert bridge.residual_amount == Decimal(claim["residual_amount"])
    assert bridge.usage_within_tolerance is claim["usage_within_tolerance"]
    assert bridge.requires_review is claim["requires_review"]


def test_demo_review_reasons_are_the_documented_ones(demo, expected):
    assert [reason.value for reason in demo.review_reasons] == expected["review"]["reasons"]
    assert demo.requires_review is expected["review"]["requires_review"]


# --- Incomplete usage ----------------------------------------------------------------------


def test_relevant_usage_rejection_prevents_the_usage_comparison(scenario):
    with (scenario / BEDROCK_B).open("a", encoding="utf-8") as log:
        log.write("this line is not JSON\n")

    result = run_scenario(scenario)

    logs = next(s for s in result.usage_sources if s.source_id == "bedrock-invocation-logs")
    (rejection,) = logs.rejections
    assert (rejection.record.file, rejection.record.locator) == (BEDROCK_B, "line:5")
    assert rejection.reason == RejectionReason.UNREADABLE_RECORD
    assert result.relevant_rejections == (rejection,)
    assert logs.complete is False
    assert logs.incomplete_reasons == (IncompleteReason.RELEVANT_REJECTIONS,)
    assert result.usage_complete is False

    # The bill is still read and totalled, but nothing is compared with it.
    period = result.period
    assert period.status == PeriodStatus.INCOMPLETE_USAGE
    assert period.usage_complete is False
    assert period.comparison is None
    assert period.estimated_cost is None
    assert period.actual_usage_cost == Decimal("4.120015")
    assert period.actual_total_cost == Decimal("3.870015")
    assert result.bridge.residual_amount is None
    assert result.bridge.usage_difference is None
    assert result.bridge.requires_review is True

    # The accepted requests and their owners are kept.
    assert _owners(result) == {"support-assistant": 3, "contract-analyzer": 3, None: 1}
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY, ReviewReason.USAGE_INCOMPLETE
    )


def test_usage_source_declared_incomplete_prevents_the_usage_comparison(scenario):
    _edit(scenario, MANIFEST, lambda m: m["usage_sources"][1].update(declared_complete=False))

    result = run_scenario(scenario)

    gateway = next(s for s in result.usage_sources if s.source_id == "litellm-gateway")
    assert gateway.incomplete_reasons == (IncompleteReason.DECLARED_INCOMPLETE,)
    assert result.usage_complete is False
    assert result.period.status == PeriodStatus.INCOMPLETE_USAGE
    assert ReviewReason.USAGE_INCOMPLETE in result.review_reasons


def test_conflicting_replay_reaches_the_core_and_keeps_usage_unresolved(scenario):
    # The redelivered copy of R2 now reports a different output count than the original.
    _replace_text(scenario, BEDROCK_B, '"outputTokenCount":50000}', '"outputTokenCount":50001}')

    result = run_scenario(scenario)

    # Every source is complete, but the conflict is not settled by picking one copy.
    assert result.usage_complete is True
    (conflict,) = result.deduplication.conflicts
    assert len(conflict.observations) == 2
    assert result.consolidation.has_unresolved is True
    assert result.period.status == PeriodStatus.INCOMPLETE_USAGE
    assert result.period.comparison is None

    # R2's gateway event is left without its provider record, so its owner is not decided.
    unresolved = [
        row
        for row in result.ownership
        if row.consolidation.status == ConsolidationStatus.UNRESOLVED
    ]
    assert len(unresolved) == 1
    assert unresolved[0].resolution.reason == OwnershipReason.REQUEST_NOT_CONSOLIDATED
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY, ReviewReason.CONSOLIDATION_UNRESOLVED
    )


# --- Missing pricing information ---------------------------------------------------------


def test_missing_rate_stays_unknown_and_prevents_the_comparison(scenario):
    _edit(
        scenario,
        RATE_CARD,
        lambda card: card.update(
            rates=[r for r in card["rates"] if r["rate_card_id"] != "demo-large-output-2026-01"]
        ),
    )

    result = run_scenario(scenario)

    estimates = _estimates_by_request_id(result)
    large = {"R3", "R4", "R6"}
    expected_requests = json.loads(EXPECTED.read_text(encoding="utf-8"))["requests"]
    for name, request in expected_requests.items():
        estimate = estimates[request["provider_request_id"]]
        components = {c.pricing_metric.value: c for c in estimate.components}
        if name in large:
            assert estimate.status == RequestEstimateStatus.INCOMPLETE, name
            assert estimate.total_amount is None, name
            assert components["output_tokens"].status == EstimateStatus.MISSING_RATE, name
            assert components["output_tokens"].amount is None, name
            assert components["input_tokens"].amount == Decimal(request["input_amount"]), name
        else:
            assert estimate.total_amount == Decimal(request["estimate_total"]), name

    period = result.period
    assert period.status == PeriodStatus.INCOMPLETE_PRICING
    assert period.estimated_cost is None
    assert period.comparison is None
    assert period.actual_total_cost == Decimal("3.870015")
    assert result.bridge.residual_amount is None
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY, ReviewReason.PRICING_INCOMPLETE
    )


def test_missing_quantity_stays_unknown_and_prevents_the_comparison(scenario):
    # R6 is logged only by the provider; its output count is removed.
    _replace_text(
        scenario,
        BEDROCK_B,
        '"output":{"outputContentType":"application/json","outputTokenCount":20000}}',
        '"output":{"outputContentType":"application/json"}}',
    )

    result = run_scenario(scenario)

    r6 = _estimates_by_request_id(result)["3f9a1c52-6b1e-4d0a-9c11-000000000006"]
    output = next(c for c in r6.components if c.pricing_metric.value == "output_tokens")
    assert output.quantity is None
    assert output.status == EstimateStatus.MISSING_QUANTITY
    assert output.amount is None
    assert r6.total_amount is None
    assert result.usage_complete is True
    assert result.period.status == PeriodStatus.INCOMPLETE_PRICING
    assert result.period.estimated_cost is None
    assert ReviewReason.PRICING_INCOMPLETE in result.review_reasons


# --- Billing revisions ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("make_incomplete", "reasons"),
    [
        (
            lambda d: _edit(d, MANIFEST, _declare(FINAL, declared_complete=False)),
            (IncompleteReason.DECLARED_INCOMPLETE,),
        ),
        (
            lambda d: _replace_text(d, FINAL_CSV, ",-1.0000000000,", ",minus one,"),
            (IncompleteReason.RELEVANT_REJECTIONS,),
        ),
    ],
    ids=["declared-incomplete", "relevant-rejection"],
)
def test_incomplete_newer_bill_leaves_the_older_bill_active_and_stale(
    scenario, make_incomplete, reasons
):
    make_incomplete(scenario)

    result = run_scenario(scenario)
    billing = result.billing
    provisional, final = billing.revisions

    assert final.applied is False
    assert final.replacement is None
    assert final.incomplete_reasons == reasons
    assert final.parse.lines  # its accepted lines are kept, unapplied

    assert billing.active_revision_id == PROVISIONAL
    assert provisional.replaced_by_revision_id is None
    assert billing.stale is True
    assert billing.stale_because == (FINAL,)
    assert billing.state == BillingState.PROVISIONAL
    assert billing.provisional is True
    assert billing.is_final is False

    # Worksheet W21: the provisional bill is the four usage rows and the fee, with no
    # credit. Usage is 4.120015 (W31) and the total 4.870015. The estimate is still 4.00
    # (W20), so the variance is 0.120015, the total difference 4.870015 - 4.00 = 0.870015,
    # and the residual 0.870015 - 0.75 = 0.120015.
    period = result.period
    assert period.is_final is False
    assert period.actual_usage_cost == Decimal("4.120015")
    assert period.actual_total_cost == Decimal("4.870015")
    assert period.comparison.variance_amount == Decimal("0.120015")
    assert result.bridge.identified_amount == Decimal("0.75")
    assert result.bridge.total_difference == Decimal("0.870015")
    assert result.bridge.residual_amount == Decimal("0.120015")
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY,
        ReviewReason.STALE_ACTIVE_REVISION,
        ReviewReason.USAGE_VARIANCE_OUTSIDE_TOLERANCE,
    )


def test_no_complete_bill_reports_billing_incomplete_and_keeps_usage(scenario):
    _edit(scenario, MANIFEST, _declare(PROVISIONAL, declared_complete=False))
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    result = run_scenario(scenario)
    billing = result.billing

    assert billing.complete is False
    assert billing.active_revision_id is None
    assert billing.active_snapshot is None
    assert billing.state == BillingState.INCOMPLETE
    assert billing.stale is False
    assert billing.provisional is False and billing.is_final is False
    assert all(not row.applied for row in billing.revisions)
    assert all(
        row.incomplete_reasons == (IncompleteReason.DECLARED_INCOMPLETE,)
        for row in billing.revisions
    )

    # No bill is invented, so there is nothing to compare or bridge.
    assert result.period is None
    assert result.bridge is None

    # Usage, prices per request and ownership are still available.
    assert result.usage_complete is True
    assert len(result.consolidation.groups) == 7
    assert len(result.deduplication.replays) == 1
    assert all(row.status == RequestEstimateStatus.PRICED for row in result.request_estimates)
    assert _owners(result) == {"support-assistant": 3, "contract-analyzer": 3, None: 1}
    assert result.review_reasons == _reasons(
        ReviewReason.BILLING_INCOMPLETE, ReviewReason.CONSOLIDATION_DISCREPANCY
    )


def _add_correction(directory: Path, *, supersedes: str = FINAL) -> None:
    """Declare an invoiced correction that bills large-model output at 56,000 tokens.

    The final bill charged 56,001 large-output tokens, one more than the provider logs
    record (worksheet W62). The correction bills 56,000 at the same rate, 0.84, and keeps
    every other row as it was.
    """
    file = "sources/cur/cur2-2026-10-correction.csv"
    text = (directory / FINAL_CSV).read_text(encoding="utf-8")
    old = "56001,tokens,0.0000150000,0.8400150000,"
    assert text.count(old) == 1
    (directory / file).write_text(
        text.replace(old, "56000,tokens,0.0000150000,0.8400000000,"), encoding="utf-8"
    )
    row = {
        "revision_id": CORRECTION,
        "profile": "synthetic-cur2-bedrock/v1",
        "source_version": "cur2-2026-10-v3",
        "file": file,
        "declared_complete": True,
        "declared_final": True,
        "supersedes": supersedes,
    }
    _edit(directory, MANIFEST, lambda m: m["billing_revisions"].append(row))


def test_correction_after_a_final_bill_becomes_the_active_adjusted_bill(scenario):
    _add_correction(scenario)

    result = run_scenario(scenario)
    billing = result.billing
    _, final, correction = billing.revisions

    assert [row.applied for row in billing.revisions] == [True, True, True]
    assert final.replaced_by_revision_id == CORRECTION
    assert correction.previous_revision_id == FINAL
    assert correction.declaration.adjusts_final_revision is True
    # The correction keeps every line's grain, so it replaces amounts and removes nothing.
    assert correction.removed_lines == ()
    assert {line.billing_line_id for line in correction.parse.lines} == {
        line.billing_line_id for line in final.parse.lines
    }
    assert {line.billing_status for line in correction.parse.lines} == {BillingStatus.ADJUSTED}

    assert billing.active_revision_id == CORRECTION
    assert billing.state == BillingState.ADJUSTED
    assert billing.adjusts_final_revision is True
    assert billing.is_final is True
    assert billing.provisional is False
    assert billing.stale is False

    # Usage 0.792 + 0.868 + 1.62 + 0.84 = 4.12; total 4.12 + 0.75 - 1.00 = 3.87.
    # Variance 4.12 - 4.00 = 0.12, which is 3 percent; total difference 3.87 - 4.00 = -0.13;
    # residual -0.13 - (-0.25) = 0.12. The variance still exceeds 0.04 (W36).
    period = result.period
    assert period.is_final is True
    assert period.actual_usage_cost == Decimal("4.12")
    assert period.actual_total_cost == Decimal("3.87")
    assert period.comparison.variance_amount == Decimal("0.12")
    assert period.comparison.variance_percent == Decimal(3)
    assert result.bridge.total_difference == Decimal("-0.13")
    assert result.bridge.residual_amount == Decimal("0.12")
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY, ReviewReason.USAGE_VARIANCE_OUTSIDE_TOLERANCE
    )


def test_skipped_middle_revision_is_bypassed_against_the_actual_head(scenario):
    _add_correction(scenario)
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    result = run_scenario(scenario)
    provisional, final, correction = result.billing.revisions

    assert final.applied is False
    assert correction.applied is True
    # The correction replaces the bill that was actually active, not the one it declares.
    assert correction.declaration.supersedes == FINAL
    assert correction.previous_revision_id == PROVISIONAL
    assert provisional.replaced_by_revision_id == CORRECTION
    assert correction.replacement.previous_snapshot_id == provisional.parse.snapshot.snapshot_id
    # The provisional usage rows have a shorter window (W23), so all four are removed.
    assert sorted(line.lineage.raw_record_locator for line in correction.removed_lines) == [
        "row:1",
        "row:2",
        "row:3",
        "row:4",
    ]
    assert result.billing.active_revision_id == CORRECTION
    assert result.billing.stale is False
    assert ReviewReason.STALE_ACTIVE_REVISION not in result.review_reasons


# --- Input errors and ownership conflicts --------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "field", "record"),
    [
        (",SYN-INV-2026-10-0001,", ",,", "billing_status", "row:1"),
        (",0.7920000000,", ",0.7920000001,", "net_amount", "row:1"),
    ],
    ids=["provisional-line-in-final-revision", "amount-finer-than-unit"],
)
def test_input_contradiction_stops_the_run_with_file_and_field(scenario, old, new, field, record):
    path = scenario / FINAL_CSV
    lines = path.read_text(encoding="utf-8").split("\n")
    assert old in lines[1]
    lines[1] = lines[1].replace(old, new)
    path.write_text("\n".join(lines), encoding="utf-8")

    with pytest.raises(InputError) as caught:
        run_scenario(scenario)
    assert (caught.value.file, caught.value.field, caught.value.record) == (
        FINAL_CSV,
        field,
        record,
    )


def test_ownership_conflict_stays_visible_and_leaves_the_figures_alone(scenario, demo):
    conflicting = {
        "mapping_id": "own-conflict",
        "evidence_class": "application_identity",
        "evidence_key": "support-assistant",
        "application_id": "another-application",
        "product_id": None,
        "team_id": None,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
    }
    _edit(scenario, OWNERSHIP, lambda refs: refs["mappings"].append(conflicting))

    result = run_scenario(scenario)

    assert result.ownership_count(OwnershipStatus.CONFLICT) == 3
    assert _owners(result) == {None: 4, "contract-analyzer": 3}
    for row in result.ownership:
        if row.resolution.status == OwnershipStatus.CONFLICT:
            assert row.resolution.conflicting_application_ids == (
                "another-application",
                "support-assistant",
            )
    assert result.period == demo.period
    assert result.bridge == demo.bridge
    assert result.billing == demo.billing
    assert result.review_reasons == demo.review_reasons


# --- Determinism ----------------------------------------------------------------------------


def test_repeated_runs_are_equal(demo):
    assert run_scenario(demo_scenario_directory()) == demo


def test_result_ignores_location_and_manifest_listing_order(tmp_path, demo):
    for name in ("one", "two/deeper"):
        with as_file(demo_scenario_directory()) as source:
            shutil.copytree(source, tmp_path / name)

    def reorder(manifest: dict) -> None:
        manifest["usage_sources"].reverse()
        for source in manifest["usage_sources"]:
            source["files"].reverse()
        manifest["billing_revisions"].reverse()
        manifest["pricing"]["required_metrics"].reverse()

    _edit(tmp_path / "two/deeper", MANIFEST, reorder)

    assert run_scenario(tmp_path / "one") == demo
    reordered = run_scenario(tmp_path / "two/deeper")
    # The rewritten manifest has different bytes, so only its recorded digest differs.
    assert replace(reordered, input_files=demo.input_files) == demo
    changed = {row.path for row in set(reordered.input_files) ^ set(demo.input_files)}
    assert changed == {MANIFEST}


def test_run_uses_the_loaded_configuration_without_reloading_it(scenario, demo):
    inputs = load_scenario(scenario)
    (scenario / MANIFEST).unlink()
    shutil.rmtree(scenario / "reference")

    assert run_inputs(inputs) == demo


def test_input_digests_describe_the_bytes_the_run_consumed(scenario):
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    rate_card_loaded = (scenario / RATE_CARD).read_bytes()
    inputs = load_scenario(scenario)
    # After loading, the rate card changes on disk, which the run must not reread, and a
    # BEDROCK_B record changes too, which the run reads only now, as evidence.
    (scenario / RATE_CARD).write_bytes(rate_card_loaded + b"\n")
    evidence = (scenario / BEDROCK_B).read_bytes().replace(b'"inputTokenCount"', b'"inputTokens"')
    assert evidence != (scenario / BEDROCK_B).read_bytes()
    (scenario / BEDROCK_B).write_bytes(evidence)

    files = {row.path: row for row in run_inputs(inputs).input_files}

    assert files[RATE_CARD].role.value == "reference"
    assert files[RATE_CARD].sha256 == digest(rate_card_loaded)
    assert files[RATE_CARD].sha256 != digest((scenario / RATE_CARD).read_bytes())
    assert files[BEDROCK_B].role.value == "evidence"
    assert (files[BEDROCK_B].sha256, files[BEDROCK_B].size) == (digest(evidence), len(evidence))
    assert files[MANIFEST].role.value == "manifest"
    assert sorted(files) == [row.path for row in run_inputs(inputs).input_files]


def test_every_timestamp_the_run_stamps_is_the_manifest_as_of(demo):
    as_of = demo.scenario.as_of
    records = [
        *(o for source in demo.usage_sources for o in source.observations),
        *(line for revision in demo.billing.revisions for line in revision.parse.lines),
    ]
    assert records
    for record in records:
        assert record.normalized_at == as_of
        assert record.lineage.ingested_at == as_of
        assert not Path(record.lineage.raw_object_uri).is_absolute()


# --- Allocation -----------------------------------------------------------------------------

COST_SHARE = AllocationMethod.POOLED_ESTIMATED_COST_SHARE
REQUEST_SHARE = AllocationMethod.POOLED_REQUEST_SHARE
FINAL_USAGE_ROWS = ("row:1", "row:2", "row:4", "row:5")
FEE_TAG = '"{""user_application"":""contract-analyzer""}"'


def _allocated(result: RunResult) -> dict[str, LineAllocation]:
    return {row.line.lineage.raw_record_locator: row for row in result.allocation.lines}


def _shares(row: LineAllocation) -> dict[str, Decimal]:
    return {share.owner_id: share.amount for share in row.shares}


def _basis_label(row: LineAllocation) -> str:
    """The worksheet's `basis`: the rule's method, or `default_method` when no rule applied."""
    return "default_method" if row.from_default else row.policy_method.value


def _owner_totals(result: RunResult) -> dict[str, Decimal]:
    return {row.owner_id: row.total for row in result.allocation.by_owner}


def _use_request_share(policy: dict) -> None:
    for rule in policy["rules"]:
        if rule["charge_type"] == "variable_usage":
            rule["method"] = "pooled_request_share"


def test_demo_allocation_matches_the_worksheet_line_by_line(demo, expected):
    allocation = demo.allocation
    claim = expected["allocation"]
    assert allocation.allocation_policy_id == claim["allocation_policy_id"]
    assert allocation.monetary_unit == Decimal(claim["monetary_unit"])
    assert allocation.currency == "USD"
    assert allocation.revision_id == FINAL
    assert allocation.snapshot_id == demo.billing.active_snapshot.snapshot_id
    assert allocation.stale is False

    # W48: one pooled set of weights, whose total is the period's estimated cost.
    basis = allocation.basis(COST_SHARE)
    assert {row.owner_id or "unowned": row.weight for row in basis.weights} == {
        owner: Decimal(weight) for owner, weight in claim["usage_weights"].items()
    }
    assert basis.unattributed_weight == Decimal("0.20")
    assert basis.conflict_weight == Decimal(0)
    assert basis.total_weight == demo.period.estimated_cost
    assert allocation.bases == (basis,)

    lines = _allocated(demo)
    assert len(lines) == len(claim["lines"])
    for name, line_claim in claim["lines"].items():
        row = lines[expected["billing"]["lines"][name]["locator"]]
        assert row.kind.value == line_claim["method"], name
        assert _basis_label(row) == line_claim["basis"], name
        assert _shares(row) == {
            owner: Decimal(amount) for owner, amount in line_claim["shares"].items()
        }, name
        assert row.unallocated_amount == Decimal(line_claim["unallocated"]), name
        assert [reason.value for reason in row.unallocated_reasons] == line_claim[
            "unallocated_reasons"
        ], name
        if "mapping_id" in line_claim:
            assert row.mapping_ids == (line_claim["mapping_id"],), name
        assert row.snapshot_id == allocation.snapshot_id, name
        assert row.revision_id == FINAL, name
        assert row.allocation.allocation_policy_id == claim["allocation_policy_id"], name
        assert row.allocation.original_amount == row.line.net_amount, name

    owners = {row.owner_id: row for row in allocation.by_owner}
    assert set(owners) == set(claim["by_owner"])
    for owner, owner_claim in claim["by_owner"].items():
        assert owners[owner].direct == Decimal(owner_claim["direct"]), owner
        assert owners[owner].usage_weighted == Decimal(owner_claim["usage_weighted"]), owner
        assert owners[owner].total == Decimal(owner_claim["total"]), owner

    assert allocation.allocated_total == Decimal(claim["allocated_total"])
    assert allocation.unallocated_total == Decimal(claim["unallocated_total"])


def test_demo_allocation_totals_conserve_the_actual_bill(demo):
    allocation = demo.allocation
    assert _owner_totals(demo) == {
        "contract-analyzer": Decimal("3.634010"),
        "support-assistant": Decimal("1.030004"),
    }
    # W60: the unallocated credit of -1.00 exceeds the unowned 0.206001 of usage.
    assert allocation.unallocated_total == Decimal("-0.793999")
    assert allocation.total_amount == Decimal("3.870015") == demo.period.actual_total_cost
    assert allocation.allocated_total + allocation.unallocated_total == Decimal("3.870015")
    assert allocation.unallocated_reasons == (
        UnallocatedReason.POLICY_UNALLOCATED,
        UnallocatedReason.UNATTRIBUTED_USAGE,
    )
    # The bridge still carries the whole variance as its residual (W61).
    assert demo.bridge.residual_amount == Decimal("0.120015")


def test_changing_the_policy_changes_only_the_allocation(scenario, demo):
    _edit(scenario, POLICY, _use_request_share)

    result = run_scenario(scenario)

    for name in ("billing", "period", "bridge", "consolidation", "request_estimates", "ownership"):
        assert getattr(result, name) == getattr(demo, name), name
    assert result.review_reasons == demo.review_reasons
    assert result.allocation != demo.allocation

    # W43 to W46: three requests each for contract-analyzer and support-assistant, and R7
    # unattributed, so the weights are 3 : 3 : 1. Each usage line in micro-dollars:
    # small-input 792,000 × 3/7 = 339,428.571... twice and × 1/7 = 113,142.857...; the 2
    # units left go to the ownerless remainder 0.857 and then to contract-analyzer, which
    # wins the 0.571 tie by owner order. small-output 868,000 divides exactly into
    # 372,000, 372,000 and 124,000. large-input 1,620,000 gives 694,285.714... twice and
    # 231,428.571...; the 2 units left go to both named owners. large-output 840,015
    # gives 360,006.428... twice and 120,002.142...; the 1 unit left goes to
    # contract-analyzer.
    basis = result.allocation.basis(REQUEST_SHARE)
    assert basis.weight_unit == "requests"
    assert {row.owner_id: row.weight for row in basis.weights} == {
        "contract-analyzer": Decimal(3),
        "support-assistant": Decimal(3),
        None: Decimal(1),
    }
    expected_shares = {
        "row:1": ("0.339429", "0.339428", "0.113143"),
        "row:2": ("0.372", "0.372", "0.124"),
        "row:4": ("0.694286", "0.694286", "0.231428"),
        "row:5": ("0.360007", "0.360006", "0.120002"),
    }
    lines = _allocated(result)
    for locator, (analyzer, assistant, unowned) in expected_shares.items():
        row = lines[locator]
        assert row.policy_method == REQUEST_SHARE, locator
        assert row.kind == AllocationKind.USAGE_WEIGHTED, locator
        assert _shares(row) == {
            "contract-analyzer": Decimal(analyzer),
            "support-assistant": Decimal(assistant),
        }, locator
        assert row.unallocated_amount == Decimal(unowned), locator
    # contract-analyzer 1.765722 + 0.75 fee; support-assistant 1.765720; unallocated
    # 0.588573 - 1.00.
    assert _owner_totals(result) == {
        "contract-analyzer": Decimal("2.515722"),
        "support-assistant": Decimal("1.765720"),
    }
    assert result.allocation.unallocated_total == Decimal("-0.411427")


def _assert_usage_lines_blocked(result: RunResult, reason: UnallocatedReason) -> None:
    lines = _allocated(result)
    for locator in FINAL_USAGE_ROWS:
        row = lines[locator]
        assert row.kind == AllocationKind.USAGE_WEIGHTED, locator
        assert row.shares == (), locator
        assert row.unallocated_amount == row.line.net_amount, locator
        assert row.unallocated_reasons == (reason,), locator
    # The fee is allocated directly whatever the usage evidence, and the credit stays
    # unallocated: 0.75 allocated, 4.120015 - 1.00 = 3.120015 unallocated.
    assert _shares(lines["row:6"]) == {"contract-analyzer": Decimal("0.75")}
    assert lines["row:7"].unallocated_amount == Decimal("-1.00")
    assert result.allocation.allocated_total == Decimal("0.75")
    assert result.allocation.unallocated_total == Decimal("3.120015")


def test_incomplete_usage_leaves_usage_charges_unallocated(scenario):
    with (scenario / BEDROCK_B).open("a", encoding="utf-8") as log:
        log.write("this line is not JSON\n")

    result = run_scenario(scenario)

    assert result.usage_complete is False
    _assert_usage_lines_blocked(result, UnallocatedReason.INCOMPLETE_USAGE)
    # Allocation adds no review reason of its own.
    assert result.review_reasons == _reasons(
        ReviewReason.CONSOLIDATION_DISCREPANCY, ReviewReason.USAGE_INCOMPLETE
    )


def test_unresolved_consolidation_leaves_usage_charges_unallocated(scenario):
    _replace_text(scenario, BEDROCK_B, '"outputTokenCount":50000}', '"outputTokenCount":50001}')

    result = run_scenario(scenario)

    assert result.usage_complete is True
    assert result.consolidation.has_unresolved is True
    _assert_usage_lines_blocked(result, UnallocatedReason.UNRESOLVED_CONSOLIDATION)


def test_missing_price_blocks_the_cost_share_but_not_the_request_share(scenario):
    _edit(
        scenario,
        RATE_CARD,
        lambda card: card.update(
            rates=[r for r in card["rates"] if r["rate_card_id"] != "demo-large-output-2026-01"]
        ),
    )

    priced_by_cost = run_scenario(scenario)
    _assert_usage_lines_blocked(priced_by_cost, UnallocatedReason.INCOMPLETE_ESTIMATES)
    basis = priced_by_cost.allocation.basis(COST_SHARE)
    unknown = [row for row in basis.requests if row.weight is None]
    assert len(unknown) == 3  # R3, R4 and R6 use the large model
    assert all(row.estimate_status == RequestEstimateStatus.INCOMPLETE for row in unknown)

    _edit(scenario, POLICY, _use_request_share)
    counted = run_scenario(scenario)
    # The request evidence is complete, so the counts of the policy-change test apply.
    assert _owner_totals(counted) == {
        "contract-analyzer": Decimal("2.515722"),
        "support-assistant": Decimal("1.765720"),
    }
    assert counted.allocation.unallocated_reasons == (
        UnallocatedReason.POLICY_UNALLOCATED,
        UnallocatedReason.UNATTRIBUTED_USAGE,
    )
    assert ReviewReason.PRICING_INCOMPLETE in counted.review_reasons


def test_no_complete_bill_allocates_nothing(scenario):
    _edit(scenario, MANIFEST, _declare(PROVISIONAL, declared_complete=False))
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    result = run_scenario(scenario)

    assert result.billing.active_snapshot is None
    assert result.allocation is None
    assert _owners(result) == {"support-assistant": 3, "contract-analyzer": 3, None: 1}


def test_a_stale_bill_is_allocated_as_itself(scenario):
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    result = run_scenario(scenario)
    provisional = result.billing.revisions[0]
    allocation = result.allocation

    assert allocation.revision_id == PROVISIONAL
    assert allocation.snapshot_id == provisional.parse.snapshot.snapshot_id
    assert allocation.stale_because == (FINAL,)
    assert allocation.stale is True
    assert {row.snapshot_id for row in allocation.lines} == {allocation.snapshot_id}
    assert {row.revision_id for row in allocation.lines} == {PROVISIONAL}

    # The provisional bill has the same four usage amounts and the fee, and no credit
    # (W21), so the worksheet's shares W49 to W55 apply to its rows 1, 2, 3, 4 and 6.
    lines = _allocated(result)
    assert sorted(lines) == ["row:1", "row:2", "row:3", "row:4", "row:6"]
    claims = json.loads(EXPECTED.read_text(encoding="utf-8"))["allocation"]["lines"]
    names = {
        "row:1": "small-input",
        "row:2": "small-output",
        "row:3": "large-input",
        "row:4": "large-output",
        "row:6": "fee",
    }
    for locator, name in names.items():
        assert _shares(lines[locator]) == {
            owner: Decimal(amount) for owner, amount in claims[name]["shares"].items()
        }, locator
        assert lines[locator].unallocated_amount == Decimal(claims[name]["unallocated"]), locator
    # Allocated 4.664014 (W59); unallocated is the unowned usage alone, 0.206001 (W60).
    assert allocation.allocated_total == Decimal("4.664014")
    assert allocation.unallocated_total == Decimal("0.206001")
    assert allocation.total_amount == Decimal("4.870015") == result.period.actual_total_cost


def test_conflicting_and_unknown_ownership_stay_apart_in_the_allocation(scenario, demo):
    conflicting = {
        "mapping_id": "own-conflict",
        "evidence_class": "application_identity",
        "evidence_key": "support-assistant",
        "application_id": "another-application",
        "product_id": None,
        "team_id": None,
        "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None,
    }
    _edit(scenario, OWNERSHIP, lambda refs: refs["mappings"].append(conflicting))

    result = run_scenario(scenario)

    # R1 to R3 (1.00) are now in conflict and R7 (0.20) is still unattributed, so
    # contract-analyzer's 2.80 is 0.7 of the 4.00 weight and the ownerless 1.20 is 0.3.
    basis = result.allocation.basis(COST_SHARE)
    assert basis.conflict_weight == Decimal("1.00")
    assert basis.unattributed_weight == Decimal("0.20")
    assert {row.owner_id: row.weight for row in basis.weights} == {
        "contract-analyzer": Decimal("2.80"),
        None: Decimal("1.20"),
    }
    # In micro-dollars: 554,400 / 237,600; 607,600 / 260,400; 1,134,000 / 486,000; and
    # 840,015 gives 588,010.5 and 252,004.5, whose one remaining unit goes to the named
    # owner on the tie.
    expected_shares = {
        "row:1": ("0.5544", "0.2376"),
        "row:2": ("0.6076", "0.2604"),
        "row:4": ("1.134", "0.486"),
        "row:5": ("0.588011", "0.252004"),
    }
    lines = _allocated(result)
    for locator, (analyzer, unowned) in expected_shares.items():
        row = lines[locator]
        assert _shares(row) == {"contract-analyzer": Decimal(analyzer)}, locator
        assert row.unallocated_amount == Decimal(unowned), locator
        assert row.unallocated_reasons == (
            UnallocatedReason.OWNERSHIP_CONFLICT,
            UnallocatedReason.UNATTRIBUTED_USAGE,
        ), locator
    # 2.884011 + 0.75; unallocated 1.236004 - 1.00.
    assert _owner_totals(result) == {"contract-analyzer": Decimal("3.634011")}
    assert result.allocation.unallocated_total == Decimal("0.236004")
    assert result.period == demo.period
    assert result.bridge == demo.bridge


def test_fee_without_its_tag_stays_unallocated(scenario):
    _replace_text(scenario, FINAL_CSV, FEE_TAG, "")

    result = run_scenario(scenario)

    fee = _allocated(result)["row:6"]
    assert fee.kind == AllocationKind.DIRECT
    assert fee.shares == ()
    assert fee.unallocated_amount == Decimal("0.75")
    assert fee.unallocated_reasons == (UnallocatedReason.UNTAGGED,)
    # contract-analyzer keeps only its usage-weighted 2.88401 (W57); the unallocated total
    # is -0.793999 + 0.75.
    assert _owner_totals(result)["contract-analyzer"] == Decimal("2.88401")
    assert result.allocation.unallocated_total == Decimal("-0.043999")


def test_fee_without_a_usage_start_is_not_evaluated(scenario):
    _replace_text(scenario, FINAL_CSV, ",Fee,2026-10-01T00:00:00Z,", ",Fee,,")

    result = run_scenario(scenario)

    fee = _allocated(result)["row:6"]
    assert fee.line.usage_start is None
    assert fee.unallocated_reasons == (UnallocatedReason.NO_EVALUATION_TIME,)
    assert fee.tag_ownership.evaluated_at is None
    assert fee.unallocated_amount == Decimal("0.75")


def test_allocation_uses_the_policy_of_the_loaded_inputs(scenario, demo):
    inputs = load_scenario(scenario)
    changed = replace(
        inputs,
        allocation_policy=replace(
            inputs.allocation_policy,
            rules=(AllocationRule(charge_type=ChargeType.VARIABLE_USAGE, method=REQUEST_SHARE),),
        ),
    )
    (scenario / MANIFEST).unlink()
    shutil.rmtree(scenario / "reference")

    result = run_inputs(changed)

    # The fee has no rule now, so it falls to the default and stays unallocated.
    fee = _allocated(result)["row:6"]
    assert fee.from_default is True
    assert fee.unallocated_reasons == (UnallocatedReason.POLICY_UNALLOCATED,)
    assert result.allocation.basis(REQUEST_SHARE) is not None
    assert result.period == demo.period
    assert result.bridge == demo.bridge


def test_the_ambient_decimal_context_does_not_change_the_run(demo):
    with localcontext(Context(prec=2, rounding=ROUND_DOWN)):
        result = run_scenario(demo_scenario_directory())
    assert result == demo
