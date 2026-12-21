"""Every registration test also passes with its writes translated for DynamoDB.

The registration tests run once more in a child process with `REGISTRY_UNDER_TEST` set to
`dynamodb`, so each conditional write they make goes through the DynamoDB registry to the
reference table instead of the in-memory registry. The same tests, with the same expected
items, outcomes and write counts, must all pass.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).parents[1]


def _run(registry: str) -> tuple[int, str]:
    environment = {**os.environ, "REGISTRY_UNDER_TEST": registry}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rP",
            "-p",
            "no:cacheprovider",
            str(TESTS / "ingestion"),
        ],
        capture_output=True,
        text=True,
        env=environment,
        cwd=TESTS.parent,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


def test_the_registration_tests_pass_on_the_dynamodb_translation() -> None:
    status, output = _run("dynamodb")
    assert status == 0, output[-4000:]
    summary = re.search(r"(\d+) passed", output)
    assert summary is not None and int(summary.group(1)) > 200, output[-2000:]
    assert not re.search(r"\d+ (failed|skipped|error)", output), output[-2000:]
    assert "registry under test: ReferenceRegistry" in output
