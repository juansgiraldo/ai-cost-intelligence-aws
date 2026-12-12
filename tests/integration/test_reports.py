"""The JSON and Markdown reports, checked against independent expectations.

The demo's figures are taken from the hand-calculated expectations in `tests/expected/`,
never from the renderer's own output. The other scenarios are writable copies of the demo
with one deliberate change each; their expected figures are derived in the test that
makes the change. Amounts are compared by decimal value, statuses and reasons by code,
and JSON types are checked directly.
"""

import copy
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_UP, Context, Decimal, localcontext
from importlib.resources import as_file
from pathlib import Path
from typing import Any

import pytest

from ai_cost_intelligence.application.inputs import demo_scenario_directory
from ai_cost_intelligence.application.runner import RunResult, run_scenario
from ai_cost_intelligence.reporting import (
    REPORT_FORMAT,
    build_report,
    decimal_text,
    display_amount,
    render_json_report,
    render_markdown,
    render_markdown_report,
)

EXPECTED = Path(__file__).resolve().parents[1] / "expected" / "demo.json"
MANIFEST = "scenario.json"
RATE_CARD = "reference/rate-card.json"
OWNERSHIP = "reference/ownership.json"
BEDROCK_B = "sources/bedrock/invocations-2026-10-b.jsonl"
GATEWAY = "sources/litellm/gateway-events-2026-10.jsonl"
FINAL_CSV = "sources/cur/cur2-2026-10-final.csv"
PROVISIONAL = "cur-2026-10-provisional"
FINAL = "cur-2026-10-final"
CORRECTION = "cur-2026-10-correction"
FEE_TAG = '"{""user_application"":""contract-analyzer""}"'
DECIMAL = re.compile(r"-?\d+(\.\d+)?")

# Keys whose values are amounts, rates, tolerances, quantities or weights.
DECIMAL_KEYS = {
    "absolute_tolerance",
    "actual_total_cost",
    "actual_usage_cost",
    "allocated_total",
    "amount",
    "conflict_weight",
    "credit_amount",
    "direct",
    "discount_amount",
    "estimated_cost",
    "estimated_usage_cost",
    "gross_amount",
    "identified_amount",
    "monetary_unit",
    "net_amount",
    "net_unblended_cost",
    "owned_weight",
    "relative_tolerance",
    "residual_amount",
    "tax_amount",
    "total",
    "total_amount",
    "total_difference",
    "total_weight",
    "unallocated_amount",
    "unallocated_total",
    "unattributed_weight",
    "unblended_cost",
    "unclassified_amount",
    "usage_difference",
    "usage_quantity",
    "usage_weighted",
    "variance_amount",
    "variance_percent",
    "weight",
}


# --- Fixtures and helpers ----------------------------------------------------------------


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def demo() -> RunResult:
    return run_scenario(demo_scenario_directory())


@pytest.fixture(scope="module")
def demo_json(demo) -> dict:
    return _strict_json(render_json_report(demo))


@pytest.fixture(scope="module")
def demo_md(demo) -> str:
    return render_markdown_report(demo)


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    """A writable copy of the packaged demo scenario."""
    target = tmp_path / "scenario"
    with as_file(demo_scenario_directory()) as source:
        shutil.copytree(source, target)
    return target


def _strict_json(text: str) -> dict:
    """Parse a report, failing on any floating-point number or non-finite constant."""

    def no_float(value: str) -> None:
        pytest.fail(f"the report contains a floating-point number: {value}")

    return json.loads(text, parse_float=no_float, parse_constant=no_float)


def _edit(directory: Path, relative: str, change: Callable[[dict], object]) -> None:
    path = directory / relative
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _replace_text(directory: Path, relative: str, old: str, new: str) -> None:
    path = directory / relative
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _declare(revision_id: str, **changes: object) -> Callable[[dict], None]:
    def change(manifest: dict) -> None:
        row = next(r for r in manifest["billing_revisions"] if r["revision_id"] == revision_id)
        row.update(changes)

    return change


def _reports(directory: Path) -> tuple[RunResult, dict, str]:
    result = run_scenario(directory)
    return result, _strict_json(render_json_report(result)), render_markdown_report(result)


def _value(text: str | None) -> Decimal | None:
    return None if text is None else Decimal(text)


def _section(markdown: str, heading: str) -> str:
    """The text of one `##` or `###` section, up to the next heading of any level."""
    start = markdown.index(heading + "\n")
    rest = markdown[start + len(heading) + 1 :]
    match = re.search(r"^#{1,3} ", rest, flags=re.MULTILINE)
    return rest if match is None else rest[: match.start()]


def _cells(line: str) -> list[str]:
    """The cells of one table row, splitting only on unescaped pipes."""
    parts = re.split(r"(?<!\\)\|", line.strip())
    return [cell.strip() for cell in parts[1:-1]]


def _row(markdown: str, first_cell: str, within: str | None = None) -> list[str]:
    """The cells of the table row whose first cell is exactly `first_cell`."""
    text = markdown if within is None else _section(markdown, within)
    rows = [
        _cells(line)
        for line in text.splitlines()
        if line.startswith("|") and _cells(line)[:1] == [first_cell]
    ]
    assert len(rows) == 1, (first_cell, rows)
    return rows[0]


def _amount_cell(cell: str) -> Decimal:
    """The amount at the start of a cell such as `4.120015 USD`."""
    return Decimal(cell.split()[0])


def _lines_by_locator(document: dict) -> dict[str, dict]:
    return {line["source"]["locator"]: line for line in document["allocation"]["lines"]}


def _walk(value: Any, key: str = "") -> list[tuple[str, Any]]:
    found = [(key, value)]
    if isinstance(value, dict):
        for name, item in value.items():
            found += _walk(item, name)
    elif isinstance(value, list):
        for item in value:
            found += _walk(item, key)
    return found


def _remove_reduced_rate(card: dict) -> None:
    """Price small-model input at 0.80 all month, as the bill did (worksheet W63)."""
    card["rates"] = [r for r in card["rates"] if r["rate_card_id"] != "demo-small-input-2026-10-20"]
    for rate in card["rates"]:
        if rate["rate_card_id"] == "demo-small-input-2026-01":
            rate["effective_to"] = None


CONFLICTING_MAPPING = {
    "mapping_id": "own-conflict",
    "evidence_class": "application_identity",
    "evidence_key": "support-assistant",
    "application_id": "another-application",
    "product_id": None,
    "team_id": None,
    "effective_from": "2026-01-01T00:00:00Z",
    "effective_to": None,
}


# --- The JSON report: structure and encoding ----------------------------------------------


