"""Load a scenario's manifest and reference files into validated core inputs.

A scenario directory holds a manifest (`scenario.json`), four reference files and the
evidence files the manifest lists. This module reads the manifest and the reference
files. It does not read evidence: it validates that each declared evidence file exists
and leaves its contents to the source parsers. It records the size and SHA-256 digest of
the exact bytes it parsed from each file it does read, so a run can state which
configuration it used.

Nothing here consults the clock or the absolute location of the directory. Every
timestamp comes from the files, every path is kept scenario-relative, and every decimal
is parsed from its text without passing through binary floating point. Unknown values
stay None, and declarations of completeness and finality are kept as declared: whether
a source or revision is actually complete also depends on what its parser rejects.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from importlib.resources import files
from importlib.resources.abc import Traversable
from os import PathLike
from pathlib import Path
from re import fullmatch
from typing import TypeVar

from ai_cost_intelligence.attribution.allocation_policy import (
    AllocationMethod,
    AllocationPolicy,
    AllocationRule,
)
from ai_cost_intelligence.attribution.ownership import (
    PROVIDER_PROJECT_FIELDS,
    EvidenceClass,
    OwnershipMapping,
)
from ai_cost_intelligence.contracts.billing import ChargeType
from ai_cost_intelligence.contracts.billing_snapshot import BillingScope
from ai_cost_intelligence.contracts.pricing import RATE_DIMENSIONS, PricingMetric, UsageRate
from ai_cost_intelligence.normalization.billing_identity import billing_snapshot_id
from ai_cost_intelligence.scenario.catalog import CatalogModel, ModelCatalog
from ai_cost_intelligence.scenario.declarations import (
    BEDROCK_INVOCATION_LOG_PROFILE,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    BILLING_PROFILES,
    CUR_BEDROCK_PROFILE,
    CUR_DELIVERY_PROFILE,
    LITELLM_GATEWAY_EVENT_PROFILE,
    LITELLM_PAYLOAD_PROFILE,
    LITELLM_VERSION,
    MANIFEST_FILE,
    USAGE_PROFILES,
    ApplicationIdentitySource,
    BillingRevisionDeclaration,
    GatewayDeclaration,
    RevisionFile,
    RoutedModel,
    UsageSourceDeclaration,
    check_billing_revision_lines,
)
from ai_cost_intelligence.scenario.json_input import (
    At,
    InputError,
    choice,
    decimal,
    fields,
    flag,
    free_text,
    items,
    mapping,
    optional_text,
    optional_timestamp,
    parse_json_bytes,
    read_bytes,
    scenario_path,
    text,
    text_list,
    timestamp,
)

# The evidence declarations, the model catalog and the billing-line check are defined in
# the scenario package, which the parsers share; they are re-exported here for the loader's
# callers.
__all__ = [
    "BEDROCK_INVOCATION_LOG_PROFILE",
    "BEDROCK_MODEL_INVOCATION_LOG_PROFILE",
    "CUR_BEDROCK_PROFILE",
    "CUR_DELIVERY_PROFILE",
    "LITELLM_GATEWAY_EVENT_PROFILE",
    "LITELLM_PAYLOAD_PROFILE",
    "MANIFEST_FILE",
    "MANIFEST_VERSION",
    "MANIFEST_VERSION_V2",
    "AllocationMethod",
    "AllocationPolicy",
    "AllocationRule",
    "ApplicationIdentitySource",
    "BillingRevisionDeclaration",
    "CatalogModel",
    "EvidenceClass",
    "GatewayDeclaration",
    "InputError",
    "InputFile",
    "InputRole",
    "InputWarning",
    "InputWarningCode",
    "ModelCatalog",
    "OwnershipMapping",
    "OwnershipReferences",
    "PricingSettings",
    "RateCard",
    "ReferenceFiles",
    "RevisionFile",
    "RoutedModel",
    "ScenarioInputs",
    "ScenarioManifest",
    "UsageSourceDeclaration",
    "check_billing_revision_lines",
    "demo_scenario_directory",
    "load_scenario",
]

MANIFEST_VERSION = "scenario-manifest/v1"
MANIFEST_VERSION_V2 = "scenario-manifest/v2"
MANIFEST_VERSIONS = (MANIFEST_VERSION, MANIFEST_VERSION_V2)

RATE_CARD_PROFILE = "synthetic-rate-card/v1"
MODEL_CATALOG_PROFILE = "synthetic-model-catalog/v1"
OWNERSHIP_PROFILE = "synthetic-ownership-references/v1"
ALLOCATION_POLICY_PROFILE = "synthetic-allocation-policy/v1"

T = TypeVar("T")


# --- Records -----------------------------------------------------------------------------


class InputWarningCode(StrEnum):
    OVERLAPPING_RATES = "overlapping_rates"
    DEFAULT_METHOD_ALLOCATES = "default_method_allocates"


class InputRole(StrEnum):
    """What a scenario file was read as."""

    MANIFEST = "manifest"
    REFERENCE = "reference"
    EVIDENCE = "evidence"


@dataclass(frozen=True, kw_only=True)
class InputFile:
    """One scenario file as it was consumed: its relative path, role, size and digest.

    The digest is of the bytes actually parsed, taken when they were read, never of the
    file read again later.
    """

    path: str
    role: InputRole
    size: int
    sha256: str

    @classmethod
    def of(cls, path: str, role: InputRole, data: bytes) -> "InputFile":
        return cls(path=path, role=role, size=len(data), sha256=sha256(data).hexdigest())


@dataclass(frozen=True, kw_only=True)
class InputWarning:
    """A valid but risky configuration that a run should surface to its reader."""

    code: InputWarningCode
    file: str
    field: str
    message: str


@dataclass(frozen=True, kw_only=True)
class PricingSettings:
    """The pricing and comparison arguments of account-period reconciliation."""

    pricing_policy_id: str
    required_metrics: tuple[PricingMetric, ...]
    contract_version: str | None
    absolute_tolerance: Decimal
    relative_tolerance: Decimal


@dataclass(frozen=True, kw_only=True)
class ReferenceFiles:
    rate_card: str
    model_catalog: str
    ownership: str
    allocation_policy: str


@dataclass(frozen=True, kw_only=True)
class ScenarioManifest:
    """The run's declarations. `billing_revisions` is in chain order, not file order."""

    manifest_version: str
    scenario_id: str
    description: str
    synthetic: bool
    as_of: datetime
    scope: BillingScope
    currency: str
    pricing: PricingSettings
    reference: ReferenceFiles
    usage_sources: tuple[UsageSourceDeclaration, ...]
    billing_revisions: tuple[BillingRevisionDeclaration, ...]

    @property
    def declared_usage_complete(self) -> bool:
        """True when every usage source is declared complete, before any rejection."""
        return all(source.declared_complete for source in self.usage_sources)

    def revision(self, revision_id: str) -> BillingRevisionDeclaration:
        for row in self.billing_revisions:
            if row.revision_id == revision_id:
                return row
        raise KeyError(revision_id)


