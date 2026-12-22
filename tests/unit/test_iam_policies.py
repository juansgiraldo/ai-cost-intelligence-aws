"""The registration infrastructure's policy documents, rendered as Terraform renders them and
checked statement by statement: who may do what, on which resource, under which condition.

The templates use only two forms Terraform's `templatefile` understands, `${name}` inside a
JSON string and `${jsonencode(name)}` as a whole value, so they are rendered here without
Terraform. Each `templatefile` call in the configuration must pass exactly the names its
template uses."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2] / "infra" / "terraform" / "registration"
POLICIES = ROOT / "policies"

ACCOUNT = "111122223333"
REGION = "us-east-1"
EVIDENCE = "arn:aws:s3:::example-evidence-bucket"
CUR = "arn:aws:s3:::example-cur-bucket"
TABLE = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/ai-cost-registration-raw-objects"
QUEUE = f"arn:aws:sqs:{REGION}:{ACCOUNT}:ai-cost-registration-notifications"
RULE = f"arn:aws:events:{REGION}:{ACCOUNT}:rule/ai-cost-registration-object-created"
ADMINISTRATOR = f"arn:aws:iam::{ACCOUNT}:role/registration-administrator"
DEPLOYER = f"arn:aws:iam::{ACCOUNT}:role/registration-deployer"
OPERATOR = f"arn:aws:iam::{ACCOUNT}:role/registration-operator-person"
REGISTRATION_ROLE = f"arn:aws:iam::{ACCOUNT}:role/ai-cost-registration-register"
OPERATOR_ROLE = f"arn:aws:iam::{ACCOUNT}:role/ai-cost-registration-operator"
LOG_GROUPS = [
    f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/ai-cost-registration-{name}"
    for name in ("register", "repair", "complete-digest")
]

PLACEHOLDER = re.compile(r"\$\{(?:jsonencode\((\w+)\)|(\w+))\}")


def render(template: str, values: dict[str, Any]) -> dict[str, Any]:
    text = (POLICIES / template).read_text("utf-8")
    used: set[str] = set()

    def substitute(match: re.Match[str]) -> str:
        whole, inside = match[1], match[2]
        name = whole or inside
        used.add(name)
        if whole:
            return json.dumps(values[name])
        assert isinstance(values[name], str), name
        return json.dumps(values[name])[1:-1]

    rendered = PLACEHOLDER.sub(substitute, text)
    assert "${" not in rendered and "%{" not in rendered, "a template form not rendered here"
    assert used == set(values), f"{template}: values not used: {set(values) - used}"
    return json.loads(rendered)


def placeholders(template: str) -> set[str]:
    text = (POLICIES / template).read_text("utf-8")
    return {match[1] or match[2] for match in PLACEHOLDER.finditer(text)}


CALL = re.compile(
    r'templatefile\("\$\{path\.module\}/policies/([\w.-]+)", \{(.*?)\n\s*\}\)', re.DOTALL
)


def test_every_template_is_given_exactly_the_names_it_uses() -> None:
    calls = []
    for path in sorted(ROOT.glob("*.tf")):
        for match in CALL.finditer(path.read_text("utf-8")):
            names = set(re.findall(r"^\s*(\w+)\s*=", match[2], re.MULTILINE))
            calls.append(match[1])
            assert names == placeholders(match[1]), (path.name, match[1])
    assert sorted(set(calls)) == sorted(p.name for p in POLICIES.glob("*.tftpl"))


def statements(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assert document["Version"] == "2012-10-17"
    found = {statement["Sid"]: statement for statement in document["Statement"]}
    assert len(found) == len(document["Statement"]), "every Sid is distinct"
    return found


def _listed(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


# The execution roles


REGISTRATION = {
    "evidence_bucket_arn": EVIDENCE,
    "cur_bucket_arn": CUR,
    "table_arn": TABLE,
    "queue_arn": QUEUE,
    "log_group_arn": LOG_GROUPS[0],
}
OPERATOR_ROLE_VALUES = {
    "evidence_bucket_arn": EVIDENCE,
    "cur_bucket_arn": CUR,
    "table_arn": TABLE,
    "repair_log_group_arn": LOG_GROUPS[1],
    "completion_log_group_arn": LOG_GROUPS[2],
}

READS = {
    "ReadRawObjectVersions": (
        ["s3:GetObject", "s3:GetObjectVersion"],
        [f"{EVIDENCE}/*", f"{CUR}/*"],
    ),
    "TellMissingFromDenied": (["s3:ListBucket"], [EVIDENCE, CUR]),
}


def _grants(document: dict[str, Any]) -> dict[str, tuple[list[str], list[str]]]:
    granted = {}
    for sid, statement in statements(document).items():
        assert statement["Effect"] == "Allow" and "Condition" not in statement
        assert "NotAction" not in statement and "NotResource" not in statement
        granted[sid] = (_listed(statement["Action"]), _listed(statement["Resource"]))
    return granted


def test_the_registration_role_reads_registers_consumes_and_logs_and_nothing_else() -> None:
    assert _grants(render("registration-role.json.tftpl", REGISTRATION)) == {
        **READS,
        "RegisterInTheRegistry": (
            ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
            [TABLE],
        ),
        "ConsumeTheMainQueue": (
            ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
            [QUEUE],
        ),
        "WriteOwnLog": (["logs:CreateLogStream", "logs:PutLogEvents"], [f"{LOG_GROUPS[0]}:*"]),
    }


def test_the_operator_role_reads_and_updates_but_never_creates_or_consumes() -> None:
    assert _grants(render("operator-role.json.tftpl", OPERATOR_ROLE_VALUES)) == {
        **READS,
        "UpdateRegistrations": (["dynamodb:GetItem", "dynamodb:UpdateItem"], [TABLE]),
        "WriteOwnLogs": (
            ["logs:CreateLogStream", "logs:PutLogEvents"],
            [f"{LOG_GROUPS[1]}:*", f"{LOG_GROUPS[2]}:*"],
        ),
    }


@pytest.mark.parametrize(
    ("template", "values"),
    [
        ("registration-role.json.tftpl", REGISTRATION),
        ("operator-role.json.tftpl", OPERATOR_ROLE_VALUES),
    ],
)
def test_no_role_has_a_wildcard_write_or_key_access(template: str, values: dict[str, Any]) -> None:
    for actions, resources in _grants(render(template, values)).values():
        assert not any("*" in action for action in actions)
        assert all(resource.count("*") <= 1 and resource != "*" for resource in resources)
        assert not any(action.startswith(("s3:Put", "s3:Delete", "kms:")) for action in actions)


def test_only_lambda_assumes_the_roles() -> None:
    trust = json.loads((POLICIES / "lambda-trust.json").read_text("utf-8"))
    (statement,) = statements(trust).values()
    assert statement["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert (statement["Effect"], statement["Action"]) == ("Allow", "sts:AssumeRole")


# The key


KEY = {
    "account_id": ACCOUNT,
    "region": REGION,
    "administrators": [ADMINISTRATOR, DEPLOYER],
    "deployer": DEPLOYER,
    "runtime_roles": [REGISTRATION_ROLE, OPERATOR_ROLE],
    "registration_role": REGISTRATION_ROLE,
    "operator": OPERATOR,
    "evidence_bucket_arn": EVIDENCE,
    "log_group_arns": LOG_GROUPS,
}
DATA_ACTIONS = (
    "kms:Decrypt",
    "kms:Encrypt",
    "kms:GenerateDataKey",
    "kms:ReEncrypt",
    "kms:CreateGrant",
)
TABLE_USE = [
    "kms:CreateGrant",
    "kms:Decrypt",
    "kms:DescribeKey",
    "kms:Encrypt",
    "kms:GenerateDataKey*",
    "kms:ReEncrypt*",
]
LOG_USE = ["kms:Decrypt", "kms:Describe*", "kms:Encrypt", "kms:GenerateDataKey*", "kms:ReEncrypt*"]


def _key() -> dict[str, dict[str, Any]]:
    return statements(render("key.json.tftpl", KEY))


def test_the_key_has_no_root_statement_no_wildcard_and_only_allows() -> None:
    for statement in _key().values():
        assert statement["Effect"] == "Allow" and statement["Resource"] == "*"
        assert "kms:*" not in _listed(statement["Action"])
        principals = _listed(statement["Principal"].get("AWS", []))
        assert not any(principal.endswith(":root") for principal in principals)


def test_administrators_manage_the_key_but_cannot_use_it_or_grant_its_use() -> None:
    statement = _key()["AdministerTheKeyWithoutUsingIt"]
    assert statement["Principal"] == {"AWS": [ADMINISTRATOR, DEPLOYER]}
    assert "Condition" not in statement
    actions = statement["Action"]
    assert {"kms:PutKeyPolicy", "kms:DescribeKey", "kms:ScheduleKeyDeletion"} <= set(actions)
    assert not any(action.startswith(DATA_ACTIONS) for action in actions)
    assert not any("*" in action for action in actions)


def test_every_principal_that_uses_the_key_is_scoped() -> None:
    key = _key()
    assert {
        sid: (key[sid]["Principal"], key[sid]["Action"], key[sid]["Condition"])
        for sid in key
        if sid != "AdministerTheKeyWithoutUsingIt"
    } == {
        "DeployerSelectsTheKeyForTheTable": (
            {"AWS": DEPLOYER},
            TABLE_USE,
            {"StringEquals": {"kms:ViaService": f"dynamodb.{REGION}.amazonaws.com"}},
        ),
        "FunctionsUseTheTable": (
            {"AWS": [REGISTRATION_ROLE, OPERATOR_ROLE]},
            TABLE_USE,
            {"StringEquals": {"kms:ViaService": f"dynamodb.{REGION}.amazonaws.com"}},
        ),
        "FunctionsReadEvidenceObjects": (
            {"AWS": [REGISTRATION_ROLE, OPERATOR_ROLE]},
            "kms:Decrypt",
            {
                "StringEquals": {
                    "kms:ViaService": f"s3.{REGION}.amazonaws.com",
                    "kms:EncryptionContext:aws:s3:arn": EVIDENCE,
                }
            },
        ),
        "FunctionsWriteTheirEncryptedLogs": (
            {"AWS": [REGISTRATION_ROLE, OPERATOR_ROLE]},
            LOG_USE,
            {
                "StringEquals": {"kms:ViaService": f"logs.{REGION}.amazonaws.com"},
                "ArnEquals": {"kms:EncryptionContext:aws:logs:arn": LOG_GROUPS},
            },
        ),
        "RegistrationReceivesFromTheMainQueue": (
            {"AWS": REGISTRATION_ROLE},
            "kms:Decrypt",
            {"StringEquals": {"kms:ViaService": f"sqs.{REGION}.amazonaws.com"}},
        ),
        "OperatorReadsAndRedrivesDeadLetters": (
            {"AWS": OPERATOR},
            ["kms:Decrypt", "kms:GenerateDataKey"],
            {"StringEquals": {"kms:ViaService": f"sqs.{REGION}.amazonaws.com"}},
        ),
        "EventBridgeSendsToTheQueues": (
            {"Service": "events.amazonaws.com"},
            ["kms:Decrypt", "kms:GenerateDataKey"],
            {"StringEquals": {"aws:SourceAccount": ACCOUNT}},
        ),
        "BedrockWritesInvocationLogs": (
            {"Service": "bedrock.amazonaws.com"},
            "kms:GenerateDataKey",
            {
                "StringEquals": {"aws:SourceAccount": ACCOUNT},
                "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock:{REGION}:{ACCOUNT}:*"},
            },
        ),
        "LogsEncryptsTheFunctionLogs": (
            {"Service": f"logs.{REGION}.amazonaws.com"},
            LOG_USE,
            {"ArnEquals": {"kms:EncryptionContext:aws:logs:arn": LOG_GROUPS}},
        ),
    }


def test_the_runtime_roles_reach_the_key_only_through_a_service() -> None:
    for statement in _key().values():
        principals = _listed(statement["Principal"].get("AWS", []))
        if set(principals) & {REGISTRATION_ROLE, OPERATOR_ROLE}:
            assert "kms:ViaService" in statement["Condition"]["StringEquals"]


# The buckets


PROTECTION = [
    "s3:DeleteBucketPolicy",
    "s3:DeleteObjectVersion",
    "s3:PutBucketPolicy",
    "s3:PutBucketVersioning",
    "s3:PutLifecycleConfiguration",
]


def _bucket(template: str, bucket: str, **values: Any) -> dict[str, dict[str, Any]]:
    return statements(
        render(
            template, {"bucket_arn": bucket, "protected_by": [ADMINISTRATOR, DEPLOYER], **values}
        )
    )


EVIDENCE_VALUES = {"bedrock_log_prefix": "bedrock", "account_id": ACCOUNT, "region": REGION}


@pytest.mark.parametrize(
    ("template", "bucket", "values"),
    [
        ("evidence-bucket.json.tftpl", EVIDENCE, EVIDENCE_VALUES),
        ("cur-bucket.json.tftpl", CUR, {"account_id": ACCOUNT}),
    ],
)
def test_each_bucket_refuses_plain_http_and_protection_changes_by_anyone_else(
    template: str, bucket: str, values: dict[str, Any]
) -> None:
    found = _bucket(template, bucket, **values)
    assert found["DenyInsecureTransport"] == {
        "Sid": "DenyInsecureTransport",
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:*",
        "Resource": [bucket, f"{bucket}/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
    }
    assert found["OnlyAdministratorsChangeProtection"] == {
        "Sid": "OnlyAdministratorsChangeProtection",
        "Effect": "Deny",
        "Principal": "*",
        "Action": PROTECTION,
        "Resource": [bucket, f"{bucket}/*"],
        "Condition": {"ArnNotEquals": {"aws:PrincipalArn": [ADMINISTRATOR, DEPLOYER]}},
    }
    allows = [statement for statement in found.values() if statement["Effect"] == "Allow"]
    assert len(allows) == 1 and allows[0]["Action"] == "s3:PutObject"
    assert set(allows[0]["Principal"]) == {"Service"}


def test_only_bedrock_writes_and_only_its_invocation_logs_to_the_evidence_bucket() -> None:
    statement = _bucket("evidence-bucket.json.tftpl", EVIDENCE, **EVIDENCE_VALUES)[
        "BedrockWritesInvocationLogs"
    ]
    assert statement["Principal"] == {"Service": "bedrock.amazonaws.com"}
    assert statement["Resource"] == (
        f"{EVIDENCE}/bedrock/AWSLogs/{ACCOUNT}/BedrockModelInvocationLogs/*"
    )
    assert statement["Condition"] == {
        "StringEquals": {"aws:SourceAccount": ACCOUNT},
        "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock:{REGION}:{ACCOUNT}:*"},
    }


def test_only_data_exports_writes_to_the_cur_bucket() -> None:
    statement = _bucket("cur-bucket.json.tftpl", CUR, account_id=ACCOUNT)[
        "DataExportsWritesExports"
    ]
    assert statement["Principal"] == {"Service": "bcm-data-exports.amazonaws.com"}
    assert statement["Resource"] == f"{CUR}/*"
    assert statement["Condition"] == {
        "StringEquals": {"aws:SourceAccount": ACCOUNT},
        "ArnLike": {"aws:SourceArn": f"arn:aws:bcm-data-exports:us-east-1:{ACCOUNT}:export/*"},
    }


# The queues


def test_only_the_rule_sends_to_a_queue_it_targets() -> None:
    found = statements(render("queue-from-rule.json.tftpl", {"queue_arn": QUEUE, "rule_arn": RULE}))
    assert found == {
        "TheRuleSendsEvents": {
            "Sid": "TheRuleSendsEvents",
            "Effect": "Allow",
            "Principal": {"Service": "events.amazonaws.com"},
            "Action": "sqs:SendMessage",
            "Resource": QUEUE,
            "Condition": {"ArnEquals": {"aws:SourceArn": RULE}},
        },
        "DenyInsecureTransport": {
            "Sid": "DenyInsecureTransport",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "sqs:*",
            "Resource": QUEUE,
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        },
    }
