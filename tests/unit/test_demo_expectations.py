"""Guard the demo scenario's files and the transcription of its hand-calculated answers.

These tests deliberately import nothing from the financial core. They check that the
expected figures agree with the worksheet, with each other and with the source files,
so that the application is tested against expectations that are internally sound.
"""

import csv
import io
import json
import re
from datetime import datetime
from decimal import Decimal
from importlib.resources import files
from pathlib import Path

import pytest

EXPECTED_DIR = Path(__file__).resolve().parents[1] / "expected"
DEMO = files("ai_cost_intelligence") / "demo_data"
DECIMAL_TEXT = re.compile(r"-?\d+(?:\.\d+)?")


def _reject_float(text: str) -> None:
    raise ValueError(f"floating-point JSON value {text!r}")


def _json(text: str) -> dict:
    return json.loads(text, parse_float=_reject_float)


def _resource(relative: str):
    resource = DEMO
    for part in relative.split("/"):
        resource = resource / part
    return resource


def _lines(relative: str) -> list[str]:
    return _resource(relative).read_text(encoding="utf-8").splitlines()


def _record(reference: dict) -> str:
    kind, number = reference["locator"].split(":")
    assert kind == "line"
    return _lines(reference["file"])[int(number) - 1]


def _row(relative: str, locator: str) -> dict[str, str]:
    kind, number = locator.split(":")
    assert kind == "row"
    text = _resource(relative).read_text(encoding="utf-8")
    return list(csv.DictReader(io.StringIO(text)))[int(number) - 1]


def _amount(value: str) -> Decimal:
    assert isinstance(value, str) and DECIMAL_TEXT.fullmatch(value), value
    return Decimal(value)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


