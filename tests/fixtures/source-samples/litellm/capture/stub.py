"""A local stand-in for the Bedrock Runtime Converse and InvokeModel APIs.

It never contacts AWS. It answers in the documented response shapes, with a fresh
`x-amzn-RequestId` header per call, so that LiteLLM runs its own Bedrock code path.
A request whose body mentions `throttle` gets a 429 ThrottlingException, and one that
mentions `cached-prefix` reports prompt-cache read and write tokens.

Two further triggers serve the scenario capture, and leave the five-request capture's
answers unchanged:

- a model path containing `always-fails` gets a 503 ServiceUnavailableException;
- a body containing `flaky-<n>-<tag>` gets a 429 ThrottlingException for the first n
  attempts carrying that tag, then the ordinary answer.

When the environment names `STUB_ATTEMPTS_LOG`, every attempt is also appended to that
file as one JSON line: the path, the status, the request id the stub issued, the region
in the request's SigV4 credential scope and the call's flaky tag, if any.

Usage: python stub.py PORT
"""

import json
import os
import re
import sys
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

CONVERSE_USAGE = {"inputTokens": 150, "outputTokens": 32, "totalTokens": 182}
CACHED_CONVERSE_USAGE = {
    "inputTokens": 40,
    "outputTokens": 32,
    "totalTokens": 1272,
    "cacheReadInputTokens": 1000,
    "cacheWriteInputTokens": 200,
}
FLAKY = re.compile(r"flaky-(\d+)-([a-z0-9]+)")
SIGV4_SCOPE = re.compile(r"Credential=[^/]+/\d{8}/([a-z0-9-]+)/bedrock/aws4_request")
flaky_attempts: dict[str, int] = {}


class BedrockStub(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        sys.stderr.write(f"stub {self.command} {self.path}\n")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
        self._body = body
        request_id = str(uuid.uuid4())
        flaky = FLAKY.search(body)
        if flaky is not None:
            flaky_attempts[flaky[2]] = flaky_attempts.get(flaky[2], 0) + 1
        throttled = "throttle" in body or (
            flaky is not None and flaky_attempts[flaky[2]] <= int(flaky[1])
        )
        if "always-fails" in self.path:
            message = {"message": "The service is unavailable. Please try again later."}
            self._send(
                503, message, request_id, {"x-amzn-ErrorType": "ServiceUnavailableException"}
            )
        elif throttled:
            message = {"message": "Too many requests, please wait before trying again."}
            self._send(429, message, request_id, {"x-amzn-ErrorType": "ThrottlingException"})
        elif self.path.endswith("/invoke"):
            message = {
                "id": "msg_stub",
                "type": "message",
                "role": "assistant",
                "model": "claude-3-haiku-20240307",
                "content": [{"type": "text", "text": "stub answer"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 120, "output_tokens": 18},
            }
            headers = {
                "X-Amzn-Bedrock-Input-Token-Count": "120",
                "X-Amzn-Bedrock-Output-Token-Count": "18",
            }
            self._send(200, message, request_id, headers)
        else:
            usage = CACHED_CONVERSE_USAGE if "cached-prefix" in body else CONVERSE_USAGE
            message = {
                "output": {"message": {"role": "assistant", "content": [{"text": "stub answer"}]}},
                "stopReason": "end_turn",
                "usage": usage,
                "metrics": {"latencyMs": 412},
            }
            self._send(200, message, request_id)

    def _send(self, status: int, payload: dict, request_id: str, extra: dict | None = None) -> None:
        self._record(status, request_id)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("x-amzn-RequestId", request_id)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self, status: int, request_id: str) -> None:
        log = os.environ.get("STUB_ATTEMPTS_LOG")
        if not log:
            return
        scope = SIGV4_SCOPE.search(self.headers.get("authorization", ""))
        flaky = FLAKY.search(self._body)
        entry = {
            "path": self.path,
            "status": status,
            "request_id": request_id,
            "sigv4_region": None if scope is None else scope[1],
            "flaky_tag": None if flaky is None else flaky[2],
        }
        with open(log, "a", encoding="utf-8") as file:
            file.write(json.dumps(entry, sort_keys=True) + "\n")


def serve(port: int) -> HTTPServer:
    return HTTPServer(("127.0.0.1", port), BedrockStub)


if __name__ == "__main__":
    serve(int(sys.argv[1])).serve_forever()