@dataclass(frozen=True, kw_only=True)
class RateCard:
    profile: str
    rate_card_version: str
    synthetic: bool
    rates: tuple[UsageRate, ...]


@dataclass(frozen=True, kw_only=True)
class OwnershipReferences:
    profile: str
    ownership_version: str
    synthetic: bool
    mappings: tuple[OwnershipMapping, ...]


@dataclass(frozen=True, kw_only=True)
class ScenarioInputs:
    """Everything a run needs from the scenario except the evidence records themselves."""

    manifest: ScenarioManifest
    rate_card: RateCard
    model_catalog: ModelCatalog
    ownership: OwnershipReferences
    allocation_policy: AllocationPolicy
    warnings: tuple[InputWarning, ...]
    configuration_files: tuple[InputFile, ...]
    root: Traversable = field(compare=False, repr=False)

    def evidence_bytes(self, relative_path: str) -> bytes:
        """Read one evidence file the manifest declares, by its scenario-relative path.

        Raises InputError, naming the file, when it cannot be read or now resolves outside
        the scenario directory.
        """
        declared = {name for source in self.manifest.usage_sources for name in source.files}
        declared.update(
            path for revision in self.manifest.billing_revisions for path in revision.paths
        )
        if relative_path not in declared:
            raise ValueError(f"{relative_path!r} is not an evidence file of this scenario")
        # The file is checked again here, because it may have changed since loading.
        return read_bytes(self.root, relative_path)


# --- Loading -----------------------------------------------------------------------------


def demo_scenario_directory() -> Traversable:
    """The packaged demonstration scenario, readable from any installation."""
    return files("ai_cost_intelligence") / "demo_data"


def load_scenario(directory: Traversable | str | PathLike[str]) -> ScenarioInputs:
    """Read and validate a scenario directory's manifest and reference files.

    Raises InputError, naming the file and field, for the first problem found.
    """
    root: Traversable = Path(directory) if isinstance(directory, str | PathLike) else directory
    warnings: list[InputWarning] = []
    consumed: list[InputFile] = []

    manifest = _load_manifest(root, consumed)
    reference = manifest.reference

    return ScenarioInputs(
        manifest=manifest,
        rate_card=_load_rate_card(root, reference.rate_card, warnings, consumed),
        model_catalog=_load_model_catalog(root, reference.model_catalog, consumed),
        ownership=_load_ownership(root, reference.ownership, consumed),
        allocation_policy=_load_allocation_policy(
            root, reference.allocation_policy, warnings, consumed
        ),
        warnings=tuple(warnings),
        configuration_files=tuple(sorted(consumed, key=lambda row: (row.path, row.role.value))),
        root=root,
    )


def _read_json(
    root: Traversable, relative: str, role: InputRole, consumed: list[InputFile]
) -> object:
    """Read and parse one configuration file, recording the bytes that were parsed."""
    data = read_bytes(root, relative)
    consumed.append(InputFile.of(relative, role, data))
    return parse_json_bytes(data, relative)


def _build(at: At, factory: Callable[..., T], **values: object) -> T:
    """Construct a core contract, reporting its own validation failure against the field."""
    try:
        return factory(**values)
    except (TypeError, ValueError) as error:
        raise at.error(str(error)) from None


def _profile(value: object, at: At, expected: str) -> str:
    profile = text(value, at)
    if profile != expected:
        raise at.error(f"must be {expected!r}, not {profile!r}")
    return profile


def _currency(value: object, at: At) -> str:
    currency = text(value, at)
    if not fullmatch(r"[A-Z]{3}", currency):
        raise at.error(f"{currency!r} must be three uppercase letters")
    return currency


def _account_id(value: object, at: At) -> str:
    account = text(value, at)
    if not fullmatch(r"[0-9]{12}", account):
        raise at.error(f"{account!r} must be a twelve-digit AWS account id")
    return account


def _non_negative(value: object, at: At) -> Decimal:
    amount = decimal(value, at)
    if amount < 0:
        raise at.error("must not be negative")
    return amount


