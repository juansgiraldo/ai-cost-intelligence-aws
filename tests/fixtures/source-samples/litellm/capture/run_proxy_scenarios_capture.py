"""Capture retries, a fallback, a reused call id and metadata conflicts at the LiteLLM proxy.

Run it with the Python of a virtual environment built from `requirements.txt`:

    <venv>/bin/python run_proxy_scenarios_capture.py OUTPUT_DIR

It reuses the machinery of `run_proxy_capture.py`: the same version and port checks, the
Prisma client, the stub, the digest-pinned PostgreSQL container, the proxy, the callback,
the sanitization and the teardown. It differs in three ways:

- the proxy runs `config-scenarios.yaml`, which adds router retries, a model group whose
  only deployment always fails and a fallback from it to a group in another region;
- the stub writes every provider attempt it answers to an attempts log;
- nothing is assumed about how many payloads a request produces. After each request the
  script waits until no new payload has appeared for a settling interval, and records
  every payload written since the request was sent, with whether its call id matches.

Every model request goes to the stub on 127.0.0.1, which never contacts AWS, and the AWS
credentials are the placeholder keys from AWS's documentation. Requests are sent one at a
time, so a payload written during a request's window can only have come from it.

The outputs are the sanitized payloads, the stub's attempts and a summary comparing, for
each request, the HTTP response, the provider attempts, the callbacks, the call ids, the
provider request ids, the retry and fallback counters, the selected model and deployment,
and the authenticated and caller-declared metadata. The script checks the outcomes
recorded in `EXPECTED`, which were observed on the first run, so that a rerun shows
whether LiteLLM still behaves the same way. With `CAPTURE_EXPLORE=1` in the environment
it records without checking them.

Counts are not enough, so before writing anything the script also runs
`validate_scenarios.validate` on what it captured: every payload must name one of its own
request's recorded attempts, in the configured deployment and region, with the captured
metadata outcomes. It then keeps watching the payload and attempt files for
`TAIL_SECONDS` after the last request, and fails if anything more arrives. The quiet
interval and the tail are bounded observation windows. They show that nothing arrived
while the script watched, not that every callback was written.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from run_proxy_capture import (
    CAPTURE_DIR,
    DB_PORT,
    LITELLM_VERSION,
    MASTER_KEY,
    POSTGRES_IMAGE,
    PROXY_PORT,
    STUB_PORT,
    CaptureError,
    call,
    check_environment,
    database_ready,
    generate_prisma_client,
    port_open,
    proxy_ready,
    read_payloads,
    sanitize,
    stop,
    venv_env,
    wait_for,
)
from validate_scenarios import read_deployments, validate

FIRST_PAYLOAD_TIMEOUT = 60.0
QUIET_SECONDS = 4.0
TAIL_SECONDS = 10.0
REUSED_CALL_ID = "0000c0de-0000-4000-8000-00000000c0de"
AUTH_METADATA_OVERRIDE = {"user_api_key_auth_metadata": {"application_id": "caller-override"}}
KEY_FIELD_OVERRIDE = {
    "user_api_key_hash": "caller-supplied-hash",
    "user_api_key_alias": "caller-supplied-alias",
    "user_api_key_team_id": "caller-supplied-team",
    "application_id": "caller-declared-app",
}

# Each request: its credential, body, client call id (None for a fresh one) and headers.
REQUESTS = [
    {
        "name": "retry-then-success",
        "case": "1 retries",
        "credential": "plain",
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "flaky-2-a"}]},
    },
    {
        "name": "retries-exhausted",
        "case": "1 retries",
        "credential": "plain",
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "throttle"}]},
    },
    {
        "name": "fallback-to-other-region",
        "case": "2 fallback",
        "credential": "plain",
        "body": {"model": "claude-primary", "messages": [{"role": "user", "content": "hello"}]},
    },
    {
        "name": "reused-call-id-first",
        "case": "3 call id reuse",
        "credential": "plain",
        "call_id": REUSED_CALL_ID,
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "first"}]},
    },
    {
        "name": "reused-call-id-second",
        "case": "3 call id reuse",
        "credential": "plain",
        "call_id": REUSED_CALL_ID,
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "second"}]},
    },
    {
        "name": "key-and-team-both-set-application",
        "case": "4 metadata",
        "credential": "key-with-app",
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "hello"}]},
    },
    {
        "name": "only-team-sets-application",
        "case": "4 metadata",
        "credential": "key-without-app",
        "body": {"model": "claude-haiku", "messages": [{"role": "user", "content": "hello"}]},
    },
    {
        "name": "caller-sets-auth-metadata",
        "case": "4 metadata",
        "credential": "key-with-app",
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "hello"}],
            "metadata": AUTH_METADATA_OVERRIDE,
        },
    },
    {
        "name": "caller-sets-key-fields-in-metadata",
        "case": "4 metadata",
        "credential": "key-with-app",
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "hello"}],
            "metadata": KEY_FIELD_OVERRIDE,
        },
    },
    {
        "name": "caller-sets-key-fields-in-litellm-metadata",
        "case": "4 metadata",
        "credential": "key-with-app",
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "hello"}],
            "litellm_metadata": KEY_FIELD_OVERRIDE,
        },
    },
]

# What the first run observed: HTTP status, provider attempts at the stub and payloads.
EXPECTED = {
    "retry-then-success": (200, 3, 2),
    "retries-exhausted": (429, 3, 1),
    "fallback-to-other-region": (200, 4, 2),
    "reused-call-id-first": (200, 1, 1),
    "reused-call-id-second": (200, 1, 1),
    "key-and-team-both-set-application": (200, 1, 1),
    "only-team-sets-application": (200, 1, 1),
    "caller-sets-auth-metadata": (401, 0, 1),
    "caller-sets-key-fields-in-metadata": (200, 1, 1),
    "caller-sets-key-fields-in-litellm-metadata": (200, 1, 1),
}


def read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def setup(credentials: dict[str, str]) -> dict[str, str]:
    """Create a team that sets an application, two keys in it and one key outside it."""
    status, _, team = call(
        "/team/new",
        MASTER_KEY,
        {
            "team_alias": "apps-team",
            "metadata": {"application_id": "team-set-app", "cost_center": "cc-apps"},
        },
    )
    if status != 200:
        raise CaptureError(f"team creation returned {status}: {team}")
    keys = {
        "key-with-app": {
            "team_id": team["team_id"],
            "metadata": {"application_id": "key-set-app"},
        },
        "key-without-app": {"team_id": team["team_id"], "metadata": {"owner_note": "no app"}},
        "plain": {"metadata": {"application_id": "plain-key-app"}},
    }
    for alias, settings in keys.items():
        status, _, key = call("/key/generate", MASTER_KEY, {"key_alias": alias, **settings})
        if status != 200:
            raise CaptureError(f"key creation returned {status}: {key}")
        credentials[alias] = key["key"]
    return team


def provider_request_id(logged: dict) -> str | None:
    headers = (logged.get("hidden_params") or {}).get("additional_headers") or {}
    error = logged.get("error_information") or {}
    return headers.get("llm_provider-x-amzn-requestid") or error.get("error_provider_request_id")


def describe(payload: dict, sent_call_id: str) -> dict:
    logged = payload["standard_logging_object"]
    metadata = logged.get("metadata") or {}
    headers = (logged.get("hidden_params") or {}).get("additional_headers") or {}
    error = logged.get("error_information") or {}
    return {
        "callback": payload["callback"],
        "status": logged["status"],
        "litellm_call_id": logged["litellm_call_id"],
        "call_id_matches_sent": logged["litellm_call_id"] == sent_call_id,
        "provider_request_id": provider_request_id(logged),
        "error_class": error.get("error_class") or None,
        "retry_counters": {
            name: headers.get(name)
            for name in ("x-litellm-attempted-retries", "x-litellm-attempted-fallbacks")
        },
        "model_group": logged.get("model_group"),
        "model": logged.get("model"),
        "model_id": logged.get("model_id"),
        "api_base": logged.get("api_base"),
        "user_api_key_alias": metadata.get("user_api_key_alias"),
        "user_api_key_team_id": metadata.get("user_api_key_team_id"),
        "user_api_key_auth_metadata": metadata.get("user_api_key_auth_metadata"),
        "requester_metadata": {
            key: value
            for key, value in (metadata.get("requester_metadata") or {}).items()
            if key != "headers"
        },
        "prompt_tokens": logged.get("prompt_tokens"),
        "completion_tokens": logged.get("completion_tokens"),
    }


def capture(raw_payloads: Path, attempts_log: Path) -> list[dict]:
    credentials = {"master": MASTER_KEY}
    team = setup(credentials)
    summary = []
    for spec in REQUESTS:
        name = spec["name"]
        call_id = spec.get("call_id") or str(uuid.uuid4())
        payloads_before = len(read_payloads(raw_payloads))
        attempts_before = len(read_lines(attempts_log))
        status, response_headers, _ = call(
            "/chat/completions",
            credentials[spec["credential"]],
            spec["body"],
            {"x-litellm-call-id": call_id},
        )

        def any_new(payloads_before=payloads_before) -> bool:
            return len(read_payloads(raw_payloads)) > payloads_before

        wait_for(f"{name}: first payload", any_new, FIRST_PAYLOAD_TIMEOUT)
        # No count is assumed: wait until the file has been quiet for a while.
        count, quiet_since = len(read_payloads(raw_payloads)), time.monotonic()
        while time.monotonic() - quiet_since < QUIET_SECONDS:
            time.sleep(0.25)
            now = len(read_payloads(raw_payloads))
            if now != count:
                count, quiet_since = now, time.monotonic()

        payloads = read_payloads(raw_payloads)[payloads_before:]
        attempts = read_lines(attempts_log)[attempts_before:]
        result = {
            "request": name,
            "case": spec["case"],
            "credential": spec["credential"],
            "model_requested": spec["body"]["model"],
            "sent_call_id": call_id,
            "http_status": status,
            "response_headers": {
                key.lower(): value
                for key, value in response_headers.items()
                if key.lower().startswith("x-litellm")
                and key.lower() != "x-litellm-key-spend"
                and "response-cost" not in key.lower()
            },
            "provider_attempts": attempts,
            "payloads": [describe(payload, call_id) for payload in payloads],
        }
        summary.append(result)
        observed = (status, len(attempts), len(payloads))
        if observed != EXPECTED[name] and not os.environ.get("CAPTURE_EXPLORE"):
            raise CaptureError(f"{name}: expected {EXPECTED[name]}, observed {observed}")
    # A bounded watch for late arrivals after the last window, not proof that none exist.
    payload_count, attempt_count = len(read_payloads(raw_payloads)), len(read_lines(attempts_log))
    time.sleep(TAIL_SECONDS)
    if (len(read_payloads(raw_payloads)), len(read_lines(attempts_log))) != (
        payload_count,
        attempt_count,
    ):
        raise CaptureError("a payload or provider attempt arrived after the last request's window")
    return [{"team_id": team["team_id"], "team_metadata": team.get("metadata")}, *summary]


def main(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    raw_payloads = output / "payloads.raw.jsonl"
    attempts_log = output / "stub-attempts.jsonl"
    stub_log = output / "stub.log"
    for leftover in (raw_payloads, attempts_log, stub_log):
        leftover.unlink(missing_ok=True)
    container = f"litellm-capture-pg-{uuid.uuid4().hex[:8]}"
    stub = proxy = None
    container_started = False
    try:
        check_environment()
        generate_prisma_client()
        with open(stub_log, "w", encoding="utf-8") as log:
            stub = subprocess.Popen(
                [sys.executable, "-I", str(CAPTURE_DIR / "stub.py"), str(STUB_PORT)],
                stderr=log,
                env=venv_env(STUB_ATTEMPTS_LOG=str(attempts_log)),
                start_new_session=True,
            )
        wait_for("stub", lambda: port_open(STUB_PORT), 15, stub)
        subprocess.run(
            [
                "docker", "run", "-d", "--rm", "--name", container,
                "-e", "POSTGRES_PASSWORD=localonly", "-e", "POSTGRES_DB=litellm",
                "-p", f"127.0.0.1:{DB_PORT}:5432", POSTGRES_IMAGE,
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
        container_started = True
        wait_for("database", lambda: database_ready(container), 60)
        environment = venv_env(
            DATABASE_URL=f"postgresql://postgres:localonly@127.0.0.1:{DB_PORT}/litellm",
            LITELLM_LOCAL_MODEL_COST_MAP="True",
            CAPTURE_PATH=str(raw_payloads),
            PYTHONPATH=str(CAPTURE_DIR),
        )
        with open(output / "proxy.log", "w", encoding="utf-8") as log:
            proxy = subprocess.Popen(
                [
                    str(Path(sys.executable).parent / "litellm"),
                    "--config", str(CAPTURE_DIR / "config-scenarios.yaml"),
                    "--host", "127.0.0.1", "--port", str(PROXY_PORT),
                ],
                cwd=CAPTURE_DIR,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )  # fmt: skip
        wait_for("proxy", proxy_ready, 300, proxy)
        summary = capture(raw_payloads, attempts_log)
        deployments = read_deployments((CAPTURE_DIR / "config-scenarios.yaml").read_text("utf-8"))
        problems = validate(
            read_payloads(raw_payloads), read_lines(attempts_log), summary, deployments
        )
        if problems and not os.environ.get("CAPTURE_EXPLORE"):
            raise CaptureError("validation failed: " + "; ".join(problems))
        prefix = f"proxy-{LITELLM_VERSION}-scenario"
        payload_file = output / f"{prefix}-standard-logging-payloads.jsonl"
        payload_file.write_text(sanitize(raw_payloads.read_text(encoding="utf-8")), "utf-8")
        (output / f"{prefix}-stub-attempts.jsonl").write_text(
            attempts_log.read_text(encoding="utf-8"), "utf-8"
        )
        (output / f"{prefix}-summary.json").write_text(
            sanitize(json.dumps(summary, indent=2, sort_keys=True)) + "\n", "utf-8"
        )
        for result in summary[1:]:
            print(json.dumps({k: result[k] for k in ("request", "http_status")}))
        print(f"captured {len(read_payloads(raw_payloads))} payloads into {payload_file}")
        raw_payloads.unlink()  # unsanitized; kept only after a failure, for diagnosis
        attempts_log.unlink()
    finally:
        stop(proxy)
        stop(stub)
        if container_started:
            subprocess.run(["docker", "stop", container], check=False, capture_output=True)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]).resolve())
    except CaptureError as error:
        sys.exit(f"capture failed: {error}")