def test_json_report_is_versioned_sorted_and_newline_terminated(demo):
    text = render_json_report(demo)
    document = _strict_json(text)
    assert document["report_format"] == REPORT_FORMAT == "ai-cost-intelligence-report/v1"
    assert text.endswith("}\n") and not text.endswith("\n\n")
    assert text == json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def test_json_amounts_are_exact_decimal_strings_counts_integers_flags_booleans(demo_json):
    amounts = [(key, value) for key, value in _walk(demo_json) if key in DECIMAL_KEYS]
    assert len(amounts) > 100
    for key, value in amounts:
        if isinstance(value, dict):  # `total` also names an owner's totals object
            continue
        assert value is None or (isinstance(value, str) and DECIMAL.fullmatch(value)), (key, value)

    evidence = demo_json["evidence"]
    for source in evidence["usage_sources"]:
        for name in ("raw_records", "accepted_observations", "excluded_records"):
            assert type(source[name]) is int, name
        assert type(source["complete"]) is bool
    assert type(evidence["deduplication"]["replays"]) is int
    assert type(demo_json["ownership"]["attributed"]) is int
    for name, flag in demo_json["flags"].items():
        assert type(flag) is bool, name
    tokens = demo_json["requests"][0]["quantities"]
    assert type(tokens["input_tokens"]) is int
    assert tokens["cache_read_tokens"] is None  # unknown, not zero
    assert demo_json["billing"]["revisions"][1]["lines"][5]["usage_quantity"] is None


def test_json_timestamps_carry_an_explicit_offset(demo_json):
    stamps = [
        demo_json["scenario"]["as_of"],
        demo_json["scenario"]["scope"]["billing_period_start"],
        *(row["event_time"] for row in demo_json["requests"]),
        *(row["ownership"]["evaluated_at"] for row in demo_json["requests"]),
    ]
    for stamp in stamps:
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?[+-]\d\d:\d\d", stamp), stamp


def test_decimal_text_is_exact_and_ignores_the_decimal_context():
    cases = {
        "1E+1": "10",
        "0.0000010000": "0.0000010000",
        "1.23E-7": "0.000000123",
        "-1.50": "-1.50",
        "-0.00": "0.00",
        "123456789012345678901234567890.123456789": "123456789012345678901234567890.123456789",
    }
    with localcontext(Context(prec=2, rounding=ROUND_UP)):
        for source, text in cases.items():
            assert decimal_text(Decimal(source)) == text, source
    with pytest.raises(ValueError):
        decimal_text(Decimal("NaN"))


def test_display_amount_trims_zeros_but_never_rounds():
    assert display_amount("0.7920000000") == "0.792"
    assert display_amount("4") == "4.00"
    assert display_amount("0.000001") == "0.000001"
    assert display_amount("-0.7939990") == "-0.793999"
    assert display_amount("12.3456789012345") == "12.3456789012345"
    assert display_amount(None) == "Not available"


# --- The demo against the independent expectations ----------------------------------------


def test_demo_json_financial_figures_match_the_worksheet(demo_json, expected):
    period = demo_json["financial"]["period"]
    comparison = period["comparison"]
    bridge = demo_json["financial"]["bridge"]
    claim = expected["period"]

    assert period["status"] == claim["status"]
    assert _value(period["estimated_usage_cost"]) == Decimal(claim["estimated_cost"]) == 4
    assert _value(period["actual_usage_cost"]) == Decimal("4.120015")
    assert _value(period["actual_total_cost"]) == Decimal("3.870015")
    assert comparison["status"] == claim["comparison_status"]
    assert _value(comparison["variance_amount"]) == Decimal("0.120015")
    assert _value(comparison["variance_percent"]) == Decimal(claim["variance_percent"])
    assert _value(comparison["absolute_tolerance"]) == Decimal(claim["absolute_tolerance"])
    assert _value(comparison["relative_tolerance"]) == Decimal(claim["relative_tolerance"])
    assert demo_json["financial"]["comparison_available"] is True
    assert demo_json["financial"]["comparison_unavailable_reason"] is None

    claim = expected["bridge"]
    for name in (
        "identified_amount",
        "unclassified_amount",
        "usage_difference",
        "total_difference",
        "residual_amount",
    ):
        assert _value(bridge[name]) == Decimal(claim[name]), name
    assert _value(bridge["residual_amount"]) == Decimal("0.120015")
    assert bridge["usage_within_tolerance"] is claim["usage_within_tolerance"]
    assert [c["locator"] for c in bridge["identified_charges"]] == ["row:6", "row:7"]
    assert bridge["unclassified_charges"] == []

    assert demo_json["review"] == {
        "requires_review": True,
        "scope": "financial_reconciliation",
        "reasons": expected["review"]["reasons"],
    }
    assert expected["review"]["reasons"] == [
        "consolidation_discrepancy",
        "usage_variance_outside_tolerance",
    ]


def test_demo_json_evidence_matches_the_worksheet(demo_json, expected):
    evidence = demo_json["evidence"]
    claims = expected["evidence"]
    sources = {row["source_id"]: row for row in evidence["usage_sources"]}
    for source_id, claim in claims["usage_sources"].items():
        row = sources[source_id]
        assert row["raw_records"] == claim["records"]
        assert row["accepted_observations"] == claim["accepted"]
        assert row["excluded_records"] == claim["excluded"]
        assert row["relevant_rejections"] == claim["relevant_rejections"]
        assert row["complete"] is claim["complete"]
    assert evidence["usage_complete"] is True
    assert evidence["relevant_rejections"] == []

    excluded = {
        (row["source"]["file"], row["source"]["locator"]): row["reason"]
        for row in evidence["excluded_records"]
    }
    assert excluded == {(c["file"], c["locator"]): c["reason"] for c in claims["excluded"].values()}

    deduplication = evidence["deduplication"]
    assert deduplication["unique_observations"] == claims["deduplication"]["accepted"]
    assert deduplication["replays"] == claims["deduplication"]["replays"]
    assert deduplication["conflicting_identities"] == claims["deduplication"]["conflicts"]
    (replay,) = deduplication["replay_records"]
    replay_claim = claims["replays"]["R2"]
    assert {k: replay["kept"][k] for k in ("file", "locator")} == replay_claim["kept"]
    assert {k: replay["replay"][k] for k in ("file", "locator")} == replay_claim["replay"]

    consolidation = evidence["consolidation"]
    for status in ("correlated", "discrepancy", "single_source", "unresolved", "ambiguous"):
        assert consolidation["status_counts"][status] == expected["consolidation"][status]
    assert consolidation["requests"] == expected["consolidation"]["groups"]
    assert consolidation["has_unresolved"] is False
    assert consolidation["discrepancies"] == [
        {"request": "R3", "differing_fields": ["output_tokens"]}
    ]


