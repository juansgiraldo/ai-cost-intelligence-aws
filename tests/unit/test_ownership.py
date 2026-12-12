"""Protect ownership resolution: explicit evidence only, class precedence, conflicts and time."""

import json
import random
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    LITELLM_GATEWAY_EVENT_PROFILE,
    ScenarioInputs,
    UsageSourceDeclaration,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.attribution import (
    DECLARED_APPLICATION_TAG_KEY,
    EvidenceClass,
    OwnershipMapping,
    OwnershipReason,
    OwnershipStatus,
    caller_identity_key,
    resolve_billing_line_tags,
    resolve_ownership,
    resolve_request_ownership,
)
from ai_cost_intelligence.contracts.billing import ChargeType
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.normalization.identity import bedrock_usage_id, litellm_usage_id
from ai_cost_intelligence.normalization.parsers import (
    parse_bedrock_invocation_log,
    parse_cur_revision,
    parse_litellm_gateway_events,
)
from ai_cost_intelligence.reconciliation.consolidation import (
    ConsolidationStatus,
    RequestConsolidation,
    consolidate_bedrock_requests,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"

ACCOUNT = "123456789012"
EVENT_TIME = datetime(2026, 10, 15, 12, tzinfo=UTC)
GATEWAY_ROLE_SESSION = f"arn:aws:sts::{ACCOUNT}:assumed-role/litellm-gateway/litellm-demo-gateway"
BATCH_ROLE = f"arn:aws:iam::{ACCOUNT}:role/contract-analyzer-batch"


# --- Builders ----------------------------------------------------------------------------


def _provider(request_id: str = "req-1", *, at: datetime = EVENT_TIME, **fields):
    return UsageObservation(
        usage_observation_id=bedrock_usage_id(
            account_id=ACCOUNT, region="us-east-1", request_id=request_id
        ),
        observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
        observation_grain=ObservationGrain.REQUEST,
        window_start=at,
        window_end=at,
        provider="aws",
        channel="bedrock",
        source_account_id=ACCOUNT,
        source_region="us-east-1",
        provider_request_id=request_id,
        request_count=1,
        lineage=RawLineage(
            raw_batch_id="provider", raw_object_uri="provider.jsonl", ingested_at=EVENT_TIME
        ),
        normalized_at=EVENT_TIME,
        **fields,
    )


def _gateway(provider: UsageObservation, event_id: str = "evt-1", **fields):
    values = {
        "caller_identity_arn": None,
        "request_metadata_json": None,
        "source_project_id": None,
        "api_key_id": None,
        **fields,
    }
    return replace(
        provider,
        usage_observation_id=litellm_usage_id(
            gateway_deployment_id="gateway", gateway_event_id=event_id
        ),
        observation_source=ObservationSource.GATEWAY,
        lineage=replace(provider.lineage, raw_batch_id="gateway", raw_object_uri="gateway.jsonl"),
        **values,
    )


def _group(*observations: UsageObservation) -> RequestConsolidation:
    (group,) = consolidate_bedrock_requests(observations).groups
    return group


def _mapping(
    mapping_id: str,
    evidence_class: EvidenceClass,
    evidence_key: str,
    application_id: str,
    *,
    start: datetime = datetime(2026, 1, 1, tzinfo=UTC),
    end: datetime | None = None,
    product_id: str | None = "product",
    team_id: str | None = "team",
) -> OwnershipMapping:
    return OwnershipMapping(
        mapping_id=mapping_id,
        evidence_class=evidence_class,
        evidence_key=evidence_key,
        application_id=application_id,
        product_id=product_id,
        team_id=team_id,
        effective_from=start,
        effective_to=end,
    )


APP = EvidenceClass.APPLICATION_IDENTITY
PROJECT = EvidenceClass.PROVIDER_PROJECT
CALLER = EvidenceClass.CALLER_IDENTITY
TAG = EvidenceClass.TAG


def _resolve(group: RequestConsolidation, mappings):
    return resolve_request_ownership(group, mappings).resolution


# --- The demonstration scenario ----------------------------------------------------------


@pytest.fixture(scope="module")
def demo() -> ScenarioInputs:
    return load_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def demo_groups(demo) -> tuple[RequestConsolidation, ...]:
    manifest = demo.manifest
    observations: list[UsageObservation] = []
    for source in manifest.usage_sources:
        parse = (
            parse_bedrock_invocation_log
            if source.profile == BEDROCK_INVOCATION_LOG_PROFILE
            else parse_litellm_gateway_events
        )
        for file in source.files:
            result = parse(
                demo.evidence_bytes(file),
                source=source,
                file=file,
                scope=manifest.scope,
                as_of=manifest.as_of,
                catalog=demo.model_catalog,
            )
            observations.extend(result.observations)
    return consolidate_bedrock_requests(observations).groups


def test_demo_requests_resolve_as_the_worksheet_says(demo, demo_groups, expected):
    results = resolve_ownership(demo_groups, demo.ownership.mappings)
    by_request = {r.consolidation.primary.provider_request_id: r for r in results}
    assert len(results) == len(expected["requests"]) == 7

    for name, request in expected["requests"].items():
        resolution = by_request[request["provider_request_id"]].resolution
        assert resolution.application_id == request["owner"], name
        assert resolution.status.value == request["attribution_status"], name
        assert (
            None if resolution.evidence_class is None else resolution.evidence_class.value
        ) == request["attribution_class"], name
        assert resolution.mapping_id == request["mapping_id"], name
        assert resolution.evaluated_at == datetime.fromisoformat(request["event_time"]), name

    owners = [r.resolution.application_id for r in results]
    assert owners.count("support-assistant") == 3
    assert owners.count("contract-analyzer") == 3
    assert owners.count(None) == 1

    figures = expected["attribution"]
    for status in OwnershipStatus:
        count = sum(1 for r in results if r.resolution.status == status)
        assert count == figures[status.value], status


def test_demo_estimates_by_owner_match_the_worksheet(demo, demo_groups, expected):
    pricing = demo.manifest.pricing
    by_owner: dict[str | None, Decimal] = {}
    for result in resolve_ownership(demo_groups, demo.ownership.mappings):
        estimate = estimate_request(
            result.consolidation.primary,
            pricing_policy_id=pricing.pricing_policy_id,
            required_metrics=pricing.required_metrics,
            rates=demo.rate_card.rates,
            currency=demo.manifest.currency,
        )
        owner = result.resolution.application_id
        by_owner[owner] = by_owner.get(owner, Decimal(0)) + estimate.total_amount

    figures = expected["attribution"]
    assert by_owner.pop(None) == Decimal(figures["unattributed_estimate"])
    assert by_owner == {owner: Decimal(v) for owner, v in figures["estimate_by_owner"].items()}


def test_demo_unattributed_request_explains_the_expired_mapping(demo, demo_groups):
    results = resolve_ownership(demo_groups, demo.ownership.mappings)
    (unattributed,) = [r.resolution for r in results if r.resolution.application_id is None]

    assert unattributed.reason == OwnershipReason.NO_MAPPING_IN_FORCE
    assert [(m.mapping.mapping_id, m.in_force) for m in unattributed.matches] == [
        ("own-004", False)
    ]
    assert "own-004" in unattributed.explanation
    assert "2026-10-01" in unattributed.explanation


def test_demo_gateway_role_contributes_no_owner(demo, demo_groups):
    """The provider records of gateway traffic carry the gateway's own role, which is unmapped."""
    for result in resolve_ownership(demo_groups, demo.ownership.mappings):
        callers = [
            e
            for e in result.resolution.evidence
            if e.evidence_class == EvidenceClass.CALLER_IDENTITY
        ]
        if any(e.source_value == GATEWAY_ROLE_SESSION for e in callers):
            assert result.resolution.evidence_class == EvidenceClass.APPLICATION_IDENTITY
            assert not [m for m in result.resolution.matches if m.mapping.evidence_class == CALLER]


def test_demo_tagged_fee_resolves_and_untagged_credit_does_not(demo, expected):
    manifest = demo.manifest
    final = manifest.billing_revisions[-1]
    lines = parse_cur_revision(
        demo.evidence_bytes(final.file),
        revision=final,
        scope=manifest.scope,
        currency=manifest.currency,
        as_of=manifest.as_of,
        catalog=demo.model_catalog,
        monetary_unit=demo.allocation_policy.monetary_unit,
    ).snapshot.lines
    tag_keys = demo.allocation_policy.rule_for(ChargeType.FEE).tag_keys
    fee = next(line for line in lines if line.charge_type == ChargeType.FEE)
    credit = next(line for line in lines if line.charge_type == ChargeType.CREDIT)

    resolved = resolve_billing_line_tags(fee, tag_keys, demo.ownership.mappings)
    claim = expected["allocation"]["lines"]["fee"]
    assert resolved.status == OwnershipStatus.ATTRIBUTED
    assert resolved.evidence_class == EvidenceClass.TAG
    assert resolved.mapping_id == claim["mapping_id"]
    assert [resolved.application_id] == list(claim["shares"])
    assert resolved.evaluated_at == fee.usage_start

    untagged = resolve_billing_line_tags(credit, tag_keys, demo.ownership.mappings)
    assert untagged.status == OwnershipStatus.UNATTRIBUTED
    assert untagged.reason == OwnershipReason.NO_OWNERSHIP_EVIDENCE


# --- Evidence across the consolidation group ---------------------------------------------


def test_gateway_application_identity_owns_the_provider_record():
    provider = _provider(caller_identity_arn=GATEWAY_ROLE_SESSION)
    group = _group(provider, _gateway(provider, application_id_raw="app-a"))
    resolution = _resolve(group, [_mapping("m-a", APP, "app-a", "app-a")])

    assert group.primary is provider
    assert resolution.status == OwnershipStatus.ATTRIBUTED
    assert resolution.application_id == "app-a"
    assert resolution.product_id == "product" and resolution.team_id == "team"
    assert resolution.evaluated_at == provider.window_start
    (evidence,) = [e for e in resolution.evidence if e.evidence_class == APP]
    assert evidence.record_id != provider.usage_observation_id


def test_result_preserves_the_consolidation_and_its_observations():
    provider = _provider(caller_identity_arn=BATCH_ROLE)
    gateway = _gateway(provider, application_id_raw="app-a")
    group = _group(provider, gateway)
    result = resolve_request_ownership(group, [_mapping("m-a", APP, "app-a", "app-a")])

    assert result.consolidation is group
    assert set(result.consolidation.evidence) == {provider, gateway}


# --- Evidence priority -------------------------------------------------------------------


def test_application_identity_outranks_weaker_classes_naming_another_owner():
    provider = _provider(caller_identity_arn=BATCH_ROLE, api_key_id="key-1")
    group = _group(provider, _gateway(provider, application_id_raw="app-a"))
    mappings = [
        _mapping("m-app", APP, "app-a", "app-a"),
        _mapping("m-key", PROJECT, "api_key:key-1", "app-b"),
        _mapping("m-role", CALLER, BATCH_ROLE, "app-c"),
    ]
    resolution = _resolve(group, mappings)

    assert resolution.application_id == "app-a"
    assert resolution.evidence_class == APP
    assert resolution.mapping_ids == ("m-app",)
    assert "m-key" in resolution.explanation and "m-role" in resolution.explanation
    assert {m.mapping.mapping_id for m in resolution.matches} == {"m-app", "m-key", "m-role"}


@pytest.mark.parametrize(
    ("field", "key"), [("source_project_id", "project:id-1"), ("api_key_id", "api_key:id-1")]
)
def test_provider_project_or_key_outranks_caller_identity(field, key):
    group = _group(_provider(caller_identity_arn=BATCH_ROLE, **{field: "id-1"}))
    resolution = _resolve(
        group,
        [
            _mapping("m-role", CALLER, BATCH_ROLE, "app-c"),
            _mapping("m-p", PROJECT, key, "app-p"),
        ],
    )
    assert (resolution.application_id, resolution.evidence_class) == ("app-p", PROJECT)
    (evidence,) = [e for e in resolution.evidence if e.evidence_class == PROJECT]
    assert (evidence.evidence_key, evidence.source_value) == (key, "id-1")


def test_a_project_and_an_api_key_with_identical_text_stay_distinct():
    """Project abc123 belongs to support and API key abc123 to legal; neither claims the other."""
    mappings = [
        _mapping("m-project", PROJECT, "project:abc123", "support"),
        _mapping("m-key", PROJECT, "api_key:abc123", "legal"),
    ]

    by_project = _resolve(_group(_provider("r-1", source_project_id="abc123")), mappings)
    assert (by_project.application_id, by_project.mapping_ids) == ("support", ("m-project",))
    assert [m.mapping.mapping_id for m in by_project.matches] == ["m-project"]

    by_key = _resolve(_group(_provider("r-2", api_key_id="abc123")), mappings)
    assert (by_key.application_id, by_key.mapping_ids) == ("legal", ("m-key",))
    assert [m.mapping.mapping_id for m in by_key.matches] == ["m-key"]

    # With only one kind mapped, the other kind of identifier with the same text finds nothing.
    only_project = _resolve(_group(_provider("r-3", api_key_id="abc123")), mappings[:1])
    assert only_project.status == OwnershipStatus.UNATTRIBUTED
    assert only_project.matches == ()

    # A request carrying both is a genuine conflict between two different identifiers.
    both = _resolve(
        _group(_provider("r-4", source_project_id="abc123", api_key_id="abc123")), mappings
    )
    assert both.status == OwnershipStatus.CONFLICT
    assert both.conflicting_application_ids == ("legal", "support")


def test_an_unprefixed_project_or_key_mapping_matches_nothing():
    group = _group(_provider(source_project_id="abc123", api_key_id="abc123"))
    resolution = _resolve(group, [_mapping("m-bare", PROJECT, "abc123", "support")])
    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.matches == ()


def test_caller_identity_outranks_a_declared_application():
    provider = _provider(caller_identity_arn=BATCH_ROLE)
    declared = json.dumps({DECLARED_APPLICATION_TAG_KEY: "app-d"})
    group = _group(provider, _gateway(provider, request_metadata_json=declared))
    resolution = _resolve(
        group,
        [
            _mapping("m-role", CALLER, BATCH_ROLE, "app-c"),
            _mapping("m-tag", TAG, f"{DECLARED_APPLICATION_TAG_KEY}=app-d", "app-d"),
        ],
    )
    assert (resolution.application_id, resolution.evidence_class) == ("app-c", CALLER)


def test_declared_application_resolves_only_through_a_tag_mapping():
    provider = _provider()
    declared = json.dumps({DECLARED_APPLICATION_TAG_KEY: "app-d"})
    group = _group(provider, _gateway(provider, request_metadata_json=declared))
    resolution = _resolve(
        group, [_mapping("m-tag", TAG, f"{DECLARED_APPLICATION_TAG_KEY}=app-d", "app-d")]
    )
    assert (resolution.application_id, resolution.evidence_class) == ("app-d", TAG)


def test_an_expired_strong_mapping_does_not_block_a_weaker_class():
    """Only mappings in force count, so the strongest class with one in force decides."""
    provider = _provider(caller_identity_arn=BATCH_ROLE)
    group = _group(provider, _gateway(provider, application_id_raw="app-a"))
    resolution = _resolve(
        group,
        [
            _mapping("m-app", APP, "app-a", "app-a", end=datetime(2026, 10, 1, tzinfo=UTC)),
            _mapping("m-role", CALLER, BATCH_ROLE, "app-c"),
        ],
    )
    assert (resolution.application_id, resolution.mapping_ids) == ("app-c", ("m-role",))


# --- Conflicts ---------------------------------------------------------------------------


def test_same_class_disagreement_is_a_conflict_that_weaker_evidence_cannot_settle():
    provider = _provider(caller_identity_arn=BATCH_ROLE)
    declared = json.dumps({DECLARED_APPLICATION_TAG_KEY: "app-a"})
    group = _group(
        provider, _gateway(provider, application_id_raw="app-a", request_metadata_json=declared)
    )
    mappings = [
        _mapping("m-app-1", APP, "app-a", "app-a"),
        _mapping("m-app-2", APP, "app-a", "app-b"),
        _mapping("m-role", CALLER, BATCH_ROLE, "app-a"),
        _mapping("m-tag", TAG, f"{DECLARED_APPLICATION_TAG_KEY}=app-a", "app-a"),
    ]
    resolution = _resolve(group, mappings)

    assert resolution.status == OwnershipStatus.CONFLICT
    assert resolution.reason == OwnershipReason.CONFLICTING_MAPPINGS
    assert resolution.application_id is None
    assert resolution.evidence_class == APP
    assert resolution.mapping_ids == ("m-app-1", "m-app-2")
    assert resolution.conflicting_application_ids == ("app-a", "app-b")
    assert "m-app-1" in resolution.explanation and "m-app-2" in resolution.explanation


def test_conflict_between_two_pieces_of_evidence_in_one_class():
    group = _group(_provider(source_project_id="project-1", api_key_id="key-1"))
    resolution = _resolve(
        group,
        [
            _mapping("m-p", PROJECT, "project:project-1", "app-a"),
            _mapping("m-k", PROJECT, "api_key:key-1", "app-b"),
        ],
    )
    assert resolution.status == OwnershipStatus.CONFLICT
    assert resolution.conflicting_application_ids == ("app-a", "app-b")


def test_two_mappings_naming_one_application_attribute_with_both_ids():
    group = _group(_provider(source_project_id="project-1", api_key_id="key-1"))
    resolution = _resolve(
        group,
        [
            _mapping("m-p", PROJECT, "project:project-1", "app-a", product_id="p-1"),
            _mapping("m-k", PROJECT, "api_key:key-1", "app-a", product_id="p-2"),
        ],
    )
    assert resolution.status == OwnershipStatus.ATTRIBUTED
    assert resolution.mapping_ids == ("m-k", "m-p")
    assert resolution.mapping_id is None
    assert resolution.product_id is None
    assert resolution.team_id == "team"


# --- Effective dates ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "in_force"),
    [
        (EVENT_TIME, None, True),  # the start is included
        (datetime(2026, 1, 1, tzinfo=UTC), EVENT_TIME, False),  # the end is excluded
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC), False),  # expired
        (datetime(2026, 11, 1, tzinfo=UTC), None, False),  # future
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), True),
    ],
)
def test_mappings_apply_only_inside_their_half_open_window(start, end, in_force):
    group = _group(_provider(caller_identity_arn=BATCH_ROLE))
    resolution = _resolve(group, [_mapping("m", CALLER, BATCH_ROLE, "app-c", start=start, end=end)])

    assert resolution.application_id == ("app-c" if in_force else None)
    assert [m.in_force for m in resolution.matches] == [in_force]
    if not in_force:
        assert resolution.reason == OwnershipReason.NO_MAPPING_IN_FORCE


