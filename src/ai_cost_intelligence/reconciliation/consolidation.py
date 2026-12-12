"""Consolidate correlated request observations under an explicit source policy."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.deduplication import UsageDeduplication, deduplicate_usage


class ConsolidationStatus(StrEnum):
    CORRELATED = "correlated"
    DISCREPANCY = "discrepancy"
    UNRESOLVED = "unresolved"
    DISTINCT_REQUESTS = "distinct_requests"
    SINGLE_SOURCE = "single_source"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, kw_only=True)
class RequestConsolidation:
    status: ConsolidationStatus
    primary: UsageObservation | None
    evidence: tuple[UsageObservation, ...]
    compared_fields: tuple[str, ...] = ()
    differing_fields: tuple[str, ...] = ()
    reason: str | None = None
    policy_id: str = "bedrock-request-provider-primary-v1"


def consolidate_bedrock_request(
    provider: UsageObservation, gateway: UsageObservation
) -> RequestConsolidation:
    """Compare a provider/gateway pair and retain provider-primary quantities."""
    if (
        provider.observation_source != ObservationSource.CLOUD_INVOCATION_LOG
        or gateway.observation_source != ObservationSource.GATEWAY
    ):
        raise ValueError("expected one provider invocation and one gateway observation")

    for observation in (provider, gateway):
        if (
            observation.provider != "aws"
            or observation.channel != "bedrock"
            or observation.observation_grain != ObservationGrain.REQUEST
        ):
            raise ValueError("this policy requires request-level AWS Bedrock observations")

    evidence = (provider, gateway)
    scope_fields = (
        "source_account_id",
        "source_region",
        "provider_request_id",
    )

    if any(
        not isinstance(value := getattr(observation, name), str) or not value.strip()
        for observation in evidence
        for name in scope_fields
    ):
        return RequestConsolidation(
            status=ConsolidationStatus.UNRESOLVED,
            primary=None,
            evidence=evidence,
            reason="missing_request_scope",
        )

    provider_scope = tuple(getattr(provider, name) for name in scope_fields)
    gateway_scope = tuple(getattr(gateway, name) for name in scope_fields)

    if provider_scope != gateway_scope:
        return RequestConsolidation(
            status=ConsolidationStatus.DISTINCT_REQUESTS,
            primary=None,
            evidence=evidence,
            reason="different_request_scope",
        )

    comparison_fields = (
        "request_count",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "error_count",
        "canonical_model_id",
        "model_channel_id",
    )
    compared = tuple(
        name
        for name in comparison_fields
        if getattr(provider, name) is not None and getattr(gateway, name) is not None
    )
    differing = tuple(
        name for name in compared if getattr(provider, name) != getattr(gateway, name)
    )

    return RequestConsolidation(
        status=(ConsolidationStatus.DISCREPANCY if differing else ConsolidationStatus.CORRELATED),
        primary=provider,
        evidence=evidence,
        compared_fields=compared,
        differing_fields=differing,
    )


@dataclass(frozen=True, kw_only=True)
class RequestConsolidationBatch:
    groups: tuple[RequestConsolidation, ...]
    deduplication: UsageDeduplication

    @property
    def primary_observations(self) -> tuple[UsageObservation, ...]:
        return tuple(group.primary for group in self.groups if group.primary is not None)

    @property
    def has_unresolved(self) -> bool:
        return bool(self.deduplication.conflicts) or any(
            group.status in (ConsolidationStatus.UNRESOLVED, ConsolidationStatus.AMBIGUOUS)
            for group in self.groups
        )


def consolidate_bedrock_requests(
    observations: Iterable[UsageObservation],
) -> RequestConsolidationBatch:
    """Consolidate request evidence without silently choosing ambiguous records."""
    deduplication = deduplicate_usage(observations)
    grouped: dict[tuple[str, ...], list[UsageObservation]] = {}
    results: list[RequestConsolidation] = []

    scope_fields = ("source_account_id", "source_region", "provider_request_id")

    for observation in deduplication.accepted:
        if (
            observation.provider != "aws"
            or observation.channel != "bedrock"
            or observation.observation_grain != ObservationGrain.REQUEST
            or observation.observation_source
            not in (
                ObservationSource.CLOUD_INVOCATION_LOG,
                ObservationSource.GATEWAY,
            )
        ):
            raise ValueError("this policy requires request-level Bedrock evidence")

        scope = tuple(getattr(observation, name) for name in scope_fields)

        if any(not isinstance(value, str) or not value.strip() for value in scope):
            results.append(
                RequestConsolidation(
                    status=ConsolidationStatus.UNRESOLVED,
                    primary=None,
                    evidence=(observation,),
                    reason="missing_request_scope",
                )
            )
            continue

        grouped.setdefault(scope, []).append(observation)

    for records in grouped.values():
        records = sorted(records, key=lambda record: record.usage_observation_id)
        providers = [
            record
            for record in records
            if record.observation_source == ObservationSource.CLOUD_INVOCATION_LOG
        ]
        gateways = [
            record for record in records if record.observation_source == ObservationSource.GATEWAY
        ]

        if len(providers) == 1 and len(gateways) == 1:
            results.append(consolidate_bedrock_request(providers[0], gateways[0]))
        elif len(records) == 1 and providers:
            results.append(
                RequestConsolidation(
                    status=ConsolidationStatus.SINGLE_SOURCE,
                    primary=providers[0],
                    evidence=tuple(records),
                )
            )
        elif len(records) == 1:
            results.append(
                RequestConsolidation(
                    status=ConsolidationStatus.UNRESOLVED,
                    primary=None,
                    evidence=tuple(records),
                    reason="provider_evidence_not_available",
                )
            )
        else:
            results.append(
                RequestConsolidation(
                    status=ConsolidationStatus.AMBIGUOUS,
                    primary=None,
                    evidence=tuple(records),
                    reason="multiple_observations_from_same_source",
                )
            )

    return RequestConsolidationBatch(
        groups=tuple(
            sorted(
                results,
                key=lambda group: tuple(record.usage_observation_id for record in group.evidence),
            )
        ),
        deduplication=deduplication,
    )
