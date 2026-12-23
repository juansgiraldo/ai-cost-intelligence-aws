"""Synthetic objects for validating raw object registration in a sandbox, and the registry
rows they must produce.

Everything here runs offline: it reads a route configuration and local files and writes local
files. It never contacts AWS. The person running a validation uploads the objects, reads the
registry and sends any notification with the AWS CLI, as docs/sandbox-validation.md describes,
and gives this script what those commands printed.

Commands:

- `fixtures` writes the synthetic objects to a directory, with `plan.json`, which names each
  object's bucket, key, size, SHA-256 and the registration it must produce. The objects are
  the same bytes on every run for the same inputs.
- `key` prints the DynamoDB key of one object version, for `aws dynamodb get-item --key`.
- `event` prints a reconstructed Object Created event for one object version, to send to the
  main queue when S3's own notification never arrived. It carries only what identifies the
  version and its bucket's owner, so a registration made from it records the event's time,
  size, ETag, sequencer, requester and reason as `not_in_event`.

- `budget-action` renders the AWS Budgets stop action from `infra/sandbox-validation/
  budget-action.json` for the run's actual roles. It checks that each role ARN is a role in
  the sandbox account, with or without an IAM path, resolves each to the role name the action
  takes, and refuses the action unless the administrator, deployer, operator and validation
  writer are four different roles, so the action can never name the role that cleans up.

`key` and `event` name the version either by a plan's object (`--plan`, `--name`) or
directly (`--bucket`, `--object-key`, and for `event` also `--account` and `--region`), so
they serve outside a validation too, as docs/registration-operations.md describes.
- `check` compares a registry item, as `aws dynamodb get-item` printed it, with the plan,
  field by field, and exits 1 if any field differs.
"""

import argparse
import base64
import gzip
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Any

from ai_cost_intelligence.ingestion.checksums import EXCEEDS_DIGEST_LIMIT, PROVENANCE
from ai_cost_intelligence.ingestion.events import NOT_IN_EVENT
from ai_cost_intelligence.ingestion.identity import object_identity
from ai_cost_intelligence.ingestion.records import SCHEMA, reason_field
from ai_cost_intelligence.ingestion.registration import (
    DIGEST_DEFERRED,
    ROUTE_MATCHED,
    VERSION_NOT_FOUND,
    VERSION_NOT_READ,
    Settings,
    classification_fields,
)
from ai_cost_intelligence.ingestion.routes import (
    BEDROCK_LAYOUT,
    CUR_LAYOUT,
    NO_ROUTE,
    Route,
    RouteConfiguration,
    load_routes,
)
from ai_cost_intelligence.storage.attributes import item_from_wire

PLAN_SCHEMA = "registration-sandbox-plan/v1"
PREFIX = "sandbox-validation"
UPLOAD_CHECKSUM = "SHA256"
RECONSTRUCTED_EVENT_VERSION = "1.0"
BUDGET_ACTION = (
    Path(__file__).resolve().parents[1] / "infra" / "sandbox-validation" / "budget-action.json"
)
ROLE_ARN = re.compile(
    r"arn:aws:iam::(?P<account>[0-9]{12}):role/(?:[!-~]*/)?(?P<name>[A-Za-z0-9_+=,.@-]{1,64})"
)
"""A role ARN, with or without an IAM path. The name follows the last `/`, and IAM keeps role
names unique in an account whatever their paths, so two roles are the same role when their
names are equal. Terraform resolves its role inputs with the same pattern."""

DIGEST_LIMIT = next(f.default for f in fields(Settings) if f.name == "max_digest_bytes")
"""Registration hashes an object at most this large; a larger one is deferred."""

_ABSENT = None
"""In an expectation, a field the item must not hold."""

_NOT_COMPARED = (
    "discovered_at",
    "last_notified_at",
    "duplicate_notifications",
    "handler_version",
    "s3_etag",
    "s3_last_modified",
    "event_time",
    "sequencer",
    "requester",
    "create_reason",
    "event_version",
    "repairs",
)
"""Fields that depend on when and how the object arrived, shown but never compared."""

_EVENT_ONLY = ("event_time", "sequencer", "requester", "create_reason")
"""Facts only the event carries: a reconstructed event leaves them out, with a reason."""


class ValidationError(Exception):
    """Inputs this script cannot work from; the message says which and why."""


def _gzip(data: bytes) -> bytes:
    # A fixed modification time and no file name, so the same text gives the same bytes.
    return gzip.compress(data, compresslevel=9, mtime=0)


