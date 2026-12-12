"""What a scenario declares about its evidence, and the check of billing lines against it.

The scenario manifest declares each usage source and each billing revision with its
evidence profile. The parsers read evidence under these declarations, and the loader
builds them from the manifest.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from ai_cost_intelligence.contracts.billing import BillingLine, BillingStatus
from ai_cost_intelligence.scenario.json_input import InputError

__all__ = [
    "BEDROCK_INVOCATION_LOG_PROFILE",
    "BEDROCK_MODEL_INVOCATION_LOG_PROFILE",
    "BILLING_PROFILES",
    "CUR_BEDROCK_PROFILE",
    "CUR_DELIVERY_PROFILE",
    "LITELLM_GATEWAY_EVENT_PROFILE",
    "LITELLM_PAYLOAD_PROFILE",
    "LITELLM_VERSION",
    "MANIFEST_FILE",
    "USAGE_PROFILES",
    "ApplicationIdentitySource",
    "BillingRevisionDeclaration",
    "GatewayDeclaration",
    "RevisionFile",
    "RoutedModel",
    "UsageSourceDeclaration",
    "check_billing_revision_lines",
]

MANIFEST_FILE = "scenario.json"

BEDROCK_INVOCATION_LOG_PROFILE = "synthetic-bedrock-invocation-log/v1"
BEDROCK_MODEL_INVOCATION_LOG_PROFILE = "bedrock-model-invocation-log/1.0"
LITELLM_GATEWAY_EVENT_PROFILE = "synthetic-litellm-gateway-event/v1"
LITELLM_PAYLOAD_PROFILE = "litellm-standard-logging-payload/1.111.1"
LITELLM_VERSION = "1.111.1"
CUR_BEDROCK_PROFILE = "synthetic-cur2-bedrock/v1"
CUR_DELIVERY_PROFILE = "aws-cur2-bedrock/2026-11"

USAGE_PROFILES = (
    BEDROCK_INVOCATION_LOG_PROFILE,
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    LITELLM_GATEWAY_EVENT_PROFILE,
    LITELLM_PAYLOAD_PROFILE,
)
BILLING_PROFILES = (CUR_BEDROCK_PROFILE, CUR_DELIVERY_PROFILE)


class ApplicationIdentitySource(StrEnum):
    """Where a LiteLLM gateway's authenticated application identity comes from."""

    # One field of the key's metadata as LiteLLM merges it with the team's, the team's
    # value winning. The deployment asserts that administrators govern it at both levels.
    ADMIN_METADATA = "admin_metadata"
    # The authenticated key itself, mapped to an application in the ownership references.
    KEY_MAPPING = "key_mapping"


@dataclass(frozen=True, kw_only=True)
class RoutedModel:
    """A LiteLLM router deployment, named by its `model_id`, and where its calls go."""

    model_group: str
    account_id: str
    region: str


@dataclass(frozen=True, kw_only=True)
class GatewayDeclaration:
    """The trusted configuration of one LiteLLM proxy, which its payloads cannot state.

    `namespace` names the proxy and scopes every observation identity and key id from it.
    It is distinct from the routed `model_id`s, which name deployments behind the proxy
    and place each attempt in an account and region. `application_field` is set only for
    `ADMIN_METADATA`.
    """

    namespace: str
    litellm_version: str
    routed_models: tuple[tuple[str, RoutedModel], ...]
    application_identity: ApplicationIdentitySource
    application_field: str | None = None

    def routed_model(self, model_id: str) -> RoutedModel | None:
        """The declared deployment with this routed `model_id`, or None."""
        return dict(self.routed_models).get(model_id)


@dataclass(frozen=True, kw_only=True)
class UsageSourceDeclaration:
    """One usage source. Its `source_id` becomes the lineage batch id of its records.

    `gateway` is the trusted declaration a LiteLLM payload source requires, and None for
    every other profile.
    """

    source_id: str
    profile: str
    files: tuple[str, ...]
    declared_complete: bool
    gateway: GatewayDeclaration | None = None


