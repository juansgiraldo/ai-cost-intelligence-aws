"""The styled summary of a run, read entirely from the report document.

It states what the plain summary states and adds the period figures of the Markdown
report's summary table, with the report's labels and its rules for figures that are not
available. The financial review status comes first, then its figures, then the reasons,
each explained in the report's words with its code dimmed beside it; ownership and
allocation follow as separate statuses.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.text import Text

from ai_cost_intelligence.analyst.render import escape
from ai_cost_intelligence.reporting.markdown_report import UNAVAILABLE_TEXT, display_amount

from ._layout import (
    FIGURE,
    GOOD,
    LABEL,
    NARROW,
    NOTE,
    VALUE,
    WARN,
    badge,
    blank,
    column,
    explained,
    gap,
    pairs,
    rows,
    text,
)
from .labels import reason_text

__all__ = ["period_figures", "print_summary", "summary_view"]

_NO_BILL = "Not available (no complete bill)"
_NO_COMPARISON = " (no comparison, see the estimated usage cost)"
_SCOPE = (
    "  This status covers the financial reconciliation only. Ownership and allocation are "
    "reported separately below."
)


def print_summary(
    console: Console, document: Mapping[str, Any], published: Sequence[Path], billing: str
) -> None:
    """Print the styled summary. `billing` is the plain summary's billing description."""
    console.print(summary_view(document, published, billing, console.width))


def period_figures(document: Mapping[str, Any]) -> list[tuple[str, Text]]:
    """The Markdown summary's figure rows, with its labels and wording."""
    currency = escape(document["scenario"]["currency"])
    financial = document["financial"]
    period = financial["period"]
    comparison = None if period is None else period["comparison"]
    bridge = financial["bridge"]
    unavailable = financial["comparison_unavailable_reason"]
    why = "" if unavailable is None else f" ({UNAVAILABLE_TEXT[unavailable]})"

    def amount(value: str | None, missing: str = "Not available", bold: bool = False) -> Text:
        if value is None:
            return text((missing, WARN))
        return Text(f"{display_amount(value)} {currency}", VALUE if bold else "")

    def of(name: str) -> str | None:
        return None if period is None else period[name]

    estimate = amount(of("estimated_usage_cost"))
    if comparison is None and why:
        estimate.append(why, FIGURE)
    if comparison is not None:
        position = "within" if comparison["status"] == "matched" else "outside"
        percent = comparison["variance_percent"]
        variance = amount(comparison["variance_amount"], bold=True)
        if percent is not None:
            variance.append(f" ({display_amount(percent)}% of the estimate)")
        variance.append(", ")
        variance.append(f"{position} tolerance", GOOD if position == "within" else WARN)
    else:
        variance = Text("Not available" + _NO_COMPARISON, WARN)
    residual_value = None if bridge is None else bridge["residual_amount"]
    residual = amount(residual_value)
    if residual_value is None:
        residual.append(_NO_COMPARISON, WARN)
    return [
        ("Estimated usage cost", estimate),
        ("Actual usage charges", amount(of("actual_usage_cost"), _NO_BILL)),
        ("Variance (actual usage minus estimate)", variance),
        ("Total bill", amount(of("actual_total_cost"), _NO_BILL)),
        ("Residual not explained by identified charges", residual),
    ]