def _positive(value: object, at: At) -> Decimal:
    amount = decimal(value, at)
    if amount <= 0:
        raise at.error("must be greater than zero")
    return amount


def _unique(values: Iterable[tuple[At, str]], what: str) -> None:
    seen: dict[str, At] = {}
    for at, value in values:
        if value in seen:
            raise at.error(f"{what} {value!r} is already used at {seen[value].field}")
        seen[value] = at


# --- Manifest ----------------------------------------------------------------------------


def _load_manifest(root: Traversable, consumed: list[InputFile]) -> ScenarioManifest:
    at = At(MANIFEST_FILE)
    data = fields(
        _read_json(root, MANIFEST_FILE, InputRole.MANIFEST, consumed),
        at,
        required=(
            "manifest_version",
            "scenario_id",
            "description",
            "synthetic",
            "as_of",
            "scope",
            "currency",
            "pricing",
            "reference",
            "usage_sources",
            "billing_revisions",
        ),
    )

    manifest_version = text(data["manifest_version"], at.child("manifest_version"))
    if manifest_version not in MANIFEST_VERSIONS:
        raise at.child("manifest_version").error(
            f"must be one of {', '.join(repr(v) for v in MANIFEST_VERSIONS)}, "
            f"not {manifest_version!r}"
        )
    scope = _scope(data["scope"], at.child("scope"))
    usage_sources = _usage_sources(
        data["usage_sources"], at.child("usage_sources"), root, manifest_version
    )
    revisions = _billing_revisions(
        data["billing_revisions"], at.child("billing_revisions"), root, scope, manifest_version
    )

    # Source and revision ids both become lineage batch ids, so they share one namespace.
    _unique(
        [
            *(
                (at.child("usage_sources").item(i).child("source_id"), row.source_id)
                for i, row in enumerate(usage_sources)
            ),
            *(
                (at.child("billing_revisions").item(i).child("revision_id"), row.revision_id)
                for i, row in enumerate(revisions.listed)
            ),
        ],
        "identifier",
    )

    # An evidence file listed twice would be read twice and look like a replay.
    _unique(
        [
            *(
                (at.child("usage_sources").item(i).child("files").item(j), name)
                for i, row in enumerate(usage_sources)
                for j, name in enumerate(row.files)
            ),
            *(
                (where, path)
                for i, row in enumerate(revisions.listed)
                for where, path in _revision_paths(
                    at.child("billing_revisions").item(i), row, manifest_version
                )
            ),
        ],
        "evidence file",
    )
    # Each gateway namespace scopes identities, so two sources may not share one.
    _unique(
        [
            (
                at.child("usage_sources").item(i).child("gateway").child("namespace"),
                row.gateway.namespace,
            )
            for i, row in enumerate(usage_sources)
            if row.gateway is not None
        ],
        "gateway namespace",
    )
    # Each delivered chunk may be declared only once in the whole scenario.
    _unique(
        [
            (at.child("billing_revisions").item(i).child("files").item(j).child("uri"), f.uri)
            for i, row in enumerate(revisions.listed)
            for j, f in enumerate(row.files)
            if f.uri is not None
        ],
        "S3 URI",
    )

    return ScenarioManifest(
        manifest_version=manifest_version,
        scenario_id=text(data["scenario_id"], at.child("scenario_id")),
        description=free_text(data["description"], at.child("description")),
        synthetic=flag(data["synthetic"], at.child("synthetic")),
        as_of=timestamp(data["as_of"], at.child("as_of")),
        scope=scope,
        currency=_currency(data["currency"], at.child("currency")),
        pricing=_pricing(data["pricing"], at.child("pricing")),
        reference=_reference(data["reference"], at.child("reference"), root),
        usage_sources=usage_sources,
        billing_revisions=revisions.ordered,
    )


def _scope(value: object, at: At) -> BillingScope:
    data = fields(
        value,
        at,
        required=(
            "provider",
            "channel",
            "payer_account_id",
            "source_account_id",
            "billing_period_start",
            "billing_period_end",
        ),
    )

    provider = text(data["provider"], at.child("provider"))
    if provider != "aws":
        raise at.child("provider").error(f"only 'aws' is supported, not {provider!r}")

    channel = text(data["channel"], at.child("channel"))
    if channel != "bedrock":
        raise at.child("channel").error(f"only 'bedrock' is supported, not {channel!r}")

    start = timestamp(data["billing_period_start"], at.child("billing_period_start"))
    end = timestamp(data["billing_period_end"], at.child("billing_period_end"))
    if end <= start:
        raise at.child("billing_period_end").error("must follow billing_period_start")

    return _build(
        at,
        BillingScope,
        provider=provider,
        channel=channel,
        payer_account_id=_account_id(data["payer_account_id"], at.child("payer_account_id")),
        source_account_id=_account_id(data["source_account_id"], at.child("source_account_id")),
        billing_period_start=start,
        billing_period_end=end,
    )


