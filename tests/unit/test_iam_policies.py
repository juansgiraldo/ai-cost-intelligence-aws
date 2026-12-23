"""The registration infrastructure's policy documents, rendered as Terraform renders them and
checked statement by statement: who may do what, on which resource, under which condition.

The templates use only two forms Terraform's `templatefile` understands, `${name}` inside a
JSON string and `${jsonencode(name)}` as a whole value, so they are rendered here without
Terraform. Each `templatefile` call in the configuration must pass exactly the names its
template uses.

The execution roles are also checked against what the S3 reader actually sends: it is run
on a client that records its requests, and every permission AWS documents for each request
must be granted by the role and, for the key, by the key policy as well."""

import json
import re
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_cost_intelligence.ingestion.protocols import ObjectLocation, VersionNotFound
from ai_cost_intelligence.storage.s3 import S3Reader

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
KEY_ARN = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/00000000-0000-4000-8000-000000000000"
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
    "region": REGION,
    "key_arn": KEY_ARN,
    "evidence_bucket_arn": EVIDENCE,
    "cur_bucket_arn": CUR,
    "table_arn": TABLE,
    "queue_arn": QUEUE,
    "log_group_arn": LOG_GROUPS[0],
}
OPERATOR_ROLE_VALUES = {
    "region": REGION,
    "key_arn": KEY_ARN,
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
CHECKSUM_KEY_USE = {
    "Sid": "ReadChecksumsOfEncryptedEvidence",
    "Effect": "Allow",
    "Action": ["kms:Decrypt", "kms:GenerateDataKey"],
    "Resource": KEY_ARN,
    "Condition": {
        "StringEquals": {
            "kms:ViaService": f"s3.{REGION}.amazonaws.com",
            "kms:EncryptionContext:aws:s3:arn": EVIDENCE,
        }
    },
}
SCOPED_KEY_USE = (["the registration key, through S3, for the evidence bucket"], [KEY_ARN])


def _grants(document: dict[str, Any]) -> dict[str, tuple[list[str], list[str]]]:
    """Each statement's actions and resources; only the key statement has a condition, and it
    must be exactly the scoped one."""
    granted = {}
    for sid, statement in statements(document).items():
        if sid == CHECKSUM_KEY_USE["Sid"]:
            assert statement == CHECKSUM_KEY_USE
            granted[sid] = SCOPED_KEY_USE
            continue
        assert statement["Effect"] == "Allow" and "Condition" not in statement
        assert "NotAction" not in statement and "NotResource" not in statement
        granted[sid] = (_listed(statement["Action"]), _listed(statement["Resource"]))
    return granted


def test_the_registration_role_reads_registers_consumes_and_logs_and_nothing_else() -> None:
    assert _grants(render("registration-role.json.tftpl", REGISTRATION)) == {
        **READS,
        "ReadChecksumsOfEncryptedEvidence": SCOPED_KEY_USE,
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
        "ReadChecksumsOfEncryptedEvidence": SCOPED_KEY_USE,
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
def test_no_role_has_a_wildcard_or_a_write_and_reaches_the_key_only_as_scoped(
    template: str, values: dict[str, Any]
) -> None:
    for sid, (actions, resources) in _grants(render(template, values)).items():
        if sid == CHECKSUM_KEY_USE["Sid"]:
            continue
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
            ["kms:Decrypt", "kms:GenerateDataKey"],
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
        "OperatorReadsRegistrations": (
            {"AWS": OPERATOR},
            TABLE_USE,
            {"StringEquals": {"kms:ViaService": f"dynamodb.{REGION}.amazonaws.com"}},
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


# The operator, a person, and a sandbox validation's writer of synthetic objects


CONSUMER_QUEUE = f"{QUEUE}-dlq"
DELIVERY_QUEUE = f"arn:aws:sqs:{REGION}:{ACCOUNT}:ai-cost-registration-delivery-dlq"
FUNCTIONS = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:ai-cost-registration"
OPERATOR_ACCESS = {
    "operator_function_arns": [f"{FUNCTIONS}-repair", f"{FUNCTIONS}-complete-digest"],
    "consumer_queue_arn": CONSUMER_QUEUE,
    "delivery_queue_arn": DELIVERY_QUEUE,
    "main_queue_arn": QUEUE,
    "table_arn": TABLE,
}
VALIDATION_WRITER = f"arn:aws:iam::{ACCOUNT}:role/registration-validation-writer"
WRITER = {
    "evidence_bucket_arn": EVIDENCE,
    "cur_bucket_arn": CUR,
    "key_arn": KEY_ARN,
    "region": REGION,
}
WRITER_KEY_USE = {
    "validation_writer": VALIDATION_WRITER,
    "region": REGION,
    "evidence_bucket_arn": EVIDENCE,
}
EVIDENCE_THROUGH_S3 = {
    "StringEquals": {
        "kms:ViaService": f"s3.{REGION}.amazonaws.com",
        "kms:EncryptionContext:aws:s3:arn": EVIDENCE,
    }
}


def test_the_operator_invokes_inspects_redrives_and_reads_and_nothing_else() -> None:
    assert _grants(render("operator-access.json.tftpl", OPERATOR_ACCESS)) == {
        "InvokeTheOperatorFunctions": (
            ["lambda:InvokeFunction"],
            [f"{FUNCTIONS}-repair", f"{FUNCTIONS}-complete-digest"],
        ),
        "InspectTheDeadLetterQueues": (
            [
                "sqs:ChangeMessageVisibility",
                "sqs:DeleteMessage",
                "sqs:GetQueueAttributes",
                "sqs:ReceiveMessage",
            ],
            [CONSUMER_QUEUE, DELIVERY_QUEUE],
        ),
        "RedriveTheConsumerDeadLetterQueue": (
            ["sqs:CancelMessageMoveTask", "sqs:ListMessageMoveTasks", "sqs:StartMessageMoveTask"],
            [CONSUMER_QUEUE],
        ),
        "ReturnMessagesToTheMainQueue": (["sqs:GetQueueAttributes", "sqs:SendMessage"], [QUEUE]),
        "ReadRegistrations": (["dynamodb:GetItem"], [TABLE]),
    }


def test_the_operator_cannot_register_change_a_registration_or_consume_notifications() -> None:
    access = render("operator-access.json.tftpl", OPERATOR_ACCESS)
    refused = [
        ("lambda:InvokeFunction", f"{FUNCTIONS}-register"),
        ("lambda:InvokeFunction", f"{FUNCTIONS}-repair:1"),
        ("dynamodb:PutItem", TABLE),
        ("dynamodb:UpdateItem", TABLE),
        ("dynamodb:DeleteItem", TABLE),
        ("sqs:ReceiveMessage", QUEUE),
        ("sqs:DeleteMessage", QUEUE),
        ("sqs:SendMessage", CONSUMER_QUEUE),
        ("sqs:StartMessageMoveTask", DELIVERY_QUEUE),
        ("sqs:PurgeQueue", CONSUMER_QUEUE),
        ("sqs:SetQueueAttributes", QUEUE),
        ("s3:GetObject", f"{EVIDENCE}/raw/object.json"),
        ("s3:PutObject", f"{EVIDENCE}/raw/object.json"),
        ("kms:Decrypt", KEY_ARN),
    ]
    for action, resource in refused:
        assert not allows(access, action, resource, {}), (action, resource)


def test_the_operator_reaches_the_key_only_through_sqs_and_dynamodb() -> None:
    for statement in _key().values():
        if OPERATOR in _listed(statement["Principal"].get("AWS", [])):
            service = statement["Condition"]["StringEquals"]["kms:ViaService"]
            assert service in {f"sqs.{REGION}.amazonaws.com", f"dynamodb.{REGION}.amazonaws.com"}


def test_the_validation_writer_uploads_and_encrypts_evidence_and_nothing_else() -> None:
    writer = statements(render("validation-writer.json.tftpl", WRITER))
    assert writer == {
        "WriteSyntheticObjects": {
            "Sid": "WriteSyntheticObjects",
            "Effect": "Allow",
            "Action": "s3:PutObject",
            "Resource": [f"{EVIDENCE}/*", f"{CUR}/*"],
        },
        "EncryptSyntheticEvidence": {
            "Sid": "EncryptSyntheticEvidence",
            "Effect": "Allow",
            "Action": "kms:GenerateDataKey",
            "Resource": KEY_ARN,
            "Condition": EVIDENCE_THROUGH_S3,
        },
    }
    assert render("key-validation-writer.json.tftpl", WRITER_KEY_USE) == {
        "Sid": "ValidationWriterEncryptsEvidence",
        "Effect": "Allow",
        "Principal": {"AWS": VALIDATION_WRITER},
        "Action": "kms:GenerateDataKey",
        "Resource": "*",
        "Condition": EVIDENCE_THROUGH_S3,
    }


def test_the_validation_writer_can_upload_a_synthetic_object_to_each_bucket_but_not_read_it() -> (
    None
):
    """A single-part PutObject needs kms:GenerateDataKey for an SSE-KMS bucket, and S3 asks
    for it with the bucket's ARN as encryption context when Bucket Keys are enabled."""
    policy = render("validation-writer.json.tftpl", WRITER)
    key_policy = render("key.json.tftpl", KEY)
    key_policy["Statement"].append(render("key-validation-writer.json.tftpl", WRITER_KEY_USE))
    through_s3 = {"kms:ViaService": f"s3.{REGION}.amazonaws.com"}
    evidence = {**through_s3, "kms:EncryptionContext:aws:s3:arn": EVIDENCE}
    for bucket in (EVIDENCE, CUR):
        assert allows(policy, "s3:PutObject", f"{bucket}/sandbox-validation/object", {})
    assert allows(policy, "kms:GenerateDataKey", KEY_ARN, evidence)
    assert allows(key_policy, "kms:GenerateDataKey", "*", evidence, principal=VALIDATION_WRITER)
    without_bucket_key = {
        **through_s3,
        "kms:EncryptionContext:aws:s3:arn": f"{EVIDENCE}/sandbox-validation/object",
    }
    refused = [
        (policy, "s3:GetObject", f"{EVIDENCE}/sandbox-validation/object", {}, None),
        (policy, "s3:DeleteObjectVersion", f"{EVIDENCE}/sandbox-validation/object", {}, None),
        (policy, "s3:PutBucketPolicy", EVIDENCE, {}, None),
        (policy, "kms:Decrypt", KEY_ARN, evidence, None),
        (policy, "kms:GenerateDataKey", KEY_ARN, without_bucket_key, None),
        (key_policy, "kms:Decrypt", "*", evidence, VALIDATION_WRITER),
        (key_policy, "kms:GenerateDataKey", "*", without_bucket_key, VALIDATION_WRITER),
    ]
    for document, action, resource, context, principal in refused:
        assert not allows(document, action, resource, context, principal=principal), action


# What the S3 reader requests, and what AWS documents each request as needing


EVIDENCE_NAME = EVIDENCE.removeprefix("arn:aws:s3:::")
CUR_NAME = CUR.removeprefix("arn:aws:s3:::")
ENCRYPTED_WITH_THE_KEY = {EVIDENCE_NAME: True, CUR_NAME: False}
"""The evidence bucket is encrypted with the registration key, with S3 Bucket Keys, whose
encryption context is the bucket's ARN; the CUR bucket with SSE-S3, which uses no key of ours.
`terraform test` checks both settings."""
SENT_PARAMETERS = {"Bucket", "Key", "VersionId", "ExpectedBucketOwner", "ChecksumMode"}


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Body:
    def iter_chunks(self, chunk_size: int) -> Any:
        return iter([b"x"])

    def close(self) -> None:
        pass


class RecordingS3:
    """Answers as S3 does for one stored version, or as for a version that is missing, and
    records every request the reader sends."""

    def __init__(self, *, missing: bool = False) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.missing = missing
        self.exceptions = SimpleNamespace(ClientError=_ClientError)

    def head_object(self, **parameters: Any) -> dict[str, Any]:
        self.requests.append(("HeadObject", parameters))
        if self.missing:
            raise _ClientError("404")
        return {
            "VersionId": parameters["VersionId"],
            "ContentLength": 1,
            "ETag": '"etag"',
            "LastModified": datetime(2026, 12, 1, tzinfo=UTC),
        }

    def get_object(self, **parameters: Any) -> dict[str, Any]:
        self.requests.append(("GetObject", parameters))
        if self.missing:
            raise _ClientError("NoSuchVersion")
        return {"VersionId": parameters["VersionId"], "Body": _Body()}


def reader_requests(bucket: str) -> list[tuple[str, dict[str, Any]]]:
    """Every request the reader sends to read a version's facts and bytes, and to tell a
    missing version from a missing key."""
    location = ObjectLocation(bucket=bucket, key="raw/object.json", version_id="v1")
    present = RecordingS3()
    S3Reader(present).head(location, ACCOUNT)
    list(S3Reader(present).stream(location, ACCOUNT, 1024))
    missing = RecordingS3(missing=True)
    with pytest.raises(VersionNotFound):
        S3Reader(missing).head(location, ACCOUNT)
    return present.requests + missing.requests


Need = tuple[str, str, dict[str, str]]


def needs(operation: str, parameters: dict[str, Any]) -> list[Need]:
    """The permissions one request needs, as action, resource and request context.

    HeadObject and GetObject need `s3:GetObject`, and `s3:GetObjectVersion` for a named
    version. HeadObject answers 404 for a missing object only with `s3:ListBucket` on the
    bucket, which the reader needs to tell a missing version from a refusal. GetObject of an
    object encrypted with a KMS key needs `kms:Decrypt`; HeadObject with checksum mode needs
    `kms:Decrypt` and `kms:GenerateDataKey`, in both the identity policy and the key policy.
    S3 calls KMS on the reader's behalf, with the bucket's ARN as encryption context."""
    bucket = parameters["Bucket"]
    bucket_arn = f"arn:aws:s3:::{bucket}"
    object_arn = f"{bucket_arn}/{parameters['Key']}"
    needed: list[Need] = [("s3:GetObject", object_arn, {})]
    if "VersionId" in parameters:
        needed.append(("s3:GetObjectVersion", object_arn, {}))
    key_actions = []
    if operation == "HeadObject":
        needed.append(("s3:ListBucket", bucket_arn, {}))
        if parameters.get("ChecksumMode") == "ENABLED":
            key_actions = ["kms:Decrypt", "kms:GenerateDataKey"]
    elif operation == "GetObject":
        key_actions = ["kms:Decrypt"]
    if ENCRYPTED_WITH_THE_KEY[bucket]:
        through_s3 = {
            "kms:ViaService": f"s3.{REGION}.amazonaws.com",
            "kms:EncryptionContext:aws:s3:arn": bucket_arn,
        }
        needed += [(action, KEY_ARN, through_s3) for action in key_actions]
    return needed


def allows(
    document: dict[str, Any],
    action: str,
    resource: str,
    context: dict[str, str],
    principal: str | None = None,
) -> bool:
    """Whether an Allow statement grants the action on the resource in this context. The
    documents evaluated here hold no Deny and only these condition operators."""
    for statement in document["Statement"]:
        assert statement["Effect"] == "Allow"
        if principal is not None and principal not in _listed(
            statement["Principal"].get("AWS", [])
        ):
            continue
        if not any(fnmatchcase(action, granted) for granted in _listed(statement["Action"])):
            continue
        if not any(fnmatchcase(resource, granted) for granted in _listed(statement["Resource"])):
            continue
        conditions = statement.get("Condition", {})
        assert set(conditions) <= {"StringEquals", "ArnEquals"}
        if all(
            key in context and context[key] in _listed(value)
            for operator in conditions.values()
            for key, value in operator.items()
        ):
            return True
    return False


ROLES = [
    ("registration-role.json.tftpl", REGISTRATION, REGISTRATION_ROLE),
    ("operator-role.json.tftpl", OPERATOR_ROLE_VALUES, OPERATOR_ROLE),
]


def test_the_reader_sends_only_the_requests_modelled_here() -> None:
    for bucket in (EVIDENCE_NAME, CUR_NAME):
        requests = reader_requests(bucket)
        assert [operation for operation, _ in requests] == [
            "HeadObject",
            "GetObject",
            "HeadObject",
            "GetObject",
        ]
        for operation, parameters in requests:
            assert set(parameters) <= SENT_PARAMETERS, operation
            assert parameters["VersionId"] == "v1"
            assert parameters.get("ChecksumMode") == (
                "ENABLED" if operation == "HeadObject" else None
            )


@pytest.mark.parametrize(("template", "values", "role"), ROLES)
@pytest.mark.parametrize("bucket", [EVIDENCE_NAME, CUR_NAME])
def test_each_role_and_the_key_policy_grant_everything_the_reader_requests(
    template: str, values: dict[str, Any], role: str, bucket: str
) -> None:
    policy = render(template, values)
    key_policy = render("key.json.tftpl", KEY)
    for operation, parameters in reader_requests(bucket):
        for action, resource, context in needs(operation, parameters):
            assert allows(policy, action, resource, context), (operation, action, resource)
            if action.startswith("kms:"):
                assert allows(key_policy, action, "*", context, principal=role), (
                    operation,
                    action,
                )


@pytest.mark.parametrize(("template", "values", "role"), ROLES)
def test_the_key_is_usable_only_through_s3_for_the_evidence_bucket(
    template: str, values: dict[str, Any], role: str
) -> None:
    policy = render(template, values)
    through_s3 = {"kms:ViaService": f"s3.{REGION}.amazonaws.com"}
    evidence = {**through_s3, "kms:EncryptionContext:aws:s3:arn": EVIDENCE}
    assert allows(policy, "kms:Decrypt", KEY_ARN, evidence)
    another_key = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/11111111-1111-4111-8111-111111111111"
    refused = [
        ("kms:Decrypt", KEY_ARN, {}),
        ("kms:Decrypt", KEY_ARN, through_s3),
        ("kms:Decrypt", KEY_ARN, {**through_s3, "kms:EncryptionContext:aws:s3:arn": CUR}),
        ("kms:Decrypt", KEY_ARN, {**evidence, "kms:ViaService": f"sqs.{REGION}.amazonaws.com"}),
        ("kms:Decrypt", another_key, evidence),
        ("kms:Encrypt", KEY_ARN, evidence),
        ("kms:ReEncryptFrom", KEY_ARN, evidence),
        ("kms:CreateGrant", KEY_ARN, evidence),
        ("kms:GenerateDataKeyWithoutPlaintext", KEY_ARN, evidence),
    ]
    for action, resource, context in refused:
        assert not allows(policy, action, resource, context), (action, resource, context)


@pytest.mark.parametrize(("template", "values", "role"), ROLES)
def test_no_role_writes_or_deletes_in_either_bucket(
    template: str, values: dict[str, Any], role: str
) -> None:
    policy = render(template, values)
    for bucket in (EVIDENCE, CUR):
        for action in (
            "s3:PutObject",
            "s3:PutObjectAcl",
            "s3:DeleteObject",
            "s3:DeleteObjectVersion",
            "s3:RestoreObject",
        ):
            assert not allows(policy, action, f"{bucket}/raw/object.json", {}), action
        for action in ("s3:PutBucketPolicy", "s3:PutBucketVersioning", "s3:DeleteBucket"):
            assert not allows(policy, action, bucket, {}), action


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


# The sandbox validation's budget stop action, and the teardown it must never block


SANDBOX = ROOT.parents[1] / "sandbox-validation"
WORKING_ROLES = ["<deployer-role-name>", "<operator-role-name>", "<validation-writer-role-name>"]
TEARDOWN_ON_BUCKETS = [
    ("s3:DeleteObjectVersion", "/*"),
    ("s3:DeleteObject", "/*"),
    ("s3:ListBucketVersions", ""),
    ("s3:DeleteBucketPolicy", ""),
    ("s3:DeleteBucket", ""),
]
TEARDOWN_ON_KEY = ["kms:DescribeKey", "kms:DeleteAlias", "kms:ScheduleKeyDeletion"]


def _sandbox(name: str) -> dict[str, Any]:
    document: dict[str, Any] = json.loads((SANDBOX / name).read_text("utf-8"))
    return document


def _denied(document: dict[str, Any], action: str, resource: str, principal: str) -> bool:
    """Whether a Deny statement of a bucket or queue policy refuses a request made over TLS.
    The policies here deny only with these two conditions."""
    for statement in document["Statement"]:
        if statement["Effect"] != "Deny":
            continue
        if not any(fnmatchcase(action, denied) for denied in _listed(statement["Action"])):
            continue
        if not any(fnmatchcase(resource, denied) for denied in _listed(statement["Resource"])):
            continue
        condition = statement["Condition"]
        assert set(condition) <= {"Bool", "ArnNotEquals"}
        if condition.get("Bool") == {"aws:SecureTransport": "false"}:
            continue
        if principal not in condition["ArnNotEquals"]["aws:PrincipalArn"]:
            return True
    return False


def test_the_budget_stop_action_applies_a_deny_policy_to_the_working_roles_only() -> None:
    action = _sandbox("budget-action.json")
    assert action["ActionType"] == "APPLY_IAM_POLICY", "an SCP would also bind the administrator"
    assert (action["ApprovalModel"], action["NotificationType"]) == ("AUTOMATIC", "ACTUAL")
    assert action["ActionThreshold"] == {
        "ActionThresholdValue": 10.0,
        "ActionThresholdType": "ABSOLUTE_VALUE",
    }
    assert action["Definition"] == {
        "IamActionDefinition": {
            "PolicyArn": "arn:aws:iam::<sandbox-account-id>:policy/registration-sandbox-validation-stop",
            "Roles": WORKING_ROLES,
        }
    }
    assert "administrator" not in json.dumps(action["Definition"])
    (stop,) = statements(_sandbox("stop-policy.json")).values()
    assert stop == {
        "Sid": "StopTheSandboxValidation",
        "Effect": "Deny",
        "Action": "*",
        "Resource": "*",
    }


def test_the_sandbox_files_hold_placeholders_and_no_account() -> None:
    for path in SANDBOX.iterdir():
        text = path.read_text("utf-8")
        assert re.search(r"[0-9]{12}", text) is None, path.name
        assert "@" not in text, path.name


@pytest.mark.parametrize(
    ("template", "bucket", "values"),
    [
        ("evidence-bucket.json.tftpl", EVIDENCE, EVIDENCE_VALUES),
        ("cur-bucket.json.tftpl", CUR, {"account_id": ACCOUNT}),
    ],
)
def test_no_bucket_policy_keeps_the_administrator_from_emptying_and_deleting_its_bucket(
    template: str, bucket: str, values: dict[str, Any]
) -> None:
    policy = render(
        template, {"bucket_arn": bucket, "protected_by": [ADMINISTRATOR, DEPLOYER], **values}
    )
    for action, suffix in TEARDOWN_ON_BUCKETS:
        assert not _denied(policy, action, bucket + suffix, ADMINISTRATOR), action
    anyone_else = f"arn:aws:iam::{ACCOUNT}:role/someone-else"
    assert _denied(policy, "s3:DeleteObjectVersion", f"{bucket}/*", anyone_else)


def test_the_key_and_queue_policies_leave_the_teardown_to_the_administrator() -> None:
    key = render("key.json.tftpl", KEY)
    for action in TEARDOWN_ON_KEY:
        assert allows(key, action, "*", {}, principal=ADMINISTRATOR), action
    queue = render("queue-from-rule.json.tftpl", {"queue_arn": QUEUE, "rule_arn": RULE})
    assert not _denied(queue, "sqs:DeleteQueue", QUEUE, ADMINISTRATOR)