def test_demo_json_requests_match_the_worksheet(demo_json, expected):
    requests = {row["provider_request_id"]: row for row in demo_json["requests"]}
    assert len(requests) == len(expected["requests"])
    for name, claim in expected["requests"].items():
        row = requests[claim["provider_request_id"]]
        # Requests are labelled in event-time order, which is the worksheet's numbering.
        assert row["label"] == name
        assert row["event_time"] == claim["event_time"].replace("Z", "+00:00")
        assert row["canonical_model_id"] == claim["canonical_model_id"]
        assert row["consolidation"]["status"] == claim["consolidation_status"]
        assert row["consolidation"]["differing_fields"] == claim["differing_fields"]
        assert row["quantities"]["input_tokens"] == claim["input_tokens"]
        assert row["quantities"]["output_tokens"] == claim["output_tokens"]
        estimate = row["estimate"]
        assert estimate["status"] == claim["estimate_status"]
        assert _value(estimate["total_amount"]) == Decimal(claim["estimate_total"])
        components = {c["metric"]: c for c in estimate["components"]}
        assert components["input_tokens"]["rate_card_id"] == claim["input_rate_id"]
        assert _value(components["input_tokens"]["amount"]) == Decimal(claim["input_amount"])
        assert _value(components["output_tokens"]["amount"]) == Decimal(claim["output_amount"])
        ownership = row["ownership"]
        assert ownership["status"] == claim["attribution_status"]
        assert ownership["application_id"] == claim["owner"]
        assert ownership["evidence_class"] == claim["attribution_class"]
        assert ownership["mapping_ids"] == (
            [] if claim["mapping_id"] is None else [claim["mapping_id"]]
        )

    r3 = requests[expected["requests"]["R3"]["provider_request_id"]]
    (difference,) = r3["consolidation"]["differences"]
    assert difference == {
        "field": "output_tokens",
        "primary": 16000,
        "other": expected["requests"]["R3"]["gateway_output_tokens"],
        "other_source": "gateway",
    }

    ownership = demo_json["ownership"]
    claim = expected["attribution"]
    assert (ownership["attributed"], ownership["unattributed"], ownership["conflict"]) == (
        claim["attributed"],
        claim["unattributed"],
        claim["conflict"],
    )
    assert ownership["unattributed_requests"] == [
        {"request": "R7", "reason": "no_mapping_in_force"}
    ]
    assert [a["application_id"] for a in ownership["applications"]] == [
        "contract-analyzer",
        "support-assistant",
    ]


def test_demo_json_billing_history_matches_the_worksheet(demo_json, expected):
    billing = demo_json["billing"]
    claims = expected["billing"]
    assert billing["active_revision_id"] == claims["active_revision"]
    assert billing["state"] == "final"
    assert billing["complete"] is True
    assert billing["is_final"] is claims["is_final"]
    assert billing["provisional"] is claims["provisional_billing"]
    assert billing["adjusts_final_revision"] is claims["adjusts_final_revision"]
    assert billing["stale"] is claims["stale_active_revision"]
    assert billing["stale_because"] == []
    assert billing["active_line_count"] == 6

    revisions = {row["revision_id"]: row for row in billing["revisions"]}
    for revision_id, claim in claims["revisions"].items():
        row = revisions[revision_id]
        assert row["chain_position"] == claim["chain_position"]
        assert row["raw_records"] == claim["records"]
        assert row["accepted_lines"] == claim["accepted_lines"]
        assert row["excluded_records"] == claim["excluded"]
        assert row["relevant_rejections"] == claim["relevant_rejections"]
        assert row["complete"] is claim["complete"]
        assert row["declared_final"] is claim["final"]
        assert row["applied"] is claim["applied"]
        assert row["previous_revision_id"] == claim["previous_revision"]
        assert row["replaced_by_revision_id"] == claim["superseded_by"]
        assert row["line_statuses"] == claim["line_statuses"]
        assert [
            {"file": line["source"]["file"], "locator": line["source"]["locator"]}
            for line in row["removed_lines"]
        ] == claim["removed_lines"]
    assert revisions[FINAL]["active"] is True and revisions[PROVISIONAL]["active"] is False

    lines = {line["source"]["locator"]: line for line in revisions[FINAL]["lines"]}
    for claim in claims["lines"].values():
        line = lines[claim["locator"]]
        assert line["line_item_type"] == claim["line_item_type"]
        assert line["charge_type"] == claim["charge_type"]
        assert line["billing_status"] == claim["billing_status"]
        assert _value(line["usage_quantity"]) == _value(claim["usage_quantity"])
        assert _value(line["net_amount"]) == Decimal(claim["net_amount"])
    # The credit stays negative.
    assert _value(lines["row:7"]["net_amount"]) == Decimal("-1.00")


def test_demo_json_allocation_matches_the_worksheet(demo_json, expected):
    allocation = demo_json["allocation"]
    claim = expected["allocation"]
    assert allocation["allocation_policy_id"] == claim["allocation_policy_id"]
    assert _value(allocation["monetary_unit"]) == Decimal(claim["monetary_unit"])
    assert allocation["revision_id"] == FINAL
    assert allocation["stale"] is False

    (basis,) = allocation["bases"]
    assert basis["method"] == "pooled_estimated_cost_share"
    assert basis["weighting_policy_id"] == "account-period-pooled-v1"
    assert basis["usable"] is True
    assert {(w["owner_id"] or "unowned"): Decimal(w["weight"]) for w in basis["weights"]} == {
        owner: Decimal(weight) for owner, weight in claim["usage_weights"].items()
    }
    assert _value(basis["unattributed_weight"]) == Decimal("0.20")
    assert _value(basis["conflict_weight"]) == 0
    assert _value(basis["total_weight"]) == Decimal("4.00")

    lines = _lines_by_locator(demo_json)
    for name, line_claim in claim["lines"].items():
        line = lines[expected["billing"]["lines"][name]["locator"]]
        assert line["kind"] == line_claim["method"], name
        basis_label = "default_method" if line["from_default"] else line["policy_method"]
        assert basis_label == line_claim["basis"], name
        assert {s["owner_id"]: Decimal(s["amount"]) for s in line["shares"]} == {
            owner: Decimal(amount) for owner, amount in line_claim["shares"].items()
        }, name
        assert _value(line["unallocated_amount"]) == Decimal(line_claim["unallocated"]), name
        assert line["unallocated_reasons"] == line_claim["unallocated_reasons"], name
        if "mapping_id" in line_claim:
            assert line["mapping_ids"] == [line_claim["mapping_id"]], name
    outcomes = {
        name: lines[expected["billing"]["lines"][name]["locator"]]["outcome"]
        for name in claim["lines"]
    }
    assert outcomes == {
        "small-input": "ownerless_share_unallocated",
        "small-output": "ownerless_share_unallocated",
        "large-input": "ownerless_share_unallocated",
        "large-output": "ownerless_share_unallocated",
        "fee": "allocated",
        "credit": "unallocated_by_policy",
    }

    owners = {row["owner_id"]: row for row in allocation["by_owner"]}
    assert set(owners) == set(claim["by_owner"])
    for owner, owner_claim in claim["by_owner"].items():
        for kind in ("direct", "usage_weighted", "total"):
            assert _value(owners[owner][kind]) == Decimal(owner_claim[kind]), (owner, kind)
    assert _value(owners["contract-analyzer"]["total"]) == Decimal("3.634010")
    assert _value(owners["support-assistant"]["total"]) == Decimal("1.030004")
    assert _value(allocation["allocated_total"]) == Decimal(claim["allocated_total"])
    assert _value(allocation["unallocated_total"]) == Decimal("-0.793999")
    assert _value(allocation["total_amount"]) == Decimal("3.870015")
    assert demo_json["flags"]["every_line_fully_allocated"] is False


