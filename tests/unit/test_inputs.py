"""Load the scenario manifest and reference files into validated core inputs."""

import dataclasses
import json
import os
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from importlib.resources import as_file
from pathlib import Path

import pytest

from ai_cost_intelligence.application.inputs import (
    AllocationMethod,
    BillingRevisionDeclaration,
    EvidenceClass,
    InputError,
    InputWarningCode,
    ScenarioInputs,
    check_billing_revision_lines,
    demo_scenario_directory,
    load_scenario,
)
from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus, ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingSnapshot
from ai_cost_intelligence.contracts.lineage import RawLineage
from ai_cost_intelligence.contracts.pricing import PricingMetric, RequestEstimateStatus, UsageRate
from ai_cost_intelligence.contracts.usage import (
    ObservationGrain,
    ObservationSource,
    UsageObservation,
)
from ai_cost_intelligence.reconciliation.billing_snapshots import (
    SnapshotApplyStatus,
    apply_billing_snapshot,
)
from ai_cost_intelligence.reconciliation.pricing import estimate_request

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
MANIFEST = "scenario.json"
RATE_CARD = "reference/rate-card.json"
CATALOG = "reference/model-catalog.json"
OWNERSHIP = "reference/ownership.json"
POLICY = "reference/allocation-policy.json"
FINAL_CSV = "sources/cur/cur2-2026-10-final.csv"
PROVISIONAL_CSV = "sources/cur/cur2-2026-10-provisional.csv"


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    """A writable copy of the packaged demo scenario."""
    target = tmp_path / "scenario"
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    return target


@pytest.fixture(scope="module")
def demo() -> ScenarioInputs:
    return load_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def _edit(directory: Path, relative: str, change: Callable[[dict], object]) -> None:
    path = directory / relative
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _replace_text(directory: Path, relative: str, old: str, new: str) -> None:
    path = directory / relative
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _failure(directory: Path) -> InputError:
    with pytest.raises(InputError) as caught:
        load_scenario(directory)
    return caught.value


def _revision(manifest: dict, revision_id: str) -> dict:
    return next(row for row in manifest["billing_revisions"] if row["revision_id"] == revision_id)


def _add_revision(
    directory: Path,
    revision_id: str,
    *,
    supersedes: str | None,
    declared_final: bool,
    first: bool = False,
) -> None:
    """Declare one more revision with its own copy of the final bill's file."""
    file = f"sources/cur/{revision_id}.csv"
    shutil.copyfile(directory / FINAL_CSV, directory / file)
    row = {
        "revision_id": revision_id,
        "profile": "synthetic-cur2-bedrock/v1",
        "source_version": f"{revision_id}-v1",
        "file": file,
        "declared_complete": True,
        "declared_final": declared_final,
        "supersedes": supersedes,
    }
    _edit(
        directory,
        MANIFEST,
        lambda m: m["billing_revisions"].insert(0 if first else len(m["billing_revisions"]), row),
    )


def _chain(inputs: ScenarioInputs) -> list[str]:
    return [row.revision_id for row in inputs.manifest.billing_revisions]


def _float_values(node: object, path: str = "inputs"):
    if isinstance(node, float):
        yield path
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for item in dataclasses.fields(node):
            if item.compare:
                yield from _float_values(getattr(node, item.name), f"{path}.{item.name}")
    elif isinstance(node, tuple | list):
        for index, value in enumerate(node):
            yield from _float_values(value, f"{path}[{index}]")


# --- The demonstration scenario ------------------------------------------------------------


def test_demo_manifest_declares_scope_pricing_and_sources(demo, expected):
    manifest = demo.manifest
    scope = manifest.scope

    assert manifest.scenario_id == expected["scenario_id"] == "demo-bedrock-2026-10"
    assert manifest.synthetic is True
    assert manifest.as_of == datetime(2026, 11, 5, tzinfo=UTC)
    assert (scope.provider, scope.channel) == ("aws", "bedrock")
    assert (scope.payer_account_id, scope.source_account_id) == ("210987654321", "123456789012")
    assert scope.billing_period_start == datetime(2026, 10, 1, tzinfo=UTC)
    assert scope.billing_period_end == datetime(2026, 11, 1, tzinfo=UTC)
    assert manifest.currency == expected["currency"]

    pricing = manifest.pricing
    assert pricing.pricing_policy_id == "demo-bedrock-text-v1"
    assert pricing.required_metrics == (PricingMetric.INPUT_TOKENS, PricingMetric.OUTPUT_TOKENS)
    assert pricing.contract_version is None
    assert pricing.absolute_tolerance == Decimal(expected["period"]["absolute_tolerance"])
    assert pricing.relative_tolerance == Decimal(expected["period"]["relative_tolerance"])

    assert [source.source_id for source in manifest.usage_sources] == list(
        expected["evidence"]["usage_sources"]
    )
    assert manifest.usage_sources[0].files == (
        "sources/bedrock/invocations-2026-10-a.jsonl",
        "sources/bedrock/invocations-2026-10-b.jsonl",
    )
    assert all(source.declared_complete for source in manifest.usage_sources)
    assert manifest.declared_usage_complete is True
    assert demo.warnings == ()


def test_demo_revision_chain_matches_the_hand_calculated_history(demo, expected):
    revisions = expected["billing"]["revisions"]
    ordered = demo.manifest.billing_revisions

    assert [row.revision_id for row in ordered] == sorted(
        revisions, key=lambda name: revisions[name]["chain_position"]
    )
    for row in ordered:
        figures = revisions[row.revision_id]
        assert row.chain_position == figures["chain_position"]
        assert row.supersedes == figures["previous_revision"]
        assert row.declared_final is figures["final"]
        assert row.declared_complete is True
        assert row.adjusts_final_revision is False
        assert row.invoiced_line_status == BillingStatus.FINAL

    assert demo.manifest.revision("cur-2026-10-final").file == FINAL_CSV


