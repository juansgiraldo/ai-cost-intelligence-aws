"""Protect usage quantity and time-window semantics."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)


@pytest.fixture
def observation():
    event_time = datetime(2026, 11, 14, 12, tzinfo=UTC)

    return UsageObservation(
        usage_observation_id="test-observation-001",
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=event_time,
        window_end=event_time,
        provider="aws",
        channel="bedrock",
        lineage=RawLineage(
            raw_batch_id="test-batch-001",
            raw_object_uri="file:///fixtures/bedrock/invocations.jsonl",
            ingested_at=event_time,
        ),
        normalized_at=event_time,
        request_count=1,
        input_tokens=100,
    )


def test_preserves_unknown_measurements(observation):
    assert observation.output_tokens is None


def test_preserves_measured_zero(observation):
    result = replace(observation, output_tokens=0)

    assert result.output_tokens == 0


def test_accepts_aggregate_window(observation):
    result = replace(
        observation,
        observation_source=ObservationSource.PROVIDER_USAGE_API,
        observation_grain=ObservationGrain.HOUR,
        window_end=observation.window_start + timedelta(hours=1),
        request_count=25,
    )

    assert result.window_end - result.window_start == timedelta(hours=1)


@pytest.mark.parametrize(
    "field",
    [
        "request_count",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "error_count",
    ],
)
@pytest.mark.parametrize("value", [-1, 1.5, True])
def test_rejects_invalid_counts(observation, field, value):
    with pytest.raises(ValueError, match=field):
        replace(observation, **{field: value})


def test_rejects_reversed_window(observation):
    with pytest.raises(ValueError, match="window_end"):
        replace(observation, window_end=observation.window_start - timedelta(seconds=1))


def test_rejects_empty_aggregate_window(observation):
    with pytest.raises(ValueError, match="non-empty window"):
        replace(observation, observation_grain=ObservationGrain.HOUR)


@pytest.mark.parametrize("field", ["window_start", "window_end", "normalized_at"])
def test_rejects_timestamp_without_timezone(observation, field):
    with pytest.raises(ValueError, match=field):
        replace(observation, **{field: datetime(2026, 11, 14, 12)})


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True])
def test_rejects_invalid_latency(observation, value):
    with pytest.raises(ValueError, match="latency_ms"):
        replace(observation, latency_ms=value)