def test_demo_markdown_states_the_worksheet_figures(demo_md, expected):
    summary = "## Summary"
    assert _amount_cell(_row(demo_md, "Estimated usage cost", summary)[1]) == Decimal("4.00")
    assert _amount_cell(_row(demo_md, "Actual usage charges", summary)[1]) == Decimal("4.120015")
    variance = _row(demo_md, "Variance (actual usage minus estimate)", summary)[1]
    assert _amount_cell(variance) == Decimal("0.120015")
    assert "**outside** tolerance" in variance
    assert _amount_cell(_row(demo_md, "Total bill", summary)[1]) == Decimal("3.870015")
    residual = _row(demo_md, "Residual not explained by identified charges", summary)[1]
    assert _amount_cell(residual) == Decimal("0.120015")

    review = _row(demo_md, "Financial review", summary)[1]
    for reason in expected["review"]["reasons"]:
        assert f"`{reason}`" in review
        assert f"`{reason}`" in _section(demo_md, "### Financial Review")

    owners = "## 6. Allocation"
    analyzer = _row(demo_md, "`contract-analyzer`", owners)
    assert [Decimal(cell) for cell in analyzer[1:]] == [
        Decimal("0.75"),
        Decimal("2.88401"),
        Decimal("3.634010"),
    ]
    assistant = _row(demo_md, "`support-assistant`", owners)
    assert [Decimal(cell) for cell in assistant[1:]] == [
        0,
        Decimal("1.030004"),
        Decimal("1.030004"),
    ]
    assert Decimal(_row(demo_md, "Unallocated", owners)[1]) == Decimal("-0.793999")
    assert Decimal(_row(demo_md, "Allocated to owners", owners)[1]) == Decimal("4.664014")

    assert demo_md.index("**Synthetic data.**") < demo_md.index("## Summary")
    assert "Pooled allocation is an accounting policy" in demo_md
    assert "not a measurement" in demo_md
    assert "does not show that the residual, or any discrepancy, has been explained" in demo_md
    assert "**Unattributed** (`no_mapping_in_force`)" in _row(demo_md, "`R7`", "## 5. Ownership")[5]


def test_every_amount_in_the_markdown_is_a_value_in_the_json(demo, demo_json, demo_md):
    in_json = {
        Decimal(value)
        for _, value in _walk(demo_json)
        if isinstance(value, str) and DECIMAL.fullmatch(value)
    }
    shown = re.findall(r"(?<![\w.:\-])-?\d+\.\d+(?![\w.:])", demo_md)
    assert len(shown) > 50
    for text in shown:
        assert Decimal(text) in in_json, text


def test_markdown_is_rendered_from_the_json_document_alone(demo, demo_md):
    assert render_markdown(_strict_json(render_json_report(demo))) == demo_md
    with pytest.raises(ValueError):
        render_markdown({"report_format": "something-else/v1"})


# --- Incomplete and missing evidence ------------------------------------------------------


def test_incomplete_usage_is_named_and_the_comparison_explained(scenario):
    with (scenario / BEDROCK_B).open("a", encoding="utf-8") as log:
        log.write("this line is not JSON\n")

    _, document, markdown = _reports(scenario)

    (rejection,) = document["evidence"]["relevant_rejections"]
    assert (rejection["source"]["file"], rejection["source"]["locator"]) == (BEDROCK_B, "line:5")
    assert rejection["reason"] == "unreadable_record"
    assert rejection["completeness_effect"] == "usage_source_incomplete"
    assert document["flags"]["usage_complete"] is False
    financial = document["financial"]
    assert financial["comparison_available"] is False
    assert financial["comparison_unavailable_reason"] == "incomplete_usage"
    assert financial["period"]["estimated_usage_cost"] is None
    assert financial["period"]["comparison"] is None
    assert financial["bridge"]["residual_amount"] is None
    assert financial["bridge"]["usage_difference"] is None
    # The bill is still known and shown.
    assert _value(financial["period"]["actual_total_cost"]) == Decimal("3.870015")
    assert "usage_incomplete" in document["review"]["reasons"]

    summary = "## Summary"
    assert (
        _row(markdown, "Usage evidence", summary)[1] == "**Incomplete**: `bedrock-invocation-logs`"
    )
    estimate = _row(markdown, "Estimated usage cost", summary)[1]
    assert estimate.startswith("Not available (usage evidence for the period is incomplete")
    assert _row(markdown, "Residual not explained by identified charges", summary)[1].startswith(
        "Not available"
    )
    rejection_row = _row(markdown, f"{BEDROCK_B} `line:5`", "### Relevant Rejections")
    assert rejection_row[-1] == "Usage source `bedrock-invocation-logs` is incomplete"
    assert "Not available: usage evidence for the period is incomplete" in markdown


