"""Feed the parsed demo evidence to the financial core and compare with the worksheet.

These tests compose the parsers with the existing core functions directly. They check
that the parsed records are what the core needs, not how a run is orchestrated.
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    ScenarioInputs,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.reconciliation import ComparisonStatus
from ai_cost_intelligence.contracts.usage import UsageObservation
from ai_cost_intelligence.normalization.deduplication import deduplicate_usage
from ai_cost_intelligence.normalization.parsers import (
    BillingParseResult,
    UsageParseResult,
    parse_bedrock_invocation_log,
    parse_cur_revision,
    parse_litellm_gateway_events,
    usage_source_complete,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import apply_billing_snapshot
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    consolidate_bedrock_requests,
)
from ai_cost_intelligence.reconciliation.explanations import build_cost_bridge
from ai_cost_intelligence.reconciliation.period import PeriodStatus, reconcile_bedrock_period
from ai_cost_intelligence.reconciliation.pricing import estimate_request

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"


@pytest.fixture(scope="module")
def demo() -> ScenarioInputs:
    return load_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def usage(demo) -> dict[str, list[UsageParseResult]]:
    manifest = demo.manifest
    results: dict[str, list[UsageParseResult]] = {}
    for source in manifest.usage_sources:
        parse = (
            parse_bedrock_invocation_log
            if source.profile == BEDROCK_INVOCATION_LOG_PROFILE
            else parse_litellm_gateway_events
        )
        results[source.source_id] = [
            parse(
                demo.evidence_bytes(file),
                source=source,
                file=file,
                scope=manifest.scope,
                as_of=manifest.as_of,
                catalog=demo.model_catalog,
            )
            for file in source.files
        ]
    return results


@pytest.fixture(scope="module")
def billing(demo) -> list[BillingParseResult]:
    manifest = demo.manifest
    return [
        parse_cur_revision(
            demo.evidence_bytes(revision.file),
            revision=revision,
            scope=manifest.scope,
            currency=manifest.currency,
            as_of=manifest.as_of,
            catalog=demo.model_catalog,
            monetary_unit=demo.allocation_policy.monetary_unit,
        )
        for revision in manifest.billing_revisions
    ]


def _observations(usage) -> list[UsageObservation]:
    return [o for results in usage.values() for result in results for o in result.observations]


def _place(observation: UsageObservation) -> dict[str, str]:
    lineage = observation.lineage
    return {"file": lineage.raw_object_uri, "locator": lineage.raw_record_locator}


def test_deduplication_finds_the_worksheet_replay(usage, expected):
    deduplication = deduplicate_usage(_observations(usage))
    figures = expected["evidence"]["deduplication"]

    assert len(deduplication.accepted) == figures["accepted"]
    assert len(deduplication.replays) == figures["replays"]
    assert len(deduplication.conflicts) == figures["conflicts"]

    (replay,) = deduplication.replays
    claim = expected["evidence"]["replays"]["R2"]
    kept = next(
        o for o in deduplication.accepted if o.usage_observation_id == replay.usage_observation_id
    )
    assert (_place(kept), _place(replay)) == (claim["kept"], claim["replay"])


def test_consolidation_pairs_provider_and_gateway_as_the_worksheet_says(usage, expected):
    batch = consolidate_bedrock_requests(_observations(usage))
    figures = expected["consolidation"]

    assert len(batch.groups) == figures["groups"]
    for status in ConsolidationStatus:
        count = sum(1 for group in batch.groups if group.status == status)
        assert count == figures[status.value], status
    assert batch.has_unresolved is figures["has_unresolved"]

    by_request = {group.primary.provider_request_id: group for group in batch.groups}
    for name, request in expected["requests"].items():
        group = by_request[request["provider_request_id"]]
        assert group.status.value == request["consolidation_status"], name
        assert list(group.differing_fields) == request["differing_fields"], name
        assert _place(group.primary) == request["provider_record"], name
        gateway = [o for o in group.evidence if o is not group.primary]
        assert [_place(o) for o in gateway] == (
            [] if request["gateway_record"] is None else [request["gateway_record"]]
        ), name


def test_primary_requests_price_as_the_worksheet_says(demo, usage, expected):
    batch = consolidate_bedrock_requests(_observations(usage))
    pricing = demo.manifest.pricing
    total = Decimal(0)

    for group in batch.groups:
        estimate = estimate_request(
            group.primary,
            pricing_policy_id=pricing.pricing_policy_id,
            required_metrics=pricing.required_metrics,
            rates=demo.rate_card.rates,
            currency=demo.manifest.currency,
        )
        request = next(
            r
            for r in expected["requests"].values()
            if r["provider_request_id"] == group.primary.provider_request_id
        )
        assert estimate.status.value == request["estimate_status"]
        assert estimate.total_amount == Decimal(request["estimate_total"])
        components = {c.pricing_metric.value: c for c in estimate.components}
        assert components["input_tokens"].rate_card_id == request["input_rate_id"]
        assert components["output_tokens"].rate_card_id == request["output_rate_id"]
        total += estimate.total_amount

    assert total == Decimal(expected["estimates"]["estimated_usage_cost"])


def test_parsed_evidence_reconciles_to_the_worksheet_figures(demo, usage, billing, expected):
    manifest = demo.manifest
    usage_complete = all(
        usage_source_complete(source, usage[source.source_id]) for source in manifest.usage_sources
    )
    assert usage_complete is expected["evidence"]["usage_complete"]

    # Replay the declared chain through the snapshot guard, each revision expecting the last.
    active = None
    for revision, result in zip(manifest.billing_revisions, billing, strict=True):
        assert result.complete
        replacement = apply_billing_snapshot(
            active,
            result.snapshot,
            expected_current_snapshot_id=None if active is None else active.snapshot_id,
        )
        active = replacement.active_snapshot
    final = manifest.billing_revisions[-1]
    assert final.revision_id == expected["billing"]["active_revision"]

    period = reconcile_bedrock_period(
        active,
        _observations(usage),
        demo.rate_card.rates,
        currency=manifest.currency,
        pricing_policy_id=manifest.pricing.pricing_policy_id,
        required_metrics=manifest.pricing.required_metrics,
        usage_complete=usage_complete,
        billing_final=final.declared_final,
        contract_version=manifest.pricing.contract_version,
        absolute_tolerance=manifest.pricing.absolute_tolerance,
        relative_tolerance=manifest.pricing.relative_tolerance,
    )
    figures = expected["period"]

    assert period.status == PeriodStatus(figures["status"])
    assert period.is_final is figures["is_final"]
    assert period.estimated_cost == Decimal(figures["estimated_cost"])
    assert period.actual_usage_cost == Decimal(figures["actual_usage_cost"])
    assert period.actual_total_cost == Decimal(figures["actual_total_cost"])
    assert period.comparison.status == ComparisonStatus(figures["comparison_status"])
    assert period.comparison.variance_amount == Decimal(figures["variance_amount"])
    assert period.comparison.variance_percent == Decimal(figures["variance_percent"])

    bridge = build_cost_bridge(period)
    claim = expected["bridge"]
    assert bridge.identified_amount == Decimal(claim["identified_amount"])
    assert bridge.unclassified_amount == Decimal(claim["unclassified_amount"])
    assert bridge.total_difference == Decimal(claim["total_difference"])
    assert bridge.residual_amount == Decimal(claim["residual_amount"])
    assert bridge.usage_within_tolerance is claim["usage_within_tolerance"]
    assert bridge.requires_review is claim["requires_review"]
