"""Protect replay handling, conflict visibility, and source separation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.deduplication import deduplicate_usage
from ai_cost_intelligence.normalization.identity import bedrock_usage_id, litellm_usage_id


@pytest.fixture
def observation():
    event_time = datetime(2026, 11, 14, 12, tzinfo=UTC)

    return UsageObservation(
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
        lineage=RawLineage(
            raw_batch_id="batch-001",
            raw_object_uri="file:///fixtures/first.jsonl",
            ingested_at=event_time,
        ),
        normalized_at=event_time,
    )


def test_identical_replay_counts_once(observation):
    result = deduplicate_usage([observation, observation])

    assert result.accepted == (observation,)
    assert result.replays == (observation,)
    assert result.conflicts == ()


def test_redelivery_retains_additional_lineage(observation):
    redelivery = replace(
        observation,
        lineage=replace(
            observation.lineage,
            raw_batch_id="batch-002",
            raw_object_uri="file:///fixtures/redelivered.jsonl",
            ingested_at=observation.lineage.ingested_at + timedelta(hours=1),
        ),
        normalized_at=observation.normalized_at + timedelta(hours=1),
    )

    result = deduplicate_usage([redelivery, observation])

    assert result.accepted == (observation,)
    assert result.replays == (redelivery,)
    assert result.conflicts == ()


def test_normalization_time_alone_does_not_create_conflict(observation):
    replay = replace(observation, normalized_at=observation.normalized_at + timedelta(hours=1))

    result = deduplicate_usage([observation, replay])

    assert result.accepted == (observation,)
    assert result.replays == (replay,)
    assert result.conflicts == ()


def test_conflicting_payload_is_excluded_from_accepted_usage(observation):
    conflicting = replace(observation, input_tokens=101)

    result = deduplicate_usage([observation, conflicting])

    assert result.accepted == ()
    assert result.replays == ()
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.usage_observation_id == observation.usage_observation_id
    assert set(conflict.observations) == {observation, conflicting}


def test_distinct_request_attempts_remain_separate(observation):
    another_attempt = replace(
        observation,
        usage_observation_id=bedrock_usage_id(
            account_id="111111111111",
            region="us-east-1",
            request_id="request-002",
        ),
        provider_request_id="request-002",
    )

    result = deduplicate_usage([observation, another_attempt])

    assert len(result.accepted) == 2
    assert result.replays == ()
    assert result.conflicts == ()


def test_gateway_and_provider_observations_remain_separate(observation):
    gateway = replace(
        observation,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway-001", gateway_event_id="event-001"
        ),
        observation_source=ObservationSource.GATEWAY,
    )

    result = deduplicate_usage([observation, gateway])

    assert len(result.accepted) == 2
    assert result.replays == ()
    assert result.conflicts == ()


def test_input_order_does_not_change_equivalent_record_selection(observation):
    replay = replace(
        observation,
        normalized_at=observation.normalized_at + timedelta(hours=1),
    )

    assert deduplicate_usage([observation, replay]) == deduplicate_usage([replay, observation])


def test_empty_input_produces_empty_results():
    result = deduplicate_usage([])

    assert result.accepted == ()
    assert result.replays == ()
    assert result.conflicts == ()


def test_conflict_order_is_independent_of_input_order(observation):
    assert observation.input_tokens is not None
    conflicting = replace(observation, input_tokens=observation.input_tokens + 1)

    forward = deduplicate_usage((observation, conflicting))
    backward = deduplicate_usage((conflicting, observation))

    assert forward.accepted == ()
    assert len(forward.conflicts) == 1
    assert forward == backward
