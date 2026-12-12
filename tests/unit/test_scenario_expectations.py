"""Guard the example scenarios' files and the transcription of their hand-calculated answers.

Like the demo's guard, these tests import nothing from the application. They check that each
scenario's expected figures appear in its worksheet, agree with each other, and agree with
the scenario's own rate card, logs and bills, so that the end-to-end tests compare the program
with expectations that are internally sound.
"""

import csv
import gzip
import io
import itertools
import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
SCENARIOS = REPOSITORY / "examples" / "scenarios"
EXPECTED = REPOSITORY / "tests" / "expected" / "scenarios"
NAMES = sorted(path.stem for path in EXPECTED.glob("*.json"))
DECIMAL_TEXT = re.compile(r"-?\d+(?:\.\d+)?")
DELIVERED = "aws-cur2-bedrock/2026-11"
GATEWAY_PAYLOADS = "litellm-standard-logging-payload/1.111.1"


def _reject_float(text: str) -> None:
    raise ValueError(f"floating-point JSON value {text!r}")


def _json(text: str) -> dict:
    return json.loads(text, parse_float=_reject_float)


def _amount(value: str) -> Decimal:
    assert isinstance(value, str) and DECIMAL_TEXT.fullmatch(value), value
    return Decimal(value)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Scenario:
    def __init__(self, name: str) -> None:
        self.name = name
        self.directory = SCENARIOS / name
        self.expected = _json((EXPECTED / f"{name}.json").read_text(encoding="utf-8"))
        self.worksheet = (EXPECTED / f"{name}.md").read_text(encoding="utf-8")
        self.manifest = _json((self.directory / "scenario.json").read_text(encoding="utf-8"))

    def reference(self, kind: str) -> dict:
        path = self.directory / self.manifest["reference"][kind]
        return _json(path.read_text(encoding="utf-8"))

    def line(self, place: dict) -> str:
        kind, number = place["locator"].split(":")
        assert kind == "line"
        return self.text(place["file"]).splitlines()[int(number) - 1]

    def usage_profile(self, relative: str) -> str:
        (profile,) = (
            row["profile"] for row in self.manifest["usage_sources"] if relative in row["files"]
        )
        return profile

    def text(self, relative: str) -> str:
        """A file's text, decompressed when it is a delivered gzip chunk."""
        data = (self.directory / relative).read_bytes()
        if relative.endswith(".gz"):
            data = gzip.decompress(data)
        return data.decode("utf-8")

    def rows(self, relative: str) -> list[dict[str, str]]:
        return list(csv.DictReader(io.StringIO(self.text(relative))))

    def row(self, place: dict) -> dict[str, str]:
        kind, number = place["locator"].split(":")
        assert kind == "row"
        return self.rows(place["file"])[int(number) - 1]

    def revision_files(self, revision: dict) -> list[str]:
        """A billing revision's data files: one file in v1, a list of chunks in v2."""
        if "file" in revision:
            return [revision["file"]]
        return [entry["path"] for entry in revision["files"]]

    def revision_of(self, relative: str) -> dict:
        (revision,) = (
            row
            for row in self.manifest["billing_revisions"]
            if relative in self.revision_files(row)
        )
        return revision

    @property
    def delivery_manifests(self) -> set[str]:
        return {
            row["delivery_manifest"]
            for row in self.manifest["billing_revisions"]
            if row.get("delivery_manifest") is not None
        }


@pytest.fixture(params=NAMES)
def scenario(request) -> Scenario:
    return Scenario(request.param)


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


# --- The files themselves ------------------------------------------------------------------