def test_missing_pricing_stays_unknown_never_zero(scenario):
    _edit(
        scenario,
        RATE_CARD,
        lambda card: card.update(
            rates=[r for r in card["rates"] if r["rate_card_id"] != "demo-large-output-2026-01"]
        ),
    )

    _, document, markdown = _reports(scenario)

    requests = {row["label"]: row for row in document["requests"]}
    for label in ("R3", "R4", "R6"):  # the large-model requests
        estimate = requests[label]["estimate"]
        assert estimate["status"] == "incomplete"
        assert estimate["total_amount"] is None
        output = next(c for c in estimate["components"] if c["metric"] == "output_tokens")
        assert output == {
            "metric": "output_tokens",
            "quantity": requests[label]["quantities"]["output_tokens"],
            "status": "missing_rate",
            "amount": None,
            "rate_card_id": None,
            "candidate_rate_ids": [],
        }
        row = _row(markdown, f"`{label}`", "### Request Estimates")
        assert row[2] == "Unknown"
        assert "Unknown (`missing_rate`)" in row[3]
    assert document["flags"]["pricing_complete"] is False
    assert document["financial"]["comparison_unavailable_reason"] == "incomplete_pricing"
    assert "pricing_incomplete" in document["review"]["reasons"]

    # The estimated-cost share cannot be built, and the unknown contributions stay unknown.
    (basis,) = document["allocation"]["bases"]
    assert basis["usable"] is False
    assert basis["blocking_reasons"] == ["incomplete_estimates"]
    assert basis["total_weight"] is None
    assert [r["weight"] for r in basis["requests"] if r["request"] in ("R3", "R4", "R6")] == [
        None,
        None,
        None,
    ]
    assert (
        _row(markdown, "`R4`", "### Pooled Basis: `pooled_estimated_cost_share`")[-1] == "Unknown"
    )


def test_no_complete_bill_is_not_a_bill_of_zero(scenario):
    _edit(scenario, MANIFEST, _declare(PROVISIONAL, declared_complete=False))
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    _, document, markdown = _reports(scenario)

    billing = document["billing"]
    assert billing["complete"] is False
    assert billing["state"] == "incomplete"
    assert billing["active_revision_id"] is None
    assert billing["active_line_count"] is None
    assert document["financial"]["period"] is None
    assert document["financial"]["bridge"] is None
    assert document["financial"]["comparison_unavailable_reason"] == "no_complete_bill"
    assert document["allocation"] is None
    assert document["flags"]["allocation_available"] is False
    assert document["flags"]["every_line_fully_allocated"] is None
    assert "billing_incomplete" in document["review"]["reasons"]
    # Usage is still priced request by request.
    assert all(row["estimate"]["total_amount"] is not None for row in document["requests"])

    assert markdown.index("**No complete bill.**") < markdown.index("## Summary")
    assert "This is not a bill of zero" in markdown
    summary = "## Summary"
    assert _row(markdown, "Total bill", summary)[1] == "Not available (no complete bill)"
    assert _row(markdown, "Actual usage charges", summary)[1] == "Not available (no complete bill)"
    assert _row(markdown, "Billing", summary)[1] == "**No complete bill**"
    assert "0.00 USD" not in _section(markdown, "## Summary")
    assert "Not available: no billing revision is complete" in _section(
        markdown, "## 6. Allocation"
    )


def _append_gateway_copy(directory: Path, replacements: dict[str, str]) -> None:
    """Append a copy of the first gateway event with each text replaced once."""
    path = directory / GATEWAY
    event = path.read_text(encoding="utf-8").splitlines()[0]
    for old, new in replacements.items():
        assert event.count(old) == 1
        event = event.replace(old, new)
    with path.open("a", encoding="utf-8") as events:
        events.write(event + "\n")


def test_an_ambiguous_group_with_a_provider_record_is_not_called_providerless(scenario):
    # A second gateway event for the first request: one provider record, two gateway events.
    _append_gateway_copy(scenario, {'"gw-evt-0001"': '"gw-evt-0099"'})

    _, document, markdown = _reports(scenario)

    (request,) = [r for r in document["requests"] if r["estimate"] is None]
    group = request["consolidation"]
    assert group["status"] == "ambiguous"
    assert group["reason"] == "multiple_observations_from_same_source"
    assert (group["provider_records"], group["gateway_records"]) == (1, 2)
    assert request["primary_observation_id"] is None
    assert request["estimate_unavailable_reason"] == "multiple_observations_from_same_source"
    sources = sorted(o["observation_source"] for o in request["observations"])
    assert sources == ["cloud_invocation_log", "gateway", "gateway"]
    consolidation = document["evidence"]["consolidation"]
    assert consolidation["requests_with_provider_record"] == consolidation["requests"] == 7
    assert consolidation["requests_with_primary_record"] == 6
    (unresolved,) = consolidation["unresolved_requests"]
    assert (unresolved["provider_records"], unresolved["gateway_records"]) == (1, 2)

    label = f"`{request['label']}`"
    why = _row(markdown, label, "### Request Estimates")[3]
    assert why.startswith("Ambiguous: 1 provider record and 2 gateway events share")
    assert "no record was chosen as primary" in why
    assert "No provider record" not in markdown
    assert "Gateway evidence only" not in markdown
    assert _row(markdown, label, "### Consolidation")[3].startswith("Ambiguous: 1 provider record")
    assert (
        _row(markdown, "Requests with a provider record", "### From Raw Records to Requests")[1]
        == "7"
    )


def test_a_gateway_only_request_is_explained_as_gateway_only(scenario):
    # A gateway event for a provider request id that no provider record carries.
    _append_gateway_copy(
        scenario,
        {
            '"gw-evt-0001"': '"gw-evt-0098"',
            "3f9a1c52-6b1e-4d0a-9c11-000000000001": "3f9a1c52-6b1e-4d0a-9c11-0000000000ff",
        },
    )

    _, document, markdown = _reports(scenario)

    (request,) = [r for r in document["requests"] if r["estimate"] is None]
    group = request["consolidation"]
    assert group["status"] == "unresolved"
    assert group["reason"] == "provider_evidence_not_available"
    assert (group["provider_records"], group["gateway_records"]) == (0, 1)
    assert request["estimate_unavailable_reason"] == "provider_evidence_not_available"
    why = _row(markdown, f"`{request['label']}`", "### Request Estimates")[3]
    assert why.startswith("Gateway evidence only (0 provider records and 1 gateway event)")


def test_all_incomplete_revisions_name_no_later_complete_bill(scenario):
    _edit(scenario, MANIFEST, _declare(PROVISIONAL, declared_complete=False))
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    _, document, markdown = _reports(scenario)

    revisions = document["billing"]["revisions"]
    assert [r["revision_id"] for r in revisions] == [PROVISIONAL, FINAL]
    for revision in revisions:
        assert revision["applied"] is False
        assert revision["active"] is False
        assert revision["bypassed_by_revision_id"] is None
        assert revision["makes_active_bill_stale"] is False
        assert revision["replaced_by_revision_id"] is None
    assert document["billing"]["stale_because"] == []

    history = _section(markdown, "## 4. Billing History")
    for position in ("1", "2"):
        assert _row(markdown, position, "## 4. Billing History")[-1] == (
            "Not applied: incomplete (declared incomplete); no complete active bill exists"
        )
    assert "bypassed" not in markdown
    assert "**No complete bill.** No revision could be applied" in history