def test_declared_chain_replays_through_the_snapshot_guard(demo):
    """Each revision applies with the previous one as its expected head."""
    active = None
    for row in demo.manifest.billing_revisions:
        incoming = BillingSnapshot(
            snapshot_id=row.snapshot_id,
            source_version=row.source_version,
            scope=demo.manifest.scope,
            is_complete=row.declared_complete,
            lines=(),
        )
        expected_head = None if active is None else active.snapshot_id
        replacement = apply_billing_snapshot(
            active, incoming, expected_current_snapshot_id=expected_head
        )
        assert replacement.status == SnapshotApplyStatus.APPLIED
        assert replacement.previous_snapshot_id == expected_head
        active = replacement.active_snapshot

    assert active is not None
    assert active.source_version == "cur2-2026-10-v2"


def test_demo_rates_are_core_contracts_with_exact_decimals(demo):
    rates = {rate.rate_card_id: rate for rate in demo.rate_card.rates}

    assert len(rates) == 5
    assert all(isinstance(rate, UsageRate) for rate in rates.values())

    small_input = rates["demo-small-input-2026-01"]
    assert small_input.unit_price == Decimal("0.80")
    assert str(small_input.unit_price) == "0.80"
    assert small_input.unit_quantity == Decimal(1000000)
    assert small_input.effective_to == datetime(2026, 10, 20, tzinfo=UTC)
    assert small_input.is_active is True
    assert small_input.operation is None
    assert small_input.contract_version is None

    assert rates["demo-small-input-2026-10-20"].effective_from == small_input.effective_to
    assert rates["demo-small-input-2026-10-20"].effective_to is None


def test_loaded_rates_price_every_request_as_the_worksheet_does(demo, expected):
    pricing = demo.manifest.pricing
    for name, request in expected["requests"].items():
        event_time = datetime.fromisoformat(request["event_time"])
        observation = UsageObservation(
            usage_observation_id=f"test-{name}",
            observation_source=ObservationSource.CLOUD_INVOCATION_LOG,
            observation_grain=ObservationGrain.REQUEST,
            window_start=event_time,
            window_end=event_time,
            provider="aws",
            channel="bedrock",
            lineage=RawLineage(
                raw_batch_id="test", raw_object_uri="test.jsonl", ingested_at=event_time
            ),
            normalized_at=event_time,
            canonical_model_id=request["canonical_model_id"],
            input_tokens=request["input_tokens"],
            output_tokens=request["output_tokens"],
        )

        estimate = estimate_request(
            observation,
            pricing_policy_id=pricing.pricing_policy_id,
            required_metrics=pricing.required_metrics,
            rates=demo.rate_card.rates,
            currency=demo.manifest.currency,
            contract_version=pricing.contract_version,
        )

        assert estimate.status == RequestEstimateStatus.PRICED, name
        assert estimate.total_amount == Decimal(request["estimate_total"]), name
        assert [component.rate_card_id for component in estimate.components] == [
            request["input_rate_id"],
            request["output_rate_id"],
        ], name


def test_demo_catalog_resolves_source_names_and_leaves_unlisted_ones_unknown(demo):
    catalog = demo.model_catalog

    small = catalog.for_provider_model_id("synthetic.text-small-v1:0")
    assert small is not None and small.canonical_model_id == "synthetic-text-small"
    assert catalog.for_gateway_model_name("bedrock/synthetic.text-small-v1:0") == small
    assert small.model_channel_id == "aws-bedrock/synthetic-text-small"

    billed = catalog.for_billing_usage_type("USE1-SyntheticTextLarge-output-tokens")
    assert billed is not None
    assert billed[0].canonical_model_id == "synthetic-text-large"
    assert billed[1] == PricingMetric.OUTPUT_TOKENS

    assert catalog.for_provider_model_id("synthetic.unlisted-v1:0") is None
    assert catalog.for_gateway_model_name("openai/synthetic-chat-model") is None
    assert catalog.for_billing_usage_type("USE1-TimedStorage-ByteHrs") is None


def test_demo_ownership_keeps_classes_windows_and_expiry(demo):
    mappings = {row.mapping_id: row for row in demo.ownership.mappings}

    assert len(mappings) == 5
    assert mappings["own-001"].evidence_class == EvidenceClass.APPLICATION_IDENTITY
    assert mappings["own-001"].effective_to is None
    assert mappings["own-005"].evidence_class == EvidenceClass.TAG
    assert mappings["own-005"].evidence_key == "user_application=contract-analyzer"

    expired = mappings["own-004"]
    assert expired.evidence_class == EvidenceClass.CALLER_IDENTITY
    assert expired.effective_from == datetime(2026, 6, 1, tzinfo=UTC)
    assert expired.effective_to == datetime(2026, 10, 1, tzinfo=UTC)


def test_demo_allocation_policy_declares_methods_and_unit(demo, expected):
    policy = demo.allocation_policy

    assert policy.allocation_policy_id == expected["allocation"]["allocation_policy_id"]
    assert policy.monetary_unit == Decimal(expected["allocation"]["monetary_unit"])
    assert policy.default_method == AllocationMethod.UNALLOCATED

    usage = policy.rule_for(ChargeType.VARIABLE_USAGE)
    assert usage.method == AllocationMethod.POOLED_ESTIMATED_COST_SHARE

    fee = policy.rule_for(ChargeType.FEE)
    assert (fee.method, fee.tag_keys) == (AllocationMethod.DIRECT_BY_TAG, ("user_application",))

    for charge_type in (ChargeType.CREDIT, ChargeType.TAX, ChargeType.ADJUSTMENT):
        assert policy.rule_for(charge_type).method == AllocationMethod.UNALLOCATED


def test_loading_depends_only_on_the_scenario_contents(demo, scenario, tmp_path):
    elsewhere = tmp_path / "somewhere" / "else"
    shutil.copytree(scenario, elsewhere)

    first = load_scenario(scenario)
    assert first == load_scenario(str(elsewhere)) == demo
    assert list(_float_values(first)) == []


