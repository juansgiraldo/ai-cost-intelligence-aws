"""The runbook's command for returning a delivery dead letter, run exactly as written.

The block is taken from `docs/registration-operations.md` and run by each available shell
against a stand-in for the AWS CLI that records every call and answers the send as the test
directs. The original message may be deleted only after a send that succeeded and was
answered with a valid digest equal to the received message's own; every other answer must
leave it in the delivery dead-letter queue.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
RUNBOOK = REPOSITORY / "docs" / "registration-operations.md"
BODY = (
    b'{"version":"0","detail-type":"Object Created","detail":{"object":{"key":"a+b (\xc3\xbc)"}}}\n'
)
DIGEST = hashlib.md5(BODY).hexdigest()  # the digest SQS documents for a body
OTHER = hashlib.md5(b"another body").hexdigest()
HANDLE = "AQEB+receipt/handle=="
MAIN_QUEUE = "https://sqs.us-east-1.amazonaws.com/111122223333/registration-notifications"
DELIVERY_DLQ = "https://sqs.us-east-1.amazonaws.com/111122223333/registration-delivery-dlq"
ABSENT = object()

STAND_IN = """#!/bin/sh
printf '%s\\n' "$*" >> "$STAND_IN_DIR/calls"
if [ "$2" = send-message ]; then
  for argument in "$@"; do
    case "$argument" in file://*) cp "${argument#file://}" "$STAND_IN_DIR/sent-body" ;; esac
  done
  printf '%s' "$AWS_CLI_FILE_ENCODING" > "$STAND_IN_DIR/encoding"
  cat "$STAND_IN_DIR/send-answer"
  exit "$(cat "$STAND_IN_DIR/send-status")"