@dataclass(frozen=True, kw_only=True)
class RevisionFile:
    """One evidence file of a billing revision: its scenario-relative path, and the full
    original S3 URI under which AWS delivered it, when the profile requires one."""

    path: str
    uri: str | None


@dataclass(frozen=True, kw_only=True)
class BillingRevisionDeclaration:
    """One billing revision, placed in the history by the `supersedes` chain.

    `files` lists the revision's evidence files in the order the manifest declares them.
    A synthetic revision has exactly one, with no URI. A delivered revision has one per
    chunk of its export execution, each with its S3 URI, and names the execution's AWS
    delivery manifest in `delivery_manifest`.

    `chain_position` counts from 1 at the revision that supersedes nothing.
    `adjusts_final_revision` is true when a revision earlier in the chain is declared
    final, directly or through intermediate revisions: this revision then corrects an
    invoiced bill, and its invoiced lines take the status `adjusted`.
    """

    revision_id: str
    profile: str
    source_version: str
    files: tuple[RevisionFile, ...]
    declared_complete: bool
    declared_final: bool
    supersedes: str | None
    chain_position: int
    snapshot_id: str
    adjusts_final_revision: bool
    delivery_manifest: str | None = None

    @property
    def file(self) -> str:
        """The path of the revision's only file. Raises ValueError for a multi-file revision."""
        if len(self.files) != 1:
            raise ValueError(f"revision {self.revision_id!r} has {len(self.files)} files, not one")
        return self.files[0].path

    @property
    def paths(self) -> tuple[str, ...]:
        """Every scenario-relative evidence path of the revision, the delivery manifest last."""
        paths = tuple(row.path for row in self.files)
        return paths if self.delivery_manifest is None else (*paths, self.delivery_manifest)

    @property
    def invoiced_line_status(self) -> BillingStatus:
        """The status of a line that carries an invoice identifier in this revision."""
        return BillingStatus.ADJUSTED if self.adjusts_final_revision else BillingStatus.FINAL


def check_billing_revision_lines(
    revision: BillingRevisionDeclaration,
    lines: Iterable[BillingLine],
    *,
    monetary_unit: Decimal,
) -> None:
    """Check a revision's parsed, in-scope lines against what the scenario declares.

    A line's status must agree with its invoice evidence: a line without an invoice id is
    provisional, and a line with one is invoiced. A revision declared final must contain no
    provisional line. An invoiced line must carry the revision's invoiced status, `adjusted`
    when the revision corrects a final one. Every net amount must be a whole multiple of the
    allocation policy's monetary unit. The first offending line is reported by its file and
    record locator.
    """
    for line in lines:
        lineage = line.lineage
        file = lineage.raw_object_uri
        record = lineage.raw_record_locator
        invoiced = line.invoice_id is not None and bool(line.invoice_id.strip())
        provisional = line.billing_status == BillingStatus.PROVISIONAL

        if not invoiced and not provisional:
            raise InputError(
                file,
                "invoice_id",
                f"the line is {line.billing_status.value!r} but has no invoice id; a line "
                "without an invoice id is provisional",
                record=record,
            )

        if invoiced and provisional:
            raise InputError(
                file,
                "billing_status",
                f"the line is provisional but has invoice id {line.invoice_id!r}; a line with "
                "an invoice id is invoiced",
                record=record,
            )

        if provisional and revision.declared_final:
            raise InputError(
                file,
                "billing_status",
                f"the line is provisional, but revision {revision.revision_id!r} is declared "
                f"final in {MANIFEST_FILE}",
                record=record,
            )

        if invoiced and line.billing_status != revision.invoiced_line_status:
            raise InputError(
                file,
                "billing_status",
                f"an invoiced line of revision {revision.revision_id!r} must be "
                f"{revision.invoiced_line_status.value!r}, not {line.billing_status.value!r}",
                record=record,
            )

        if (Fraction(line.net_amount) / Fraction(monetary_unit)).denominator != 1:
            raise InputError(
                file,
                "net_amount",
                f"{line.net_amount} is not a whole multiple of the allocation policy's "
                f"monetary_unit {monetary_unit}",
                record=record,
            )