def test_evidence_bytes_reads_only_declared_files(demo):
    assert demo.evidence_bytes(FINAL_CSV).startswith(b"bill_bill_type,")

    with pytest.raises(ValueError, match="not an evidence file"):
        demo.evidence_bytes(MANIFEST)


# --- The revision chain --------------------------------------------------------------------


def test_listing_order_does_not_change_the_chain(scenario, demo):
    _edit(scenario, MANIFEST, lambda m: m["billing_revisions"].reverse())

    reversed_listing = load_scenario(scenario)
    assert _chain(reversed_listing) == ["cur-2026-10-provisional", "cur-2026-10-final"]
    assert reversed_listing.manifest == demo.manifest


def test_correction_of_a_final_bill_is_accepted_as_an_adjustment(scenario):
    _add_revision(
        scenario,
        "cur-2026-10-correction",
        supersedes="cur-2026-10-final",
        declared_final=True,
        first=True,
    )

    ordered = load_scenario(scenario).manifest.billing_revisions
    assert [row.revision_id for row in ordered] == [
        "cur-2026-10-provisional",
        "cur-2026-10-final",
        "cur-2026-10-correction",
    ]
    assert [row.chain_position for row in ordered] == [1, 2, 3]
    assert [row.adjusts_final_revision for row in ordered] == [False, False, True]
    assert ordered[2].invoiced_line_status == BillingStatus.ADJUSTED
    assert ordered[2].declared_final is True


def test_adjustment_carries_through_intermediate_revisions(scenario):
    _add_revision(
        scenario, "cur-2026-10-interim", supersedes="cur-2026-10-final", declared_final=False
    )
    _add_revision(
        scenario, "cur-2026-10-corrected", supersedes="cur-2026-10-interim", declared_final=True
    )

    ordered = load_scenario(scenario).manifest.billing_revisions
    assert [row.adjusts_final_revision for row in ordered] == [False, False, True, True]


@pytest.mark.parametrize(
    ("change", "field", "reason"),
    [
        (
            lambda m: _revision(m, "cur-2026-10-final").update(supersedes="cur-2026-09-final"),
            "billing_revisions[1].supersedes",
            "unknown revision 'cur-2026-09-final'",
        ),
        (
            lambda m: _revision(m, "cur-2026-10-final").update(supersedes="cur-2026-10-final"),
            "billing_revisions[1].supersedes",
            "cannot supersede itself",
        ),
        (
            lambda m: _revision(m, "cur-2026-10-final").update(supersedes=None),
            "billing_revisions[1].supersedes",
            "only one revision may supersede nothing",
        ),
        (
            lambda m: _revision(m, "cur-2026-10-provisional").update(
                supersedes="cur-2026-10-final"
            ),
            "billing_revisions",
            "supersede each other in a cycle",
        ),
        (
            lambda m: _revision(m, "cur-2026-10-final").update(
                revision_id="cur-2026-10-provisional"
            ),
            "billing_revisions[1].revision_id",
            "already used at billing_revisions[0].revision_id",
        ),
        (
            lambda m: _revision(m, "cur-2026-10-final").update(source_version="cur2-2026-10-v1"),
            "billing_revisions[1].source_version",
            "source_version 'cur2-2026-10-v1' is already used",
        ),
        (
            lambda m: m.update(billing_revisions=[]),
            "billing_revisions",
            "must not be empty",
        ),
    ],
    ids=[
        "unknown",
        "self",
        "two-roots",
        "no-root-cycle",
        "duplicate-id",
        "duplicate-version",
        "empty",
    ],
)
def test_invalid_revision_chains_are_rejected(scenario, change, field, reason):
    _edit(scenario, MANIFEST, change)

    error = _failure(scenario)
    assert (error.file, error.field) == (MANIFEST, field)
    assert reason in error.reason


def test_fork_is_rejected(scenario):
    _add_revision(
        scenario,
        "cur-2026-10-alternative",
        supersedes="cur-2026-10-provisional",
        declared_final=True,
    )

    error = _failure(scenario)
    assert error.field == "billing_revisions[2].supersedes"
    assert "already superseded by 'cur-2026-10-final'" in error.reason
    assert "must not fork" in error.reason


def test_cycle_detached_from_the_chain_is_rejected(scenario):
    _add_revision(scenario, "loop-a", supersedes="loop-b", declared_final=False)
    _add_revision(scenario, "loop-b", supersedes="loop-a", declared_final=False)

    error = _failure(scenario)
    assert error.field == "billing_revisions[2].supersedes"
    assert "'loop-a' -> 'loop-b'" in error.reason
    assert "cycle" in error.reason


# --- Decimals and other strict values ------------------------------------------------------


@pytest.mark.parametrize(
    ("file", "old", "new", "field", "reason"),
    [
        (
            RATE_CARD,
            '"unit_price": "0.80"',
            '"unit_price": 0.80',
            "rates[0].unit_price",
            "not the JSON number 0.80",
        ),
        (
            RATE_CARD,
            '"unit_price": "0.80"',
            '"unit_price": NaN',
            "rates[0].unit_price",
            "not the JSON number NaN",
        ),
        (
            MANIFEST,
            '"absolute_tolerance": "0.01"',
            '"absolute_tolerance": 1e-2',
            "pricing.absolute_tolerance",
            "not the JSON number 1e-2",
        ),
        (
            POLICY,
            '"monetary_unit": "0.000001"',
            '"monetary_unit": 1',
            "monetary_unit",
            "not the JSON integer 1",
        ),
        (
            POLICY,
            '"monetary_unit": "0.000001"',
            '"monetary_unit": "1E-6"',
            "monetary_unit",
            "not a plain decimal string",
        ),
        (
            RATE_CARD,
            '"unit_price": "0.80"',
            '"unit_price": " 0.80"',
            "rates[0].unit_price",
            "not a plain decimal string",
        ),
    ],
    ids=["float", "nan", "exponent-number", "integer", "exponent-string", "whitespace"],
)
def test_decimals_must_be_plain_decimal_strings(scenario, file, old, new, field, reason):
    _replace_text(scenario, file, old, new)

    error = _failure(scenario)
    assert (error.file, error.field) == (file, field)
    assert reason in error.reason


