"""The styled run summary: what it shows, at every width, for every example scenario.

Each scenario is run in memory and its report document laid out at narrow and normal
terminal widths. The figures must be the Markdown report's own summary figures, every
status, reason and count the plain summary gives must be there, and nothing may be cut
short: a value too long for the width wraps, so it can be found whole once borders and
line breaks are removed.
"""

import copy
import io
import re
from pathlib import Path
from typing import Any

import pytest
from ui_support import dimmed, flat, plain

from ai_cost_intelligence import cli
from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import run_scenario
from ai_cost_intelligence.reporting import build_report, display_amount, render_markdown
from ai_cost_intelligence.ui import make_console
from ai_cost_intelligence.ui.labels import reason_text
from ai_cost_intelligence.ui.summary import print_summary

SCENARIOS = Path(__file__).resolve().parents[2] / "examples" / "scenarios"
EXAMPLES = sorted(p.name for p in SCENARIOS.iterdir() if (p / "scenario.json").is_file())
VARIANTS = ["demo:stale", "demo:no-bill", "delivered-cur-export:mixed-basis"]
WIDTHS = [40, 60, 79, 80, 100, 160]
FIGURES = [
    "Estimated usage cost",
    "Actual usage charges",
    "Variance (actual usage minus estimate)",
    "Total bill",
    "Residual not explained by identified charges",
]
PUBLISHED = [Path("/out/demo") / name for name in ("report.json", "report.md", "run-manifest.json")]


def _document(directory: Any) -> dict[str, Any]:
    return build_report(run_scenario(directory))


@pytest.fixture(scope="module")
def documents(inputs) -> dict[str, dict[str, Any]]:
    found = {"demo": _document(demo_scenario_directory())}
    found.update({name: _document(SCENARIOS / name) for name in EXAMPLES})
    found.update({name: _document(inputs.directory(name)) for name in VARIANTS})
    return found


def render(document: dict[str, Any], width: int, published: list[Path] = PUBLISHED) -> str:
    stream = io.StringIO()
    console = make_console(stream, width=width, force_terminal=True, color_system="truecolor")
    print_summary(console, document, published, cli._billing_summary(document["billing"]))
    return stream.getvalue()


def _markdown_figures(document: dict[str, Any]) -> dict[str, str]:
    """The Markdown summary table's figure rows, as the report states them."""
    rows = {}
    for line in render_markdown(document).splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 2 and cells[0] in FIGURES and cells[0] not in rows:
            rows[cells[0]] = cells[1].replace("**", "")
    assert set(rows) == set(FIGURES)
    return rows


def _check(document: dict[str, Any], shown: str) -> None:
    text = plain(shown)
    assert "…" not in text and "..." not in text
    assert "\x1b" not in text, "only colour and style sequences may reach the terminal"
    whole = flat(shown)
    for label, value in _markdown_figures(document).items():
        assert flat(label) in whole and flat(value) in whole, (label, value)

    review = document["review"]
    assert ("REQUIRED" if review["requires_review"] else "not required") in text
    for code in review["reasons"]:
        assert flat(code) in whole
        if reason_text(code):
            assert flat(reason_text(code)) in whole

    assert flat(document["scenario"]["scenario_id"]) in whole
    assert (flat("SYNTHETIC DATA") in whole) == document["scenario"]["synthetic"]
    assert flat(cli._billing_summary(document["billing"])) in whole
    if document["billing"].get("active_cost_basis") == "unblended_cost":
        assert flat("Cost basis: UNBLENDED cost") in whole

    ownership = document["ownership"]
    assert (
        flat(
            f"{ownership['attributed']} of {ownership['requests']} request(s) attributed · "
            f"{ownership['unattributed']} unattributed · {ownership['conflict']} in conflict"
        )
        in whole
    )
    allocation = document["allocation"]
    currency = document["scenario"]["currency"]
    if allocation is None:
        assert flat("not available, because there is no complete bill") in whole
    else:
        for name in ("allocated_total", "unallocated_total", "total_amount"):
            assert flat(f"{display_amount(allocation[name])} {currency}") in whole
    for path in PUBLISHED:
        assert flat(path.name) in whole


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("name", ["demo", *EXAMPLES, *VARIANTS])
def test_every_scenario_is_summarised_whole_at_every_width(documents, name, width) -> None:
    _check(documents[name], render(documents[name], width))


