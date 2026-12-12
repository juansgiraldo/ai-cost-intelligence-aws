"""Normalized usage observations preserving source grain and evidence"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite

from ai_cost_intelligence.contracts.lineage import RawLineage


class ObservationSource(StrEnum):
    GATEWAY = "gateway"
    PROVIDER_USAGE_API = "provider_usage_api"
    CLOUD_INVOCATION_LOG = "cloud_invocation_log"


class ObservationGrain(StrEnum):
    REQUEST = "request"
    MINUTE = "minute"
    HOUR = "hour"
    DAY = "day"
    PROVIDER_DEFINED = "provider_defined"


@dataclass(frozen=True, kw_only=True)
class UsageObservation:
    """One source observation of AI consumption.

    `input_tokens` counts uncached input only. It excludes cache-read and cache-write
    tokens, which are counted separately in `cache_read_tokens` and `cache_write_tokens`.
    A count of None is unknown and is never read as zero; 0 is a measured zero.
    """

    usage_observation_id: str
    observation_source: ObservationSource
    observation_grain: ObservationGrain
    window_start: datetime
    window_end: datetime
    provider: str
    channel: str
    lineage: RawLineage
    normalized_at: datetime

    source_account_id: str | None = None
    source_project_id: str | None = None
    source_region: str | None = None
    resource_id: str | None = None
    operation: str | None = None
    usage_type: str | None = None
    service_tier: str | None = None
    routing_type: str | None = None
    pricing_dimension: str | None = None
    api_key_id: str | None = None
    provider_request_id: str | None = None
    caller_identity_arn: str | None = None
    request_metadata_json: str | None = None

    provider_model_id: str | None = None
    canonical_model_id: str | None = None
    model_channel_id: str | None = None

    application_id_raw: str | None = None
    team_id_raw: str | None = None
    product_id_raw: str | None = None
    environment_raw: str | None = None
    agent_run_id: str | None = None
    trace_id: str | None = None
    span_id: str | None = None

    request_count: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    error_count: int | None = None
    latency_ms: float | None = None

    source_record_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("usage_observation_id", "provider", "channel"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        if not isinstance(self.observation_source, ObservationSource):
            raise TypeError("observation_source must be an ObservationSource")

        if not isinstance(self.observation_grain, ObservationGrain):
            raise TypeError("observation_grain must be an ObservationGrain")

        if not isinstance(self.lineage, RawLineage):
            raise TypeError("lineage must be a RawLineage instance")

        for name in ("window_start", "window_end", "normalized_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.utcoffset() is None:
                raise ValueError(f"{name} must be a timezone-aware datetime object")

        if self.window_end < self.window_start:
            raise ValueError("window_end must not precede window_start")

        if (
            self.observation_grain != ObservationGrain.REQUEST
            and self.window_end == self.window_start
        ):
            raise ValueError("aggregate observations require a non-empty window")

        for name in (
            "request_count",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "error_count",
        ):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative integer or None")

        if self.latency_ms is not None:
            value = self.latency_ms
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                raise ValueError("latency_ms must be a non-negative finite number or None")