def _log_lines(name: str, count: int) -> bytes:
    lines = (
        json.dumps(
            {"synthetic": True, "fixture": name, "sequence": n, "note": "sandbox validation"},
            sort_keys=True,
        )
        for n in range(count)
    )
    return ("\n".join(lines) + "\n").encode()


def _large(minimum: int) -> bytes:
    """Stored gzip of synthetic lines, longer than `minimum` bytes once compressed.

    Level 0 stores the text uncompressed, so the file is a little longer than its text.
    """
    line = b'{"fixture": "evidence-large", "note": "sandbox validation", "synthetic": true}\n'
    text = line * (minimum // len(line) + 1)
    data = gzip.compress(text, compresslevel=0, mtime=0)
    if len(data) <= minimum:
        raise AssertionError("the large fixture must exceed the digest limit")
    return data


def _only_route(routes: RouteConfiguration, layout: str) -> Route:
    matching = [route for route in routes.routes if route.layout == layout]
    if len(matching) != 1:
        raise ValidationError(f"the route configuration must have exactly one {layout} route")
    return matching[0]


def _hour(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H")
    except ValueError:
        raise ValidationError("--hour must be YYYY-MM-DDTHH, in UTC") from None


def _read_fields(data: bytes, *, digest_limit: int) -> dict[str, Any]:
    """What registration records about the bytes of an object uploaded with its SHA-256."""
    checksum = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
    expected: dict[str, Any] = {
        "size": len(data),
        "facts_source": "head",
        "s3_checksum": {
            "algorithm": UPLOAD_CHECKSUM,
            "type": "FULL_OBJECT",
            "value": checksum,
            "provenance": PROVENANCE,
        },
        reason_field("s3_checksum"): _ABSENT,
    }
    if len(data) > digest_limit:
        expected |= {
            "content_sha256": _ABSENT,
            reason_field("content_sha256"): DIGEST_DEFERRED,
            "digest_state": "deferred",
            "digest_reason": EXCEEDS_DIGEST_LIMIT,
            "s3_checksum_agreement": _ABSENT,
            reason_field("s3_checksum_agreement"): DIGEST_DEFERRED,
        }
    else:
        expected |= _verified(data)
    return expected


def _verified(data: bytes) -> dict[str, Any]:
    return {
        "content_sha256": hashlib.sha256(data).hexdigest(),
        reason_field("content_sha256"): _ABSENT,
        "digest_state": "verified",
        "digest_reason": _ABSENT,
        "s3_checksum_agreement": "match",
        reason_field("s3_checksum_agreement"): _ABSENT,
    }


def _unread_fields() -> dict[str, Any]:
    """What registration records about a version it could not read, from a reconstructed
    event that carries no size or ETag."""
    expected: dict[str, Any] = {"facts_source": "event"}
    for name in ("size", "s3_etag"):
        expected |= {name: _ABSENT, reason_field(name): NOT_IN_EVENT}
    for name in ("s3_last_modified", "s3_checksum", "content_sha256", "digest_state"):
        expected |= {name: _ABSENT, reason_field(name): VERSION_NOT_READ}
    expected |= {
        "s3_checksum_agreement": _ABSENT,
        reason_field("s3_checksum_agreement"): VERSION_NOT_READ,
    }
    return expected


def _lifecycle(state: str, reason: str, routes: RouteConfiguration) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "processing_state": state,
        "state_reason": reason,
        "state_version": 0,
        "review_hold": False,
        "conflicts": {},
        "conflict_count": 0,
        "conflicts_overflow": False,
        "routes_digest": routes.digest,
    }


def write_fixtures(
    routes_document: bytes,
    *,
    account: str,
    region: str,
    hour: datetime,
    out: Path,
    digest_limit: int = DIGEST_LIMIT,
) -> dict[str, Any]:
    """Write the synthetic objects and `plan.json` to `out`, and return the plan."""
    routes = load_routes(routes_document)
    bedrock = _only_route(routes, BEDROCK_LAYOUT)
    cur = _only_route(routes, CUR_LAYOUT)
    for bucket in {bedrock.bucket, cur.bucket}:
        if routes.owner(bucket) != account:
            raise ValidationError(f"the route configuration does not give {account} as owner")
    if account not in bedrock.allowed_accounts:
        raise ValidationError("the Bedrock route does not allow the validation account")

    day = hour.strftime("%Y/%m/%d/%H")
    logs = f"{bedrock.key_prefix}AWSLogs/{account}/BedrockModelInvocationLogs/{region}/{day}/"
    execution = f"{hour.strftime('%Y%m%dT%H0000Z')}-{PREFIX}"
    period = hour.strftime("%Y-%m")
    unrouted = f"{PREFIX}/unrouted.txt"
    if routes.classify(bedrock.bucket, unrouted).route_id is not None:
        raise ValidationError(f"a route matches {unrouted}; it must match none")

    csv = b"synthetic,fixture,note\ntrue,cur-data,sandbox validation\n"
    objects = [
        (
            "evidence-small",
            bedrock.bucket,
            f"{logs}{PREFIX}-small.json.gz",
            "evidence-small.json.gz",
            _gzip(_log_lines("evidence-small", 3)),
        ),
        # A space, a plus sign, parentheses and a non-ASCII letter: whether EventBridge
        # delivers such a key unencoded, as registration assumes, is what this object shows.
        (
            "evidence-awkward-key",
            bedrock.bucket,
            f"{logs}{PREFIX} awkward+key (ü).json.gz",
            "evidence-awkward-key.json.gz",
            _gzip(_log_lines("evidence-awkward-key", 3)),
        ),
        (
            "evidence-large",
            bedrock.bucket,
            f"{logs}{PREFIX}-large.json.gz",
            "evidence-large.json.gz",
            _large(digest_limit),
        ),
        (
            "cur-data",
            cur.bucket,
            f"{cur.key_prefix}data/BILLING_PERIOD={period}/{execution}/{PREFIX}-00001.csv.gz",
            "cur-data.csv.gz",
            _gzip(csv),
        ),
        (
            "unrouted",
            bedrock.bucket,
            unrouted,
            "unrouted.txt",
            b"Synthetic object for a sandbox validation. No route matches its key.\n",
        ),
    ]

    out.mkdir(parents=True, exist_ok=True)
    entries = []
    for name, bucket, key, file_name, data in objects:
        (out / file_name).write_bytes(data)
        classified = classification_fields(routes.classify(bucket, key))
        if classified.get("route_id") is None:
            state, reason = "unrouted", NO_ROUTE
        else:
            state, reason = "registered", ROUTE_MATCHED
        expect = (
            _lifecycle(state, reason, routes)
            | classified
            | _read_fields(data, digest_limit=digest_limit)
        )
        entry: dict[str, Any] = {
            "name": name,
            "bucket": bucket,
            "key": key,
            "file": file_name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "checksum_sha256": base64.b64encode(hashlib.sha256(data).digest()).decode("ascii"),
            "expect": _complete(expect, routes, bucket, key),
        }
        if len(data) > digest_limit:
            entry["expect_after_completion"] = _verified(data) | {"review_hold": False}
        entries.append(entry)

    # A notification for a version the key never had: the version id of another object,
    # which S3 knows the form of, sent for the small object's key.
    small = entries[0]
    missing = _lifecycle("unreadable", VERSION_NOT_FOUND, routes)
    missing |= classification_fields(routes.classify(small["bucket"], small["key"]))
    missing |= _unread_fields()
    entries.append(
        {
            "name": "missing-version",
            "bucket": small["bucket"],
            "key": small["key"],
            "file": None,
            "expect": _complete(missing, routes, small["bucket"], small["key"]),
        }
    )

    plan = {
        "schema": PLAN_SCHEMA,
        "account": account,
        "region": region,
        "hour": hour.strftime("%Y-%m-%dT%H"),
        "routes_sha256": routes.digest,
        "digest_limit": digest_limit,
        "upload_checksum": UPLOAD_CHECKSUM,
        "objects": entries,
    }
    (out / "plan.json").write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
    return plan


def _complete(
    expect: dict[str, Any], routes: RouteConfiguration, bucket: str, key: str
) -> dict[str, Any]:
    """Add the fields every registration holds and that do not depend on the version id."""
    owner = routes.owner(bucket)
    assert owner is not None
    return dict(
        sorted((expect | {"bucket": bucket, "key": key, "bucket_owner_account": owner}).items())
    )


def plan_entry(plan: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    if plan.get("schema") != PLAN_SCHEMA:
        raise ValidationError(f"the plan is not a {PLAN_SCHEMA} document")
    for entry in plan["objects"]:
        if entry["name"] == name:
            return entry
    raise ValidationError(f"the plan has no object named {name!r}")


def dynamodb_key(bucket: str, key: str, version_id: str) -> dict[str, dict[str, str]]:
    return {"object_id": {"S": object_identity(bucket, key, version_id)}}


def reconstructed_event(
    *, account: str, region: str, bucket: str, key: str, version_id: str
) -> dict[str, Any]:
    """An Object Created event naming one version, with nothing it cannot know."""
    return {
        "version": "0",
        "detail-type": "Object Created",
        "source": "aws.s3",
        "account": account,
        "region": region,
        "resources": [f"arn:aws:s3:::{bucket}"],
        "detail": {
            "version": "0",
            "event-version": RECONSTRUCTED_EVENT_VERSION,
            "bucket": {"name": bucket},
            "object": {"key": key, "version-id": version_id},
        },
    }


def role_name(arn: str, account: str) -> str:
    """The name of a role in `account`, from its ARN."""
    match = ROLE_ARN.fullmatch(arn)
    if match is None:
        raise ValidationError(f"{arn!r} is not the ARN of an IAM role")
    if match["account"] != account:
        raise ValidationError(f"{arn!r} is not a role in the sandbox account")
    return match["name"]


def budget_action(
    template: Mapping[str, Any],
    *,
    account: str,
    administrator: str,
    deployer: str,
    operator: str,
    validation_writer: str,
    execution_role: str,
    notification_address: str,
) -> dict[str, Any]:
    """The stop action for the run's roles. It applies the stop policy to the deployer, the
    operator and the validation writer, by name, and is refused unless those three, the
    administrator who cleans up, and the action's own execution role are all different."""
    if not re.fullmatch(r"[0-9]{12}", account):
        raise ValidationError("--account must be a 12-digit AWS account id")
    names = {
        "administrator": role_name(administrator, account),
        "deployer": role_name(deployer, account),
        "operator": role_name(operator, account),
        "validation writer": role_name(validation_writer, account),
        "budget action execution role": role_name(execution_role, account),
    }
    # IAM keeps a role name unique in the account whatever its path and its case, so names
    # are compared case-folded; the action keeps each name as spelled.
    for role, name in names.items():
        others = [
            other for other, same in names.items() if same.lower() == name.lower() and other != role
        ]
        if others:
            raise ValidationError(f"the {role} and the {others[0]} must be different roles")
    working = [names["deployer"], names["operator"], names["validation writer"]]
    replacements = {
        "<sandbox-account-id>": account,
        "<deployer-role-name>": names["deployer"],
        "<operator-role-name>": names["operator"],
        "<validation-writer-role-name>": names["validation writer"],
        "<notification-address>": notification_address,
    }
    text = json.dumps(template)
    for placeholder, value in replacements.items():
        text = text.replace(placeholder, json.dumps(value)[1:-1])
    action: dict[str, Any] = json.loads(text)
    action["ExecutionRoleArn"] = execution_role
    roles = action["Definition"]["IamActionDefinition"]["Roles"]
    assert roles == working and names["administrator"] not in roles
    if "<" in json.dumps(action):
        raise ValidationError("the budget action template holds a placeholder not filled here")
    return action


def check_item(
    entry: Mapping[str, Any],
    version_id: str,
    item: Mapping[str, Any],
    *,
    after_completion: bool = False,
) -> list[tuple[str, str, Any, Any]]:
    """Each compared field as (verdict, name, expected, actual); the verdict is `ok` or
    `DIFFERS`, or `shown` for a field that depends on the arrival and is not compared."""
    expected = dict(entry["expect"])
    expected |= {
        "object_id": object_identity(entry["bucket"], entry["key"], version_id),
        "version_id": version_id,
    }
    if after_completion:
        if "expect_after_completion" not in entry:
            raise ValidationError(f"{entry['name']} has no digest to complete")
        expected |= entry["expect_after_completion"]
    rows = []
    for name in sorted(expected):
        want, got = expected[name], item.get(name, _ABSENT)
        rows.append(("ok" if want == got else "DIFFERS", name, want, got))
    ignored = {*_NOT_COMPARED, *(reason_field(name) for name in _EVENT_ONLY)}
    unexpected = sorted(set(item) - set(expected) - ignored)
    rows.extend(("DIFFERS", name, _ABSENT, item[name]) for name in unexpected)
    rows.extend(("shown", name, _ABSENT, item[name]) for name in _NOT_COMPARED if name in item)
    return rows


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValidationError(f"cannot read {path}: {error}") from None


def _location(args: argparse.Namespace) -> dict[str, str]:
    """The bucket and key, and for `event` the account and Region, from a plan or as given."""
    named = args.plan is not None or args.name is not None
    given = args.bucket is not None or args.object_key is not None
    if named == given:
        raise ValidationError(
            "name the version by --plan and --name, or by --bucket and --object-key"
        )
    wanted = ("bucket", "key") + (("account", "region") if args.command == "event" else ())
    if named:
        if args.plan is None or args.name is None:
            raise ValidationError("--plan and --name go together")
        plan = _load_json(args.plan)
        entry = plan_entry(plan, args.name)
        found = {"bucket": entry["bucket"], "key": entry["key"]} | {
            "account": plan["account"],
            "region": plan["region"],
        }
    else:
        found = {
            "bucket": args.bucket,
            "key": args.object_key,
            "account": getattr(args, "account", None),
            "region": getattr(args, "region", None),
        }
    missing = [name for name in wanted if not found.get(name)]
    if missing:
        raise ValidationError(f"missing: {', '.join(missing)}")
    return {name: found[name] for name in wanted}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    make = commands.add_parser("fixtures", help="write the synthetic objects and plan.json")
    make.add_argument("--routes", type=Path, required=True)
    make.add_argument("--account", required=True)
    make.add_argument("--region", required=True)
    make.add_argument("--hour", required=True, help="the UTC hour of the run, YYYY-MM-DDTHH")
    make.add_argument("--out", type=Path, required=True)

    for name, text in (
        ("key", "print the DynamoDB key of one object version"),
        ("event", "print a reconstructed Object Created event for one object version"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--plan", type=Path, help="with --name, a plan's object")
        command.add_argument("--name")
        command.add_argument("--bucket", help="with --object-key, the version's location")
        command.add_argument("--object-key")
        if name == "event":
            command.add_argument("--account", help="the bucket owner, unless --plan gives it")
            command.add_argument("--region", help="the bucket's Region, unless --plan gives it")
        command.add_argument("--version-id", required=True)

    stop = commands.add_parser("budget-action", help="render the budget stop action")
    stop.add_argument("--account", required=True)
    for role in ("administrator", "deployer", "operator", "validation-writer"):
        stop.add_argument(f"--{role}-role-arn", required=True)
    stop.add_argument("--execution-role-arn", required=True, help="the role AWS Budgets acts as")
    stop.add_argument("--notification-address", required=True)
    stop.add_argument("--template", type=Path, default=BUDGET_ACTION)

    check = commands.add_parser("check", help="compare a registry item with the plan")
    check.add_argument("--plan", type=Path, required=True)
    check.add_argument("--name", required=True)
    check.add_argument("--version-id", required=True)
    check.add_argument(
        "--item",
        type=Path,
        required=True,
        help="what `aws dynamodb get-item --output json` printed",
    )
    check.add_argument("--after-completion", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "fixtures":
            plan = write_fixtures(
                args.routes.read_bytes(),
                account=args.account,
                region=args.region,
                hour=_hour(args.hour),
                out=args.out,
            )
            for entry in plan["objects"]:
                print(f"{entry['name']}\t{entry['bucket']}\t{entry['key']}")
            return 0
        if args.command == "budget-action":
            action = budget_action(
                _load_json(args.template),
                account=args.account,
                administrator=args.administrator_role_arn,
                deployer=args.deployer_role_arn,
                operator=args.operator_role_arn,
                validation_writer=args.validation_writer_role_arn,
                execution_role=args.execution_role_arn,
                notification_address=args.notification_address,
            )
            print(json.dumps(action, indent=2))
            return 0
        if args.command in ("key", "event"):
            location = _location(args)
            if args.command == "key":
                print(
                    json.dumps(dynamodb_key(location["bucket"], location["key"], args.version_id))
                )
            else:
                print(json.dumps(reconstructed_event(**location, version_id=args.version_id)))
            return 0
        plan = _load_json(args.plan)
        entry = plan_entry(plan, args.name)
        answer = _load_json(args.item)
        if not isinstance(answer, dict) or not isinstance(answer.get("Item"), dict):
            print(f"{args.name}: no registration found")
            return 1
        rows = check_item(
            entry,
            args.version_id,
            item_from_wire(answer["Item"]),
            after_completion=args.after_completion,
        )
    except ValidationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for verdict, name, want, got in rows:
        print(f"{verdict}\t{name}\texpected={json.dumps(want)}\tactual={json.dumps(got)}")
    differing = sum(verdict == "DIFFERS" for verdict, *_ in rows)
    print(f"{args.name}: {'matches the plan' if not differing else f'{differing} field(s) differ'}")
    return 1 if differing else 0


if __name__ == "__main__":
    sys.exit(main())