def test_invalid_json_names_the_file_and_position(scenario):
    (scenario / RATE_CARD).write_text('{"profile": "synthetic-rate-card/v1",', encoding="utf-8")

    error = _failure(scenario)
    assert (error.file, error.field) == (RATE_CARD, None)
    assert error.reason.startswith("invalid JSON at line 1")


def test_duplicate_keys_are_rejected(scenario):
    _replace_text(
        scenario, MANIFEST, '"currency": "USD",', '"currency": "USD",\n  "currency": "EUR",'
    )

    error = _failure(scenario)
    assert error.file == MANIFEST
    assert "'currency' appears twice" in error.reason


def test_missing_manifest_is_reported(tmp_path):
    error = _failure(tmp_path)
    assert (error.file, error.field) == (MANIFEST, None)
    assert "not found" in error.reason


def test_non_utf8_file_is_rejected(scenario):
    (scenario / OWNERSHIP).write_bytes(b'{"profile": "\xff"}')

    error = _failure(scenario)
    assert (error.file, error.reason) == (OWNERSHIP, "file is not valid UTF-8")


# --- Manifest fields -----------------------------------------------------------------------


def _set(path: tuple[str | int, ...], value: object) -> Callable[[dict], None]:
    def change(data: dict) -> None:
        node = data
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return change


def _delete(path: tuple[str | int, ...]) -> Callable[[dict], None]:
    def change(data: dict) -> None:
        node = data
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]

    return change


@pytest.mark.parametrize(
    ("change", "field", "reason"),
    [
        (_set(("manifest_version",), "scenario-manifest/v3"), "manifest_version", "must be"),
        (_delete(("as_of",)), "as_of", "is required"),
        (_set(("as_of",), "2026-11-05T00:00:00"), "as_of", "explicit offset or Z"),
        (_set(("as_of",), "2026-11-05"), "as_of", "explicit offset or Z"),
        (_set(("as_of",), "2026-13-05T00:00:00Z"), "as_of", "not a valid timestamp"),
        (_set(("synthetic",), "true"), "synthetic", "must be true or false"),
        (_set(("scope", "provider"), "gcp"), "scope.provider", "only 'aws'"),
        (_set(("scope", "channel"), "vertex"), "scope.channel", "only 'bedrock'"),
        (_set(("scope", "payer_account_id"), "2109"), "scope.payer_account_id", "twelve-digit"),
        (
            _set(("scope", "billing_period_end"), "2026-10-01T00:00:00Z"),
            "scope.billing_period_end",
            "must follow billing_period_start",
        ),
        (_set(("currency",), "usd"), "currency", "three uppercase letters"),
        (_set(("pricing", "required_metrics"), []), "pricing.required_metrics", "not be empty"),
        (
            _set(("pricing", "required_metrics"), ["input_tokens", "input_tokens"]),
            "pricing.required_metrics[1]",
            "repeats 'input_tokens'",
        ),
        (
            _set(("pricing", "required_metrics"), ["image_tokens"]),
            "pricing.required_metrics[0]",
            "is not one of",
        ),
        (_delete(("pricing", "contract_version")), "pricing.contract_version", "is required"),
        (
            _set(("pricing", "relative_tolerance"), "-0.01"),
            "pricing.relative_tolerance",
            "must not be negative",
        ),
        (_set(("pricing", "pricing_policy_id"), " "), "pricing.pricing_policy_id", "not be empty"),
        (
            _set(("reference", "ownership"), "reference/rate-card.json"),
            "reference.ownership",
            "reference file 'reference/rate-card.json' is already used",
        ),
        (_set(("usage_sources",), []), "usage_sources", "must not be empty"),
        (
            _set(("usage_sources", 0, "declared_compelte"), True),
            "usage_sources[0].declared_compelte",
            "is not a field of this profile",
        ),
        (
            _set(("usage_sources", 0, "declared_complete"), None),
            "usage_sources[0].declared_complete",
            "must be true or false, not null",
        ),
        (
            _set(("usage_sources", 0, "profile"), "bedrock-invocation-log/v1"),
            "usage_sources[0].profile",
            "is not a usage profile",
        ),
        (
            _set(("usage_sources", 1, "files"), ["sources/bedrock/invocations-2026-10-a.jsonl"]),
            "usage_sources[1].files[0]",
            "evidence file 'sources/bedrock/invocations-2026-10-a.jsonl' is already used",
        ),
        (
            _set(("usage_sources", 1, "source_id"), "cur-2026-10-final"),
            "billing_revisions[1].revision_id",
            "identifier 'cur-2026-10-final' is already used at usage_sources[1].source_id",
        ),
        (
            _set(("usage_sources", 1, "files", 0), "../scenario.json"),
            "usage_sources[1].files[0]",
            "'..' segments",
        ),
        (
            _set(("usage_sources", 1, "files", 0), "/etc/hosts"),
            "usage_sources[1].files[0]",
            "relative to the scenario directory",
        ),
        (
            _set(("usage_sources", 1, "files", 0), "sources\\litellm\\events.jsonl"),
            "usage_sources[1].files[0]",
            "forward slashes",
        ),
        (
            _set(("usage_sources", 1, "files", 0), "sources/litellm/missing.jsonl"),
            "usage_sources[1].files[0]",
            "file not found in the scenario directory",
        ),
        (
            _set(("billing_revisions", 0, "profile"), "cur2/v1"),
            "billing_revisions[0].profile",
            "is not a billing profile",
        ),
        (
            _set(("billing_revisions", 1, "declared_final"), "yes"),
            "billing_revisions[1].declared_final",
            "must be true or false",
        ),
        (
            _delete(("billing_revisions", 0, "supersedes")),
            "billing_revisions[0].supersedes",
            "is required",
        ),
    ],
)
def test_invalid_manifest_fields_are_named(scenario, change, field, reason):
    _edit(scenario, MANIFEST, change)

    error = _failure(scenario)
    assert (error.file, error.field) == (MANIFEST, field)
    assert reason in error.reason
    assert str(error).startswith(f"{MANIFEST}: {field}: ")


