"""Amazon Bedrock configuration, checked offline against a small documented allowlist.

Nothing here imports an optional package or contacts any service, so a configuration is
refused before the input is read, the SDK is imported or a credential is looked up.

A model is named as `bedrock:ID`, with `--region` always given. `ID` is either one of the
system-defined geographic inference profiles recorded below, or an application inference
profile ARN with `--base-model`, which declares the foundation model the profile was made
from, since that cannot be learned without asking AWS. A bare foundation model ID is not
accepted: the model cards mark in-Region use of these models as unsupported in nearly every
Region, so requests go through an inference profile. Global profiles are not on the
allowlist, because the model cards do not say clearly which Regions may call them.

The checks are about configuration only. A profile's Region must be one of the source
Regions its model card lists, and an application profile's ARN must name the Region given.
They do not show that the account may use the model, that it is available in the Region,
or where a profile routes requests, and no call is made to find out.

**Allowlist.** Each entry records what the program relies on, from the official model card
and the adaptive thinking page, verified on VERIFIED_ON:

- the Converse API and client-side tool calling are supported, and tool choice `auto` is the
  Converse default;
- thinking is turned off with `"thinking": {"type": "disabled"}` in the request's additional
  model fields: Claude Sonnet 4.6 has it off by default and accepts `disabled`, and Claude
  Haiku 5.5 has adaptive thinking on by default and turns it off with `disabled` at its
  default effort;
- temperature 0 is sent to Claude Sonnet 4.6, whose parameters page documents temperature
  from 0 to 1 with no exception for this model. Claude Haiku 5.5's card does not document
  temperature, so none is sent;
- the output limit of 4096 tokens is far below each model's documented maximum.
"""

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ai_cost_intelligence.analyst.limits import LIMITS

__all__ = [
    "ALLOWLIST",
    "CONNECT_TIMEOUT_SECONDS",
    "MAX_ATTEMPTS",
    "MAX_RESPONSE_BYTES",
    "READ_TIMEOUT_SECONDS",
    "SOURCES",
    "VERIFIED_ON",
    "BedrockConfig",
    "ConfigError",
    "FoundationModel",
    "configure",
]

VERIFIED_ON = "2026-12-09"
"""The day the allowlist was checked against the pages in SOURCES."""

_DOCS = "https://docs.aws.amazon.com/bedrock/latest"
SOURCES = (
    f"{_DOCS}/userguide/model-card-anthropic-claude-sonnet-4-6.md",
    f"{_DOCS}/userguide/model-card-anthropic-claude-haiku-5-5.md",
    f"{_DOCS}/userguide/claude-messages-adaptive-thinking.html",
    f"{_DOCS}/userguide/model-parameters-anthropic-claude-messages-request-response.html",
    f"{_DOCS}/APIReference/API_runtime_ToolChoice.html",
    f"{_DOCS}/userguide/inference-profiles-support.html",
)

CONNECT_TIMEOUT_SECONDS = 10
"""How long a connection to Bedrock may take to open."""
READ_TIMEOUT_SECONDS = 180
"""How long Bedrock may take to send a response, which is up to 4096 tokens long."""
MAX_ATTEMPTS = 1
"""Each request is sent once. A failed request is never retried by any layer."""
MAX_RESPONSE_BYTES = 1024 * 1024
"""The largest response body read. A longer one is refused unparsed."""

_US = ("us-east-1", "us-east-2", "us-west-1", "us-west-2", "ca-central-1", "ca-west-1")
_EU = (
    "eu-central-1",
    "eu-central-2",
    "eu-north-1",
    "eu-south-1",
    "eu-south-2",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
)
_JP = ("ap-northeast-1", "ap-northeast-3")
_THINKING_OFF = MappingProxyType({"thinking": MappingProxyType({"type": "disabled"})})


@dataclass(frozen=True)
class FoundationModel:
    """One allowlisted model: what the adapter sends it, and which profiles reach it.

    `profiles` maps each system-defined geographic profile to the source Regions its
    model card lists. `temperature` is None where the model's documentation does not
    support sending it.
    """

    model_id: str
    name: str
    provider: str
    profiles: MappingProxyType[str, tuple[str, ...]]
    temperature: float | None
    request_fields: MappingProxyType[str, Any]
    source: str