def test_each_scenario_is_self_contained_synthetic_and_free_of_floats(scenario):
    manifest = scenario.manifest
    assert manifest["scenario_id"] == scenario.name == scenario.expected["scenario_id"]
    assert manifest["synthetic"] is True
    assert scenario.expected["scenario"] == f"examples/scenarios/{scenario.name}"

    declared = {
        "scenario.json",
        *manifest["reference"].values(),
        *(name for source in manifest["usage_sources"] for name in source["files"]),
        *(
            path
            for revision in manifest["billing_revisions"]
            for path in scenario.revision_files(revision)
        ),
        *scenario.delivery_manifests,
    }
    present = {
        path.relative_to(scenario.directory).as_posix()
        for path in scenario.directory.rglob("*")
        if path.is_file()
    }
    assert present == declared

    unreadable = {
        (row["file"], row["locator"])
        for row in scenario.expected["evidence"]["relevant_rejections"].values()
        if row["reason"] == "unreadable_record"
    }
    for relative in sorted(declared):
        text = scenario.text(relative)
        if relative in scenario.delivery_manifests:
            # An AWS manifest has no synthetic marker; the scenario manifest declares it.
            _json(text)
        elif relative.endswith(".json"):
            assert _json(text)["synthetic"] is True, relative
        elif relative.endswith((".jsonl", ".jsonl.gz")):
            # LiteLLM writes its timings and cost estimate as JSON fractions, by design.
            read = json.loads if scenario.usage_profile(relative) == GATEWAY_PAYLOADS else _json
            for number, line in enumerate(text.splitlines(), start=1):
                if (relative, f"line:{number}") not in unreadable:
                    read(line)


def test_every_expected_number_appears_in_the_worksheet(scenario):
    written = {
        Decimal(token) for token in DECIMAL_TEXT.findall(scenario.worksheet.replace(",", ""))
    }
    missing = [path for path, value in _numeric_leaves(scenario.expected) if value not in written]
    assert missing == []


# --- Pricing -------------------------------------------------------------------------------


def test_request_estimates_follow_the_rate_card(scenario):
    rates = scenario.reference("rate_card")["rates"]
    by_id = {rate["rate_card_id"]: rate for rate in rates}

    for name, request in scenario.expected["requests"].items():
        event_time = _time(request["event_time"])
        estimate = request["estimate"]
        total = Decimal(0)

        for metric, component in estimate["components"].items():
            in_force = [
                rate
                for rate in rates
                if rate["canonical_model_id"] == request["canonical_model_id"]
                and rate["pricing_metric"] == metric
                and _time(rate["effective_from"]) <= event_time
                and (rate["effective_to"] is None or event_time < _time(rate["effective_to"]))
            ]
            if component["status"] == "missing_rate":
                assert in_force == [], (name, metric)
                assert component["rate_card_id"] is None and component["amount"] is None
                continue

            assert component["status"] == "priced", (name, metric)
            assert in_force == [by_id[component["rate_card_id"]]], (name, metric)
            rate = in_force[0]
            amount = (
                Decimal(request[metric])
                * _amount(rate["unit_price"])
                / _amount(rate["unit_quantity"])
            )
            assert amount == _amount(component["amount"]), (name, metric)
            total += amount

        if estimate["status"] == "priced":
            assert total == _amount(estimate["total"]), name
        else:
            assert estimate["status"] == "incomplete" and estimate["total"] is None, name

    statuses = [request["estimate"]["status"] for request in scenario.expected["requests"].values()]
    assert statuses.count("priced") == scenario.expected["estimates"]["priced_requests"]
    assert statuses.count("incomplete") == scenario.expected["estimates"]["incomplete_requests"]


def test_the_period_estimate_exists_only_when_the_period_is_compared(scenario):
    expected = scenario.expected
    period = expected["financial"]["period"]
    estimate = expected["estimates"]["estimated_usage_cost"]
    assert period["estimated_usage_cost"] == estimate

    if period["status"] == "compared":
        total = sum(
            (_amount(r["estimate"]["total"]) for r in expected["requests"].values()), Decimal(0)
        )
        assert _amount(estimate) == total
    else:
        assert estimate is None and period["comparison"] is None
        assert expected["financial"]["comparison_available"] is False


# --- Billing -------------------------------------------------------------------------------


