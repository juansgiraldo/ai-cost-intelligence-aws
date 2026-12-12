"""Build the run manifest: what a run consumed and produced, by exact digest.

The manifest names the scenario, the implementation version and the report format, the
reference versions and every policy identifier the run applied, and each scenario file the
run consumed, with its scenario-relative path, role, size and the SHA-256 digest of the
exact bytes that were parsed. It also names each report published beside it with that
report's size and digest, so a reader can confirm that the files in a directory belong
together. It holds no clock reading and no absolute path, so the same scenario run by the
same version always gives the same manifest, wherever its files are written.
"""

import copy
from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from ai_cost_intelligence.application.runner import RunResult
from ai_cost_intelligence.reporting.json_report import REPORT_FORMATS, serialize_report

__all__ = ["RUN_MANIFEST_FORMAT", "build_run_manifest", "serialize_run_manifest"]

RUN_MANIFEST_FORMAT = "ai-cost-intelligence-run-manifest/v1"
"""The identifier of the manifest structure. A change to its meaning changes the version."""

DISTRIBUTION = "ai-cost-intelligence-aws"


def build_run_manifest(
    result: RunResult,
    *,
    report_document: Mapping[str, Any],
    outputs: Mapping[str, bytes],
    implementation_version: str,
) -> dict[str, Any]:
    """The run manifest for one run, as plain JSON data.

    `report_document` is the JSON report document built from `result`, and supplies the
    scenario and policy identifiers exactly as the report states them. `outputs` maps each
    published report's file name to its exact bytes.
    """
    if not isinstance(result, RunResult):
        raise TypeError("result must be a RunResult")
    if report_document.get("report_format") not in REPORT_FORMATS:
        raise ValueError(f"the report document is not in one of the {REPORT_FORMATS} formats")

    scenario = report_document["scenario"]
    return {
        "manifest_format": RUN_MANIFEST_FORMAT,
        "implementation": {
            "distribution": DISTRIBUTION,
            "version": implementation_version,
            "report_format": report_document["report_format"],
        },
        "scenario": {
            "scenario_id": scenario["scenario_id"],
            "synthetic": scenario["synthetic"],
            "as_of": scenario["as_of"],
            "currency": scenario["currency"],
        },
        "references": copy.deepcopy(dict(report_document["references"])),
        "inputs": [
            {
                "path": row.path,
                "role": row.role.value,
                "size": row.size,
                "sha256": row.sha256,
            }
            for row in result.input_files
        ],
        "outputs": [
            {"path": name, "size": len(data), "sha256": sha256(data).hexdigest()}
            for name, data in sorted(outputs.items())
        ],
    }


def serialize_run_manifest(manifest: Mapping[str, Any]) -> str:
    """Serialize a run manifest as the reports are: sorted keys, UTF-8, final newline."""
    return serialize_report(manifest)