ALLOWLIST = (
    FoundationModel(
        model_id="anthropic.claude-sonnet-4-6",
        name="Claude Sonnet 4.6",
        provider="anthropic",
        profiles=MappingProxyType(
            {
                "us.anthropic.claude-sonnet-4-6": _US,
                "eu.anthropic.claude-sonnet-4-6": _EU,
                "au.anthropic.claude-sonnet-4-6": (
                    "ap-southeast-2",
                    "ap-southeast-4",
                    "ap-southeast-6",
                ),
                "jp.anthropic.claude-sonnet-4-6": _JP,
            }
        ),
        temperature=0.0,
        request_fields=_THINKING_OFF,
        source=SOURCES[0],
    ),
    FoundationModel(
        model_id="anthropic.claude-haiku-5-5",
        name="Claude Haiku 5.5",
        provider="anthropic",
        profiles=MappingProxyType(
            {
                "us.anthropic.claude-haiku-5-5": _US,
                "ca.anthropic.claude-haiku-5-5": ("ca-central-1", "ca-west-1"),
                "eu.anthropic.claude-haiku-5-5": _EU,
                "au.anthropic.claude-haiku-5-5": ("ap-southeast-2", "ap-southeast-4"),
                "jp.anthropic.claude-haiku-5-5": _JP,
            }
        ),
        temperature=None,
        request_fields=_THINKING_OFF,
        source=SOURCES[1],
    ),
)

_REGION = re.compile(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]{1,2}")
_APPLICATION_PROFILE = re.compile(
    r"arn:aws:bedrock:(?P<region>[a-z0-9-]+):[0-9]{12}:application-inference-profile/[a-z0-9]{1,64}"
)
_GEOGRAPHIES = ("us.", "eu.", "apac.", "au.", "jp.", "ca.", "in.", "us-gov.", "global.")


class ConfigError(ValueError):
    """A Bedrock configuration this program cannot vouch for."""


@dataclass(frozen=True)
class BedrockConfig:
    """A checked configuration: the model or profile requests name, its Region, and the
    allowlisted foundation model it runs."""

    model: str
    region: str
    base: FoundationModel
    application_profile: bool
    output_tokens: int = LIMITS.output_tokens

    def describe(self) -> str:
        if self.application_profile:
            return (
                f"the application inference profile {self.model}, declared to run "
                f"{self.base.name} ({self.base.model_id}), in {self.region}"
            )
        return f"{self.base.name} through the inference profile {self.model} in {self.region}"


def _profiles() -> dict[str, FoundationModel]:
    return {profile: entry for entry in ALLOWLIST for profile in entry.profiles}


def _allowed() -> str:
    return ", ".join(_profiles())


def configure(model: str, region: str | None, base_model: str | None) -> BedrockConfig:
    """The checked configuration for `bedrock:MODEL` in `region`. Raises ConfigError."""
    if region is None:
        raise ConfigError(
            "a Bedrock model needs --region REGION; no Region is taken from the environment"
        )
    if not _REGION.fullmatch(region):
        raise ConfigError(f"{region!r} is not an AWS Region name, such as us-east-1")
    found = _APPLICATION_PROFILE.fullmatch(model)
    if found is not None:
        return _application_profile(model, found.group("region"), region, base_model)
    if model.startswith("arn:"):
        raise ConfigError(
            "the only ARNs accepted are application inference profiles, "
            "arn:aws:bedrock:REGION:ACCOUNT:application-inference-profile/ID"
        )
    if base_model is not None:
        raise ConfigError(
            "--base-model is given only with an application inference profile ARN; the "
            f"foundation model behind {model} is recorded in the allowlist"
        )
    entry = _profiles().get(model)
    if entry is None:
        raise ConfigError(_not_allowed(model))
    regions = entry.profiles[model]
    if region not in regions:
        raise ConfigError(
            f"{model} is documented for requests from {', '.join(regions)}, not {region}"
        )
    return BedrockConfig(model=model, region=region, base=entry, application_profile=False)


def _application_profile(
    model: str, named: str, region: str, base_model: str | None
) -> BedrockConfig:
    if named != region:
        raise ConfigError(f"the profile's ARN names the Region {named}, not {region}")
    if base_model is None:
        raise ConfigError(
            "an application inference profile needs --base-model MODEL-ID, the foundation "
            "model it was made from, such as anthropic.claude-sonnet-4-6; it is not looked "
            "up through AWS"
        )
    entries = {entry.model_id: entry for entry in ALLOWLIST}
    entry = entries.get(base_model)
    if entry is None:
        raise ConfigError(
            f"--base-model must be an allowlisted foundation model ({', '.join(entries)}), "
            f"not {base_model!r}"
        )
    return BedrockConfig(model=model, region=region, base=entry, application_profile=True)


def _not_allowed(model: str) -> str:
    known = {entry.model_id: entry for entry in ALLOWLIST}
    if model in known:
        profiles = ", ".join(known[model].profiles)
        return (
            f"{model} is called through an inference profile in this program, since its model "
            f"card marks in-Region use as unsupported nearly everywhere: use one of {profiles}"
        )
    if model.startswith("global."):
        return (
            "global inference profiles are not on the allowlist, because the model cards do "
            f"not state their source Regions clearly; use one of {_allowed()}"
        )
    if model.startswith(_GEOGRAPHIES) or "." in model:
        return f"{model!r} is not on the allowlist; the allowed profiles are {_allowed()}"
    return f"{model!r} is not a Bedrock model or profile id; the allowed profiles are {_allowed()}"