def test_billing_lines_match_their_rows_and_totals(scenario):
    billing = scenario.expected["billing"]
    usage = total = Decimal(0)

    for key, line in billing["lines"].items():
        row = scenario.row(line)
        assert row["line_item_line_item_type"] == line["line_item_type"], key
        if scenario.revision_of(line["file"])["profile"] == DELIVERED:
            # A delivered export with the net-cost column bills each line at its net cell.
            assert _amount(row["line_item_net_unblended_cost"]) == _amount(line["net_amount"]), key
        else:
            assert _amount(row["line_item_unblended_cost"]) == _amount(line["net_amount"]), key
            assert row["line_item_net_unblended_cost"] == "", key
        if line["usage_quantity"] is None:
            assert row["line_item_usage_amount"] == "", key
        else:
            assert row["line_item_usage_amount"] == line["usage_quantity"], key
        invoiced = row["bill_invoice_id"] != ""
        assert (line["billing_status"] != "provisional") is invoiced, key

        total += _amount(line["net_amount"])
        if line["charge_type"] == "variable_usage":
            usage += _amount(line["net_amount"])

    assert usage == _amount(billing["actual_usage_cost"])
    assert total == _amount(billing["actual_total_cost"])
    active = billing["revisions"][billing["active_revision"]]
    assert active["active"] is True
    assert sum(active["line_statuses"].values()) == len(billing["lines"])


def test_the_revision_chain_follows_the_manifest(scenario):
    declared = {row["revision_id"]: row for row in scenario.manifest["billing_revisions"]}
    revisions = scenario.expected["billing"]["revisions"]
    assert sorted(revisions) == sorted(declared)

    order = [next(r for r, row in declared.items() if row["supersedes"] is None)]
    while successors := [r for r, row in declared.items() if row["supersedes"] == order[-1]]:
        (successor,) = successors
        order.append(successor)
    assert [revisions[r]["chain_position"] for r in order] == list(range(1, len(order) + 1))
    if "revision_chain_order" in scenario.expected:
        assert scenario.expected["revision_chain_order"] == order

    for before, after in itertools.pairwise(order):
        assert revisions[before]["superseded_by"] == after
        assert revisions[after]["previous_revision"] == before
    assert scenario.expected["billing"]["active_revision"] == order[-1]


# --- Comparison, bridge and allocation -----------------------------------------------------


def test_comparison_and_bridge_balance(scenario):
    financial = scenario.expected["financial"]
    period, bridge = financial["period"], financial["bridge"]
    lines = scenario.expected["billing"]["lines"]
    usage = _amount(period["actual_usage_cost"])
    total = _amount(period["actual_total_cost"])

    identified = sum(
        (_amount(lines[k]["net_amount"]) for k in bridge["identified_lines"]), Decimal(0)
    )
    unclassified = sum(
        (_amount(lines[k]["net_amount"]) for k in bridge["unclassified_lines"]), Decimal(0)
    )
    assert identified == _amount(bridge["identified_amount"])
    assert unclassified == _amount(bridge["unclassified_amount"])
    assert usage + identified + unclassified == total

    if period["comparison"] is None:
        for key in (
            "usage_difference",
            "total_difference",
            "residual_amount",
            "usage_within_tolerance",
        ):
            assert bridge[key] is None, key
        return

    estimate = _amount(period["estimated_usage_cost"])
    variance = _amount(period["comparison"]["variance_amount"])
    assert variance == usage - estimate
    assert _amount(period["comparison"]["variance_percent"]) == variance * 100 / estimate
    tolerances = scenario.manifest["pricing"]
    within = abs(variance) <= _amount(tolerances["absolute_tolerance"]) or abs(variance) <= (
        estimate * _amount(tolerances["relative_tolerance"])
    )
    assert period["comparison"]["status"] == ("matched" if within else "variance")
    assert bridge["usage_within_tolerance"] is within
    assert _amount(bridge["usage_difference"]) == variance
    assert _amount(bridge["total_difference"]) == total - estimate
    assert _amount(bridge["residual_amount"]) == total - estimate - identified


def test_pooled_weights_are_the_owners_estimates(scenario):
    expected = scenario.expected
    basis = expected["allocation"]["basis"]
    if not basis["usable"]:
        assert basis["owner_weights"] == {} and basis["total_weight"] is None
        return

    owned: dict[str, Decimal] = {}
    ownerless = {"unattributed": Decimal(0), "conflict": Decimal(0)}
    for request in expected["requests"].values():
        weight = _amount(request["estimate"]["total"])
        ownership = request["ownership"]
        if ownership["status"] == "attributed":
            owner = ownership["application_id"]
            owned[owner] = owned.get(owner, Decimal(0)) + weight
        else:
            ownerless[ownership["status"]] += weight

    assert {k: _amount(v) for k, v in basis["owner_weights"].items()} == owned
    assert _amount(basis["unattributed_weight"]) == ownerless["unattributed"]
    assert _amount(basis["conflict_weight"]) == ownerless["conflict"]
    assert _amount(basis["total_weight"]) == sum(owned.values(), Decimal(0)) + sum(
        ownerless.values(), Decimal(0)
    )


