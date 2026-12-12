"""Reproduce the LiteLLM proxy capture end to end, using local resources only.

Run it with the Python of a virtual environment built from `requirements.txt`:

    <venv>/bin/python run_proxy_capture.py OUTPUT_DIR

The procedure:

1. Refuses to run unless LiteLLM 1.111.1 and Prisma 0.11.0 are installed, Docker is
   reachable and the fixed local ports are free.
2. Generates the Prisma client from LiteLLM's own schema.
3. Starts `stub.py`, a throwaway PostgreSQL container pinned by digest, and the LiteLLM
   proxy with `config.yaml` and `capture_callback.py`.
4. Creates a team and a virtual key that may use only `claude-haiku`.
5. Sends the five requests one at a time, each with its own `x-litellm-call-id`, and
   sends the next only once the callback payload for the previous one has been written.
   A payload is matched to its request by that call id. The one exception is the
   request refused during authentication, whose payload LiteLLM 1.111.1 gives a call id
   of its own; it is matched by order, model group and virtual-key hash instead.
6. Checks every request's HTTP status, callback, payload status and stub hits, and
   that the capture holds exactly five payloads.
7. Writes the payloads, with local paths replaced by `<site-packages>` and
   `<capture-dir>`, and a summary of the requests.
8. Stops the proxy, the stub and the container, whether or not the capture succeeded.

Every model request goes to the stub on 127.0.0.1, which never contacts AWS, and the
AWS credentials in `config.yaml` are the placeholder keys from AWS's documentation. The
only network access is preparation: Docker may pull the image and Prisma may download
its engines on first use.
"""

import hashlib
import importlib.metadata
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

LITELLM_VERSION = "1.111.1"
PRISMA_VERSION = "0.11.0"
POSTGRES_IMAGE = (
    "postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
)
STUB_PORT = 18431  # fixed in config.yaml
DB_PORT = 15432
PROXY_PORT = 14000
MASTER_KEY = "sk-local-master-0000"  # fixed in config.yaml
PROXY = f"http://127.0.0.1:{PROXY_PORT}"
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
CAPTURE_DIR = Path(__file__).resolve().parent
PAYLOAD_TIMEOUT = 60.0
SETTLE_SECONDS = 3.0

VIRTUAL_KEY_HEADERS = {"traceparent": TRACEPARENT, "x-litellm-tags": "env:sandbox"}

# Each request, and what it must produce. `call_id_logged` is False where LiteLLM 1.111.1
# logs a call id of its own: a refusal during authentication ignores the client's
# x-litellm-call-id, so that payload is identified by order and content instead.
REQUESTS = [
    {
        "name": "success",
        "credential": "virtual",
        "headers": VIRTUAL_KEY_HEADERS,
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "hello"}],
            "user": "end-user-42",
            "metadata": {"agent_run_id": "run-sa-0001", "application_id": "declared-by-caller"},
        },
        "http_status": 200,
        "callback": "success",
        "stub_requests": 1,
        "call_id_logged": True,
    },
    {
        "name": "cache-tokens",
        "credential": "virtual",
        "headers": VIRTUAL_KEY_HEADERS,
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "cached-prefix hello"}],
            "metadata": {"agent_run_id": "run-sa-0002"},
        },
        "http_status": 200,
        "callback": "success",
        "stub_requests": 1,
        "call_id_logged": True,
    },
    {
        "name": "throttled",
        "credential": "virtual",
        "headers": VIRTUAL_KEY_HEADERS,
        "body": {
            "model": "claude-haiku",
            "messages": [{"role": "user", "content": "throttle"}],
            "metadata": {"agent_run_id": "run-sa-0003"},
        },
        "http_status": 429,
        "callback": "failure",
        "stub_requests": 1,
        "call_id_logged": True,
    },
    {
        "name": "refused-before-dispatch",
        "credential": "virtual",
        "headers": VIRTUAL_KEY_HEADERS,
        "body": {
            "model": "claude-haiku-us-profile",
            "messages": [{"role": "user", "content": "hello"}],
            "metadata": {"agent_run_id": "run-sa-0004"},
        },
        "http_status": 403,
        "callback": "failure",
        "stub_requests": 0,
        "call_id_logged": False,
    },
    {
        "name": "master-key-cross-region-profile",
        "credential": "master",
        "headers": {},
        "body": {
            "model": "claude-haiku-us-profile",
            "messages": [{"role": "user", "content": "hello"}],
        },
        "http_status": 200,
        "callback": "success",
        "stub_requests": 1,
        "call_id_logged": True,
    },
]


class CaptureError(Exception):
    pass


def check_environment() -> None:
    for package, wanted in (("litellm", LITELLM_VERSION), ("prisma", PRISMA_VERSION)):
        found = importlib.metadata.version(package)
        if found != wanted:
            raise CaptureError(f"{package} {found} is installed; this capture needs {wanted}")
    if shutil.which("docker") is None:
        raise CaptureError("docker is not on PATH")
    subprocess.run(["docker", "info"], check=True, capture_output=True)
    for port in (STUB_PORT, DB_PORT, PROXY_PORT):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise CaptureError(f"port {port} is already in use")


def venv_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env.update(extra)
    return env


def generate_prisma_client() -> None:
    schema_dir = Path(sysconfig.get_paths()["purelib"]) / "litellm" / "proxy"
    subprocess.run(
        ["prisma", "generate", "--schema=schema.prisma"],
        cwd=schema_dir,
        env=venv_env(),
        check=True,
        capture_output=True,
    )


