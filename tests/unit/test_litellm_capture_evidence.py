"""Check the committed LiteLLM scenario capture with its own validator, offline.

The validator lives beside the capture scripts and needs only the standard library. Here
it runs on the committed evidence, which must hold, and on copies altered so that every
count stays the same while a provider request id, a placement, a metadata value or the
order of the evidence is wrong. Each altered copy must fail, naming what is wrong.
"""

import copy
import importlib.util
from pathlib import Path

import pytest

CAPTURE = Path(__file__).resolve().parents[1] / "fixtures/source-samples/litellm/capture"


def _validator():
    spec = importlib.util.spec_from_file_location(
        "validate_scenarios", CAPTURE / "validate_scenarios.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validator = _validator()
EVIDENCE = validator.load(CAPTURE.parent / "scenarios")
DEPLOYMENTS = validator.read_deployments(
    (CAPTURE / "config-scenarios.yaml").read_text(encoding="utf-8")
)


def _problems(change=None) -> list[str]:
    payloads, attempts, summary = copy.deepcopy(EVIDENCE)
    if change is not None:
        change(payloads, attempts, summary)
    return validator.validate(payloads, attempts, summary, DEPLOYMENTS)


def _index(summary: list[dict], name: str) -> int:
    """The position in the payload file of a request's first payload."""
    position = 0
    for request in summary[1:]:
        if request["request"] == name:
            return position
        position += len(request["payloads"])
    raise KeyError(name)


def _request(summary: list[dict], name: str) -> dict:
    return next(r for r in summary[1:] if r["request"] == name)


def _logged(payloads: list[dict], summary: list[dict], name: str, number: int = 1) -> dict:
    return payloads[_index(summary, name) + number - 1]["standard_logging_object"]


def _set_provider_id(payload: dict, summary_entry: dict, value: str) -> None:
    logged = payload["standard_logging_object"]
    headers = logged["hidden_params"]["additional_headers"]
    if "llm_provider-x-amzn-requestid" in headers:
        headers["llm_provider-x-amzn-requestid"] = value
    else:
        logged["error_information"]["error_provider_request_id"] = value
        headers["x-amzn-requestid"] = value
    summary_entry["provider_request_id"] = value


def test_the_committed_capture_holds() -> None:
    assert _problems() == []


def test_the_deployments_are_read_from_the_configuration() -> None:
    assert DEPLOYMENTS == {
        "claude-haiku": {
            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            "aws_region_name": "us-east-1",
        },
        "claude-primary": {
            "model": "bedrock/converse/anthropic.always-fails-v1:0",
            "aws_region_name": "us-east-1",
        },
        "claude-backup": {
            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            "aws_region_name": "us-west-2",
        },
    }


def _swap_provider_ids(payloads, attempts, summary):
    """Two successes exchange their provider request ids; every count is unchanged."""
    a, b = _index(summary, "retry-then-success") + 1, _index(summary, "reused-call-id-first")
    first = _request(summary, "retry-then-success")["payloads"][1]
    second = _request(summary, "reused-call-id-first")["payloads"][0]
    id_a, id_b = first["provider_request_id"], second["provider_request_id"]
    _set_provider_id(payloads[a], first, id_b)
    _set_provider_id(payloads[b], second, id_a)


def _name_another_attempt(payloads, attempts, summary):
    """The retried success names attempt 2 of its own request instead of attempt 3."""
    request = _request(summary, "retry-then-success")
    other = request["provider_attempts"][1]["request_id"]
    _set_provider_id(
        payloads[_index(summary, "retry-then-success") + 1], request["payloads"][1], other
    )


def _wrong_region(payloads, attempts, summary):
    """The fallback's successful attempt is recorded as signed for the primary's region."""
    request = _request(summary, "fallback-to-other-region")
    request["provider_attempts"][3]["sigv4_region"] = "us-east-1"
    attempts[
        [a["request_id"] for a in attempts].index(request["provider_attempts"][3]["request_id"])
    ]["sigv4_region"] = "us-east-1"


def _wrong_group(payloads, attempts, summary):
    """The fallback's success is placed in the group whose deployment failed."""
    _logged(payloads, summary, "fallback-to-other-region", 2)["model_group"] = "claude-primary"


def _wrong_model_id(payloads, attempts, summary):
    """One claude-haiku payload carries the backup deployment's id."""
    backup = _logged(payloads, summary, "fallback-to-other-region", 2)["model_id"]
    _logged(payloads, summary, "reused-call-id-second")["model_id"] = backup


def _key_wins(payloads, attempts, summary):
    """The key's own application appears instead of the team's."""
    logged = _logged(payloads, summary, "key-and-team-both-set-application")
    logged["metadata"]["user_api_key_auth_metadata"]["application_id"] = "key-set-app"


def _caller_alias_kept(payloads, attempts, summary):
    """A caller-supplied alias replaces the authenticated one."""
    logged = _logged(payloads, summary, "caller-sets-key-fields-in-metadata")
    logged["metadata"]["user_api_key_alias"] = "caller-supplied-alias"


def _caller_value_logged(payloads, attempts, summary):
    """A caller-supplied hash appears somewhere in the payload."""
    logged = _logged(payloads, summary, "caller-sets-key-fields-in-litellm-metadata")
    logged["metadata"]["requester_metadata"]["user_api_key_hash"] = "caller-supplied-hash"


def _callback_disagrees(payloads, attempts, summary):
    """A failure is written by the success callback."""
    payloads[_index(summary, "retries-exhausted")]["callback"] = "success"


def _reused_ids_merge(payloads, attempts, summary):
    """Both reused-call-id payloads, and their attempts, name one provider request id."""
    first = _request(summary, "reused-call-id-first")
    second = _request(summary, "reused-call-id-second")
    shared = first["payloads"][0]["provider_request_id"]
    old = second["payloads"][0]["provider_request_id"]
    _set_provider_id(
        payloads[_index(summary, "reused-call-id-second")], second["payloads"][0], shared
    )
    second["provider_attempts"][0]["request_id"] = shared
    attempts[[a["request_id"] for a in attempts].index(old)]["request_id"] = shared


def _refusal_dispatched(payloads, attempts, summary):
    """The refusal names a provider request id."""
    logged = _logged(payloads, summary, "caller-sets-auth-metadata")
    logged["error_information"]["error_provider_request_id"] = (
        "0f0f0f0f-0000-4000-8000-000000000000"
    )
    _request(summary, "caller-sets-auth-metadata")["payloads"][0]["provider_request_id"] = (
        "0f0f0f0f-0000-4000-8000-000000000000"
    )


def _late_payload(payloads, attempts, summary):
    """The retried request's success is written late, during the next request's window.

    The file then reads: retry failure, exhausted failure, retry success. Attributed by
    window, the retry gets the first two and the exhausted request the third, so every
    count is unchanged.
    """
    retry = _request(summary, "retry-then-success")
    exhausted = _request(summary, "retries-exhausted")
    start = _index(summary, "retry-then-success")
    payloads[start + 1], payloads[start + 2] = payloads[start + 2], payloads[start + 1]
    late = retry["payloads"].pop()
    retry["payloads"].append(exhausted["payloads"].pop())
    exhausted["payloads"].append(late)


def _file_reordered(payloads, attempts, summary):
    """Two payloads in the file exchange places, while the summary keeps the order."""
    a = _index(summary, "reused-call-id-first")
    payloads[a], payloads[a + 1] = payloads[a + 1], payloads[a]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_swap_provider_ids, "is none of this request's attempts"),
        (_name_another_attempt, "is not attempt 3"),
        (_wrong_region, "signed for us-east-1, but claude-backup is configured in us-west-2"),
        (_wrong_group, "model group claude-primary, expected claude-backup"),
        (_wrong_model_id, "claude-haiku: payloads carry 2 deployment ids"),
        (_key_wins, "application key-set-app in the key's metadata, expected team-set-app"),
        (_caller_alias_kept, "key alias caller-supplied-alias"),
        (_caller_value_logged, "a caller-supplied value appears at .metadata.requester_metadata"),
        (_callback_disagrees, "callback success but status failure"),
        (_reused_ids_merge, "do not keep distinct provider request ids"),
        (_refusal_dispatched, "expected none"),
        (_late_payload, "retries-exhausted: payload 1: status success, expected failure"),
        (_file_reordered, "is not the one the summary places there"),
    ],
    ids=lambda value: getattr(value, "__name__", "")[1:],
)
def test_a_wrong_capture_fails_although_every_count_is_unchanged(change, expected) -> None:
    payloads, attempts, summary = copy.deepcopy(EVIDENCE)
    counts = (len(payloads), len(attempts), [len(r["payloads"]) for r in summary[1:]])
    change(payloads, attempts, summary)
    assert (len(payloads), len(attempts), [len(r["payloads"]) for r in summary[1:]]) == counts

    problems = validator.validate(payloads, attempts, summary, DEPLOYMENTS)
    assert any(expected in problem for problem in problems), problems
