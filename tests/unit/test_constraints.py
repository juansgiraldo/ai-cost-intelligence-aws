"""The development tools are pinned once, and every CI job installs the same versions of them.

`constraints/dev.txt` pins the tools of the `dev` extra and everything they need. The agent,
ui, Bedrock and aws constraints are generated from environments installed with it, so each
package it lists must appear there at the same version: otherwise a job could lint,
type-check or test with a different tool from the main job. The aws constraints pin the
same AWS SDK as the Bedrock constraints, so both jobs test one version of it.
"""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONSTRAINTS = ROOT / "constraints"
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)$")


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins(name: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in (CONSTRAINTS / name).read_text("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        match = PIN.match(line)
        assert match, f"{name}: not an exact pin: {line!r}"
        package = _normalized(match.group(1))
        assert package not in pins, f"{name}: {package} is pinned twice"
        pins[package] = match.group(2)
    return pins


def _requirement_name(requirement: str) -> str:
    return _normalized(re.split(r"[\s<>=!~\[;]", requirement, maxsplit=1)[0])


def test_every_dev_tool_is_pinned():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    tools = {_requirement_name(r) for r in project["optional-dependencies"]["dev"]}
    assert tools <= _pins("dev.txt").keys()


def test_agent_ui_bedrock_and_aws_constraints_pin_the_same_dev_tools():
    dev = _pins("dev.txt")
    for name in ("agent.txt", "ui.txt", "bedrock.txt", "aws.txt"):
        other = _pins(name)
        missing = sorted(dev.keys() - other.keys())
        differing = {p: (v, other[p]) for p, v in dev.items() if p in other and other[p] != v}
        assert not missing, f"{name} lacks {missing}"
        assert not differing, f"{name} pins other versions: {differing}"


def test_shared_packages_agree_between_agent_and_bedrock_constraints():
    agent, bedrock = _pins("agent.txt"), _pins("bedrock.txt")
    assert agent.keys() <= bedrock.keys()
    assert {p: v for p, v in agent.items() if bedrock[p] != v} == {}


def test_the_ui_constraints_pin_the_agent_packages_at_the_same_versions():
    agent, ui = _pins("agent.txt"), _pins("ui.txt")
    assert agent.keys() <= ui.keys()
    assert {p: v for p, v in agent.items() if ui[p] != v} == {}
    assert {"rich", "markdown-it-py", "mdurl"} <= ui.keys()


def test_the_aws_constraints_pin_the_bedrock_sdk_and_nothing_of_the_agent():
    aws, bedrock, dev = _pins("aws.txt"), _pins("bedrock.txt"), _pins("dev.txt")
    assert aws.keys() <= bedrock.keys()
    assert {p: v for p, v in aws.items() if bedrock[p] != v} == {}
    assert {"boto3", "botocore", "s3transfer", "jmespath"} <= aws.keys()
    assert aws.keys() - dev.keys() == {
        "boto3",
        "botocore",
        "jmespath",
        "python-dateutil",
        "s3transfer",
        "six",
        "urllib3",
    }


def test_the_aws_extra_has_the_bedrock_extras_sdk_bounds():
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"][
        "optional-dependencies"
    ]
    aws = sorted(extras["aws"])
    assert aws == sorted(
        r for r in extras["bedrock"] if _requirement_name(r) in ("boto3", "botocore")
    )
    assert {_requirement_name(r) for r in aws} == {"boto3", "botocore"}