def test_declarations_are_preserved_as_written(scenario):
    _edit(scenario, MANIFEST, _set(("usage_sources", 1, "declared_complete"), False))
    _edit(scenario, MANIFEST, _set(("billing_revisions", 0, "declared_complete"), False))

    manifest = load_scenario(scenario).manifest
    assert [source.declared_complete for source in manifest.usage_sources] == [True, False]
    assert manifest.declared_usage_complete is False
    assert manifest.revision("cur-2026-10-provisional").declared_complete is False
    assert manifest.revision("cur-2026-10-final").declared_complete is True


# --- Reference files -----------------------------------------------------------------------


def _small_input_rate(**changes: object) -> dict[str, object]:
    rate: dict[str, object] = {
        "rate_card_id": "demo-small-input-generic",
        "provider": "aws",
        "channel": "bedrock",
        "canonical_model_id": "synthetic-text-small",
        "pricing_metric": "input_tokens",
        "unit_quantity": "1000000",
        "unit_price": "0.70",
        "currency": "USD",
        "effective_from": "2026-10-01T00:00:00Z",
    }
    rate.update(changes)
    return rate


def test_overlapping_rates_load_with_a_warning(scenario):
    _edit(scenario, RATE_CARD, lambda card: card["rates"].append(_small_input_rate()))

    inputs = load_scenario(scenario)
    assert len(inputs.rate_card.rates) == 6
    assert [(w.code, w.file, w.field) for w in inputs.warnings] == [
        (InputWarningCode.OVERLAPPING_RATES, RATE_CARD, "rates[5]"),
        (InputWarningCode.OVERLAPPING_RATES, RATE_CARD, "rates[5]"),
    ]
    assert "'demo-small-input-2026-01'" in inputs.warnings[0].message
    assert "'demo-small-input-2026-10-20'" in inputs.warnings[1].message


@pytest.mark.parametrize(
    "changes",
    [
        {"is_active": False},
        {"currency": "EUR"},
        {"contract_version": "enterprise-2026"},
        {"effective_from": "2025-01-01T00:00:00Z", "effective_to": "2026-01-01T00:00:00Z"},
    ],
    ids=["inactive", "other-currency", "other-contract", "adjacent-earlier-window"],
)
def test_rates_that_cannot_match_the_same_request_do_not_warn(scenario, changes):
    _edit(scenario, RATE_CARD, lambda card: card["rates"].append(_small_input_rate(**changes)))

    inputs = load_scenario(scenario)
    assert inputs.warnings == ()
    assert inputs.rate_card.rates[5].is_active is changes.get("is_active", True)


def test_rates_with_different_specific_dimensions_do_not_warn(scenario):
    def change(card: dict) -> None:
        card["rates"][0]["source_region"] = "us-east-1"
        card["rates"].append(
            _small_input_rate(source_region="eu-west-1", effective_from="2026-01-01T00:00:00Z")
        )

    _edit(scenario, RATE_CARD, change)
    inputs = load_scenario(scenario)

    # The new eu-west-1 row cannot match a us-east-1 request, but it can match any request
    # the region-agnostic reduced price matches, so that is the only overlap reported.
    assert [rate.source_region for rate in inputs.rate_card.rates] == [
        "us-east-1",
        None,
        None,
        None,
        None,
        "eu-west-1",
    ]
    assert len(inputs.warnings) == 1
    assert "overlaps 'demo-small-input-2026-10-20' (rates[1])" in inputs.warnings[0].message