fi
exit 0
"""


def _resend_block() -> str:
    text = RUNBOOK.read_text("utf-8")
    section = text[text.index("## 5. Delivery Dead-Letter Queue") : text.index("## 6. ")]
    blocks = [
        textwrap.dedent(block)
        for block in re.findall(r"^ *```sh\n(.*?)^ *```$", section, re.DOTALL | re.MULTILINE)
        if "delete-message" in block
    ]
    assert len(blocks) == 1, "section 5 holds one block that deletes"
    return blocks[0]


SHELLS = [shell for shell in ("sh", "bash", "zsh") if shutil.which(shell)]


@pytest.fixture(autouse=True)
def _needs_jq() -> None:
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("jq is needed to run the runbook's commands")
        pytest.skip("jq is not installed")


def _message(md5: Any = DIGEST, handle: Any = HANDLE) -> dict[str, Any]:
    message: dict[str, Any] = {"MessageId": "dead-letter-1", "Body": BODY.decode()}
    if md5 is not ABSENT:
        message["MD5OfBody"] = md5
    if handle is not ABSENT:
        message["ReceiptHandle"] = handle
    return {"Messages": [message]}


def _answer(md5: Any = DIGEST) -> str:
    answer: dict[str, Any] = {"MessageId": "new-message-1"}
    if md5 is not ABSENT:
        answer["MD5OfMessageBody"] = md5
    return json.dumps(answer)


def _run(
    tmp_path: Path,
    shell: str,
    *,
    received: dict[str, Any] | str,
    answer: str,
    status: int = 0,
    body: bytes = BODY,
) -> list[str]:
    stand_in = tmp_path / "bin"
    stand_in.mkdir()
    aws = stand_in / "aws"
    aws.write_text(STAND_IN)
    aws.chmod(0o755)
    (stand_in / "send-answer").write_text(answer)
    (stand_in / "send-status").write_text(str(status))
    work = tmp_path / "work"
    work.mkdir()
    dead_letter = received if isinstance(received, str) else json.dumps(received)
    (work / "dead-letter.json").write_text(dead_letter)
    (work / "body.json").write_bytes(body)
    environment = {
        "PATH": f"{stand_in}{os.pathsep}{os.environ['PATH']}",
        "STAND_IN_DIR": str(stand_in),
        "MAIN_QUEUE": MAIN_QUEUE,
        "DELIVERY_DLQ": DELIVERY_DLQ,
    }
    subprocess.run(
        [shell, "-c", _resend_block()], cwd=work, env=environment, check=True, timeout=30
    )
    calls = stand_in / "calls"
    lines = calls.read_text().splitlines() if calls.exists() else []
    if any(line.startswith("sqs send-message") for line in lines):
        assert (stand_in / "sent-body").read_bytes() == body, "the body is sent unchanged"
        assert (stand_in / "encoding").read_text() == "UTF-8"
    return lines


def _deleted(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("sqs delete-message")]


def _sent(calls: list[str]) -> list[str]:
    return [line for line in calls if line.startswith("sqs send-message")]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("sent_md5", [DIGEST, DIGEST.upper()], ids=["lower", "upper"])
def test_a_confirmed_send_deletes_the_original_with_its_receipt_handle(
    tmp_path: Path, shell: str, sent_md5: str
) -> None:
    calls = _run(tmp_path, shell, received=_message(), answer=_answer(sent_md5))
    assert len(_sent(calls)) == 1
    assert _sent(calls)[0].startswith(f"sqs send-message --queue-url {MAIN_QUEUE} ")
    assert _deleted(calls) == [
        f"sqs delete-message --queue-url {DELIVERY_DLQ} --receipt-handle {HANDLE}"
    ]


MALFORMED = {
    "missing": ABSENT,
    "null": None,
    "empty": "",
    "number": 12345,
    "short": DIGEST[:31],
    "long": DIGEST + "0",
    "not-hex": "g" * 32,
    "newline": DIGEST + "\n",
    "spaced": f" {DIGEST[1:]}",
    "list": [DIGEST],
}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("sent_md5", list(MALFORMED.values()), ids=list(MALFORMED))
def test_a_send_answered_without_a_valid_digest_never_deletes(
    tmp_path: Path, shell: str, sent_md5: Any
) -> None:
    calls = _run(tmp_path, shell, received=_message(), answer=_answer(sent_md5))
    assert len(_sent(calls)) == 1
    assert _deleted(calls) == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (_answer(DIGEST), 255),
        (_answer(DIGEST), 1),
        ("", 0),
        ("not json", 0),
        (_answer(OTHER), 0),
    ],
    ids=["failed-with-digest", "failed", "no-answer", "not-json", "mismatched"],
)
def test_a_failed_unanswered_or_mismatched_send_never_deletes(
    tmp_path: Path, shell: str, answer: str, status: int
) -> None:
    calls = _run(tmp_path, shell, received=_message(), answer=answer, status=status)
    assert len(_sent(calls)) == 1
    assert _deleted(calls) == []


@pytest.mark.parametrize("shell", SHELLS)
def test_both_digests_missing_never_deletes(tmp_path: Path, shell: str) -> None:
    """Both answers without a digest once read as `null` on each side and matched."""
    calls = _run(tmp_path, shell, received=_message(md5=ABSENT), answer=_answer(ABSENT))
    assert _sent(calls) == [] and _deleted(calls) == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "received",
    [
        *(_message(md5=value) for value in MALFORMED.values()),
        _message(handle=ABSENT),
        _message(handle=None),
        _message(handle=""),
        _message(handle=42),
        {},
        {"Messages": []},
        "not json",
    ],
    ids=[
        *(f"received-digest-{name}" for name in MALFORMED),
        "handle-missing",
        "handle-null",
        "handle-empty",
        "handle-number",
        "no-messages",
        "empty-messages",
        "not-json",
    ],
)
def test_a_received_message_that_cannot_be_confirmed_is_neither_sent_nor_deleted(
    tmp_path: Path, shell: str, received: dict[str, Any] | str
) -> None:
    calls = _run(tmp_path, shell, received=received, answer=_answer(DIGEST))
    assert _sent(calls) == [] and _deleted(calls) == []


@pytest.mark.parametrize("shell", SHELLS)
def test_an_empty_body_is_neither_sent_nor_deleted(tmp_path: Path, shell: str) -> None:
    calls = _run(tmp_path, shell, received=_message(), answer=_answer(DIGEST), body=b"")
    assert _sent(calls) == [] and _deleted(calls) == []
