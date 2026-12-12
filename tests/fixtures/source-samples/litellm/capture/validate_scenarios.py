"""Validate the LiteLLM scenario capture against the stub's record of provider attempts.

It needs only the standard library, so it runs in the capture environment during a live
capture and in the project's test suite against the committed evidence:

    python validate_scenarios.py [EVIDENCE_DIR]

EVIDENCE_DIR defaults to `../scenarios` and must hold the three files the capture writes.
The payload and attempt files are the evidence. The summary is derived from them, so it
is first checked against them, and is then used only for what the files cannot say:
which request was sent when, with which call id and credential.

Counts alone prove little: a payload naming the wrong attempt, placed in the wrong
deployment or carrying the wrong metadata leaves every count unchanged. So every payload
is checked on its own evidence:

- its callback agrees with its status;
- a provider request id it names belongs to one of its own request's recorded attempts,
  with the outcome that attempt had, and the attempt's region and model agree with the
  payload's deployment as configured;
- the deployment ids are consistent: one per configured model group;
- its call id is the one sent, except where LiteLLM logs a refusal under its own;
- its key, team and metadata show the precedence and override outcomes captured;
- no value a caller supplied for an authenticated field appears anywhere in it.

A payload that arrives late, during a later request, is detected when it names a provider
request id: that id belongs to no attempt of the request it was attributed to. A late
payload without one is detected only if its call id differs from the one sent. Nothing
here can detect a payload that was never written, or one written after the capture ended.
"""

import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

PREFIX = "proxy-1.111.1-scenario"
CAPTURE_DIR = Path(__file__).resolve().parent
TEAM_APPLICATION = "team-set-app"
CALLER_VALUES = (
    "caller-supplied-hash",
    "caller-supplied-alias",
    "caller-supplied-team",
    "caller-override",
)
REFUSAL_MESSAGE = "Rejected Request: user_api_key_auth_metadata is not allowed in request body"

# For each request: what each payload, in order, must be and which attempt it names.
# `attempt` counts the request's own attempts from 1; None means no provider request id.
# `group` is the model group whose deployment the payload, and its attempt, belong to.
EXPECTED_PAYLOADS = {
    "retry-then-success": [
        {"status": "failure", "attempt": 1, "group": "claude-haiku"},
        {"status": "success", "attempt": 3, "group": "claude-haiku"},
    ],
    "retries-exhausted": [{"status": "failure", "attempt": 1, "group": "claude-haiku"}],
    "fallback-to-other-region": [
        {"status": "failure", "attempt": 1, "group": "claude-primary"},
        {"status": "success", "attempt": 4, "group": "claude-backup"},
    ],
    "reused-call-id-first": [{"status": "success", "attempt": 1, "group": "claude-haiku"}],
    "reused-call-id-second": [{"status": "success", "attempt": 1, "group": "claude-haiku"}],
    "key-and-team-both-set-application": [
        {"status": "success", "attempt": 1, "group": "claude-haiku"}
    ],
    "only-team-sets-application": [{"status": "success", "attempt": 1, "group": "claude-haiku"}],
    "caller-sets-auth-metadata": [
        {"status": "failure", "attempt": None, "group": "claude-haiku", "refusal": True}
    ],
    "caller-sets-key-fields-in-metadata": [
        {"status": "success", "attempt": 1, "group": "claude-haiku"}
    ],
    "caller-sets-key-fields-in-litellm-metadata": [
        {"status": "success", "attempt": 1, "group": "claude-haiku"}
    ],
}
# The attempt statuses and their deployments' groups, per request.
EXPECTED_ATTEMPTS = {
    "retry-then-success": [(429, "claude-haiku"), (429, "claude-haiku"), (200, "claude-haiku")],
    "retries-exhausted": [(429, "claude-haiku")] * 3,
    "fallback-to-other-region": [
        (503, "claude-primary"),
        (503, "claude-primary"),
        (503, "claude-primary"),
        (200, "claude-backup"),
    ],
    "caller-sets-auth-metadata": [],
}
EXPECTED_KEYS = {
    # credential: (application in the merged metadata, in the team)
    "plain": ("plain-key-app", False),
    "key-with-app": (TEAM_APPLICATION, True),
    "key-without-app": (TEAM_APPLICATION, True),
}
REUSED_CALL_ID_REQUESTS = ("reused-call-id-first", "reused-call-id-second")


def read_deployments(config_text: str) -> dict[str, dict[str, str]]:
    """The model name, model and region of each deployment in `config-scenarios.yaml`.

    This reads only the layout of that one file, three keys per `model_list` entry, so
    the validator needs no YAML library.
    """
    deployments: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in config_text.splitlines():
        if match := re.fullmatch(r"\s*- model_name:\s*(\S+)\s*", line):
            current = deployments.setdefault(match[1], {})
        elif current is not None and (
            match := re.fullmatch(r"\s+(model|aws_region_name):\s*(\S+)\s*", line)
        ):
            current[match[1]] = match[2]
    return deployments