@pytest.mark.parametrize(
    ("file", "change", "field", "reason"),
    [
        (RATE_CARD, _set(("profile",), "rate-card/v1"), "profile", "must be"),
        (
            RATE_CARD,
            _set(("rates", 1, "rate_card_id"), "demo-small-input-2026-01"),
            "rates[1].rate_card_id",
            "already used at rates[0].rate_card_id",
        ),
        (
            RATE_CARD,
            _set(("rates", 0, "effective_to"), "2026-01-01T00:00:00Z"),
            "rates[0].effective_to",
            "must follow effective_from",
        ),
        (RATE_CARD, _set(("rates", 0, "unit_quantity"), "0"), "rates[0].unit_quantity", "zero"),
        (RATE_CARD, _set(("rates", 0, "unit_price"), "-0.80"), "rates[0].unit_price", "negative"),
        (
            RATE_CARD,
            _set(("rates", 0, "pricing_metric"), "tokens"),
            "rates[0].pricing_metric",
            "is not one of",
        ),
        (RATE_CARD, _set(("rates", 0, "region"), "us-east-1"), "rates[0].region", "not a field"),
        (RATE_CARD, _set(("rates", 0, "operation"), ""), "rates[0].operation", "not be empty"),
        (RATE_CARD, _set(("rates", 0, "is_active"), None), "rates[0].is_active", "true or false"),
        (
            CATALOG,
            _set(("models", 1, "provider_model_ids"), ["synthetic.text-small-v1:0"]),
            "models[1].provider_model_ids[0]",
            "provider model id 'synthetic.text-small-v1:0' is already used",
        ),
        (
            CATALOG,
            _set(("models", 1, "canonical_model_id"), "synthetic-text-small"),
            "models[1].canonical_model_id",
            "already used",
        ),
        (
            CATALOG,
            _set(
                ("models", 0, "billing_usage_types", "USE1-SyntheticTextSmall-input-tokens"),
                "tokens",
            ),
            "models[0].billing_usage_types.USE1-SyntheticTextSmall-input-tokens",
            "is not one of",
        ),
        (
            OWNERSHIP,
            _set(("mappings", 0, "evidence_class"), "declared_tag"),
            "mappings[0].evidence_class",
            "is not one of",
        ),
        (
            OWNERSHIP,
            _set(("mappings", 4, "evidence_key"), "user_application"),
            "mappings[4].evidence_key",
            "'<tag key>=<value>'",
        ),
        (
            OWNERSHIP,
            _set(("mappings", 0, "evidence_class"), "provider_project"),
            "mappings[0].evidence_key",
            "'project:<id>' or 'api_key:<id>'",
        ),
        (
            OWNERSHIP,
            _set(
                ("mappings", 2, "evidence_key"),
                "arn:aws:sts::123456789012:assumed-role/contract-analyzer-batch/nightly",
            ),
            "mappings[2].evidence_key",
            "role session",
        ),
        (
            OWNERSHIP,
            _set(
                ("mappings", 2, "evidence_key"),
                "arn:aws:iam::123456789012:role/service-role/contract-analyzer-batch",
            ),
            "mappings[2].evidence_key",
            "map 'arn:aws:iam::123456789012:role/contract-analyzer-batch'",
        ),
        (
            OWNERSHIP,
            _set(
                ("mappings", 2, "evidence_key"),
                "arn:aws-cn:iam::123456789012:role/a/b/contract-analyzer-batch",
            ),
            "mappings[2].evidence_key",
            "map 'arn:aws-cn:iam::123456789012:role/contract-analyzer-batch'",
        ),
        (
            OWNERSHIP,
            _set(("mappings", 1, "mapping_id"), "own-001"),
            "mappings[1].mapping_id",
            "already used",
        ),
        (
            OWNERSHIP,
            _set(("mappings", 3, "effective_to"), "2026-06-01T00:00:00Z"),
            "mappings[3].effective_to",
            "must follow effective_from",
        ),
        (
            POLICY,
            _set(("rules", 0, "method"), "estimated_cost_share"),
            "rules[0].method",
            "is not one of",
        ),
        (
            POLICY,
            _delete(("rules", 1, "tag_keys")),
            "rules[1].tag_keys",
            "required for 'direct_by_tag'",
        ),
        (
            POLICY,
            _set(("rules", 0, "tag_keys"), ["user_application"]),
            "rules[0].tag_keys",
            "applies only to 'direct_by_tag'",
        ),
        (
            POLICY,
            _set(("rules", 1, "charge_type"), "variable_usage"),
            "rules[1].charge_type",
            "already used at rules[0].charge_type",
        ),
        (
            POLICY,
            _set(("rules", 1, "charge_type"), "fees"),
            "rules[1].charge_type",
            "is not one of",
        ),
        (POLICY, _set(("monetary_unit",), "0"), "monetary_unit", "greater than zero"),
        (POLICY, _set(("default_method",), "direct_by_tag"), "default_method", "no tag_keys"),
    ],
)
def test_invalid_reference_fields_are_named(scenario, file, change, field, reason):
    _edit(scenario, file, change)

    error = _failure(scenario)
    assert (error.file, error.field) == (file, field)
    assert reason in error.reason


@pytest.mark.parametrize("key", ["project:abc123", "api_key:abc123"])
def test_provider_project_keys_name_their_kind(scenario, key):
    def change(data: dict) -> None:
        data["mappings"][0]["evidence_class"] = "provider_project"
        data["mappings"][0]["evidence_key"] = key

    _edit(scenario, OWNERSHIP, change)
    assert load_scenario(scenario).ownership.mappings[0].evidence_key == key


@pytest.mark.parametrize("key", ["abc123", "key:abc123", "project:", "api_key"])
def test_provider_project_keys_without_a_known_kind_are_rejected(scenario, key):
    def change(data: dict) -> None:
        data["mappings"][0]["evidence_class"] = "provider_project"
        data["mappings"][0]["evidence_key"] = key

    _edit(scenario, OWNERSHIP, change)
    error = _failure(scenario)
    assert (error.file, error.field) == (OWNERSHIP, "mappings[0].evidence_key")


@pytest.mark.parametrize(
    "key",
    [
        "arn:aws:iam::123456789012:role/contract-analyzer-batch",
        "arn:aws:iam::123456789012:user/division/sandbox-developer",
    ],
)
def test_path_free_roles_and_users_with_paths_load(scenario, key):
    """Only a role's path is refused; a user ARN is matched exactly, path included."""
    _edit(scenario, OWNERSHIP, _set(("mappings", 2, "evidence_key"), key))
    assert load_scenario(scenario).ownership.mappings[2].evidence_key == key


def test_unknown_ownership_details_stay_unknown(scenario):
    _edit(scenario, OWNERSHIP, _set(("mappings", 0, "team_id"), None))

    mapping = load_scenario(scenario).ownership.mappings[0]
    assert mapping.team_id is None
    assert mapping.product_id == "customer-support"


def test_allocating_default_method_loads_with_a_warning(scenario):
    _edit(scenario, POLICY, _set(("default_method",), "pooled_request_share"))

    inputs = load_scenario(scenario)
    assert inputs.allocation_policy.rule_for(ChargeType.CREDIT).method == (
        AllocationMethod.POOLED_REQUEST_SHARE
    )
    assert [(w.code, w.file, w.field) for w in inputs.warnings] == [
        (InputWarningCode.DEFAULT_METHOD_ALLOCATES, POLICY, "default_method")
    ]


# --- Checks over parsed billing lines ------------------------------------------------------


_MATCHING_INVOICE = object()


