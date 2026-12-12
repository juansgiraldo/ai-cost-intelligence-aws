"""Bedrock configuration, checked offline against the allowlist, with the standard library only.

These tests run in the base installation. They show which model and Region combinations the
program accepts and why it refuses the rest; they do not show that an account may use a
model or that a Region serves it, which no offline check can.
"""

import re
import subprocess
import sys
from datetime import date

import pytest

from ai_cost_intelligence.analyst.limits import LIMITS
from ai_cost_intelligence.analyst.providers.bedrock_config import (
    ALLOWLIST,
    CONNECT_TIMEOUT_SECONDS,
    MAX_ATTEMPTS,
    READ_TIMEOUT_SECONDS,
    SOURCES,
    VERIFIED_ON,
    ConfigError,
    configure,
)

ARN = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4"


def test_the_allowlist_records_its_sources_and_the_day_it_was_verified() -> None:
    assert date.fromisoformat(VERIFIED_ON)
    assert all(source.startswith("https://docs.aws.amazon.com/bedrock/") for source in SOURCES)
    assert [entry.model_id for entry in ALLOWLIST] == [
        "anthropic.claude-sonnet-4-6",
        "anthropic.claude-haiku-5-5",
    ]
    for entry in ALLOWLIST:
        assert entry.source in SOURCES
        assert entry.provider == "anthropic"
        assert dict(entry.request_fields) == {"thinking": {"type": "disabled"}}
        assert not any(profile.startswith("global.") for profile in entry.profiles)
        assert all(profile.endswith(entry.model_id) for profile in entry.profiles)


def test_the_request_settings_are_fixed() -> None:
    assert MAX_ATTEMPTS == 1
    assert (CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS) == (10, 180)
    assert LIMITS.output_tokens == 4096


@pytest.mark.parametrize(
    ("model", "region", "name", "temperature"),
    [
        ("us.anthropic.claude-sonnet-4-6", "us-east-1", "Claude Sonnet 4.6", 0.0),
        ("us.anthropic.claude-sonnet-4-6", "ca-west-1", "Claude Sonnet 4.6", 0.0),
        ("eu.anthropic.claude-sonnet-4-6", "eu-west-3", "Claude Sonnet 4.6", 0.0),
        ("au.anthropic.claude-sonnet-4-6", "ap-southeast-6", "Claude Sonnet 4.6", 0.0),
        ("jp.anthropic.claude-sonnet-4-6", "ap-northeast-3", "Claude Sonnet 4.6", 0.0),
        ("us.anthropic.claude-haiku-5-5", "us-west-2", "Claude Haiku 5.5", None),
        ("ca.anthropic.claude-haiku-5-5", "ca-central-1", "Claude Haiku 5.5", None),
        ("eu.anthropic.claude-haiku-5-5", "eu-north-1", "Claude Haiku 5.5", None),
        ("au.anthropic.claude-haiku-5-5", "ap-southeast-4", "Claude Haiku 5.5", None),
        ("jp.anthropic.claude-haiku-5-5", "ap-northeast-1", "Claude Haiku 5.5", None),
    ],
)
def test_an_allowlisted_profile_from_a_documented_region_is_accepted(
    model: str, region: str, name: str, temperature: float | None
) -> None:
    config = configure(model, region, None)
    assert (config.model, config.region, config.base.name) == (model, region, name)
    assert config.base.temperature == temperature
    assert config.application_profile is False
    assert config.output_tokens == 4096
    assert config.describe() == f"{name} through the inference profile {model} in {region}"


def test_an_application_profile_runs_the_declared_base_model() -> None:
    config = configure(ARN, "us-east-1", "anthropic.claude-haiku-5-5")
    assert config.application_profile is True
    assert config.base.model_id == "anthropic.claude-haiku-5-5"
    assert config.describe() == (
        f"the application inference profile {ARN}, declared to run Claude Haiku 5.5 "
        "(anthropic.claude-haiku-5-5), in us-east-1"
    )


@pytest.mark.parametrize(
    ("model", "region", "base", "problem"),
    [
        ("us.anthropic.claude-sonnet-4-6", None, None, "needs --region REGION"),
        ("us.anthropic.claude-sonnet-4-6", "US-EAST-1", None, "is not an AWS Region name"),
        ("us.anthropic.claude-sonnet-4-6", "us-east-1 ", None, "is not an AWS Region name"),
        ("us.anthropic.claude-sonnet-4-6", "eu-west-1", None, "documented for requests from"),
        ("au.anthropic.claude-haiku-5-5", "ap-southeast-6", None, "not ap-southeast-6"),
        ("ca.anthropic.claude-haiku-5-5", "us-east-1", None, "not us-east-1"),
        ("anthropic.claude-sonnet-4-6", "us-east-1", None, "called through an inference profile"),
        ("global.anthropic.claude-sonnet-4-6", "us-east-1", None, "global inference profiles"),
        ("us.anthropic.claude-opus-4-1", "us-east-1", None, "is not on the allowlist"),
        ("us.amazon.nova-pro-v1:0", "us-east-1", None, "is not on the allowlist"),
        ("claude", "us-east-1", None, "is not a Bedrock model or profile id"),
        ("", "us-east-1", None, "is not a Bedrock model or profile id"),
        (
            "us.anthropic.claude-sonnet-4-6",
            "us-east-1",
            "anthropic.claude-sonnet-4-6",
            "--base-model is given only with an application inference profile ARN",
        ),
        (ARN, "us-east-1", None, "needs --base-model MODEL-ID"),
        (
            ARN,
            "us-west-2",
            "anthropic.claude-sonnet-4-6",
            "names the Region us-east-1, not us-west-2",
        ),
        (ARN, "us-east-1", "us.anthropic.claude-sonnet-4-6", "must be an allowlisted foundation"),
        (ARN, "us-east-1", "anthropic.claude-opus-4-1", "must be an allowlisted foundation"),
        (
            "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-6",
            "us-east-1",
            None,
            "the only ARNs accepted are application inference profiles",
        ),
        (
            "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-6",
            "us-east-1",
            None,
            "the only ARNs accepted are application inference profiles",
        ),
    ],
)
def test_a_configuration_the_program_cannot_vouch_for_is_refused(
    model: str, region: str | None, base: str | None, problem: str
) -> None:
    with pytest.raises(ConfigError, match=re.escape(problem)):
        configure(model, region, base)


def test_a_refusal_names_the_profiles_that_are_allowed() -> None:
    with pytest.raises(ConfigError) as refused:
        configure("anthropic.claude-haiku-5-5", "us-east-1", None)
    for profile in ALLOWLIST[1].profiles:
        assert profile in str(refused.value)


def test_checking_a_configuration_loads_no_optional_package() -> None:
    script = (
        "import sys\n"
        "from ai_cost_intelligence.analyst.providers.bedrock_config import configure\n"
        "configure('us.anthropic.claude-sonnet-4-6', 'us-east-1', None)\n"
        "optional = ('boto3', 'botocore', 'langchain_aws', 'langchain_core', 'langgraph')\n"
        "print('\\n'.join(m for m in sys.modules if m.split('.')[0] in optional))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