def _pricing(value: object, at: At) -> PricingSettings:
    data = fields(
        value,
        at,
        required=(
            "pricing_policy_id",
            "required_metrics",
            "contract_version",
            "absolute_tolerance",
            "relative_tolerance",
        ),
    )

    metrics: list[PricingMetric] = []
    for item_at, row in items(
        data["required_metrics"], at.child("required_metrics"), non_empty=True
    ):
        metric = choice(row, item_at, PricingMetric)
        if metric in metrics:
            raise item_at.error(f"repeats {metric.value!r}")
        metrics.append(metric)

    return PricingSettings(
        pricing_policy_id=text(data["pricing_policy_id"], at.child("pricing_policy_id")),
        required_metrics=tuple(metrics),
        contract_version=optional_text(data["contract_version"], at.child("contract_version")),
        absolute_tolerance=_non_negative(
            data["absolute_tolerance"], at.child("absolute_tolerance")
        ),
        relative_tolerance=_non_negative(
            data["relative_tolerance"], at.child("relative_tolerance")
        ),
    )


def _reference(value: object, at: At, root: Traversable) -> ReferenceFiles:
    names = ("rate_card", "model_catalog", "ownership", "allocation_policy")
    data = fields(value, at, required=names)
    paths = {name: scenario_path(data[name], at.child(name), root) for name in names}
    _unique([(at.child(name), path) for name, path in paths.items()], "reference file")
    return ReferenceFiles(**paths)


def _usage_sources(
    value: object, at: At, root: Traversable, manifest_version: str
) -> tuple[UsageSourceDeclaration, ...]:
    sources = []
    for item_at, row in items(value, at, non_empty=True):
        data = fields(
            row,
            item_at,
            required=("source_id", "profile", "files", "declared_complete"),
            optional=("gateway",),
        )

        profile = text(data["profile"], item_at.child("profile"))
        if profile not in USAGE_PROFILES:
            raise item_at.child("profile").error(
                f"{profile!r} is not a usage profile; expected one of {', '.join(USAGE_PROFILES)}"
            )

        gateway = None
        if profile == LITELLM_PAYLOAD_PROFILE:
            if manifest_version != MANIFEST_VERSION_V2:
                raise item_at.child("profile").error(
                    f"profile {profile!r} requires {MANIFEST_VERSION_V2!r}, because it declares "
                    "a gateway"
                )
            if "gateway" not in data:
                raise item_at.child("gateway").error(
                    f"is required for profile {profile!r}: the payloads cannot state the "
                    "account, region or identity source"
                )
            gateway = _gateway(data["gateway"], item_at.child("gateway"))
        elif "gateway" in data:
            raise item_at.child("gateway").error(
                f"is allowed only for profile {LITELLM_PAYLOAD_PROFILE!r}"
            )

        file_rows = items(data["files"], item_at.child("files"), non_empty=True)
        sources.append(
            UsageSourceDeclaration(
                source_id=text(data["source_id"], item_at.child("source_id")),
                profile=profile,
                files=tuple(scenario_path(name, name_at, root) for name_at, name in file_rows),
                declared_complete=flag(
                    data["declared_complete"], item_at.child("declared_complete")
                ),
                gateway=gateway,
            )
        )
    return tuple(sources)


def _gateway(value: object, at: At) -> GatewayDeclaration:
    """The trusted configuration of one LiteLLM proxy (`docs/input-profiles.md` section 5.2)."""
    data = fields(
        value,
        at,
        required=("namespace", "litellm_version", "routed_models", "application_identity"),
    )
    namespace = text(data["namespace"], at.child("namespace"))
    version = text(data["litellm_version"], at.child("litellm_version"))
    if version != LITELLM_VERSION:
        raise at.child("litellm_version").error(
            f"must be {LITELLM_VERSION!r}, the only LiteLLM version this profile has evidence "
            f"for, not {version!r}"
        )

    routed_at = at.child("routed_models")
    table = mapping(data["routed_models"], routed_at)
    if not table:
        raise routed_at.error("must name at least one routed model")
    routed: dict[str, RoutedModel] = {}
    for model_id, row in table.items():
        row_at = routed_at.child(model_id)
        if model_id == namespace:
            raise row_at.error(
                "a routed model id may not equal the gateway namespace; the namespace names "
                "the proxy, and a routed model id names one deployment behind it"
            )
        row_data = fields(row, row_at, required=("model_group", "account_id", "region"))
        region = text(row_data["region"], row_at.child("region"))
        if not fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region):
            raise row_at.child("region").error(f"{region!r} is not an AWS region name")
        routed[model_id] = RoutedModel(
            model_group=text(row_data["model_group"], row_at.child("model_group")),
            account_id=_account_id(row_data["account_id"], row_at.child("account_id")),
            region=region,
        )

    identity_at = at.child("application_identity")
    identity = fields(
        data["application_identity"], identity_at, required=("source",), optional=("field",)
    )
    source = choice(identity["source"], identity_at.child("source"), ApplicationIdentitySource)
    field_name = None
    if source == ApplicationIdentitySource.ADMIN_METADATA:
        if "field" not in identity:
            raise identity_at.child("field").error(
                "is required: it names the governed field of the administrator metadata"
            )
        field_name = text(identity["field"], identity_at.child("field"))
    elif "field" in identity:
        raise identity_at.child("field").error(
            f"is allowed only with source {ApplicationIdentitySource.ADMIN_METADATA.value!r}"
        )

    return GatewayDeclaration(
        namespace=namespace,
        litellm_version=version,
        routed_models=tuple(sorted(routed.items())),
        application_identity=source,
        application_field=field_name,
    )


@dataclass(frozen=True)
class _Revisions:
    listed: tuple[BillingRevisionDeclaration, ...]
    ordered: tuple[BillingRevisionDeclaration, ...]


@dataclass(frozen=True)
class _ListedRevision:
    at: At
    revision_id: str
    profile: str
    source_version: str
    files: tuple[RevisionFile, ...]
    delivery_manifest: str | None
    declared_complete: bool
    declared_final: bool
    supersedes: str | None