def _line(
    revision: BillingRevisionDeclaration,
    status: BillingStatus,
    amount: str,
    locator: str = "row:1",
    *,
    invoice_id: object = _MATCHING_INVOICE,
) -> BillingLine:
    """A parsed line whose invoice id agrees with its status unless one is given."""
    if invoice_id is _MATCHING_INVOICE:
        invoice_id = None if status == BillingStatus.PROVISIONAL else "SYN-INV-2026-10-0001"
    assert invoice_id is None or isinstance(invoice_id, str)
    as_of = datetime(2026, 11, 5, tzinfo=UTC)
    return BillingLine(
        billing_line_id=f"line-{locator}",
        billing_period_start=datetime(2026, 10, 1, tzinfo=UTC),
        billing_period_end=datetime(2026, 11, 1, tzinfo=UTC),
        provider="aws",
        channel="bedrock",
        source_account_id="123456789012",
        charge_type=ChargeType.VARIABLE_USAGE,
        net_amount=Decimal(amount),
        currency="USD",
        billing_status=status,
        invoice_id=invoice_id,
        export_snapshot_id=revision.snapshot_id,
        lineage=RawLineage(
            raw_batch_id=revision.revision_id,
            raw_object_uri=revision.file,
            raw_record_locator=locator,
            ingested_at=as_of,
        ),
        normalized_at=as_of,
    )


def test_conforming_revision_lines_pass(demo):
    unit = demo.allocation_policy.monetary_unit
    provisional = demo.manifest.revision("cur-2026-10-provisional")
    final = demo.manifest.revision("cur-2026-10-final")

    check_billing_revision_lines(
        provisional,
        [_line(provisional, BillingStatus.PROVISIONAL, "0.8400150000")],
        monetary_unit=unit,
    )
    check_billing_revision_lines(
        final,
        [
            _line(final, BillingStatus.FINAL, "0.8400150000"),
            _line(final, BillingStatus.FINAL, "-1.0000000000", "row:7"),
        ],
        monetary_unit=unit,
    )


def test_provisional_line_in_a_revision_declared_final_is_rejected(demo):
    final = demo.manifest.revision("cur-2026-10-final")

    with pytest.raises(InputError) as caught:
        check_billing_revision_lines(
            final,
            [
                _line(final, BillingStatus.FINAL, "0.792"),
                _line(final, BillingStatus.PROVISIONAL, "0.868", "row:2"),
            ],
            monetary_unit=demo.allocation_policy.monetary_unit,
        )

    error = caught.value
    assert (error.file, error.record, error.field) == (FINAL_CSV, "row:2", "billing_status")
    assert "'cur-2026-10-final' is declared final" in error.reason
    assert str(error).startswith(f"{FINAL_CSV} row:2: billing_status: ")


def test_amount_finer_than_the_monetary_unit_is_rejected(demo):
    provisional = demo.manifest.revision("cur-2026-10-provisional")

    with pytest.raises(InputError) as caught:
        check_billing_revision_lines(
            provisional,
            [_line(provisional, BillingStatus.PROVISIONAL, "0.0000005", "row:4")],
            monetary_unit=demo.allocation_policy.monetary_unit,
        )

    error = caught.value
    assert (error.file, error.record, error.field) == (PROVISIONAL_CSV, "row:4", "net_amount")
    assert "monetary_unit 0.000001" in error.reason


def test_correction_of_a_final_bill_requires_adjusted_lines(scenario):
    _add_revision(
        scenario, "cur-2026-10-correction", supersedes="cur-2026-10-final", declared_final=True
    )
    inputs = load_scenario(scenario)
    correction = inputs.manifest.revision("cur-2026-10-correction")
    unit = inputs.allocation_policy.monetary_unit

    check_billing_revision_lines(
        correction, [_line(correction, BillingStatus.ADJUSTED, "0.792")], monetary_unit=unit
    )

    with pytest.raises(InputError, match="must be 'adjusted', not 'final'"):
        check_billing_revision_lines(
            correction, [_line(correction, BillingStatus.FINAL, "0.792")], monetary_unit=unit
        )

    final = inputs.manifest.revision("cur-2026-10-final")
    with pytest.raises(InputError, match="must be 'final', not 'adjusted'"):
        check_billing_revision_lines(
            final, [_line(final, BillingStatus.ADJUSTED, "0.792")], monetary_unit=unit
        )


# --- Review fixes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("file", "old", "new", "field"),
    [
        (RATE_CARD, '"unit_price": "0.80"', '"unit_price": "٠.٨٠"', "rates[0].unit_price"),
        (
            MANIFEST,
            '"payer_account_id": "210987654321"',
            '"payer_account_id": "２１０９８７６５４３２１"',
            "scope.payer_account_id",
        ),
        (
            MANIFEST,
            '"as_of": "2026-11-05T00:00:00Z"',
            '"as_of": "٢٠٢٦-11-05T00:00:00Z"',
            "as_of",
        ),
    ],
    ids=["decimal", "account-id", "timestamp"],
)
def test_only_ascii_digits_are_accepted(scenario, file, old, new, field):
    """Python's Decimal and \\d accept digits from other scripts; the profiles do not."""
    _replace_text(scenario, file, old, new)

    error = _failure(scenario)
    assert (error.file, error.field) == (file, field)


def test_a_reference_path_to_the_wrong_kind_of_file_reports_its_profile(scenario):
    _edit(scenario, MANIFEST, _set(("reference", "rate_card"), OWNERSHIP))
    _edit(scenario, MANIFEST, _set(("reference", "ownership"), RATE_CARD))

    error = _failure(scenario)
    assert (error.file, error.field) == (OWNERSHIP, "profile")
    assert "must be 'synthetic-rate-card/v1', not 'synthetic-ownership-references/v1'" in (
        error.reason
    )


# --- Invoice evidence and status ------------------------------------------------------------