def test_allocation_conserves_every_line_and_the_bill(scenario):
    expected = scenario.expected
    allocation = expected["allocation"]
    basis = allocation["basis"]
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
        if line["outcome"] in ("allocated", "ownerless_share_unallocated"):
            # Every split here is exact, so each share is the amount times its weight.
            total = _amount(basis["total_weight"])
            for owner, value in shares.items():
                assert value == amount * _amount(basis["owner_weights"][owner]) / total, key

        for owner, value in shares.items():
            owners[owner] = owners.get(owner, Decimal(0)) + value
        unallocated += rest

    for owner, figures in allocation["by_owner"].items():
        direct, weighted = _amount(figures["direct"]), _amount(figures["usage_weighted"])
        assert direct + weighted == _amount(figures["total"]) == owners[owner], owner
    assert sorted(allocation["by_owner"]) == sorted(owners)

    allocated = sum(owners.values(), Decimal(0))
    assert allocated == _amount(allocation["allocated_total"])
    assert unallocated == _amount(allocation["unallocated_total"])
    assert allocated + unallocated == _amount(allocation["total_amount"])
    assert _amount(allocation["total_amount"]) == _amount(expected["billing"]["actual_total_cost"])


# --- Source references ---------------------------------------------------------------------


def test_source_references_point_at_the_claimed_records(scenario):
    expected = scenario.expected
    start = _time(scenario.manifest["scope"]["billing_period_start"])
    end = _time(scenario.manifest["scope"]["billing_period_end"])

    for name, request in expected["requests"].items():
        provider = _json(scenario.line(request["provider_record"]))
        assert provider["requestId"] == request["provider_request_id"], name
        assert provider["timestamp"] == request["event_time"], name
        assert provider["input"]["inputTokenCount"] == request["input_tokens"], name
        assert provider["output"]["outputTokenCount"] == request["output_tokens"], name

        if request["gateway_record"] is not None:
            place = request["gateway_record"]
            others = {d["field"]: d["other"] for d in request.get("differences", [])}
            output = others.get("output_tokens", request["output_tokens"])
            if scenario.usage_profile(place["file"]) == GATEWAY_PAYLOADS:
                payload = json.loads(scenario.line(place))["standard_logging_object"]
                headers = payload["hidden_params"]["additional_headers"]
                assert payload["status"] == "success", name
                assert headers["llm_provider-x-amzn-requestid"] == request["provider_request_id"]
                assert payload["completion_tokens"] == output, name
                details = payload["metadata"]["usage_object"]["prompt_tokens_details"]
                assert details["text_tokens"] == request["input_tokens"], name
            else:
                gateway = _json(scenario.line(place))
                assert gateway["provider_request_id"] == request["provider_request_id"], name
                assert gateway["usage"]["completion_tokens"] == output, name

    for replay in expected["evidence"]["replays"].values():
        assert scenario.line(replay["kept"]) == scenario.line(replay["replay"])

    for excluded in expected["evidence"]["excluded"].values():
        if excluded["reason"] == "other_service":
            assert scenario.row(excluded)["line_item_product_code"] != "AmazonBedrock"
            continue
        if excluded["reason"] == "stopped_before_dispatch":
            payload = json.loads(scenario.line(excluded))["standard_logging_object"]
            error = payload["error_information"]
            assert payload["status"] == "failure" and payload["api_base"] == ""
            assert (error["error_class"], error["error_code"]) == (
                "ModelAccessDeniedProxyException",
                "403",
            )
            assert not error["error_provider_request_id"]
            continue
        assert excluded["reason"] == "outside_billing_period"
        moment = _time(_json(scenario.line(excluded))["timestamp"])
        assert not start <= moment < end

    for rejected in expected["evidence"]["relevant_rejections"].values():
        assert rejected["reason"] == "unreadable_record"
        with pytest.raises(json.JSONDecodeError):
            json.loads(scenario.line(rejected))


# --- Delivered executions ------------------------------------------------------------------