def _revision_paths(
    at: At, revision: BillingRevisionDeclaration, manifest_version: str
) -> list[tuple[At, str]]:
    """Each evidence path of a listed revision, with the manifest field that declares it."""
    if manifest_version == MANIFEST_VERSION:
        return [(at.child("file"), revision.file)]
    paths = [
        (at.child("files").item(j).child("path"), row.path) for j, row in enumerate(revision.files)
    ]
    if revision.delivery_manifest is not None:
        paths.append((at.child("delivery_manifest"), revision.delivery_manifest))
    return paths


_S3_URI = r"s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/\S+"


def _revision_files(
    data: dict[str, object], at: At, root: Traversable, profile: str
) -> tuple[tuple[RevisionFile, ...], str | None]:
    """A v2 revision's `files` and `delivery_manifest`, checked against its profile."""
    rows: list[RevisionFile] = []
    for file_at, row in items(data["files"], at.child("files"), non_empty=True):
        entry = fields(row, file_at, required=("path", "uri"))
        uri = optional_text(entry["uri"], file_at.child("uri"))
        if profile == CUR_DELIVERY_PROFILE:
            if uri is None:
                raise file_at.child("uri").error(
                    f"is required by profile {profile!r}: the full S3 URI under which AWS "
                    "delivered the file"
                )
            if not fullmatch(_S3_URI, uri):
                raise file_at.child("uri").error(f"{uri!r} is not a full s3:// object URI")
        elif uri is not None:
            raise file_at.child("uri").error(f"must be null under profile {profile!r}")
        rows.append(
            RevisionFile(path=scenario_path(entry["path"], file_at.child("path"), root), uri=uri)
        )

    manifest_at = at.child("delivery_manifest")
    if profile == CUR_DELIVERY_PROFILE:
        if data["delivery_manifest"] is None:
            raise manifest_at.error(
                f"is required by profile {profile!r}: the execution's AWS Manifest.json"
            )
        delivery_manifest: str | None = scenario_path(data["delivery_manifest"], manifest_at, root)
    else:
        if data["delivery_manifest"] is not None:
            raise manifest_at.error(f"must be null under profile {profile!r}")
        if len(rows) != 1:
            raise at.child("files").error(
                f"must hold exactly one file under profile {profile!r}, not {len(rows)}"
            )
        delivery_manifest = None

    _unique(
        [(at.child("files").item(j).child("path"), row.path) for j, row in enumerate(rows)],
        "file path",
    )
    _unique(
        [
            (at.child("files").item(j).child("uri"), row.uri)
            for j, row in enumerate(rows)
            if row.uri is not None
        ],
        "S3 URI",
    )
    return tuple(rows), delivery_manifest


def _billing_revisions(
    value: object, at: At, root: Traversable, scope: BillingScope, manifest_version: str
) -> _Revisions:
    v1 = manifest_version == MANIFEST_VERSION
    listed: list[_ListedRevision] = []
    for item_at, row in items(value, at, non_empty=True):
        data = fields(
            row,
            item_at,
            required=(
                "revision_id",
                "profile",
                "source_version",
                *(("file",) if v1 else ("files", "delivery_manifest")),
                "declared_complete",
                "declared_final",
                "supersedes",
            ),
        )

        profile = text(data["profile"], item_at.child("profile"))
        if profile not in BILLING_PROFILES:
            raise item_at.child("profile").error(
                f"{profile!r} is not a billing profile; expected {', '.join(BILLING_PROFILES)}"
            )
        if v1 and profile != CUR_BEDROCK_PROFILE:
            raise item_at.child("profile").error(
                f"profile {profile!r} requires {MANIFEST_VERSION_V2!r}, because it declares "
                "several files with their S3 URIs and a delivery manifest"
            )

        if v1:
            files: tuple[RevisionFile, ...] = (
                RevisionFile(
                    path=scenario_path(data["file"], item_at.child("file"), root), uri=None
                ),
            )
            delivery_manifest = None
        else:
            files, delivery_manifest = _revision_files(data, item_at, root, profile)

        listed.append(
            _ListedRevision(
                at=item_at,
                revision_id=text(data["revision_id"], item_at.child("revision_id")),
                profile=profile,
                source_version=text(data["source_version"], item_at.child("source_version")),
                files=files,
                delivery_manifest=delivery_manifest,
                declared_complete=flag(
                    data["declared_complete"], item_at.child("declared_complete")
                ),
                declared_final=flag(data["declared_final"], item_at.child("declared_final")),
                supersedes=optional_text(data["supersedes"], item_at.child("supersedes")),
            )
        )

    # The two billing profiles identify their lines differently, so one chain cannot mix them.
    for row in listed[1:]:
        if row.profile != listed[0].profile:
            raise row.at.child("profile").error(
                f"{row.profile!r} differs from {listed[0].profile!r} at "
                f"{listed[0].at.child('profile').field}; one revision chain must use one billing "
                "profile, because the profiles identify billing lines differently"
            )

    _unique([(row.at.child("revision_id"), row.revision_id) for row in listed], "revision_id")
    # The source version determines the snapshot identity, so two revisions sharing one
    # would be indistinguishable to snapshot replacement.
    _unique(
        [(row.at.child("source_version"), row.source_version) for row in listed],
        "source_version",
    )

    chain = _resolve_chain(listed, at)

    declarations: dict[str, BillingRevisionDeclaration] = {}
    earlier_final = False
    for position, row in enumerate(chain, start=1):
        declarations[row.revision_id] = BillingRevisionDeclaration(
            revision_id=row.revision_id,
            profile=row.profile,
            source_version=row.source_version,
            files=row.files,
            delivery_manifest=row.delivery_manifest,
            declared_complete=row.declared_complete,
            declared_final=row.declared_final,
            supersedes=row.supersedes,
            chain_position=position,
            snapshot_id=billing_snapshot_id(scope, source_version=row.source_version),
            adjusts_final_revision=earlier_final,
        )
        earlier_final = earlier_final or row.declared_final

    return _Revisions(
        listed=tuple(declarations[row.revision_id] for row in listed),
        ordered=tuple(declarations[row.revision_id] for row in chain),
    )