def test_history_follows_the_mapping_in_force_at_each_event_time():
    mappings = [
        _mapping("m-old", CALLER, BATCH_ROLE, "app-old", end=datetime(2026, 10, 10, tzinfo=UTC)),
        _mapping("m-new", CALLER, BATCH_ROLE, "app-new", start=datetime(2026, 10, 10, tzinfo=UTC)),
    ]
    before = _group(
        _provider(
            "r-1", at=datetime(2026, 10, 9, 23, 59, 59, tzinfo=UTC), caller_identity_arn=BATCH_ROLE
        )
    )
    at_change = _group(
        _provider("r-2", at=datetime(2026, 10, 10, tzinfo=UTC), caller_identity_arn=BATCH_ROLE)
    )

    assert _resolve(before, mappings).mapping_ids == ("m-old",)
    assert _resolve(at_change, mappings).mapping_ids == ("m-new",)


def test_provider_event_time_decides_even_when_the_gateway_clock_differs():
    boundary = datetime(2026, 10, 10, tzinfo=UTC)
    provider = _provider(at=boundary)
    gateway = replace(
        _gateway(provider, application_id_raw="app-a"),
        window_start=datetime(2026, 10, 9, 23, 59, 59, tzinfo=UTC),
        window_end=datetime(2026, 10, 9, 23, 59, 59, tzinfo=UTC),
    )
    group = _group(provider, gateway)
    resolution = _resolve(group, [_mapping("m-a", APP, "app-a", "app-a", end=boundary)])

    assert resolution.evaluated_at == boundary
    assert resolution.status == OwnershipStatus.UNATTRIBUTED