@pytest.fixture(scope="module")
def expected() -> dict:
    return _json((EXPECTED_DIR / "demo.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def manifest() -> dict:
    return _json(_resource("scenario.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def rates(manifest) -> dict[str, dict]:
    card = _json(_resource(manifest["reference"]["rate_card"]).read_text(encoding="utf-8"))
    return {rate["rate_card_id"]: rate for rate in card["rates"]}


def _numeric_leaves(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _numeric_leaves(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _numeric_leaves(value, f"{path}[{index}]")
    elif isinstance(node, bool) or node is None:
        return
    elif isinstance(node, int) or (isinstance(node, str) and DECIMAL_TEXT.fullmatch(node)):
        yield path, Decimal(node)


def test_demo_files_are_packaged_and_contain_no_floats(manifest):
    referenced = [
        *manifest["reference"].values(),
        *(name for source in manifest["usage_sources"] for name in source["files"]),
        *(revision["file"] for revision in manifest["billing_revisions"]),
    ]

    for relative in referenced:
        assert _resource(relative).is_file(), relative
        if relative.endswith(".json"):
            _json(_resource(relative).read_text(encoding="utf-8"))
        elif relative.endswith(".jsonl"):
            for line in _lines(relative):
                _json(line)

    assert manifest["synthetic"] is True


def test_every_expected_number_appears_in_the_worksheet(expected):
    worksheet = (EXPECTED_DIR / expected["worksheet"].split("/")[-1]).read_text(encoding="utf-8")
    written = {Decimal(token) for token in DECIMAL_TEXT.findall(worksheet.replace(",", ""))}

    missing = [path for path, value in _numeric_leaves(expected) if value not in written]
    assert missing == []


def test_request_estimates_follow_the_rate_card(expected, rates):
    for name, request in expected["requests"].items():
        event_time = _time(request["event_time"])
        components = Decimal(0)

        for metric in ("input", "output"):
            rate = rates[request[f"{metric}_rate_id"]]
            assert rate["canonical_model_id"] == request["canonical_model_id"], name
            assert rate["pricing_metric"] == f"{metric}_tokens", name
            assert _time(rate["effective_from"]) <= event_time, name
            assert rate["effective_to"] is None or event_time < _time(rate["effective_to"]), name

            amount = (
                Decimal(request[f"{metric}_tokens"])
                * _amount(rate["unit_price"])
                / _amount(rate["unit_quantity"])
            )
            assert amount == _amount(request[f"{metric}_amount"]), (name, metric)
            components += amount

        assert components == _amount(request["estimate_total"]), name


def test_estimates_and_owner_weights_sum_consistently(expected):
    requests = expected["requests"].values()
    total = sum((_amount(request["estimate_total"]) for request in requests), Decimal(0))
    assert total == _amount(expected["estimates"]["estimated_usage_cost"])
    assert total == _amount(expected["period"]["estimated_cost"])

    by_owner: dict[str, Decimal] = {}
    for request in requests:
        owner = request["owner"] or "unowned"
        by_owner[owner] = by_owner.get(owner, Decimal(0)) + _amount(request["estimate_total"])

    weights = {
        owner: _amount(value) for owner, value in expected["allocation"]["usage_weights"].items()
    }
    assert weights == by_owner

    attribution = expected["attribution"]
    owned = {owner: _amount(value) for owner, value in attribution["estimate_by_owner"].items()}
    assert owned == {owner: value for owner, value in by_owner.items() if owner != "unowned"}
    assert _amount(attribution["unattributed_estimate"]) == by_owner["unowned"]


def test_billing_totals_match_the_line_amounts(expected):
    billing = expected["billing"]
    lines = billing["lines"].values()

    usage = sum(
        (_amount(line["net_amount"]) for line in lines if line["charge_type"] == "variable_usage"),
        Decimal(0),
    )
    total = sum((_amount(line["net_amount"]) for line in lines), Decimal(0))

    by_type: dict[str, Decimal] = {}
    for line in lines:
        by_type[line["charge_type"]] = by_type.get(line["charge_type"], Decimal(0)) + _amount(
            line["net_amount"]
        )

    assert (
        usage
        == _amount(billing["actual_usage_cost"])
        == _amount(expected["period"]["actual_usage_cost"])
    )
    assert (
        total
        == _amount(billing["actual_total_cost"])
        == _amount(expected["period"]["actual_total_cost"])
    )
    assert total == _amount(billing["revisions"][billing["active_revision"]]["total"])
    assert by_type == {kind: _amount(value) for kind, value in billing["charges_by_type"].items()}


def test_comparison_and_bridge_balance(expected):
    period = expected["period"]
    bridge = expected["bridge"]
    lines = expected["billing"]["lines"]

    estimate = _amount(period["estimated_cost"])
    usage = _amount(period["actual_usage_cost"])
    total = _amount(period["actual_total_cost"])
    variance = _amount(period["variance_amount"])

    assert variance == usage - estimate
    assert _amount(period["variance_percent"]) == variance * 100 / estimate
    outside = abs(variance) > _amount(period["absolute_tolerance"]) and abs(variance) > (
        estimate * _amount(period["relative_tolerance"])
    )
    assert period["comparison_status"] == ("variance" if outside else "matched")

    identified = sum(
        (_amount(lines[key]["net_amount"]) for key in bridge["identified_lines"]), Decimal(0)
    )
    unclassified = sum(
        (_amount(lines[key]["net_amount"]) for key in bridge["unclassified_lines"]), Decimal(0)
    )
    assert identified == _amount(bridge["identified_amount"])
    assert unclassified == _amount(bridge["unclassified_amount"])
    assert _amount(bridge["usage_difference"]) == variance
    assert _amount(bridge["total_difference"]) == total - estimate
    assert _amount(bridge["residual_amount"]) == total - estimate - identified
    assert total - estimate == identified + unclassified + variance


def test_allocation_conserves_every_line_and_the_bill(expected):
    allocation = expected["allocation"]
    unit = _amount(allocation["monetary_unit"])
    owners: dict[str, Decimal] = {}
    unallocated = Decimal(0)

    for key, line in allocation["lines"].items():
        amount = _amount(expected["billing"]["lines"][key]["net_amount"])
        shares = {owner: _amount(value) for owner, value in line["shares"].items()}
        rest = _amount(line["unallocated"])

        assert sum(shares.values(), Decimal(0)) + rest == amount, key
        assert all(value % unit == 0 for value in (amount, rest, *shares.values())), key
        assert bool(line["unallocated_reasons"]) == (rest != 0), key

        for owner, value in shares.items():
            owners[owner] = owners.get(owner, Decimal(0)) + value
        unallocated += rest

    by_owner = allocation["by_owner"]
    for owner, figures in by_owner.items():
        direct, weighted = _amount(figures["direct"]), _amount(figures["usage_weighted"])
        assert direct + weighted == _amount(figures["total"]) == owners[owner], owner

    allocated = sum(owners.values(), Decimal(0))
    assert allocated == _amount(allocation["allocated_total"])
    assert unallocated == _amount(allocation["unallocated_total"])
    assert allocated + unallocated == _amount(expected["period"]["actual_total_cost"])


def test_source_references_point_at_the_claimed_records(expected):
    for name, request in expected["requests"].items():
        provider = _json(_record(request["provider_record"]))
        assert provider["requestId"] == request["provider_request_id"], name
        assert provider["timestamp"] == request["event_time"], name
        assert provider["input"]["inputTokenCount"] == request["input_tokens"], name
        assert provider["output"]["outputTokenCount"] == request["output_tokens"], name

        if request["gateway_record"] is not None:
            gateway = _json(_record(request["gateway_record"]))
            assert gateway["provider_request_id"] == request["provider_request_id"], name
            assert gateway["usage"]["prompt_tokens"] == request["input_tokens"], name
            assert gateway["usage"]["completion_tokens"] == request.get(
                "gateway_output_tokens", request["output_tokens"]
            ), name

    for replay in expected["evidence"]["replays"].values():
        assert _record(replay["kept"]) == _record(replay["replay"])

    final = expected["billing"]["active_revision"]
    final_file = next(
        revision["file"]
        for revision in _json(_resource("scenario.json").read_text(encoding="utf-8"))[
            "billing_revisions"
        ]
        if revision["revision_id"] == final
    )
    for key, line in expected["billing"]["lines"].items():
        row = _row(final_file, line["locator"])
        assert row["line_item_line_item_type"] == line["line_item_type"], key
        assert _amount(row["line_item_unblended_cost"]) == _amount(line["net_amount"]), key
        assert row["line_item_net_unblended_cost"] == "", key

    for removed in expected["billing"]["revisions"][final]["removed_lines"]:
        row = _row(removed["file"], removed["locator"])
        assert row["line_item_line_item_type"] == "Usage"
        assert row["line_item_usage_end_date"] == "2026-10-31T00:00:00Z"

    for excluded in expected["evidence"]["excluded"].values():
        if excluded["locator"].startswith("row:"):
            assert _row(excluded["file"], excluded["locator"])["line_item_product_code"] != (
                "AmazonBedrock"
            )
        else:
            _json(_record(excluded))