def test_a_complete_empty_bill_is_a_known_zero(scenario):
    path = scenario / FINAL_CSV
    header = path.read_text(encoding="utf-8").split("\n")[0]
    path.write_text(header + "\n", encoding="utf-8")

    _, document, markdown = _reports(scenario)

    billing = document["billing"]
    assert billing["complete"] is True
    assert billing["active_revision_id"] == FINAL
    assert billing["active_line_count"] == 0
    final = next(r for r in billing["revisions"] if r["revision_id"] == FINAL)
    assert final["lines"] == []
    assert len(final["removed_lines"]) == 5  # every provisional line
    period = document["financial"]["period"]
    assert _value(period["actual_total_cost"]) == 0
    assert _value(period["actual_usage_cost"]) == 0
    # Usage was priced, but there is no usage charge to compare it with.
    assert period["status"] == "unmatched_usage"
    assert "period_not_compared" in document["review"]["reasons"]
    allocation = document["allocation"]
    assert allocation["lines"] == []
    assert _value(allocation["total_amount"]) == 0

    assert "No complete bill" not in markdown
    assert "contains no in-scope charges, so its total is a known zero" in markdown
    assert "No lines: the bill is complete and empty." in markdown
    assert _amount_cell(_row(markdown, "Total bill", "## Summary")[1]) == 0
    assert "there is usage but no usage charge" in markdown


# --- Billing revisions --------------------------------------------------------------------


def test_a_stale_bill_names_the_older_bill_it_reports(scenario):
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    _, document, markdown = _reports(scenario)

    billing = document["billing"]
    assert billing["stale"] is True
    assert billing["stale_because"] == [FINAL]
    assert billing["active_revision_id"] == PROVISIONAL
    assert billing["state"] == "provisional"
    final = next(r for r in billing["revisions"] if r["revision_id"] == FINAL)
    assert final["applied"] is False
    assert final["makes_active_bill_stale"] is True
    assert final["incomplete_reasons"] == ["declared_incomplete"]
    assert document["allocation"]["revision_id"] == PROVISIONAL
    assert document["allocation"]["stale_because"] == [FINAL]
    assert "stale_active_revision" in document["review"]["reasons"]
    # W21: the provisional bill is 4.870015.
    assert _value(document["financial"]["period"]["actual_total_cost"]) == Decimal("4.870015")

    banner = markdown[: markdown.index("## Summary")]
    assert "**Stale bill.**" in banner
    assert f"revision `{PROVISIONAL}`" in banner and f"`{FINAL}`" in banner
    assert "**Provisional bill.**" in banner
    assert _row(markdown, "Billing", "## Summary")[1] == (
        f"**Stale**: Provisional, revision `{PROVISIONAL}`"
    )
    assert "**This is the stale, older bill.**" in _section(markdown, "## 6. Allocation")
    final_row = _row(markdown, "2", "## 4. Billing History")
    assert "makes the active bill **stale**" in final_row[-1]


def _add_correction(directory: Path, *, supersedes: str = FINAL) -> None:
    """An invoiced correction billing large-model output at 56,000 tokens, 0.84."""
    file = "sources/cur/cur2-2026-10-correction.csv"
    text = (directory / FINAL_CSV).read_text(encoding="utf-8")
    old = "56001,tokens,0.0000150000,0.8400150000,"
    assert text.count(old) == 1
    (directory / file).write_text(
        text.replace(old, "56000,tokens,0.0000150000,0.8400000000,"), encoding="utf-8"
    )
    row = {
        "revision_id": CORRECTION,
        "profile": "synthetic-cur2-bedrock/v1",
        "source_version": "cur2-2026-10-v3",
        "file": file,
        "declared_complete": True,
        "declared_final": True,
        "supersedes": supersedes,
    }
    _edit(directory, MANIFEST, lambda m: m["billing_revisions"].append(row))


def test_an_adjusted_bill_says_it_corrects_a_final_bill(scenario):
    _add_correction(scenario)

    _, document, markdown = _reports(scenario)

    billing = document["billing"]
    assert billing["state"] == "adjusted"
    assert billing["adjusts_final_revision"] is True
    assert billing["is_final"] is True
    correction = next(r for r in billing["revisions"] if r["revision_id"] == CORRECTION)
    assert correction["active"] is True
    assert correction["previous_revision_id"] == FINAL
    assert correction["invoiced_line_status"] == "adjusted"
    assert correction["line_statuses"] == {"adjusted": 6}
    assert correction["removed_lines"] == []
    # 0.792 + 0.868 + 1.62 + 0.84 + 0.75 - 1.00 = 3.87.
    assert _value(document["financial"]["period"]["actual_total_cost"]) == Decimal("3.87")

    assert "**Adjusted bill.**" in markdown[: markdown.index("## Summary")]
    assert _row(markdown, "Billing", "## Summary")[1] == (
        f"Adjusted (corrects a final bill), revision `{CORRECTION}`"
    )
    assert "corrects a previously final revision" in markdown


def test_a_bypassed_revision_is_explained(scenario):
    _add_correction(scenario)
    _edit(scenario, MANIFEST, _declare(FINAL, declared_complete=False))

    _, document, markdown = _reports(scenario)

    revisions = {r["revision_id"]: r for r in document["billing"]["revisions"]}
    assert revisions[CORRECTION]["previous_revision_id"] == PROVISIONAL
    assert revisions[CORRECTION]["supersedes"] == FINAL
    assert revisions[CORRECTION]["replaced_previous_other_than_declared"] is True
    assert revisions[FINAL]["makes_active_bill_stale"] is False
    assert document["billing"]["stale"] is False
    assert revisions[FINAL]["bypassed_by_revision_id"] == CORRECTION
    assert revisions[CORRECTION]["applied"] is True
    assert revisions[PROVISIONAL]["bypassed_by_revision_id"] is None  # it was applied
    assert _row(markdown, "2", "## 4. Billing History")[-1] == (
        "Not applied: incomplete (declared incomplete); bypassed by the later complete "
        f"revision `{CORRECTION}`"
    )
    assert f"so it replaced `{PROVISIONAL}`, the bill actually active" in markdown