def wait_for(description: str, ready, timeout: float, process=None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise CaptureError(f"{description}: the process exited with {process.returncode}")
        if ready():
            return
        time.sleep(0.5)
    raise CaptureError(f"{description}: not ready after {timeout:.0f} seconds")


def port_open(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def database_ready(container: str) -> bool:
    command = ["docker", "exec", container, "pg_isready", "-U", "postgres", "-d", "litellm"]
    return subprocess.run(command, check=False, capture_output=True).returncode == 0


def proxy_ready() -> bool:
    try:
        with urllib.request.urlopen(f"{PROXY}/health/readiness", timeout=5) as response:
            return json.load(response).get("db") == "connected"
    except (OSError, ValueError):
        return False


def call(path: str, key: str, body: dict, headers: dict[str, str] | None = None):
    request = urllib.request.Request(
        f"{PROXY}{path}",
        data=json.dumps(body).encode(),
        headers={
            "authorization": f"Bearer {key}",
            "content-type": "application/json",
            "user-agent": "litellm-capture",
            **(headers or {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, dict(response.headers), json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), json.loads(error.read() or b"{}")


def read_payloads(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def stub_requests(log: Path) -> int:
    return sum(1 for line in log.read_text().splitlines() if line.startswith("stub POST"))


def capture(raw_payloads: Path, stub_log: Path) -> list[dict]:
    status, _, team = call(
        "/team/new",
        MASTER_KEY,
        {"team_alias": "support-team", "metadata": {"cost_center": "cc-support"}},
    )
    if status != 200:
        raise CaptureError(f"team creation returned {status}: {team}")
    status, _, key = call(
        "/key/generate",
        MASTER_KEY,
        {
            "key_alias": "support-assistant",
            "team_id": team["team_id"],
            "models": ["claude-haiku"],
            "metadata": {"application_id": "support-assistant"},
        },
    )
    if status != 200:
        raise CaptureError(f"key creation returned {status}: {key}")
    credentials = {"virtual": key["key"], "master": MASTER_KEY}

    summary = []
    for spec in REQUESTS:
        name = spec["name"]
        key = credentials[spec["credential"]]
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        call_id = str(uuid.uuid4())
        payloads_before = len(read_payloads(raw_payloads))
        stub_before = stub_requests(stub_log)
        status, _, _ = call(
            "/chat/completions",
            key,
            spec["body"],
            {**spec["headers"], "x-litellm-call-id": call_id},
        )

        def belongs(payload: dict, spec=spec, call_id=call_id, key_hash=key_hash) -> bool:
            logged = payload["standard_logging_object"]
            if spec["call_id_logged"]:
                return logged["litellm_call_id"] == call_id
            # Requests are sent one at a time, so a payload written after this one was
            # sent, for the same model group and key, can only belong to it.
            return (
                logged["model_group"] == spec["body"]["model"]
                and logged["metadata"]["user_api_key_hash"] == key_hash
            )

        def written(belongs=belongs, payloads_before=payloads_before) -> bool:
            return any(belongs(p) for p in read_payloads(raw_payloads)[payloads_before:])

        wait_for(f"{name}: callback payload", written, PAYLOAD_TIMEOUT)
        new = read_payloads(raw_payloads)[payloads_before:]
        logged = new[0]["standard_logging_object"]
        result = {
            "request": name,
            "sent_call_id": call_id,
            "logged_call_id": logged["litellm_call_id"],
            "matched_by": "call id" if spec["call_id_logged"] else "order, model group, key hash",
            "http_status": status,
            "callback": new[0]["callback"],
            "payload_status": logged["status"],
            "payloads_written": len(new),
            "stub_requests": stub_requests(stub_log) - stub_before,
        }
        summary.append(result)
        expected = {
            "http_status": spec["http_status"],
            "callback": spec["callback"],
            "payload_status": spec["callback"],
            "payloads_written": 1,
            "stub_requests": spec["stub_requests"],
        }
        wrong = {
            field: result[field] for field, value in expected.items() if result[field] != value
        }
        if (result["logged_call_id"] == call_id) != spec["call_id_logged"]:
            wrong["logged_call_id"] = result["logged_call_id"]
        if wrong:
            raise CaptureError(f"{name}: expected {expected}, got {wrong}")

    time.sleep(SETTLE_SECONDS)  # only to catch late duplicates, not to associate payloads
    payloads = read_payloads(raw_payloads)
    if len(payloads) != len(REQUESTS):
        raise CaptureError(f"expected {len(REQUESTS)} payloads in total, found {len(payloads)}")
    return summary


def sanitize(raw: str) -> str:
    replacements = {
        str(Path(sysconfig.get_paths()["purelib"])): "<site-packages>",
        str(CAPTURE_DIR): "<capture-dir>",
    }
    for local, placeholder in replacements.items():
        raw = raw.replace(local, placeholder)
    if str(Path.home()) in raw:
        raise CaptureError("a local home-directory path remains in the payloads")
    return raw


def stop(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def main(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    raw_payloads = output / "payloads.raw.jsonl"
    stub_log = output / "stub.log"
    for leftover in (raw_payloads, stub_log):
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
                    "--config", str(CAPTURE_DIR / "config.yaml"),
                    "--host", "127.0.0.1", "--port", str(PROXY_PORT),
                ],
                cwd=CAPTURE_DIR,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )  # fmt: skip
        wait_for("proxy", proxy_ready, 300, proxy)
        summary = capture(raw_payloads, stub_log)
        sanitized = output / f"proxy-{LITELLM_VERSION}-standard-logging-payloads.jsonl"
        sanitized.write_text(sanitize(raw_payloads.read_text(encoding="utf-8")), encoding="utf-8")
        with open(output / "capture-summary.json", "w", encoding="utf-8") as file:
            json.dump(summary, file, indent=2)
        for result in summary:
            print(json.dumps(result))
        print(f"captured {len(summary)} payloads into {sanitized}")
        raw_payloads.unlink()  # unsanitized; kept only after a failure, for diagnosis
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