def test_the_figures_come_before_the_review_reasons(documents) -> None:
    text = plain(render(documents["demo"], 100))
    assert text.index("Financial review") < text.index("Estimated usage cost")
    assert text.index("Residual not explained") < text.index("Reasons")
    assert text.index("Reasons") < text.index("consolidation_discrepancy")
    assert text.index("Provider and gateway records") < text.index("consolidation_discrepancy")
    assert text.index("Reasons") < text.index("Usage evidence") < text.index("Billing")
    assert text.index("Billing") < text.index("NOT fully resolved")
    assert text.index("NOT fully resolved") < text.index("NOT every line fully allocated")


def test_negative_and_tiny_amounts_keep_every_digit_and_sign(documents) -> None:
    document = copy.deepcopy(documents["demo"])
    comparison = document["financial"]["period"]["comparison"]
    comparison["variance_amount"] = "-0.0000000003"
    comparison["variance_percent"] = "-0.0000000075"
    document["financial"]["period"]["actual_usage_cost"] = "0.0000000001"
    document["allocation"]["unallocated_total"] = "-123456789.000000001"
    for width in WIDTHS:
        whole = flat(render(document, width))
        assert flat("-0.0000000003 USD (-0.0000000075% of the estimate)") in whole
        assert flat("0.0000000001 USD") in whole
        assert flat("-123456789.000000001 USD unallocated") in whole


def test_unknown_figures_say_why_they_are_not_available(documents) -> None:
    document = copy.deepcopy(documents["demo"])
    document["financial"]["period"] = None
    document["financial"]["bridge"] = None
    document["financial"]["comparison_unavailable_reason"] = "incomplete_pricing"
    for width in WIDTHS:
        whole = flat(render(document, width))
        assert (
            flat(
                "Not available (at least one request could not be priced, so no estimate total "
                "exists)"
            )
            in whole
        )
        assert flat("Not available (no complete bill)") in whole
        assert flat("Not available (no comparison, see the estimated usage cost)") in whole


def test_long_identifiers_and_paths_wrap_whole(documents) -> None:
    document = copy.deepcopy(documents["demo"])
    document["scenario"]["scenario_id"] = "scenario-" + "x" * 150 + "-end"
    document["billing"]["active_revision_id"] = "revision-" + "y" * 120 + "-end"
    folder = Path("/" + "/".join(["a-very-long-directory-name"] * 8))
    published = [folder / name for name in ("report.json", "report.md", "run-manifest.json")]
    for width in WIDTHS:
        shown = render(document, width, published)
        assert "…" not in plain(shown)
        whole = flat(shown)
        assert document["scenario"]["scenario_id"] in whole
        assert "revision-" + "y" * 120 + "-end" in whole
        assert flat(str(folder)) in whole


def test_report_text_is_escaped_and_never_read_as_markup(documents) -> None:
    document = copy.deepcopy(documents["demo"])
    document["scenario"]["scenario_id"] = "[bold red]boom[/bold red] \x1b[2J :smile: \u202e"
    for width in (40, 100):
        text = plain(render(document, width))
        assert "\x1b" not in text and "\u202e" not in text
        assert "😄" not in text
        assert "[bold red]boom[/bold red]" in flat(text) or "[boldred]boom[/boldred]" in flat(text)
        assert "\\u001b[2J" in text and ":smile:" in text and "\\u202e" in text


def test_a_terminal_without_colour_keeps_the_words(documents, monkeypatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    stream = io.StringIO()
    console = make_console(stream, width=100, force_terminal=True)
    document = documents["demo"]
    print_summary(console, document, PUBLISHED, cli._billing_summary(document["billing"]))
    shown = stream.getvalue()
    assert not re.search(r"\x1b\[[0-9;]*3[0-9]", shown), "no colour after NO_COLOR"
    _check(document, shown)


def test_financial_labels_and_cost_bases_are_never_dimmed(documents) -> None:
    shown = render(documents["demo"], 160)
    for label in FIGURES:
        assert not dimmed(shown, label), label
    # Paths and reason codes stay secondary.
    assert dimmed(shown, "/out/demo/")
    assert dimmed(shown, "usage_variance_outside_tolerance")
    net = render(documents["delivered-cur-export"], 160)
    assert not dimmed(net, "Cost basis: net unblended cost, after discounts")