# --- Ownership and allocation -------------------------------------------------------------


def test_ownership_conflict_stays_visible_when_no_review_is_required(scenario):
    # Price small input at the billed 0.80 all month and correct R3's gateway count, so the
    # estimate is 4.12 (W13 to W19 with R5 at 0.4 + 0.4 and R7 at 0.08 + 0.14) against
    # 4.120015 billed: a variance of 0.000015, within the 0.01 tolerance, and no discrepancy.
    _edit(scenario, RATE_CARD, _remove_reduced_rate)
    _replace_text(scenario, GATEWAY, '"completion_tokens":15200', '"completion_tokens":16000')
    _edit(scenario, OWNERSHIP, lambda refs: refs["mappings"].append(CONFLICTING_MAPPING))

    _, document, markdown = _reports(scenario)

    assert document["review"] == {
        "requires_review": False,
        "scope": "financial_reconciliation",
        "reasons": [],
    }
    comparison = document["financial"]["period"]["comparison"]
    assert comparison["status"] == "matched"
    assert _value(comparison["variance_amount"]) == Decimal("0.000015")
    ownership = document["ownership"]
    assert (ownership["attributed"], ownership["unattributed"], ownership["conflict"]) == (3, 1, 3)
    assert [row["request"] for row in ownership["conflicting_requests"]] == ["R1", "R2", "R3"]
    for row in ownership["conflicting_requests"]:
        assert row["conflicting_application_ids"] == ["another-application", "support-assistant"]
    assert document["flags"]["requires_review"] is False
    assert document["flags"]["every_request_attributed"] is False
    assert "ownership_conflict" in document["allocation"]["unallocated_reasons"]

    summary = "## Summary"
    assert _row(markdown, "Financial review", summary)[1] == "Not required"
    assert _row(markdown, "Ownership", summary)[1] == (
        "3 attributed, 1 unattributed, 3 in conflict, of 7 requests"
    )
    review = _section(markdown, "### Financial Review")
    assert "Review is not required" in review
    assert "Ownership is **not** fully resolved (section 5)" in review
    assert _row(markdown, "`R1`", "## 5. Ownership")[5] == (
        "**Conflict**: `another-application`, `support-assistant`"
    )
    # The small variance is still shown exactly, not as zero.
    assert "0.000015 USD" in _row(markdown, "Variance (actual usage minus estimate)", summary)[1]


def test_blocked_pooled_and_unresolved_direct_lines_are_not_shown_as_splits(scenario):
    with (scenario / BEDROCK_B).open("a", encoding="utf-8") as log:
        log.write("this line is not JSON\n")
    _replace_text(scenario, FINAL_CSV, FEE_TAG, "")

    _, document, markdown = _reports(scenario)

    lines = _lines_by_locator(document)
    for locator in ("row:1", "row:2", "row:4", "row:5"):
        line = lines[locator]
        assert line["kind"] == "usage_weighted"  # the rule's method is kept
        assert line["outcome"] == "blocked"
        assert line["shares"] == []
        assert line["weights"] == []
        assert line["unallocated_reasons"] == ["incomplete_usage"]
        assert _value(line["unallocated_amount"]) == _value(line["amount"])
        row = _row(markdown, f"`{locator}`", "### Allocation by Line")
        assert row[3] == "**Blocked**: nothing allocated"
        assert row[5] == "None"
    fee = lines["row:6"]
    assert fee["outcome"] == "owner_unresolved"
    assert fee["unallocated_reasons"] == ["untagged"]
    assert fee["tag_ownership"]["status"] == "unattributed"
    assert (
        _row(markdown, "`row:6`", "### Allocation by Line")[3] == "Not allocated: owner unresolved"
    )

    (basis,) = document["allocation"]["bases"]
    assert basis["usable"] is False
    assert basis["weights"] == []
    assert basis["owned_weight"] is None and basis["total_weight"] is None
    assert document["allocation"]["by_owner"] == []
    assert _value(document["allocation"]["allocated_total"]) == 0
    assert _value(document["allocation"]["unallocated_total"]) == Decimal("3.870015")

    allocation = _section(markdown, "## 6. Allocation")
    assert "No amount is allocated to any owner." in allocation
    assert "**Blocked lines were not split.**" in markdown
    assert "**Blocked.** No weights were built" in markdown
    assert "Allocated except the ownerless share" not in markdown


def test_ownerless_weight_with_zero_unallocated_money_is_explained(scenario):
    # Large-output is billed one micro-dollar. Its quotas are 0.7, 0.25 and 0.05 units, all
    # floored to zero, and the single unit goes to the largest remainder, contract-analyzer.
    # The ownerless weight was present, but this line leaves nothing unallocated.
    _replace_text(scenario, FINAL_CSV, ",0.8400150000,", ",0.0000010000,")

    _, document, markdown = _reports(scenario)

    lines = _lines_by_locator(document)
    line = lines["row:5"]
    assert [(s["owner_id"], Decimal(s["amount"])) for s in line["shares"]] == [
        ("contract-analyzer", Decimal("0.000001")),
        ("support-assistant", 0),
    ]
    assert _value(line["unallocated_amount"]) == 0
    assert line["unallocated_reasons"] == ["unattributed_usage"]
    assert line["outcome"] == "ownerless_share_unallocated"
    assert line["ownerless_weight_without_unallocated_amount"] is True
    assert all(
        not other["ownerless_weight_without_unallocated_amount"]
        for locator, other in lines.items()
        if locator != "row:5"
    )

    row = _row(markdown, "`row:5`", "### Allocation by Line")
    assert row[4] == "0.000001"  # the nonzero amount is not displayed as zero
    assert "`contract-analyzer` 0.000001" in row[5]
    assert row[6] == "0.00"
    assert row[7] == "`unattributed_usage`"
    reasons = _section(markdown, "### Unallocated Reasons")
    assert "On line(s) `row:5`, ownerless usage carried weight in the pooled basis" in reasons
    assert "It is not an amount." in reasons
    # The reasons table counts lines and gives meanings, never a dollar amount per reason.
    assert "| Reason | Lines | Meaning |" in reasons