def provider_model_id(model: str) -> str:
    """The Bedrock model id inside a LiteLLM model string such as `bedrock/converse/<id>`."""
    for prefix in ("bedrock/", "converse/"):
        model = model.removeprefix(prefix)
    return model


def _attempt_model(path: str) -> str | None:
    match = re.fullmatch(r"/model/([^/]+)/(converse|invoke)", path)
    return None if match is None else unquote(match[1])


def _strings(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


def _provider_id(logged: dict) -> str | None:
    headers = (logged.get("hidden_params") or {}).get("additional_headers") or {}
    error = logged.get("error_information") or {}
    return headers.get("llm_provider-x-amzn-requestid") or error.get("error_provider_request_id")


def validate(
    payload_records: list[dict],
    attempts: list[dict],
    summary: list[dict],
    deployments: dict[str, dict[str, str]],
) -> list[str]:
    """Every problem found, as readable sentences. An empty list means the capture holds."""
    problems: list[str] = []
    team, requests = summary[0], summary[1:]

    # The summary must describe the evidence files exactly, in order, with nothing left over.
    flat_payloads = [p for r in requests for p in r["payloads"]]
    if len(flat_payloads) != len(payload_records):
        problems.append(
            f"the payload file holds {len(payload_records)} payloads but the requests' "
            f"windows account for {len(flat_payloads)}: a payload is unattributed or late"
        )
    for index, (described, record) in enumerate(zip(flat_payloads, payload_records, strict=False)):
        logged = record["standard_logging_object"]
        if (
            described["litellm_call_id"],
            described["status"],
            described["provider_request_id"],
        ) != (
            logged["litellm_call_id"],
            logged["status"],
            _provider_id(logged),
        ):
            problems.append(
                f"payload {index + 1} in the file is not the one the summary places there"
            )
    flat_attempts = [a for r in requests for a in r["provider_attempts"]]
    if flat_attempts != attempts:
        problems.append("the stub's attempt log differs from the attempts the summary records")

    model_ids: dict[str, set[str]] = {}
    position = 0
    seen_provider_ids: dict[str, str] = {}
    for request in requests:
        name = request["request"]
        records = payload_records[position : position + len(request["payloads"])]
        position += len(request["payloads"])
        window = request["provider_attempts"]
        where = f"{name}:"

        expected = EXPECTED_PAYLOADS.get(name)
        if expected is None:
            problems.append(f"{where} no expectation is recorded for this request")
            continue
        if len(records) != len(expected):
            problems.append(f"{where} {len(records)} payloads, expected {len(expected)}")
            continue
        if name in EXPECTED_ATTEMPTS:
            groups = {g: provider_model_id(deployments[g]["model"]) for g in deployments}
            observed = [(a["status"], _attempt_model(a["path"])) for a in window]
            wanted = [(status, groups[group]) for status, group in EXPECTED_ATTEMPTS[name]]
            if observed != wanted:
                problems.append(f"{where} attempts {observed}, expected {wanted}")

        for number, (record, want) in enumerate(zip(records, expected, strict=True), start=1):
            logged = record["standard_logging_object"]
            here = f"{where} payload {number}:"
            metadata = logged.get("metadata") or {}
            error = logged.get("error_information") or {}
            provider_id = _provider_id(logged)

            if record["callback"] != logged["status"]:
                problems.append(
                    f"{here} callback {record['callback']} but status {logged['status']}"
                )
            if logged["status"] != want["status"]:
                problems.append(f"{here} status {logged['status']}, expected {want['status']}")

            # Placement: the payload's own deployment, as configured.
            group = logged.get("model_group")
            if group != want["group"]:
                problems.append(f"{here} model group {group}, expected {want['group']}")
            deployment = deployments.get(group or "")
            if deployment is None:
                problems.append(f"{here} model group {group} is not configured")
                continue
            if logged.get("model") != deployment["model"]:
                problems.append(
                    f"{here} model {logged.get('model')} is not the configured "
                    f"{deployment['model']} of {group}"
                )
            model_ids.setdefault(group, set()).add(logged.get("model_id"))

            if want["attempt"] is None:
                if provider_id is not None:
                    problems.append(f"{here} names provider request {provider_id}, expected none")
            else:
                attempt = window[want["attempt"] - 1] if len(window) >= want["attempt"] else None
                owners = [a for a in window if a["request_id"] == provider_id]
                if not owners:
                    problems.append(
                        f"{here} provider request {provider_id} is none of this request's attempts"
                    )
                elif attempt is None or owners[0] is not attempt:
                    problems.append(
                        f"{here} provider request {provider_id} is not attempt {want['attempt']}"
                    )
                else:
                    succeeded = attempt["status"] == 200
                    if succeeded != (logged["status"] == "success"):
                        problems.append(
                            f"{here} status {logged['status']} but its attempt answered "
                            f"{attempt['status']}"
                        )
                    if attempt["sigv4_region"] != deployment["aws_region_name"]:
                        problems.append(
                            f"{here} its attempt was signed for {attempt['sigv4_region']}, "
                            f"but {group} is configured in {deployment['aws_region_name']}"
                        )
                    if _attempt_model(attempt["path"]) != provider_model_id(deployment["model"]):
                        problems.append(f"{here} its attempt called another model than {group}")
                    api_path = urlparse(logged.get("api_base") or "").path
                    if api_path != attempt["path"]:
                        problems.append(f"{here} api_base path {api_path} is not its attempt's")
                if logged["status"] == "failure":
                    headers = (logged.get("hidden_params") or {}).get("additional_headers") or {}
                    unprefixed = headers.get("x-amzn-requestid")
                    if unprefixed is not None and unprefixed != provider_id:
                        problems.append(f"{here} its two provider request ids disagree")
                if provider_id in seen_provider_ids:
                    problems.append(
                        f"{here} provider request {provider_id} is also named by "
                        f"{seen_provider_ids[provider_id]}"
                    )
                seen_provider_ids[provider_id] = f"{name} payload {number}"

            # Call ids: the client's, except a refusal LiteLLM logs under its own.
            sent = request["sent_call_id"]
            if want.get("refusal"):
                if logged["litellm_call_id"] == sent:
                    problems.append(f"{here} a refusal logged under the client's call id")
                if window:
                    problems.append(f"{here} a refusal, yet the stub recorded attempts")
                if (
                    error.get("error_class") != "ValueError"
                    or error.get("error_code") != ""
                    or not (error.get("error_message") or "").startswith(REFUSAL_MESSAGE)
                    or logged.get("api_base") != ""
                    or error.get("llm_provider") != ""
                ):
                    problems.append(f"{here} is not the captured authenticated-metadata refusal")
            elif logged["litellm_call_id"] != sent:
                problems.append(f"{here} call id {logged['litellm_call_id']} is not the one sent")

            # Keys, teams and metadata.
            if not want.get("refusal"):
                application, in_team = EXPECTED_KEYS[request["credential"]]
                if metadata.get("user_api_key_alias") != request["credential"]:
                    problems.append(f"{here} key alias {metadata.get('user_api_key_alias')}")
                team_id = metadata.get("user_api_key_team_id")
                if team_id != (team["team_id"] if in_team else None):
                    problems.append(f"{here} team {team_id}")
                merged = metadata.get("user_api_key_auth_metadata") or {}
                if merged.get("application_id") != application:
                    problems.append(
                        f"{here} application {merged.get('application_id')} in the key's "
                        f"metadata, expected {application}"
                    )
            for path, value in _strings(logged):
                if any(caller in value for caller in CALLER_VALUES):
                    problems.append(f"{here} a caller-supplied value appears at {path}")
            declared = (metadata.get("requester_metadata") or {}).get("application_id")
            wanted_declared = (
                "caller-declared-app" if name == "caller-sets-key-fields-in-metadata" else None
            )
            if declared != wanted_declared:
                problems.append(f"{here} caller-declared application {declared}")

    # One deployment id per configured group, and a different one for each group.
    for group, ids in sorted(model_ids.items()):
        if len(ids) != 1:
            problems.append(f"{group}: payloads carry {len(ids)} deployment ids")
    flattened = [next(iter(ids)) for ids in model_ids.values() if len(ids) == 1]
    if len(flattened) != len(set(flattened)):
        problems.append("two model groups share one deployment id")

    # Reused call ids: one call id, distinct provider request ids.
    reused = [r for r in requests if r["request"] in REUSED_CALL_ID_REQUESTS]
    sent_ids = {r["sent_call_id"] for r in reused}
    reused_providers = [p["provider_request_id"] for r in reused for p in r["payloads"]]
    if len(reused) != 2 or len(sent_ids) != 1:
        problems.append("the reused-call-id requests did not share one call id")
    elif len(set(reused_providers)) != len(reused_providers):
        problems.append("the reused-call-id requests do not keep distinct provider request ids")
    return problems


def load(directory: Path) -> tuple[list[dict], list[dict], list[dict]]:
    def lines(path: Path) -> list[dict]:
        text = path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    return (
        lines(directory / f"{PREFIX}-standard-logging-payloads.jsonl"),
        lines(directory / f"{PREFIX}-stub-attempts.jsonl"),
        json.loads((directory / f"{PREFIX}-summary.json").read_text(encoding="utf-8")),
    )


def validate_directory(directory: Path) -> list[str]:
    config = (CAPTURE_DIR / "config-scenarios.yaml").read_text(encoding="utf-8")
    return validate(*load(directory), read_deployments(config))


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else CAPTURE_DIR.parent / "scenarios"
    found = validate_directory(target)
    for problem in found:
        print(problem)
    print(f"{len(found)} problem(s) in {target}")
    sys.exit(1 if found else 0)
