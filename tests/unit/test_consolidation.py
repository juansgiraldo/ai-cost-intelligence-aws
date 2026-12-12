"""Protect request correlation, source authority, and discrepancy visibility."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import (
    bedrock_usage_id,
    litellm_usage_id,
)
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    consolidate_bedrock_request,
    consolidate_bedrock_requests,
)


@pytest.fixture
def observation_pair():
    event_time = datetime(2026, 11, 14, 12, tzinfo=UTC)

    provider = UsageObservation(
        usage_observation_id=bedrock_usage_id(
            account_id="111111111111",
            region="us-east-1",
            request_id="request-001",
        ),
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=event_time,
        window_end=event_time,
        provider="aws",
        channel="bedrock",
        source_account_id="111111111111",
        source_region="us-east-1",
        provider_request_id="request-001",
        request_count=1,
        input_tokens=100,
        output_tokens=20,
        lineage=RawLineage(
            raw_batch_id="provider-batch",
            raw_object_uri="file:///fixtures/provider.jsonl",
            ingested_at=event_time,
        ),
        normalized_at=event_time,
    )

    gateway = replace(
        provider,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway-001",
            gateway_event_id="event-001",
        ),
        observation_source=ObservationSource.GATEWAY,
        application_id_raw="application-001",
        lineage=replace(
            provider.lineage,
            raw_batch_id="gateway-batch",
            raw_object_uri="file:///fixtures/gateway.jsonl",
        ),
    )

    return provider, gateway


def test_correlated_request_has_one_primary_observation(observation_pair):
    provider, gateway = observation_pair

    result = consolidate_bedrock_request(provider, gateway)

    assert result.status == ConsolidationStatus.CORRELATED
    assert result.primary == provider
    assert result.primary.input_tokens == 100
    assert result.evidence == (provider, gateway)
    assert result.differing_fields == ()


def test_disagreement_preserves_provider_quantity_and_both_sources(observation_pair):
    provider, gateway = observation_pair
    gateway = replace(gateway, input_tokens=120)

    result = consolidate_bedrock_request(provider, gateway)

    assert result.status == ConsolidationStatus.DISCREPANCY
    assert result.primary is not None
    assert result.primary.input_tokens == 100
    assert result.differing_fields == ("input_tokens",)
    assert result.evidence[1].input_tokens == 120


def test_missing_provider_measurement_remains_unknown(observation_pair):
    provider, gateway = observation_pair
    provider = replace(provider, output_tokens=None)

    result = consolidate_bedrock_request(provider, gateway)

    assert result.status == ConsolidationStatus.CORRELATED
    assert result.primary is not None
    assert result.primary.output_tokens is None
    assert "output_tokens" not in result.compared_fields
    assert result.evidence[1].output_tokens == 20


@pytest.mark.parametrize("field", ["source_account_id", "source_region", "provider_request_id"])
def test_missing_scope_remains_unresolved(observation_pair, field):
    provider, gateway = observation_pair
    gateway = replace(gateway, **{field: None})

    result = consolidate_bedrock_request(provider, gateway)

    assert result.status == ConsolidationStatus.UNRESOLVED
    assert result.primary is None
    assert result.reason == "missing_request_scope"
    assert result.evidence == (provider, gateway)


@pytest.mark.parametrize("field", ["source_account_id", "source_region", "provider_request_id"])
def test_different_scope_identities_distinct_requests(observation_pair, field):
    provider, gateway = observation_pair
    gateway = replace(gateway, **{field: "different-value"})

    result = consolidate_bedrock_request(provider, gateway)

    assert result.status == ConsolidationStatus.DISTINCT_REQUESTS
    assert result.primary is None
    assert result.reason == "different_request_scope"


def test_latency_difference_does_not_created_usage_discrepancy(observation_pair):
    provider, gateway = observation_pair

    result = consolidate_bedrock_request(
        replace(provider, latency_ms=50), replace(gateway, latency_ms=75)
    )

    assert result.status == ConsolidationStatus.CORRELATED
    assert "latency_ms" not in result.compared_fields


def test_rejects_reversed_source_argument(observation_pair):
    provider, gateway = observation_pair

    with pytest.raises(ValueError, match="provider invocation"):
        consolidate_bedrock_request(gateway, provider)


def test_collection_consolidates_matching_pair(observation_pair):
    provider, gateway = observation_pair

    result = consolidate_bedrock_requests([provider, gateway])

    assert len(result.groups) == 1
    assert result.primary_observations == (provider,)
    assert not result.has_unresolved


def test_collection_accepts_provider_only_request(observation_pair):
    provider, _ = observation_pair

    result = consolidate_bedrock_requests([provider])

    assert result.primary_observations == (provider,)
    assert result.groups[0].status == ConsolidationStatus.SINGLE_SOURCE
    assert not result.has_unresolved


def test_collection_keeps_gateway_only_request_pending(observation_pair):
    _, gateway = observation_pair

    result = consolidate_bedrock_requests([gateway])

    assert result.primary_observations == ()
    assert result.groups[0].reason == "provider_evidence_not_available"
    assert result.has_unresolved


def test_collection_retains_replay_evidence_without_double_counting(observation_pair):
    provider, gateway = observation_pair

    result = consolidate_bedrock_requests([provider, gateway, provider])

    assert result.primary_observations == (provider,)
    assert result.deduplication.replays == (provider,)
    assert not result.has_unresolved


def test_collection_preserves_source_conflicts(observation_pair):
    provider, gateway = observation_pair
    conflicting = replace(provider, input_tokens=101)

    result = consolidate_bedrock_requests([provider, conflicting, gateway])

    assert result.primary_observations == ()
    assert len(result.deduplication.conflicts) == 1
    assert result.has_unresolved


def test_collection_does_not_guess_missing_scope(observation_pair):
    provider, gateway = observation_pair
    gateway = replace(gateway, provider_request_id=None)

    result = consolidate_bedrock_requests([provider, gateway])

    assert result.primary_observations == (provider,)
    assert len(result.groups) == 2
    assert result.has_unresolved


def test_collection_preserves_distinct_requests(observation_pair):
    provider, gateway = observation_pair
    another_provider = replace(
        provider,
        usage_observation_id=bedrock_usage_id(
            account_id="111111111111",
            region="us-east-1",
            request_id="request-002",
        ),
        provider_request_id="request-002",
    )

    result = consolidate_bedrock_requests([provider, gateway, another_provider])

    assert set(result.primary_observations) == {provider, another_provider}
    assert len(result.groups) == 2
    assert not result.has_unresolved


def test_collection_isolates_ambiguous_gateway_evidence(observation_pair):
    provider, gateway = observation_pair
    another_gateway = replace(
        gateway,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway-001",
            gateway_event_id="event-002",
        ),
    )

    result = consolidate_bedrock_requests([provider, gateway, another_gateway])

    assert result.primary_observations == ()
    assert result.groups[0].status == ConsolidationStatus.AMBIGUOUS
    assert len(result.groups[0].evidence) == 3
    assert result.has_unresolved


def test_collection_selection_is_indepdent_of_input_order(observation_pair):
    provider, gateway = observation_pair

    assert consolidate_bedrock_requests([provider, gateway]) == consolidate_bedrock_requests(
        [gateway, provider]
    )


def test_empty_collection_has_no_selected_usage():
    result = consolidate_bedrock_requests([])

    assert result.groups == ()
    assert result.primary_observations == ()
    assert not result.has_unresolved