def summary_view(
    document: Mapping[str, Any], published: Sequence[Path], billing_text: str, width: int
) -> RenderableType:
    scenario, flags, review = document["scenario"], document["flags"], document["review"]
    billing, ownership, allocation = (
        document["billing"],
        document["ownership"],
        document["allocation"],
    )
    currency = escape(scenario["currency"])
    inner = max(width - 6, 20)  # the panel's border and padding
    grid, add = pairs(inner)

    name = text(escape(scenario["scenario_id"]))
    if scenario["synthetic"]:
        name.append("  ")
        name.append_text(badge("SYNTHETIC DATA"))
    add("Scenario", name)
    add("", blank())

    # Financial review: its status, then the figures it concerns, then why.
    required = review["requires_review"]
    # The figures sit in the value column, beside the widest label unless labels stack.
    beside = inner if inner < NARROW else inner - len("Financial review") - 2
    figures, figure = pairs(beside, label_style=FIGURE, narrow_below=72)
    for label, value in period_figures(document):
        figure(label, value)
    review_rows: list[RenderableType] = [
        text(
            ("REQUIRED", WARN) if required else ("not required", GOOD),
            (_SCOPE, NOTE),
        ),
        gap(figures),
    ]
    if review["reasons"]:
        review_rows.append(gap(Text("Reasons", LABEL)))
        review_rows += [explained(escape(code), reason_text) for code in review["reasons"]]
    add("Financial review", rows(review_rows))
    add("", blank())

    usage_ok = flags["usage_complete"]
    usage_rejections = document["evidence"]["usage_records"]["relevant_rejections"]
    add(
        "Usage evidence",
        text(
            ("complete", GOOD) if usage_ok else ("INCOMPLETE", WARN),
            (f" · {usage_rejections} relevant rejected usage record(s)", NOTE),
        ),
    )

    billing_rejections = sum(row["relevant_rejections"] for row in billing["revisions"])
    rejected = (
        f" · {billing_rejections} relevant rejected billing row(s) across "
        f"{len(billing['revisions'])} revision(s)"
    )
    plain_bill = billing["complete"] and billing["state"] == "final" and not billing["stale"]
    bill_rows: list[RenderableType] = [
        text(
            (escape(billing_text), "" if plain_bill else WARN),
            (rejected, NOTE),
        )
    ]
    basis = billing.get("active_cost_basis")
    if basis == "unblended_cost":
        bill_rows.append(
            Text(
                "Cost basis: UNBLENDED cost; the export has no net-cost column, so discounts it "
                "does not show cannot be ruled out",
                WARN,
            )
        )
    elif basis is not None:
        bill_rows.append(Text("Cost basis: net unblended cost, after discounts", FIGURE))
    add("Billing", rows(bill_rows))
    add("", blank())

    resolved = flags["every_request_attributed"]
    add(
        "Ownership",
        rows(
            [
                Text("all attributed", GOOD) if resolved else Text("NOT fully resolved", WARN),
                Text(
                    f"{ownership['attributed']} of {ownership['requests']} request(s) attributed "
                    f"· {ownership['unattributed']} unattributed · {ownership['conflict']} in "
                    "conflict"
                ),
            ]
        ),
    )
    add("", blank())

    if allocation is None:
        add("Allocation", Text("not available, because there is no complete bill", WARN))
    else:
        complete = flags["every_line_fully_allocated"]
        status = Text()
        if allocation["stale"]:
            status.append("of the STALE active bill: ", WARN)
        status.append_text(
            Text("every line fully allocated", GOOD)
            if complete
            else Text("NOT every line fully allocated", WARN)
        )
        add(
            "Allocation",
            rows(
                [
                    status,
                    text(
                        (f"{display_amount(allocation['allocated_total'])} {currency}", VALUE),
                        " allocated · ",
                        (f"{display_amount(allocation['unallocated_total'])} {currency}", VALUE),
                        " unallocated · of ",
                        f"{display_amount(allocation['total_amount'])} {currency}",
                    ),
                ]
            ),
        )

    if document["warnings"]:
        add("", blank())
        add(
            "Warnings",
            Text(
                f"Configuration warnings: {len(document['warnings'])} (listed in the reports)",
                WARN,
            ),
        )

    return Group(
        Panel(
            Padding(grid, (1, 1)),
            title=Text("Run complete", LABEL),
            title_align="left",
            box=box.ROUNDED,
        ),
        Padding(_outputs(published, width), (0, 1)),
    )


def _outputs(published: Sequence[Path], width: int) -> RenderableType:
    folders = {str(Path(path).parent) for path in published}
    grid, add = pairs(width - 2)
    if len(folders) == 1:
        names = " · ".join(escape(Path(path).name) for path in published)
        add("Reports", rows([Text(escape(folders.pop()) + "/", NOTE), Text(names)]))
    else:
        grid_rows = column()
        for path in published:
            grid_rows.add_row(Text(escape(str(path))))
        add("Reports", grid_rows)
    return grid
