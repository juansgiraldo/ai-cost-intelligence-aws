"""Present a run result as a versioned JSON report and a Markdown report rendered from it.

`build_report` turns a run result into the JSON report document, `render_json_report`
serializes it, and `render_markdown_report` renders the Markdown report from that same
document. `build_run_manifest` records what the run consumed and the reports it produced,
by digest. The functions are pure: they read the result, never the clock or the
filesystem, and the same result always gives the same text.
"""

from ai_cost_intelligence.reporting.json_report import (
    REPORT_FORMAT,
    REPORT_FORMAT_V2,
    REPORT_FORMATS,
    AllocationOutcome,
    allocation_outcome,
    build_report,
    decimal_text,
    render_json_report,
    report_format,
    serialize_report,
    timestamp_text,
)
from ai_cost_intelligence.reporting.markdown_report import (
    display_amount,
    render_markdown,
    render_markdown_report,
)
from ai_cost_intelligence.reporting.run_manifest import (
    RUN_MANIFEST_FORMAT,
    build_run_manifest,
    serialize_run_manifest,
)

__all__ = [
    "REPORT_FORMAT",
    "REPORT_FORMATS",
    "REPORT_FORMAT_V2",
    "RUN_MANIFEST_FORMAT",
    "AllocationOutcome",
    "allocation_outcome",
    "build_report",
    "build_run_manifest",
    "decimal_text",
    "display_amount",
    "render_json_report",
    "render_markdown",
    "render_markdown_report",
    "report_format",
    "serialize_report",
    "serialize_run_manifest",
    "timestamp_text",
]
