"""The sandbox validation fixtures and the registry rows they predict.

Each prediction is checked against what registration itself writes: every synthetic object is
registered by the real registration code, with the in-memory reader and registry, from the
event the script reconstructs, and the script's own check must then find nothing that
differs. A change to registration that alters a row fails here before any sandbox run.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ai_cost_intelligence.ingestion.checksums import S3Checksum
from ai_cost_intelligence.ingestion.identity import object_identity
from ai_cost_intelligence.ingestion.memory import (
    FixedBudget,
    FixedClock,
    MemoryReader,
    MemoryRegistry,
    StoredObject,
)
from ai_cost_intelligence.ingestion.operations import (
    COMPLETE_DIGEST,
    REPAIR,
    OperationResult,
    handle_request,
)
from ai_cost_intelligence.ingestion.protocols import ObjectLocation
from ai_cost_intelligence.ingestion.registration import Services, Settings, register
from ai_cost_intelligence.ingestion.repair import complete_digest
from ai_cost_intelligence.ingestion.routes import load_routes
from ai_cost_intelligence.storage.attributes import item_to_wire

REPOSITORY = Path(__file__).resolve().parents[2]
EXAMPLE_ROUTES = REPOSITORY / "infra" / "terraform" / "registration" / "routes.example.json"
ACCOUNT = "111122223333"
LIMIT = 4096
"""A small digest limit, so the large object stays small here."""


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "registration_validation", REPOSITORY / "scripts" / "registration_validation.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


validation = _load_script()
HOUR = validation._hour("2026-12-24T10")


def _plan(out: Path, routes: bytes | None = None, **changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "account": ACCOUNT,
        "region": "us-east-1",
        "hour": HOUR,
        "out": out,
        "digest_limit": LIMIT,
    }
    values.update(changes)
    plan: dict[str, Any] = validation.write_fixtures(
        routes if routes is not None else EXAMPLE_ROUTES.read_bytes(), **values
    )
    return plan


class Sandbox:
    """Registration, in memory, with every synthetic object stored as S3 would hold it."""

    def __init__(self, plan: dict[str, Any], out: Path) -> None:
        self.reader = MemoryReader()
        self.registry = MemoryRegistry()
        self.services = Services(
            routes=load_routes(EXAMPLE_ROUTES.read_bytes()),
            reader=self.reader,
            registry=self.registry,
            clock=FixedClock(),
            budget=FixedBudget(),
            settings=Settings(handler_version="test", max_digest_bytes=LIMIT),
        )
        self.plan = plan
        self.versions: dict[str, str] = {}
        for number, entry in enumerate(plan["objects"]):
            if entry["file"] is None:
                continue
            version = f"version-{number:02d}"
            self.versions[entry["name"]] = version
            stored = StoredObject(
                (out / entry["file"]).read_bytes(),
                checksum=S3Checksum("SHA256", "FULL_OBJECT", entry["checksum_sha256"]),
            )
            self.reader.add(ObjectLocation(entry["bucket"], entry["key"], version), stored, ACCOUNT)

    def notify(self, name: str, version_id: str) -> dict[str, Any]:
        entry = validation.plan_entry(self.plan, name)
        event = validation.reconstructed_event(
            account=self.plan["account"],
            region=self.plan["region"],
            bucket=entry["bucket"],
            key=entry["key"],
            version_id=version_id,
        )
        register(event, self.services)
        item = self.registry.get(object_identity(entry["bucket"], entry["key"], version_id))
        assert item is not None
        return item


def _differences(rows: list[tuple[str, str, Any, Any]]) -> list[tuple[str, str, Any, Any]]:
    return [row for row in rows if row[0] == "DIFFERS"]


def test_the_fixtures_are_the_same_bytes_on_every_run(tmp_path: Path) -> None:
    first, second = _plan(tmp_path / "a"), _plan(tmp_path / "b")
    assert first == second
    files = sorted(path.name for path in (tmp_path / "a").iterdir())
    assert files == sorted(path.name for path in (tmp_path / "b").iterdir())
    for name in files:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_the_fixtures_cover_each_path_the_validation_checks(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    by_name = {entry["name"]: entry for entry in plan["objects"]}
    assert list(by_name) == [
        "evidence-small",
        "evidence-awkward-key",
        "evidence-large",
        "cur-data",
        "unrouted",
        "missing-version",
    ]
    states = {name: entry["expect"]["processing_state"] for name, entry in by_name.items()}
    assert states == {
        "evidence-small": "registered",
        "evidence-awkward-key": "registered",
        "evidence-large": "registered",
        "cur-data": "registered",
        "unrouted": "unrouted",
        "missing-version": "unreadable",
    }
    assert by_name["evidence-small"]["bucket"] == "example-evidence-bucket"
    assert by_name["cur-data"]["bucket"] == "example-cur-bucket"
    assert by_name["cur-data"]["expect"]["scope_value"] == "444455556666"
    assert by_name["evidence-large"]["size"] > LIMIT
    assert by_name["evidence-large"]["expect"]["digest_state"] == "deferred"
    assert by_name["evidence-small"]["size"] <= LIMIT
    awkward = by_name["evidence-awkward-key"]["key"]
    assert " " in awkward and "+" in awkward and "ü" in awkward
    assert by_name["missing-version"]["key"] == by_name["evidence-small"]["key"]


def test_every_predicted_row_is_the_row_registration_writes(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    for name, version in sandbox.versions.items():
        entry = validation.plan_entry(plan, name)
        rows = validation.check_item(entry, version, sandbox.notify(name, version))
        assert _differences(rows) == [], name

    # Another object's version id, for the small object's key: a version the key never had.
    missing = validation.plan_entry(plan, "missing-version")
    version = sandbox.versions["evidence-awkward-key"]
    rows = validation.check_item(missing, version, sandbox.notify("missing-version", version))
    assert _differences(rows) == []


def test_the_large_object_matches_its_prediction_once_its_digest_is_completed(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    entry = validation.plan_entry(plan, "evidence-large")
    version = sandbox.versions["evidence-large"]
    item = sandbox.notify("evidence-large", version)
    before = validation.check_item(entry, version, item, after_completion=True)
    assert {row[1] for row in _differences(before)} >= {"content_sha256", "digest_state"}

    complete_digest(item["object_id"], "sandbox-validation-1", sandbox.services)
    completed = sandbox.registry.get(item["object_id"])
    assert completed is not None
    assert _differences(validation.check_item(entry, version, completed)) != []
    after = validation.check_item(entry, version, completed, after_completion=True)
    assert _differences(after) == []


def test_the_check_names_each_field_that_differs_and_each_it_did_not_expect(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    version = sandbox.versions["evidence-small"]
    item = sandbox.notify("evidence-small", version)
    entry = validation.plan_entry(plan, "evidence-small")
    changed = dict(item, processing_state="unrouted", stray="value")
    del changed["batch_key"]
    differing = {row[1] for row in _differences(validation.check_item(entry, version, changed))}
    assert differing == {"processing_state", "stray", "batch_key"}
    # The same item under another version id is another object.
    other = validation.check_item(entry, "another-version", item)
    assert {row[1] for row in _differences(other)} == {"object_id", "version_id"}


def test_arrival_details_are_shown_and_never_compared(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    version = sandbox.versions["cur-data"]
    item = sandbox.notify("cur-data", version)
    item = dict(item, duplicate_notifications=3, discovered_at="2027-01-01T00:00:00.000000Z")
    rows = validation.check_item(validation.plan_entry(plan, "cur-data"), version, item)
    shown = {row[1] for row in rows if row[0] == "shown"}
    assert {"duplicate_notifications", "discovered_at", "handler_version"} <= shown
    assert _differences(rows) == []


def test_the_real_digest_limit_is_registrations(tmp_path: Path) -> None:
    assert validation.DIGEST_LIMIT == Settings(handler_version="x").max_digest_bytes
    assert len(validation._large(LIMIT)) > LIMIT


def test_routes_the_validation_cannot_use_are_refused(tmp_path: Path) -> None:
    routes = json.loads(EXAMPLE_ROUTES.read_text())
    with pytest.raises(validation.ValidationError, match="does not allow"):
        _plan(tmp_path, account="111122223333", routes=_without_allowed(routes))
    with pytest.raises(validation.ValidationError, match="owner"):
        _plan(tmp_path, account="999988887777")
    unrouted = json.loads(EXAMPLE_ROUTES.read_text())
    unrouted["routes"][2]["key_prefix"] = "sandbox-validation/"
    with pytest.raises(validation.ValidationError, match="must match none"):
        _plan(tmp_path, routes=json.dumps(unrouted).encode())


def _without_allowed(routes: dict[str, Any]) -> bytes:
    routes["routes"][0]["scope"]["allowed_accounts"] = ["999988887777"]
    return json.dumps(routes).encode()


def test_the_commands_print_the_key_and_event_and_check_a_get_item_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "fixtures"
    arguments = ["--account", ACCOUNT, "--region", "us-east-1", "--hour", "2026-12-24T10"]
    assert (
        validation.main(
            ["fixtures", "--routes", str(EXAMPLE_ROUTES), "--out", str(out), *arguments]
        )
        == 0
    )
    plan_file = out / "plan.json"
    plan = json.loads(plan_file.read_text())
    assert plan["digest_limit"] == validation.DIGEST_LIMIT
    capsys.readouterr()

    named = ["--plan", str(plan_file), "--name", "evidence-small", "--version-id", "v1"]
    assert validation.main(["key", *named]) == 0
    entry = validation.plan_entry(plan, "evidence-small")
    expected_id = object_identity(entry["bucket"], entry["key"], "v1")
    assert json.loads(capsys.readouterr().out) == {"object_id": {"S": expected_id}}

    assert validation.main(["event", *named]) == 0
    event = json.loads(capsys.readouterr().out)
    assert event["detail"]["object"] == {"key": entry["key"], "version-id": "v1"}
    assert event["resources"] == [f"arn:aws:s3:::{entry['bucket']}"]
    assert (event["account"], event["region"]) == (ACCOUNT, "us-east-1")

    # The same version named directly, as an operator does outside a validation.
    direct = ["--bucket", entry["bucket"], "--object-key", entry["key"], "--version-id", "v1"]
    assert validation.main(["key", *direct]) == 0
    assert json.loads(capsys.readouterr().out) == {"object_id": {"S": expected_id}}
    assert validation.main(["event", *direct, "--account", ACCOUNT, "--region", "us-east-1"]) == 0
    assert json.loads(capsys.readouterr().out) == event
    assert validation.main(["event", *direct]) == 2
    assert "missing: account, region" in capsys.readouterr().err
    assert validation.main(["key", *named[:4], *direct]) == 2
    assert "or by --bucket" in capsys.readouterr().err

    reader = MemoryReader()
    reader.add(
        ObjectLocation(entry["bucket"], entry["key"], "v1"),
        StoredObject(
            (out / entry["file"]).read_bytes(),
            checksum=S3Checksum("SHA256", "FULL_OBJECT", entry["checksum_sha256"]),
        ),
        ACCOUNT,
    )
    registry = MemoryRegistry()
    services = Services(
        load_routes(EXAMPLE_ROUTES.read_bytes()),
        reader,
        registry,
        FixedClock(),
        FixedBudget(),
        Settings(handler_version="test"),
    )
    register(event, services)
    item = registry.get(expected_id)
    assert item is not None
    answer = tmp_path / "item.json"
    answer.write_text(json.dumps({"Item": item_to_wire(item)}))
    assert validation.main(["check", *named, "--item", str(answer)]) == 0
    assert capsys.readouterr().out.endswith("evidence-small: matches the plan\n")

    answer.write_text(json.dumps({"Item": item_to_wire(dict(item, review_hold=True))}))
    assert validation.main(["check", *named, "--item", str(answer)]) == 1
    assert "1 field(s) differ" in capsys.readouterr().out

    answer.write_text("{}")
    assert validation.main(["check", *named, "--item", str(answer)]) == 1
    assert "no registration found" in capsys.readouterr().out

    assert validation.main(["key", *named[:3], "no-such-object", *named[4:]]) == 2
    assert "no object named" in capsys.readouterr().err
    assert (
        validation.main(
            [
                "fixtures",
                "--routes",
                str(EXAMPLE_ROUTES),
                "--out",
                str(out),
                *arguments[:5],
                "24 December",
            ]
        )
        == 2
    )


# What O1 and O2 expect from the operator functions, through the real request handling


def _request(sandbox: Sandbox, operation: str, request: dict[str, str]) -> OperationResult:
    logged: list[Any] = []
    return handle_request(
        request, operation, sandbox.services, start_margin_seconds=76, log=logged.append
    )


def test_o2_a_repair_of_a_missing_version_applies_nothing_so_its_id_stays_unused(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    # The awkward-key object's version id, which S3 issued, but never for the small object's key.
    version = sandbox.versions["evidence-awkward-key"]
    before = sandbox.notify("missing-version", version)
    entry = validation.plan_entry(plan, "missing-version")
    assert _differences(validation.check_item(entry, version, before)) == []
    object_id = before["object_id"]
    first = {"object_id": object_id, "operation_id": "sandbox-validation-repair-1"}

    answer = _request(sandbox, REPAIR, {**first, "reason": "sandbox validation: first reason"})
    assert (answer.outcome, answer.reason) == ("read_failed_again", "version_not_found")
    assert sandbox.registry.get(object_id) == before, "a repair that did not apply writes nothing"

    # No operation applied under the id, so the same id with another reason runs again.
    again = _request(sandbox, REPAIR, {**first, "reason": "sandbox validation: another reason"})
    assert (again.outcome, again.reason) == ("read_failed_again", "version_not_found")
    after = sandbox.registry.get(object_id)
    assert after == before and after is not None and after["repairs"] == {}

    assert _request(sandbox, REPAIR, first).outcome == "invalid_request"
    assert sandbox.registry.get(object_id) == before


def test_o1_an_id_applied_by_digest_completion_is_refused_to_a_repair(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    sandbox = Sandbox(plan, tmp_path)
    version = sandbox.versions["evidence-large"]
    object_id = sandbox.notify("evidence-large", version)["object_id"]
    request = {"object_id": object_id, "operation_id": "sandbox-validation-complete-1"}

    assert _request(sandbox, COMPLETE_DIGEST, request).outcome == "completed"
    completed = sandbox.registry.get(object_id)
    assert completed is not None
    entry = validation.plan_entry(plan, "evidence-large")
    assert (
        _differences(validation.check_item(entry, version, completed, after_completion=True)) == []
    )
    assert list(completed["repairs"]) == ["sandbox-validation-complete-1"]
    assert _request(sandbox, COMPLETE_DIGEST, request).outcome == "already_applied"

    collision = _request(sandbox, REPAIR, {**request, "reason": "sandbox validation: reused id"})
    assert (collision.outcome, collision.reason) == ("refused", "operation_id_conflict")
    assert sandbox.registry.get(object_id) == completed


# The budget stop action, resolved for the run's actual roles


ROLES = {
    "administrator": f"arn:aws:iam::{ACCOUNT}:role/sandbox/admins/registration-administrator",
    "deployer": f"arn:aws:iam::{ACCOUNT}:role/sandbox/registration-deployer",
    "operator": f"arn:aws:iam::{ACCOUNT}:role/people/registration-operator-person",
    "validation_writer": f"arn:aws:iam::{ACCOUNT}:role/registration-validation-writer",
    "execution_role": f"arn:aws:iam::{ACCOUNT}:role/service-role/registration-budget-action",
}


def _action(**changes: str) -> dict[str, Any]:
    template = json.loads(validation.BUDGET_ACTION.read_text())
    values = {**ROLES, **changes}
    action: dict[str, Any] = validation.budget_action(
        template, account=ACCOUNT, notification_address="alerts@example.com", **values
    )
    return action


def test_the_stop_action_names_the_working_roles_by_name_whatever_their_paths() -> None:
    action = _action()
    assert action["Definition"] == {
        "IamActionDefinition": {
            "PolicyArn": f"arn:aws:iam::{ACCOUNT}:policy/registration-sandbox-validation-stop",
            "Roles": [
                "registration-deployer",
                "registration-operator-person",
                "registration-validation-writer",
            ],
        }
    }
    assert action["AccountId"] == ACCOUNT
    assert action["ExecutionRoleArn"] == ROLES["execution_role"]
    assert action["Subscribers"] == [{"SubscriptionType": "EMAIL", "Address": "alerts@example.com"}]
    assert action["ActionType"] == "APPLY_IAM_POLICY"
    assert "registration-administrator" not in json.dumps(action)


@pytest.mark.parametrize("working", ["deployer", "operator", "validation_writer"])
@pytest.mark.parametrize(
    "administrator",
    [
        ROLES["administrator"],
        f"arn:aws:iam::{ACCOUNT}:role/elsewhere/registration-administrator",
        f"arn:aws:iam::{ACCOUNT}:role/sandbox/admins/Registration-Administrator",
        f"arn:aws:iam::{ACCOUNT}:role/team/REGISTRATION-ADMINISTRATOR",
    ],
    ids=["same-arn", "same-name-other-path", "other-case", "other-case-other-path"],
)
def test_an_administrator_that_is_also_a_working_role_is_refused(
    working: str, administrator: str
) -> None:
    """The same ARN, or the same role name under another path or in another case, which IAM
    treats as the same role: either way the stop action, which names roles, would deny the
    cleanup."""
    with pytest.raises(
        validation.ValidationError, match="administrator and the .* must be different"
    ):
        _action(administrator=administrator, **{working: ROLES["administrator"]})


@pytest.mark.parametrize(
    ("role", "arn", "problem"),
    [
        (
            "deployer",
            f"arn:aws:iam::{ACCOUNT}:user/registration-deployer",
            "not the ARN of an IAM role",
        ),
        (
            "operator",
            "arn:aws:iam::444455556666:role/registration-operator-person",
            "not a role in the sandbox account",
        ),
        (
            "validation_writer",
            f"arn:aws:iam::{ACCOUNT}:role/bad name",
            "not the ARN of an IAM role",
        ),
        ("execution_role", ROLES["deployer"], "must be different"),
    ],
)
def test_roles_the_stop_action_cannot_safely_name_are_refused(
    role: str, arn: str, problem: str
) -> None:
    with pytest.raises(validation.ValidationError, match=problem):
        _action(**{role: arn})


def test_the_budget_action_command_refuses_an_overlapping_administrator(
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = [
        "budget-action",
        "--account",
        ACCOUNT,
        "--deployer-role-arn",
        ROLES["deployer"],
        "--operator-role-arn",
        ROLES["operator"],
        "--validation-writer-role-arn",
        ROLES["validation_writer"],
        "--execution-role-arn",
        ROLES["execution_role"],
        "--notification-address",
        "alerts@example.com",
    ]
    assert validation.main([*arguments, "--administrator-role-arn", ROLES["administrator"]]) == 0
    assert (
        json.loads(capsys.readouterr().out)["Definition"]["IamActionDefinition"]["Roles"][0]
        == "registration-deployer"
    )
    assert validation.main([*arguments, "--administrator-role-arn", ROLES["deployer"]]) == 2
    assert "must be different roles" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("administrator", "deployer"),
    [
        (
            f"arn:aws:iam::{ACCOUNT}:role/ValidationAdmin",
            f"arn:aws:iam::{ACCOUNT}:role/team/validationadmin",
        ),
        (
            f"arn:aws:iam::{ACCOUNT}:role/ValidationAdmin",
            f"arn:aws:iam::{ACCOUNT}:role/VALIDATIONADMIN",
        ),
    ],
    ids=["case-and-path", "case-only"],
)
def test_role_names_that_differ_only_in_case_are_one_role(
    administrator: str, deployer: str
) -> None:
    with pytest.raises(
        validation.ValidationError, match="the administrator and the deployer must be different"
    ):
        _action(administrator=administrator, deployer=deployer)


@pytest.mark.parametrize("working", ["deployer", "operator", "validation_writer", "administrator"])
@pytest.mark.parametrize("path", ["", "service-role/"])
def test_an_execution_role_that_is_another_role_in_another_case_is_refused(
    working: str, path: str
) -> None:
    name = ROLES[working].rsplit("/", 1)[1].upper()
    with pytest.raises(
        validation.ValidationError,
        match="execution role .*must be different|must be different .*execution role",
    ):
        _action(execution_role=f"arn:aws:iam::{ACCOUNT}:role/{path}{name}")


def test_role_names_are_compared_without_case_but_kept_as_spelled() -> None:
    action = _action(
        operator=f"arn:aws:iam::{ACCOUNT}:role/People/Registration-Operator",
        validation_writer=f"arn:aws:iam::{ACCOUNT}:role/Sandbox-Validation-Writer",
    )
    assert action["Definition"]["IamActionDefinition"]["Roles"] == [
        "registration-deployer",
        "Registration-Operator",
        "Sandbox-Validation-Writer",
    ]