def _resolve_chain(listed: list[_ListedRevision], at: At) -> list[_ListedRevision]:
    """Order revisions by `supersedes` alone, as one linear chain."""
    by_id = {row.revision_id: row for row in listed}

    successor: dict[str, _ListedRevision] = {}
    for row in listed:
        if row.supersedes is None:
            continue

        field_at = row.at.child("supersedes")
        if row.supersedes == row.revision_id:
            raise field_at.error(f"revision {row.revision_id!r} cannot supersede itself")

        if row.supersedes not in by_id:
            raise field_at.error(f"names unknown revision {row.supersedes!r}")

        if row.supersedes in successor:
            other = successor[row.supersedes].revision_id
            raise field_at.error(
                f"{row.supersedes!r} is already superseded by {other!r}; "
                "the revision chain must not fork"
            )

        successor[row.supersedes] = row

    roots = [row for row in listed if row.supersedes is None]
    if len(roots) > 1:
        raise (
            roots[1]
            .at.child("supersedes")
            .error(
                f"only one revision may supersede nothing, and {roots[0].revision_id!r} already does"
            )
        )

    chain: list[_ListedRevision] = []
    if roots:
        current: _ListedRevision | None = roots[0]
        while current is not None:
            chain.append(current)
            current = successor.get(current.revision_id)

    if len(chain) < len(listed):
        # Without forks, every revision the first one cannot reach lies on a cycle.
        reached = {row.revision_id for row in chain}
        start = next(row for row in listed if row.revision_id not in reached)
        cycle = [start.revision_id]
        predecessor = start.supersedes
        while predecessor is not None and predecessor != start.revision_id:
            cycle.append(predecessor)
            predecessor = by_id[predecessor].supersedes
        members = " -> ".join(repr(name) for name in cycle)
        location = start.at.child("supersedes") if roots else at
        raise location.error(f"revisions {members} supersede each other in a cycle")

    return chain


def _reference_fields(
    root: Traversable,
    relative: str,
    profile: str,
    required: tuple[str, ...],
    consumed: list[InputFile],
) -> tuple[At, dict[str, object]]:
    """Read a reference file, confirming its profile before judging any other field."""
    at = At(relative)
    value = _read_json(root, relative, InputRole.REFERENCE, consumed)
    if isinstance(value, dict) and "profile" in value:
        _profile(value["profile"], at.child("profile"), profile)
    return at, fields(value, at, required=("profile", *required))


# --- Reference files ---------------------------------------------------------------------


def _load_rate_card(
    root: Traversable, relative: str, warnings: list[InputWarning], consumed: list[InputFile]
) -> RateCard:
    at, data = _reference_fields(
        root, relative, RATE_CARD_PROFILE, ("rate_card_version", "synthetic", "rates"), consumed
    )

    rates: list[UsageRate] = []
    rate_ats: list[At] = []
    for item_at, row in items(data["rates"], at.child("rates"), non_empty=False):
        rates.append(_rate(row, item_at))
        rate_ats.append(item_at)

    _unique(
        [(a.child("rate_card_id"), rate.rate_card_id) for a, rate in zip(rate_ats, rates)],
        "rate_card_id",
    )

    for later in range(len(rates)):
        for earlier in range(later):
            if _rates_overlap(rates[earlier], rates[later]):
                warnings.append(
                    InputWarning(
                        code=InputWarningCode.OVERLAPPING_RATES,
                        file=relative,
                        field=rate_ats[later].field or "",
                        message=(
                            f"rate {rates[later].rate_card_id!r} overlaps "
                            f"{rates[earlier].rate_card_id!r} ({rate_ats[earlier].field}); "
                            "a request matching both is not priced, because its rate is "
                            "ambiguous"
                        ),
                    )
                )

    return RateCard(
        profile=RATE_CARD_PROFILE,
        rate_card_version=text(data["rate_card_version"], at.child("rate_card_version")),
        synthetic=flag(data["synthetic"], at.child("synthetic")),
        rates=tuple(rates),
    )


_RATE_OPTIONAL = (
    "effective_to",
    "is_active",
    "pricing_source",
    "contract_version",
    *sorted(RATE_DIMENSIONS),
)


