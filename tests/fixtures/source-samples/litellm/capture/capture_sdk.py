"""Capture LiteLLM SDK logging output for Bedrock calls answered by the local stub.

Nothing here contacts AWS or a model provider. The SDK is pointed at the stub in
`stub.py` through `aws_bedrock_runtime_endpoint`, and the AWS credentials are the
placeholder keys from AWS's own documentation, used only for local request signing.
Every payload LiteLLM hands to its callbacks is written out unchanged, with the spans
from its OpenTelemetry integration.

Each call is given its own `litellm_call_id`, and the next call starts only once the
payload carrying that id has reached the callback. A case fails if it produces no such
payload within the timeout, or more than one payload.

Run it with the Python of a virtual environment built from `requirements.txt`, which
must hold LiteLLM 1.111.1: python capture_sdk.py OUTPUT_DIR
"""

import importlib.metadata
import json
import os
import sys
import sysconfig
import threading
import time
import uuid
from pathlib import Path

from stub import serve

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["AWS_ACCESS_KEY_ID"] = "AKIAIOSFODNN7EXAMPLE"
os.environ["AWS_SECRET_ACCESS_KEY"] = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"

import litellm
from litellm.integrations.custom_logger import CustomLogger
from litellm.integrations.opentelemetry import OpenTelemetry, OpenTelemetryConfig
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

LITELLM_VERSION = "1.111.1"
PAYLOAD_TIMEOUT = 30.0
PAYLOADS: list[dict] = []
MESSAGES = [{"role": "user", "content": "hello"}]
METADATA = {"application_id": "support-assistant", "agent_run_id": "run-sa-0001"}
CASES = [
    ("converse-success", "bedrock/anthropic.claude-3-haiku-20240307-v1:0", MESSAGES),
    (
        "converse-cross-region-profile",
        "bedrock/us.anthropic.claude-3-5-haiku-20241022-v1:0",
        MESSAGES,
    ),
    (
        "converse-cache-tokens",
        "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
        [{"role": "user", "content": "cached-prefix hello"}],
    ),
    ("invoke-success", "bedrock/invoke/anthropic.claude-3-haiku-20240307-v1:0", MESSAGES),
    (
        "converse-throttled",
        "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
        [{"role": "user", "content": "throttle"}],
    ),
]


class Capture(CustomLogger):
    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        PAYLOADS.append(
            {
                "callback": "success",
                "standard_logging_object": kwargs.get("standard_logging_object"),
            }
        )

    def log_failure_event(self, kwargs, response_obj, start_time, end_time):
        PAYLOADS.append(
            {
                "callback": "failure",
                "standard_logging_object": kwargs.get("standard_logging_object"),
            }
        )


def wait_for_payload(case: str, call_id: str, before: int) -> list[dict]:
    """Wait until the payload for `call_id` has arrived, and return the case's payloads."""
    deadline = time.monotonic() + PAYLOAD_TIMEOUT
    while time.monotonic() < deadline:
        new = PAYLOADS[before:]
        if any(p["standard_logging_object"]["litellm_call_id"] == call_id for p in new):
            if len(new) != 1:
                sys.exit(f"{case}: expected one payload, got {len(new)}")
            return new
        time.sleep(0.1)  # success callbacks run on a background thread
    sys.exit(f"{case}: no payload with call id {call_id} after {PAYLOAD_TIMEOUT:.0f} seconds")


def main(output: Path) -> None:
    installed = importlib.metadata.version("litellm")
    if installed != LITELLM_VERSION:
        sys.exit(f"litellm {installed} is installed; this capture needs {LITELLM_VERSION}")
    output.mkdir(parents=True, exist_ok=True)
    server = serve(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    spans = InMemorySpanExporter()
    otel = OpenTelemetry(config=OpenTelemetryConfig(exporter=spans, skip_set_global=True))
    litellm.callbacks = [Capture(), otel]

    results = []
    for name, model, messages in CASES:
        before = len(PAYLOADS)
        call_id = str(uuid.uuid4())
        raised = None
        try:
            litellm.completion(
                model=model,
                messages=messages,
                metadata=METADATA,
                aws_bedrock_runtime_endpoint=endpoint,
                aws_region_name="us-east-1",
                num_retries=0,
                litellm_call_id=call_id,
            )
        except litellm.RateLimitError as exc:  # the throttled case is expected to raise
            raised = f"{type(exc).__name__}: {str(exc)[:200]}"
        payloads = wait_for_payload(name, call_id, before)
        results.append({"case": name, "raised": raised, "payloads": payloads})

    # LiteLLM's own mock_response short-circuit, which reaches no provider at all.
    before = len(PAYLOADS)
    call_id = str(uuid.uuid4())
    litellm.completion(
        model="bedrock/anthropic.claude-3-haiku-20240307-v1:0",
        messages=MESSAGES,
        metadata=METADATA,
        mock_response="mocked",
        litellm_call_id=call_id,
    )
    payloads = wait_for_payload("litellm-mock-response", call_id, before)
    results.append({"case": "litellm-mock-response", "raised": None, "payloads": payloads})

    finished = [
        {
            "name": span.name,
            "kind": str(span.kind),
            "status": str(span.status.status_code),
            "attributes": dict(span.attributes or {}),
        }
        for span in spans.get_finished_spans()
    ]
    server.shutdown()
    for name, content in (
        (f"sdk-{LITELLM_VERSION}-standard-logging-payloads.json", results),
        (f"sdk-{LITELLM_VERSION}-otel-spans.json", finished),
    ):
        text = json.dumps(content, indent=2, default=str, sort_keys=True) + "\n"
        (output / name).write_text(sanitize(text), encoding="utf-8")
        print(f"wrote {output / name}")


def sanitize(text: str) -> str:
    """Replace the local paths that appear in error tracebacks with placeholders."""
    text = text.replace(sysconfig.get_paths()["purelib"], "<site-packages>")
    text = text.replace(str(Path(__file__).resolve().parent), "<capture-dir>")
    if str(Path.home()) in text or "/Users/" in text:
        sys.exit("a local user path remains in the capture")
    return text


if __name__ == "__main__":
    main(Path(sys.argv[1]))