# --- Role sessions and shared principals -------------------------------------------------


@pytest.mark.parametrize(
    ("arn", "key"),
    [
        (f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch/nightly", BATCH_ROLE),
        (f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch/other", BATCH_ROLE),
        (
            "arn:aws-cn:sts::210987654321:assumed-role/batch/s",
            "arn:aws-cn:iam::210987654321:role/batch",
        ),
        (
            f"arn:aws:iam::{ACCOUNT}:user/sandbox-developer",
            f"arn:aws:iam::{ACCOUNT}:user/sandbox-developer",
        ),
        (BATCH_ROLE, BATCH_ROLE),
        (
            f"arn:aws:sts::{ACCOUNT}:assumed-role/no-session",
            f"arn:aws:sts::{ACCOUNT}:assumed-role/no-session",
        ),
    ],
)
def test_caller_identity_key_reduces_only_role_sessions(arn, key):
    assert caller_identity_key(arn) == key


def test_every_session_of_a_role_shares_its_owner():
    mappings = [_mapping("m-role", CALLER, BATCH_ROLE, "app-c")]
    for i, session in enumerate(("nightly-2026-10-27", "adhoc-run")):
        arn = f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch/{session}"
        resolution = _resolve(_group(_provider(f"r-{i}", caller_identity_arn=arn)), mappings)
        assert resolution.application_id == "app-c"
        (evidence,) = resolution.evidence
        assert (evidence.evidence_key, evidence.source_value) == (BATCH_ROLE, arn)


@pytest.mark.parametrize(
    "arn",
    [
        f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batchx/s",
        "arn:aws:sts::999999999999:assumed-role/contract-analyzer-batch/s",
        f"arn:aws:iam::{ACCOUNT}:user/contract-analyzer-batch",
    ],
)
def test_similar_names_never_match(arn):
    resolution = _resolve(
        _group(_provider(caller_identity_arn=arn)),
        [_mapping("m-role", CALLER, BATCH_ROLE, "app-c")],
    )
    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.matches == ()


ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role"
PATH_AND_PARTIAL_ROLE_MAPPINGS = [
    # The role written with its path, which a session ARN never carries. The loader refuses
    # this key, and the resolver must still never match it if one is built directly.
    _mapping("m-path", CALLER, f"{ROLE_ARN}/service-role/contract-analyzer-batch", "app-path"),
    # Shortened, extended and path-only names of roles that are not the caller's role.
    _mapping("m-prefix", CALLER, f"{ROLE_ARN}/contract-analyzer", "app-prefix"),
    _mapping("m-suffix", CALLER, f"{ROLE_ARN}/batch", "app-suffix"),
    _mapping("m-longer", CALLER, f"{ROLE_ARN}/contract-analyzer-batch-v2", "app-longer"),
    _mapping("m-path-only", CALLER, f"{ROLE_ARN}/service-role", "app-path-only"),
    _mapping("m-path-prefix", CALLER, f"{ROLE_ARN}/service-role/contract-analyzer", "app-pp"),
]


@pytest.mark.parametrize(
    "arn",
    [
        f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch/nightly-2026-10-27",
        # Not a well-formed session ARN: extra segments are not read as a path.
        f"arn:aws:sts::{ACCOUNT}:assumed-role/service-role/contract-analyzer-batch/nightly",
        f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch",
    ],
)
def test_a_session_matches_no_role_by_path_or_partial_name(arn):
    """A session whose role is mapped only with its path stays unresolved.

    Matching is whole-key equality after the session is reduced to its role, so no shorter,
    longer or path-qualified role name can claim it.
    """
    resolution = _resolve(
        _group(_provider(caller_identity_arn=arn)), PATH_AND_PARTIAL_ROLE_MAPPINGS
    )

    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.reason == OwnershipReason.NO_MAPPING_IN_FORCE
    assert resolution.matches == ()


def test_the_path_free_role_key_is_the_one_that_matches_a_session():
    arn = f"arn:aws:sts::{ACCOUNT}:assumed-role/contract-analyzer-batch/nightly-2026-10-27"
    mappings = [*PATH_AND_PARTIAL_ROLE_MAPPINGS, _mapping("m-role", CALLER, BATCH_ROLE, "app-c")]
    resolution = _resolve(_group(_provider(caller_identity_arn=arn)), mappings)

    assert (resolution.application_id, resolution.mapping_ids) == ("app-c", ("m-role",))
    assert [m.mapping.mapping_id for m in resolution.matches] == ["m-role"]


def test_unmapped_shared_gateway_role_and_no_application_identity_stays_unattributed():
    provider = _provider(caller_identity_arn=GATEWAY_ROLE_SESSION)
    group = _group(provider, _gateway(provider))
    resolution = _resolve(group, [_mapping("m-role", CALLER, BATCH_ROLE, "app-c")])

    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.reason == OwnershipReason.NO_MAPPING_IN_FORCE
    (evidence,) = resolution.evidence
    assert evidence.evidence_key == f"arn:aws:iam::{ACCOUNT}:role/litellm-gateway"


# --- Missing evidence and groups without one request -------------------------------------


def test_missing_evidence_is_unattributed_with_its_reason():
    resolution = _resolve(_group(_provider()), [_mapping("m-a", APP, "app-a", "app-a")])

    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.reason == OwnershipReason.NO_OWNERSHIP_EVIDENCE
    assert resolution.evidence == () and resolution.matches == ()
    assert resolution.explanation


def test_gateway_only_group_is_not_evaluated():
    gateway = _gateway(_provider(), application_id_raw="app-a")
    group = _group(gateway)
    resolution = _resolve(group, [_mapping("m-a", APP, "app-a", "app-a")])

    assert group.status == ConsolidationStatus.UNRESOLVED
    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.reason == OwnershipReason.REQUEST_NOT_CONSOLIDATED
    assert resolution.evaluated_at is None
    assert "provider_evidence_not_available" in resolution.explanation


def test_ambiguous_group_is_not_evaluated():
    provider = _provider()
    group = _group(
        provider,
        _gateway(provider, "evt-1", application_id_raw="app-a"),
        _gateway(provider, "evt-2", application_id_raw="app-b"),
    )
    resolution = _resolve(group, [_mapping("m-a", APP, "app-a", "app-a")])

    assert group.status == ConsolidationStatus.AMBIGUOUS
    assert resolution.reason == OwnershipReason.REQUEST_NOT_CONSOLIDATED


# --- Untrusted metadata ------------------------------------------------------------------


def _parsed_pair(demo, *, application_source: str | None, provider_metadata=None):
    manifest = demo.manifest
    by_profile = {source.profile: source for source in manifest.usage_sources}
    request_id = "3f9a1c52-6b1e-4d0a-9c11-00000000ffff"
    metadata = {"application_id": "support-assistant"}
    if application_source is not None:
        metadata["application_id_source"] = application_source
    gateway_line = {
        "schema": LITELLM_GATEWAY_EVENT_PROFILE,
        "deployment_id": "litellm-demo-gateway",
        "event_id": "gw-evt-ffff",
        "start_time": "2026-10-15T12:00:00Z",
        "status": "success",
        "custom_llm_provider": "bedrock",
        "model": "bedrock/synthetic.text-small-v1:0",
        "provider_account_id": ACCOUNT,
        "provider_region": "us-east-1",
        "provider_request_id": request_id,
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "metadata": metadata,
    }
    provider_line = {
        "schemaType": "ModelInvocationLog",
        "schemaVersion": "1.0",
        "timestamp": "2026-10-15T12:00:00Z",
        "accountId": ACCOUNT,
        "identity": {"arn": GATEWAY_ROLE_SESSION},
        "region": "us-east-1",
        "requestId": request_id,
        "operation": "Converse",
        "modelId": "synthetic.text-small-v1:0",
        "input": {"inputTokenCount": 10},
        "output": {"outputTokenCount": 5},
    }
    if provider_metadata is not None:
        provider_line["requestMetadata"] = provider_metadata

    def parse(parser, source: UsageSourceDeclaration, line: dict):
        return parser(
            json.dumps(line).encode(),
            source=source,
            file=source.files[0],
            scope=manifest.scope,
            as_of=manifest.as_of,
            catalog=demo.model_catalog,
        ).observations

    return _group(
        *parse(
            parse_bedrock_invocation_log, by_profile[BEDROCK_INVOCATION_LOG_PROFILE], provider_line
        ),
        *parse(
            parse_litellm_gateway_events, by_profile[LITELLM_GATEWAY_EVENT_PROFILE], gateway_line
        ),
    )


@pytest.mark.parametrize("application_source", ["header", "unknown", None])
def test_declared_application_cannot_impersonate_an_authenticated_identity(
    demo, application_source
):
    group = _parsed_pair(demo, application_source=application_source)
    resolution = _resolve(group, demo.ownership.mappings)

    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert not [e for e in resolution.evidence if e.evidence_class == APP]
    (declared,) = [e for e in resolution.evidence if e.evidence_class == TAG]
    assert declared.evidence_key == f"{DECLARED_APPLICATION_TAG_KEY}=support-assistant"


def test_virtual_key_identity_is_authenticated(demo):
    resolution = _resolve(
        _parsed_pair(demo, application_source="virtual_key"), demo.ownership.mappings
    )
    assert (resolution.application_id, resolution.mapping_id) == ("support-assistant", "own-001")


def test_provider_request_metadata_is_not_ownership_evidence(demo):
    group = _parsed_pair(
        demo,
        application_source="header",
        provider_metadata={
            "application_id": "support-assistant",
            DECLARED_APPLICATION_TAG_KEY: "x",
        },
    )
    resolution = _resolve(group, demo.ownership.mappings)
    from_provider = [
        e for e in resolution.evidence if e.record_id == group.primary.usage_observation_id
    ]

    assert group.primary.request_metadata_json is not None
    assert [e.source_field for e in from_provider] == ["caller_identity_arn"]
    assert not [e for e in resolution.evidence if e.evidence_class == APP]
    assert resolution.status == OwnershipStatus.UNATTRIBUTED


def test_application_identity_on_a_provider_record_is_not_trusted():
    group = _group(_provider(application_id_raw="app-a"))
    resolution = _resolve(group, [_mapping("m-a", APP, "app-a", "app-a")])
    assert resolution.reason == OwnershipReason.NO_OWNERSHIP_EVIDENCE


def test_a_metadata_key_named_like_a_mapping_key_is_not_an_identity():
    provider = _provider()
    group = _group(
        provider, _gateway(provider, request_metadata_json=json.dumps({"application_id": "app-a"}))
    )
    resolution = _resolve(
        group,
        [
            _mapping("m-a", APP, "app-a", "app-a"),
            _mapping("m-t", TAG, "application_id=app-a", "app-a"),
        ],
    )
    assert resolution.status == OwnershipStatus.UNATTRIBUTED
    assert resolution.evidence == ()


def test_malformed_gateway_metadata_is_an_error():
    provider = _provider()
    group = _group(provider, _gateway(provider, request_metadata_json="[1]"))
    with pytest.raises(ValueError, match="request_metadata_json"):
        _resolve(group, [])


# --- Billing line tags -------------------------------------------------------------------


def test_billing_tags_use_only_listed_keys_and_tag_mappings(demo):
    final = demo.manifest.billing_revisions[-1]
    manifest = demo.manifest
    lines = parse_cur_revision(
        demo.evidence_bytes(final.file),
        revision=final,
        scope=manifest.scope,
        currency=manifest.currency,
        as_of=manifest.as_of,
        catalog=demo.model_catalog,
        monetary_unit=demo.allocation_policy.monetary_unit,
    ).snapshot.lines
    fee = next(line for line in lines if line.charge_type == ChargeType.FEE)
    tagged = replace(
        fee, cost_allocation_tags_json=json.dumps({"user_application": "app-a", "team": "t"})
    )
    mappings = [
        _mapping("m-tag", TAG, "user_application=app-a", "app-a"),
        _mapping("m-team", TAG, "team=t", "app-b"),
        _mapping("m-app", APP, "user_application=app-a", "app-z"),
    ]

    only_listed = resolve_billing_line_tags(tagged, ["user_application"], mappings)
    assert (only_listed.application_id, only_listed.mapping_ids) == ("app-a", ("m-tag",))

    both = resolve_billing_line_tags(tagged, ["team", "user_application"], mappings)
    assert both.status == OwnershipStatus.CONFLICT
    assert both.conflicting_application_ids == ("app-a", "app-b")

    unmapped = resolve_billing_line_tags(tagged, ["other"], mappings)
    assert unmapped.reason == OwnershipReason.NO_OWNERSHIP_EVIDENCE

    expired = resolve_billing_line_tags(
        tagged,
        ["user_application"],
        [_mapping("m-tag", TAG, "user_application=app-a", "app-a", end=fee.usage_start)],
    )
    assert expired.reason == OwnershipReason.NO_MAPPING_IN_FORCE

    undated = resolve_billing_line_tags(
        replace(tagged, usage_start=None, usage_end=None), ["user_application"], mappings
    )
    assert undated.reason == OwnershipReason.NO_EVALUATION_TIME


# --- Input order -------------------------------------------------------------------------


def test_input_order_changes_nothing(demo, demo_groups):
    provider = _provider("r-x", caller_identity_arn=BATCH_ROLE, api_key_id="key-1")
    extra = _group(provider, _gateway(provider, "evt-x", application_id_raw="app-a"))
    groups = [*demo_groups, extra]
    mappings = [
        *demo.ownership.mappings,
        _mapping("m-app-1", APP, "app-a", "app-a"),
        _mapping("m-app-2", APP, "app-a", "app-b"),
        _mapping("m-key", PROJECT, "api_key:key-1", "app-k"),
    ]
    baseline = resolve_ownership(groups, mappings)

    shuffler = random.Random(20261023)
    for _ in range(10):
        shuffled_groups = [
            replace(g, evidence=tuple(shuffler.sample(g.evidence, len(g.evidence)))) for g in groups
        ]
        shuffler.shuffle(shuffled_groups)
        shuffled_mappings = shuffler.sample(mappings, len(mappings))
        result = resolve_ownership(shuffled_groups, shuffled_mappings)
        assert [r.resolution for r in result] == [r.resolution for r in baseline]