@pytest.mark.parametrize(
    ("revision_id", "status", "invoice_id", "field", "reason"),
    [
        (
            "cur-2026-10-final",
            BillingStatus.FINAL,
            None,
            "invoice_id",
            "the line is 'final' but has no invoice id",
        ),
        (
            "cur-2026-10-final",
            BillingStatus.FINAL,
            "  ",
            "invoice_id",
            "the line is 'final' but has no invoice id",
        ),
        (
            "cur-2026-10-provisional",
            BillingStatus.PROVISIONAL,
            "SYN-INV-2026-10-0001",
            "billing_status",
            "the line is provisional but has invoice id 'SYN-INV-2026-10-0001'",
        ),
    ],
    ids=["final-without-invoice", "final-with-blank-invoice", "provisional-with-invoice"],
)
def test_status_contradicting_the_invoice_evidence_is_rejected(
    demo, revision_id, status, invoice_id, field, reason
):
    revision = demo.manifest.revision(revision_id)

    with pytest.raises(InputError) as caught:
        check_billing_revision_lines(
            revision,
            [_line(revision, status, "0.792", "row:3", invoice_id=invoice_id)],
            monetary_unit=demo.allocation_policy.monetary_unit,
        )

    error = caught.value
    assert (error.file, error.record, error.field) == (revision.file, "row:3", field)
    assert reason in error.reason


def test_adjusted_line_without_an_invoice_is_rejected(scenario):
    _add_revision(
        scenario, "cur-2026-10-correction", supersedes="cur-2026-10-final", declared_final=True
    )
    inputs = load_scenario(scenario)
    correction = inputs.manifest.revision("cur-2026-10-correction")

    with pytest.raises(InputError, match="the line is 'adjusted' but has no invoice id"):
        check_billing_revision_lines(
            correction,
            [_line(correction, BillingStatus.ADJUSTED, "0.792", invoice_id=None)],
            monetary_unit=inputs.allocation_policy.monetary_unit,
        )


# --- Files outside the scenario directory ---------------------------------------------------


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory next to the scenario, holding a rate card with a different price."""
    directory = tmp_path / "outside"
    directory.mkdir()
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source / "reference", directory / "reference")
        shutil.copytree(source / "sources", directory / "sources")
    card = directory / "reference" / "rate-card.json"
    card.write_text(card.read_text(encoding="utf-8").replace('"0.80"', '"0.01"'), encoding="utf-8")
    return directory


def _link(link: Path, target: Path) -> None:
    if link.is_dir():
        shutil.rmtree(link)
    else:
        link.unlink()
    link.symlink_to(target)


@pytest.mark.parametrize(
    ("relative", "file", "field"),
    [
        (RATE_CARD, MANIFEST, "reference.rate_card"),
        ("reference", MANIFEST, "reference.rate_card"),
        (
            "sources/bedrock/invocations-2026-10-a.jsonl",
            MANIFEST,
            "usage_sources[0].files[0]",
        ),
        (FINAL_CSV, MANIFEST, "billing_revisions[1].file"),
        (MANIFEST, MANIFEST, None),
    ],
    ids=["reference-file", "reference-directory", "usage-file", "billing-file", "manifest"],
)
def test_symbolic_links_leaving_the_scenario_are_rejected(scenario, outside, relative, file, field):
    if relative == MANIFEST:
        shutil.copyfile(scenario / MANIFEST, outside / MANIFEST)
    _link(scenario / relative, outside / relative)

    error = _failure(scenario)
    assert (error.file, error.field) == (file, field)
    assert "resolves outside the scenario directory" in error.reason


def test_symbolic_links_within_the_scenario_are_followed(scenario, tmp_path, demo):
    shutil.move(scenario / RATE_CARD, scenario / "reference" / "rates-2026-10.json")
    (scenario / RATE_CARD).symlink_to("rates-2026-10.json")
    alias = tmp_path / "alias"
    alias.symlink_to(scenario, target_is_directory=True)

    assert load_scenario(alias) == demo


def test_evidence_swapped_for_an_outside_link_after_loading_is_refused(scenario, outside):
    inputs = load_scenario(scenario)
    _link(scenario / FINAL_CSV, outside / FINAL_CSV)

    with pytest.raises(InputError) as caught:
        inputs.evidence_bytes(FINAL_CSV)

    assert (caught.value.file, caught.value.field) == (FINAL_CSV, None)
    assert "resolves outside the scenario directory" in caught.value.reason


# --- Unreadable files ------------------------------------------------------------------------

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="file permissions do not restrict the superuser",
)


@pytest.fixture
def locked() -> Iterator[Callable[[Path], None]]:
    """Remove all permissions from paths, restoring them after the test."""
    paths: list[Path] = []

    def lock(path: Path) -> None:
        paths.append(path)
        path.chmod(0)

    yield lock
    for path in paths:
        path.chmod(0o755 if path.is_dir() else 0o644)


@needs_permissions
def test_unreadable_reference_file_is_an_input_error(scenario, locked):
    locked(scenario / RATE_CARD)

    error = _failure(scenario)
    assert (error.file, error.field) == (RATE_CARD, None)
    assert error.reason == "file cannot be read: Permission denied"


@needs_permissions
def test_unreadable_manifest_is_an_input_error(scenario, locked):
    locked(scenario / MANIFEST)

    error = _failure(scenario)
    assert (error.file, error.field) == (MANIFEST, None)
    assert error.reason == "file cannot be read: Permission denied"


@needs_permissions
def test_inaccessible_evidence_directory_names_the_manifest_field(scenario, locked):
    locked(scenario / "sources" / "litellm")

    error = _failure(scenario)
    assert (error.file, error.field) == (MANIFEST, "usage_sources[1].files[0]")
    assert "file cannot be accessed: Permission denied" in error.reason


@needs_permissions
def test_evidence_unreadable_after_loading_is_an_input_error(scenario, locked):
    inputs = load_scenario(scenario)
    locked(scenario / FINAL_CSV)

    with pytest.raises(InputError) as caught:
        inputs.evidence_bytes(FINAL_CSV)

    assert (caught.value.file, caught.value.field) == (FINAL_CSV, None)
    assert caught.value.reason == "file cannot be read: Permission denied"