def _rate(value: object, at: At) -> UsageRate:
    data = fields(
        value,
        at,
        required=(
            "rate_card_id",
            "provider",
            "channel",
            "canonical_model_id",
            "pricing_metric",
            "unit_quantity",
            "unit_price",
            "currency",
            "effective_from",
        ),
        optional=_RATE_OPTIONAL,
    )

    effective_from = timestamp(data["effective_from"], at.child("effective_from"))
    effective_to = optional_timestamp(data.get("effective_to"), at.child("effective_to"))
    if effective_to is not None and effective_to <= effective_from:
        raise at.child("effective_to").error("must follow effective_from")

    dimensions = {
        name: optional_text(data.get(name), at.child(name)) for name in sorted(RATE_DIMENSIONS)
    }

    return _build(
        at,
        UsageRate,
        rate_card_id=text(data["rate_card_id"], at.child("rate_card_id")),
        provider=text(data["provider"], at.child("provider")),
        channel=text(data["channel"], at.child("channel")),
        canonical_model_id=text(data["canonical_model_id"], at.child("canonical_model_id")),
        pricing_metric=choice(data["pricing_metric"], at.child("pricing_metric"), PricingMetric),
        unit_quantity=_positive(data["unit_quantity"], at.child("unit_quantity")),
        unit_price=_non_negative(data["unit_price"], at.child("unit_price")),
        currency=_currency(data["currency"], at.child("currency")),
        effective_from=effective_from,
        effective_to=effective_to,
        is_active=(flag(data["is_active"], at.child("is_active")) if "is_active" in data else True),
        pricing_source=optional_text(data.get("pricing_source"), at.child("pricing_source")),
        contract_version=optional_text(data.get("contract_version"), at.child("contract_version")),
        **dimensions,
    )


def _rates_overlap(first: UsageRate, second: UsageRate) -> bool:
    """True when some request could match both rates, making its estimate ambiguous."""
    if not (first.is_active and second.is_active):
        return False

    def key(rate: UsageRate) -> tuple[object, ...]:
        return (
            rate.provider,
            rate.channel,
            rate.canonical_model_id,
            rate.pricing_metric,
            rate.currency,
            rate.contract_version,
        )

    if key(first) != key(second):
        return False

    for name in RATE_DIMENSIONS:
        a, b = getattr(first, name), getattr(second, name)
        if a is not None and b is not None and a != b:
            return False

    first_ends_after = first.effective_to is None or second.effective_from < first.effective_to
    second_ends_after = second.effective_to is None or first.effective_from < second.effective_to
    return first_ends_after and second_ends_after


def _load_model_catalog(
    root: Traversable, relative: str, consumed: list[InputFile]
) -> ModelCatalog:
    at, data = _reference_fields(
        root, relative, MODEL_CATALOG_PROFILE, ("catalog_version", "synthetic", "models"), consumed
    )

    models: list[CatalogModel] = []
    canonical: list[tuple[At, str]] = []
    provider_ids: list[tuple[At, str]] = []
    gateway_names: list[tuple[At, str]] = []
    usage_types: list[tuple[At, str]] = []

    for item_at, row in items(data["models"], at.child("models"), non_empty=False):
        model_data = fields(
            row,
            item_at,
            required=(
                "canonical_model_id",
                "provider",
                "channel",
                "model_channel_id",
                "provider_model_ids",
                "gateway_model_names",
                "billing_usage_types",
            ),
        )

        types_at = item_at.child("billing_usage_types")
        billed = tuple(
            (name, choice(metric, types_at.child(name), PricingMetric))
            for name, metric in sorted(mapping(model_data["billing_usage_types"], types_at).items())
        )

        model = CatalogModel(
            canonical_model_id=text(
                model_data["canonical_model_id"], item_at.child("canonical_model_id")
            ),
            provider=text(model_data["provider"], item_at.child("provider")),
            channel=text(model_data["channel"], item_at.child("channel")),
            model_channel_id=text(
                model_data["model_channel_id"], item_at.child("model_channel_id")
            ),
            provider_model_ids=text_list(
                model_data["provider_model_ids"],
                item_at.child("provider_model_ids"),
                non_empty=False,
            ),
            gateway_model_names=text_list(
                model_data["gateway_model_names"],
                item_at.child("gateway_model_names"),
                non_empty=False,
            ),
            billing_usage_types=billed,
        )
        models.append(model)

        canonical.append((item_at.child("canonical_model_id"), model.canonical_model_id))
        provider_ids.extend(
            (item_at.child("provider_model_ids").item(i), name)
            for i, name in enumerate(model.provider_model_ids)
        )
        gateway_names.extend(
            (item_at.child("gateway_model_names").item(i), name)
            for i, name in enumerate(model.gateway_model_names)
        )
        usage_types.extend((types_at.child(name), name) for name, _ in billed)

    _unique(canonical, "canonical_model_id")
    _unique(provider_ids, "provider model id")
    _unique(gateway_names, "gateway model name")
    _unique(usage_types, "billing usage type")

    return ModelCatalog(
        profile=MODEL_CATALOG_PROFILE,
        catalog_version=text(data["catalog_version"], at.child("catalog_version")),
        synthetic=flag(data["synthetic"], at.child("synthetic")),
        models=tuple(models),
    )