def _delivered(scenario: Scenario) -> list[dict]:
    return [r for r in scenario.manifest["billing_revisions"] if r["profile"] == DELIVERED]


def test_v2_manifests_use_the_v2_expectations_format(scenario):
    v2 = scenario.manifest["manifest_version"] == "scenario-manifest/v2"
    assert scenario.expected["format"] == (
        "scenario-expectations/v2" if v2 else "scenario-expectations/v1"
    )
    # Only a v2 manifest can declare a delivered CUR revision or a gateway payload source.
    if _delivered(scenario) or any(
        row["profile"] == GATEWAY_PAYLOADS for row in scenario.manifest["usage_sources"]
    ):
        assert v2


def test_each_delivery_manifest_describes_its_declared_chunks(scenario):
    expected = scenario.expected["billing"]["revisions"]
    for revision in _delivered(scenario):
        aws = _json(scenario.text(revision["delivery_manifest"]))
        uris = [entry["uri"] for entry in revision["files"]]
        records = [row for path in scenario.revision_files(revision) for row in scenario.rows(path)]
        headers = {
            tuple(next(csv.reader(io.StringIO(scenario.text(path)))))
            for path in scenario.revision_files(revision)
        }

        assert aws["executionId"] == revision["source_version"]
        assert sorted(aws["dataFiles"]) == sorted(uris)
        assert all(
            "/BILLING_PERIOD=" + scenario.manifest["scope"]["billing_period_start"][:7] + "/" in uri
            for uri in uris
        )
        assert headers == {tuple(column["name"] for column in aws["columns"])}
        assert aws["additionalInfo"]["rowCount"] == len(records)

        claim = expected[revision["revision_id"]]
        assert claim["delivery"]["execution_id"] == aws["executionId"]
        assert claim["delivery"]["declared_row_count"] == aws["additionalInfo"]["rowCount"]
        assert claim["delivery"]["counted_rows"] == len(records) == claim["records"]
        assert all(claim["delivery"]["checks"].values())
        assert claim["delivery_rejections"] == 0
        net = "line_item_net_unblended_cost" in headers.pop()
        assert claim["cost_basis"] == ("net_unblended_cost" if net else "unblended_cost")
        assert claim["line_identity"] == "source_row"


def test_replaced_rows_and_compared_charges_follow_the_chunks(scenario):
    expected = scenario.expected["billing"]["revisions"]
    declared = {r["revision_id"]: r for r in _delivered(scenario)}
    for revision_id, claim in expected.items():
        if revision_id not in declared:
            continue
        previous = claim["previous_revision"]
        if previous is None:
            assert claim["replaced_source_rows"] == [] and claim["charge_comparison"] is None
            continue

        # Every in-scope row of the replaced bill is a replaced source row.
        in_scope = [
            {"file": path, "locator": f"row:{number}"}
            for path in scenario.revision_files(declared[previous])
            for number, row in enumerate(scenario.rows(path), start=1)
            if row["line_item_product_code"] == "AmazonBedrock"
        ]
        assert claim["replaced_source_rows"] == in_scope

        def amounts(revision: dict) -> dict[str, list[Decimal]]:
            grouped: dict[str, list[Decimal]] = {}
            for path in scenario.revision_files(revision):
                for row in scenario.rows(path):
                    if row["line_item_product_code"] == "AmazonBedrock":
                        grouped.setdefault(row["line_item_usage_type"], []).append(
                            _amount(row["line_item_net_unblended_cost"])
                        )
            return grouped

        before, after = amounts(declared[previous]), amounts(declared[revision_id])
        for charge in claim["charge_comparison"]:
            usage_type = charge["usage_type"]
            assert [_amount(a) for a in charge["previous_amounts"]] == before.get(usage_type, [])
            assert [_amount(a) for a in charge["amounts"]] == after.get(usage_type, [])
            status = (
                "in_both"
                if charge["previous_amounts"] and charge["amounts"]
                else "only_in_previous"
                if charge["previous_amounts"]
                else "only_in_this"
            )
            assert charge["status"] == status
            assert charge["same_amounts"] == (
                sorted(before[usage_type]) == sorted(after[usage_type])
                if status == "in_both"
                else None
            )
        assert sorted(c["usage_type"] for c in claim["charge_comparison"]) == sorted(
            {*before, *after}
        )