def test_offsetting_unclassified_charges_stay_visible_with_their_signs(scenario):
    # The fee and the credit get a native type the charge-type table does not know, so both
    # map to `other` and are unclassified. The credit becomes -0.75, so the two offset.
    _replace_text(
        scenario, FINAL_CSV, ",Fee,2026-10-01T00:00:00Z,", ",MysteryCharge,2026-10-01T00:00:00Z,"
    )
    _replace_text(
        scenario, FINAL_CSV, ",Credit,2026-10-01T00:00:00Z,", ",MysteryCharge,2026-10-01T00:00:00Z,"
    )
    _replace_text(scenario, FINAL_CSV, ",-1.0000000000,", ",-0.7500000000,")

    _, document, markdown = _reports(scenario)

    bridge = document["financial"]["bridge"]
    assert bridge["identified_charges"] == []
    assert _value(bridge["identified_amount"]) == 0
    assert [(c["locator"], Decimal(c["net_amount"])) for c in bridge["unclassified_charges"]] == [
        ("row:6", Decimal("0.75")),
        ("row:7", Decimal("-0.75")),
    ]
    assert _value(bridge["unclassified_amount"]) == 0
    # Total 4.120015 + 0.75 - 0.75 = 4.120015; total difference 0.120015; nothing identified,
    # so the whole difference is residual.
    assert _value(bridge["total_difference"]) == Decimal("0.120015")
    assert _value(bridge["residual_amount"]) == Decimal("0.120015")
    assert "unclassified_charges" in document["review"]["reasons"]

    bridge_text = _section(markdown, "### Cost Bridge")
    assert "Unclassified charges (2 lines)" in bridge_text
    rows = [
        _cells(line)
        for line in bridge_text.splitlines()
        if line.startswith("|") and "**Unclassified**" in line
    ]
    assert [Decimal(cells[-1]) for cells in rows] == [Decimal("0.75"), Decimal("-0.75")]
    # Both fall to the default rule and stay unallocated with their signs.
    lines = _lines_by_locator(document)
    assert _value(lines["row:7"]["unallocated_amount"]) == Decimal("-0.75")
    assert _row(markdown, "`row:7`", "### Allocation by Line")[6] == "-0.75"


def test_offsetting_unallocated_lines_are_not_reported_as_fully_allocated(scenario):
    # In the demo the unallocated lines other than the credit hold 0.206001 (the ownerless
    # pooled shares and the untagged fee). A credit of -0.206001 offsets them exactly, so the
    # net unallocated total is zero while several lines still carry unallocated money.
    _replace_text(scenario, FINAL_CSV, ",-1.0000000000,", ",-0.2060010000,")

    _, document, markdown = _reports(scenario)

    allocation = document["allocation"]
    assert _value(allocation["unallocated_total"]) == 0
    carrying = {
        line["source"]["locator"]: _value(line["unallocated_amount"])
        for line in allocation["lines"]
        if _value(line["unallocated_amount"]) != 0
    }
    assert carrying["row:7"] == Decimal("-0.206001")
    assert len(carrying) > 1
    assert sum(carrying.values()) == 0
    assert document["flags"]["every_line_fully_allocated"] is False
    assert all(
        line["unallocated_reasons"]
        for line in allocation["lines"]
        if line["source"]["locator"] in carrying
    )

    assert "not every line is fully allocated" in _row(markdown, "Allocation", "## Summary")[1]
    assert "Not every billing line is fully allocated (section 6)." in markdown
    assert "Every line is fully allocated." not in markdown
    reasons = _section(markdown, "### Unallocated Reasons")
    assert "| Reason | Lines | Meaning |" in reasons
    assert _row(markdown, "Unallocated", "## 6. Allocation")[1] == "0.00"


def test_negative_amounts_keep_their_sign_in_both_formats(demo_json, demo_md):
    bridge = demo_json["financial"]["bridge"]
    assert _value(bridge["total_difference"]) == Decimal("-0.129985")
    assert _value(bridge["identified_amount"]) == Decimal("-0.25")
    assert Decimal(
        _row(demo_md, "Total difference (bill minus estimate)", "### Cost Bridge")[1]
    ) == (Decimal("-0.129985"))
    assert _row(demo_md, "`row:7`", "### Active Bill Lines")[-1] == "-1.00"
    assert "The unallocated total is negative" in demo_md


# --- Determinism and safety ---------------------------------------------------------------


def test_rendering_is_repeatable_and_independent_of_the_decimal_context(demo, demo_md):
    text = render_json_report(demo)
    assert render_json_report(demo) == text
    with localcontext(Context(prec=1, rounding=ROUND_UP)):
        assert render_json_report(demo) == text
        assert render_markdown_report(demo) == demo_md
        rerun = run_scenario(demo_scenario_directory())
    assert render_json_report(rerun) == text
    assert render_markdown_report(rerun) == demo_md


def test_reports_do_not_depend_on_the_scenario_location(tmp_path, demo):
    for name in ("one", "two/deeper"):
        with as_file(demo_scenario_directory()) as source:
            shutil.copytree(source, tmp_path / name)
    first = run_scenario(tmp_path / "one")
    second = run_scenario(tmp_path / "two/deeper")
    assert render_json_report(first) == render_json_report(second) == render_json_report(demo)
    assert render_markdown_report(first) == render_markdown_report(demo)
    assert str(tmp_path) not in render_json_report(first)
    assert str(tmp_path) not in render_markdown_report(first)


def test_rendering_leaves_the_result_unchanged(demo):
    before = copy.deepcopy(demo)
    document = build_report(demo)
    render_markdown(document)
    render_json_report(demo)
    assert demo == before
    # The document holds no reference into the result.
    document["allocation"]["lines"].clear()
    document["requests"][0]["ownership"]["mapping_ids"].append("changed")
    assert demo == before
    assert build_report(demo) != document


def test_source_text_cannot_break_markdown_structure(demo):
    hostile = "Pipe | here\n# Injected heading\r\n<script>x</script> *b* _i_ [l](u) `c` ~s~ & #"
    first = demo.ownership[0]
    result = replace(
        demo,
        scenario=replace(demo.scenario, description=hostile, scenario_id="demo|id`x"),
        ownership=(
            replace(first, resolution=replace(first.resolution, explanation=hostile)),
            *demo.ownership[1:],
        ),
    )

    document = build_report(result)
    assert document["scenario"]["description"] == hostile  # JSON keeps the text exactly
    markdown = render_markdown(document)

    headings = [line for line in markdown.splitlines() if line.startswith("#")]
    assert all("Injected" not in line for line in headings)
    assert "<script>" not in markdown
    assert r"\<script\>" in markdown
    assert r"demo\|id\`x" in markdown
    assert r"Pipe \| here \# Injected heading" in markdown

    # Every table row has as many unescaped cell separators as its header.
    table: list[str] = []
    for line in [*markdown.splitlines(), ""]:
        if line.startswith("|"):
            table.append(line)
            continue
        if table:
            widths = {len(re.findall(r"(?<!\\)\|", row)) for row in table}
            assert len(widths) == 1, table
            table = []