def _load_ownership(
    root: Traversable, relative: str, consumed: list[InputFile]
) -> OwnershipReferences:
    at, data = _reference_fields(
        root,
        relative,
        OWNERSHIP_PROFILE,
        ("ownership_version", "synthetic", "mappings"),
        consumed,
    )

    mappings: list[OwnershipMapping] = []
    for item_at, row in items(data["mappings"], at.child("mappings"), non_empty=False):
        mapping_data = fields(
            row,
            item_at,
            required=(
                "mapping_id",
                "evidence_class",
                "evidence_key",
                "application_id",
                "product_id",
                "team_id",
                "effective_from",
                "effective_to",
            ),
        )

        evidence_class = choice(
            mapping_data["evidence_class"], item_at.child("evidence_class"), EvidenceClass
        )
        key_at = item_at.child("evidence_key")
        evidence_key = text(mapping_data["evidence_key"], key_at)

        if evidence_class == EvidenceClass.TAG:
            tag_key, separator, _ = evidence_key.partition("=")
            if not separator or not tag_key:
                raise key_at.error(f"{evidence_key!r} must have the form '<tag key>=<value>'")

        if evidence_class == EvidenceClass.PROVIDER_PROJECT:
            kind, separator, identifier = evidence_key.partition(":")
            if not separator or kind not in PROVIDER_PROJECT_FIELDS or not identifier:
                raise key_at.error(
                    f"{evidence_key!r} must have the form 'project:<id>' or 'api_key:<id>'"
                )

        if evidence_class == EvidenceClass.CALLER_IDENTITY:
            if not evidence_key.startswith("arn:"):
                raise key_at.error(f"{evidence_key!r} must be an IAM principal ARN")
            if ":assumed-role/" in evidence_key:
                raise key_at.error(
                    f"{evidence_key!r} is a role session; map the role ARN "
                    "'arn:aws:iam::<account>:role/<role>', which every session of it matches"
                )
            role = fullmatch(r"(arn:[^:]+:iam::\d{12}:role/)(.+/)([^/]+)", evidence_key)
            if role is not None:
                prefix, _, name = role.groups()
                raise key_at.error(
                    f"{evidence_key!r} names a role with a path, which a session never carries; "
                    f"map {prefix + name!r}, which every session of the role matches"
                )

        effective_from = timestamp(mapping_data["effective_from"], item_at.child("effective_from"))
        effective_to = optional_timestamp(
            mapping_data["effective_to"], item_at.child("effective_to")
        )
        if effective_to is not None and effective_to <= effective_from:
            raise item_at.child("effective_to").error("must follow effective_from")

        mappings.append(
            OwnershipMapping(
                mapping_id=text(mapping_data["mapping_id"], item_at.child("mapping_id")),
                evidence_class=evidence_class,
                evidence_key=evidence_key,
                application_id=text(
                    mapping_data["application_id"], item_at.child("application_id")
                ),
                product_id=optional_text(mapping_data["product_id"], item_at.child("product_id")),
                team_id=optional_text(mapping_data["team_id"], item_at.child("team_id")),
                effective_from=effective_from,
                effective_to=effective_to,
            )
        )

    _unique(
        [
            (at.child("mappings").item(i).child("mapping_id"), row.mapping_id)
            for i, row in enumerate(mappings)
        ],
        "mapping_id",
    )

    return OwnershipReferences(
        profile=OWNERSHIP_PROFILE,
        ownership_version=text(data["ownership_version"], at.child("ownership_version")),
        synthetic=flag(data["synthetic"], at.child("synthetic")),
        mappings=tuple(mappings),
    )


def _load_allocation_policy(
    root: Traversable, relative: str, warnings: list[InputWarning], consumed: list[InputFile]
) -> AllocationPolicy:
    at, data = _reference_fields(
        root,
        relative,
        ALLOCATION_POLICY_PROFILE,
        ("allocation_policy_id", "synthetic", "monetary_unit", "default_method", "rules"),
        consumed,
    )

    default_at = at.child("default_method")
    default_method = choice(data["default_method"], default_at, AllocationMethod)
    if default_method == AllocationMethod.DIRECT_BY_TAG:
        raise default_at.error("cannot be 'direct_by_tag', because the default has no tag_keys")
    if default_method != AllocationMethod.UNALLOCATED:
        warnings.append(
            InputWarning(
                code=InputWarningCode.DEFAULT_METHOD_ALLOCATES,
                file=relative,
                field="default_method",
                message=(
                    f"the default method is {default_method.value!r}, so fees, credits, "
                    "taxes, discounts and adjustments without a rule are distributed by "
                    "usage weights instead of staying unallocated"
                ),
            )
        )

    rules: list[AllocationRule] = []
    charge_types: list[tuple[At, str]] = []
    for item_at, row in items(data["rules"], at.child("rules"), non_empty=False):
        rule_data = fields(row, item_at, required=("charge_type", "method"), optional=("tag_keys",))
        charge_type = choice(rule_data["charge_type"], item_at.child("charge_type"), ChargeType)
        method = choice(rule_data["method"], item_at.child("method"), AllocationMethod)

        tag_keys: tuple[str, ...] = ()
        if method == AllocationMethod.DIRECT_BY_TAG:
            if "tag_keys" not in rule_data:
                raise item_at.child("tag_keys").error("is required for 'direct_by_tag'")
            tag_keys = text_list(rule_data["tag_keys"], item_at.child("tag_keys"), non_empty=True)
        elif "tag_keys" in rule_data:
            raise item_at.child("tag_keys").error(
                f"applies only to 'direct_by_tag', not {method.value!r}"
            )

        rules.append(AllocationRule(charge_type=charge_type, method=method, tag_keys=tag_keys))
        charge_types.append((item_at.child("charge_type"), charge_type.value))

    _unique(charge_types, "charge_type")

    return AllocationPolicy(
        profile=ALLOCATION_POLICY_PROFILE,
        allocation_policy_id=text(data["allocation_policy_id"], at.child("allocation_policy_id")),
        synthetic=flag(data["synthetic"], at.child("synthetic")),
        monetary_unit=_positive(data["monetary_unit"], at.child("monetary_unit")),
        default_method=default_method,
        rules=tuple(rules),
    )
