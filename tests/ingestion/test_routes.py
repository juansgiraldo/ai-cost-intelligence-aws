"""The route configuration: loading and its refusals, and the classification of every
documented key layout."""

import copy
import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
from registration_support import (
    BEDROCK_KEY,
    CUR_BUCKET,
    CUR_DATA_KEY,
    EVIDENCE_BUCKET,
    GATEWAY_KEY,
    OWNER,
    PAYER,
    ROUTES,
    routes_document,
)

from ai_cost_intelligence.ingestion.routes import RoutesError, load_routes

SPECIFICATION = Path(__file__).parents[2] / "docs" / "raw-object-registration.md"


def _routes() -> dict[str, Any]:
    return copy.deepcopy(ROUTES)


def _refused(routes: dict[str, Any] | bytes) -> str:
    document = routes if isinstance(routes, bytes) else routes_document(routes)
    with pytest.raises(RoutesError) as raised:
        load_routes(document)
    return str(raised.value)


def test_the_specification_example_loads() -> None:
    text = SPECIFICATION.read_text("utf-8")
    match = re.search(
        r"```json\n(\{\n  \"schema\": \"registration-routes/v1\".*?)\n```", text, re.DOTALL
    )
    assert match is not None
    loaded = load_routes(match.group(1).encode())
    assert [route.route_id for route in loaded.routes] == [
        "bedrock-invocation-logs",
        "cur-bedrock",
        "gateway-payloads",
    ]


def test_the_digest_is_the_sha256_of_the_document_as_packaged() -> None:
    document = routes_document()
    assert load_routes(document).digest == hashlib.sha256(document).hexdigest()
    assert load_routes(document + b"\n").digest != load_routes(document).digest


def test_loading_refuses_what_could_match_a_key_twice_or_name_a_wrong_scope() -> None:
    def changed(edit: Any) -> dict[str, Any]:
        routes = _routes()
        edit(routes)
        return routes

    first = 0
    cases = {
        "schema": changed(lambda r: r.update(schema="registration-routes/v2")),
        "no buckets": changed(lambda r: r.update(buckets=[])),
        "duplicate bucket": changed(lambda r: r["buckets"].append(dict(r["buckets"][0]))),
        "bad owner": changed(lambda r: r["buckets"][0].update(owner_account="1234")),
        "no routes": changed(lambda r: r.update(routes=[])),
        "duplicate route id": changed(
            lambda r: r["routes"][2].update(route_id=r["routes"][first]["route_id"])
        ),
        "unlisted bucket": changed(lambda r: r["routes"][first].update(bucket="unlisted")),
        "empty prefix": changed(lambda r: r["routes"][first].update(key_prefix="")),
        "prefix without slash": changed(lambda r: r["routes"][first].update(key_prefix="bedrock")),
        "same prefix": changed(lambda r: r["routes"][2].update(key_prefix="bedrock/")),
        "nested prefix": changed(lambda r: r["routes"][2].update(key_prefix="bedrock/gateway/")),
        "unknown profile": changed(lambda r: r["routes"][first].update(source_profile="x/1")),
        "layout for another profile": changed(
            lambda r: r["routes"][first].update(layout="unbatched")
        ),
        "scope for another profile": changed(
            lambda r: r["routes"][1].update(
                scope={"kind": "usage_account", "allowed_accounts": [OWNER]}
            )
        ),
        "empty allow-list": changed(
            lambda r: r["routes"][first]["scope"].update(allowed_accounts=[])
        ),
        "bad allowed account": changed(
            lambda r: r["routes"][first]["scope"].update(allowed_accounts=["12345678901a"])
        ),
        "bad payer": changed(lambda r: r["routes"][1]["scope"].update(account="44445555666")),
        "missing export name": changed(lambda r: r["routes"][1].pop("export_name")),
        "export name with a slash": changed(lambda r: r["routes"][1].update(export_name="a/b")),
        "missing namespace": changed(lambda r: r["routes"][2]["scope"].pop("namespace")),
    }
    for name, routes in cases.items():
        assert _refused(routes), name
    assert _refused(b"not json")
    assert _refused(b"[]")


def test_a_prefix_never_matches_a_longer_folder_name() -> None:
    routes = _routes()
    routes["routes"][0]["key_prefix"] = "logs/"
    loaded = load_routes(routes_document(routes))
    assert loaded.classify(EVIDENCE_BUCKET, "logs2/AWSLogs/x").route_id is None
    assert loaded.classify(EVIDENCE_BUCKET, "logs/anything").route_id == "bedrock-invocation-logs"


def test_a_route_matches_only_in_its_own_bucket() -> None:
    loaded = load_routes(routes_document())
    assert loaded.classify(CUR_BUCKET, BEDROCK_KEY).route_id is None
    assert loaded.classify(EVIDENCE_BUCKET, BEDROCK_KEY).route_id == "bedrock-invocation-logs"


BEDROCK = "bedrock/AWSLogs/{account}/BedrockModelInvocationLogs/"


@pytest.mark.parametrize(
    ("key", "role", "scope", "batch"),
    [
        (
            BEDROCK_KEY,
            "invocation_log",
            (OWNER, "key_segment_allowed", None),
            ("bedrock-invocation-logs/111122223333/us-east-1/2026-11-03", None),
        ),
        (
            BEDROCK.format(account=OWNER) + "data/large-body.json",
            "unrecognized_object",
            (OWNER, "key_segment_allowed", None),
            (None, "layout_not_recognized"),
        ),
        (
            BEDROCK.format(account=OWNER) + "us-east-1/2026/02/30/10/f.json.gz",
            "unrecognized_object",
            (OWNER, "key_segment_allowed", None),
            (None, "layout_not_recognized"),
        ),
        (
            BEDROCK.format(account=OWNER) + "us-east-1/2026/11/03/24/f.json.gz",
            "unrecognized_object",
            (OWNER, "key_segment_allowed", None),
            (None, "layout_not_recognized"),
        ),
        (
            BEDROCK.format(account="999988887777") + "us-east-1/2026/11/03/10/f.json.gz",
            "invocation_log",
            (None, None, "account_not_allowed"),
            ("bedrock-invocation-logs/999988887777/us-east-1/2026-11-03", None),
        ),
        (
            "bedrock/2026/11/03/f.json.gz",
            "unrecognized_object",
            (None, None, "account_segment_missing"),
            (None, "layout_not_recognized"),
        ),
    ],
)
def test_bedrock_keys_take_the_usage_account_only_from_an_allowed_key_segment(
    key: str, role: str, scope: tuple[str | None, ...], batch: tuple[str | None, ...]
) -> None:
    found = load_routes(routes_document()).classify(EVIDENCE_BUCKET, key)
    assert found.route_id == "bedrock-invocation-logs"
    assert found.source_profile == "bedrock-model-invocation-log/1.0"
    assert found.object_role == role
    assert found.scope_kind == "usage_account"
    assert (found.scope_value, found.scope_basis, found.scope_reason) == scope
    assert (found.batch_key, found.batch_reason) == batch


CUR = "cur/ai-cost-export/"
EXECUTION = "BILLING_PERIOD=2026-11/20261103T101500Z-4f1c2a"
CUR_BATCH = f"cur-bedrock/ai-cost-export/{EXECUTION}"


@pytest.mark.parametrize(
    ("key", "role", "batch"),
    [
        (CUR_DATA_KEY, "data_file", (CUR_BATCH, None)),
        (
            f"{CUR}metadata/{EXECUTION}/ai-cost-export-Manifest.json",
            "execution_manifest",
            (CUR_BATCH, None),
        ),
        (f"{CUR}metadata/{EXECUTION}/Manifest.json", "execution_manifest", (CUR_BATCH, None)),
        (
            f"{CUR}metadata/BILLING_PERIOD=2026-11/Manifest.json",
            "latest_manifest_pointer",
            (None, "latest_manifest_pointer"),
        ),
        (
            f"{CUR}metadata/BILLING_PERIOD=2026-11/ai-cost-export-Manifest.json",
            "latest_manifest_pointer",
            (None, "latest_manifest_pointer"),
        ),
        (
            f"{CUR}data/BILLING_PERIOD=2026-11/ai-cost-export-00001.csv.gz",
            "data_file",
            (None, "overwrite_mode_unsupported"),
        ),
        (
            f"{CUR}metadata/{EXECUTION}/notes.txt",
            "unrecognized_object",
            (None, "layout_not_recognized"),
        ),
        (
            f"{CUR}metadata/BILLING_PERIOD=2026-11/other.json",
            "unrecognized_object",
            (None, "layout_not_recognized"),
        ),
        (
            f"{CUR}data/BILLING_PERIOD=2026-13/x/y.csv.gz",
            "unrecognized_object",
            (None, "layout_not_recognized"),
        ),
        (f"{CUR}README.txt", "unrecognized_object", (None, "layout_not_recognized")),
    ],
)
def test_cur_keys_are_scoped_to_the_payer_account_and_batched_by_execution(
    key: str, role: str, batch: tuple[str | None, ...]
) -> None:
    found = load_routes(routes_document()).classify(CUR_BUCKET, key)
    assert found.route_id == "cur-bedrock" and found.object_role == role
    assert (found.scope_kind, found.scope_value, found.scope_basis) == (
        "payer_account",
        PAYER,
        "configured",
    )
    assert (found.batch_key, found.batch_reason) == batch


def test_gateway_payloads_take_the_configured_namespace_and_no_batch() -> None:
    found = load_routes(routes_document()).classify(EVIDENCE_BUCKET, GATEWAY_KEY)
    assert (found.object_role, found.scope_kind, found.scope_value, found.scope_basis) == (
        "gateway_payload",
        "gateway_namespace",
        "gateway-production",
        "configured",
    )
    assert (found.batch_key, found.batch_reason) == (None, "no_batch_rule")


def test_a_key_under_no_route_has_nothing_classified() -> None:
    found = load_routes(routes_document()).classify(EVIDENCE_BUCKET, "example-key")
    assert found.route_id is found.object_role is found.scope_value is found.batch_key is None
    assert found.route_reason == found.scope_reason == found.batch_reason == "no_route"


EXECUTION_FOLDERS = [
    "20261102T000000Z-6f1c2a10-0000-4000-8000-000000000001",
    "20261103T101500Z-4f1c2a",
    "20261231T235959Z-e",
]
"""`{timestamp}-{execution-id}`: the first as the delivered CUR example scenario names it."""

MALFORMED_EXECUTION_FOLDERS = [
    "tmp",
    "latest",
    "20261103T101500Z",
    "20261103T101500Z-",
    "-4f1c2a",
    "20261303T101500Z-4f1c2a",
    "20261131T101500Z-4f1c2a",
    "20261103T241500Z-4f1c2a",
    "20261103T106000Z-4f1c2a",
    "20261103T101500-4f1c2a",
    "20261103101500Z-4f1c2a",
    "2026-11-03T10:15:00Z-4f1c2a",
    "x20261103T101500Z-4f1c2a",
]


def _execution_keys(folder: str) -> list[str]:
    period = "BILLING_PERIOD=2026-11"
    return [
        f"{CUR}data/{period}/{folder}/ai-cost-export-00001.csv.gz",
        f"{CUR}metadata/{period}/{folder}/ai-cost-export-Manifest.json",
        f"{CUR}metadata/{period}/{folder}/Manifest.json",
    ]


@pytest.mark.parametrize("folder", EXECUTION_FOLDERS)
def test_an_execution_folder_of_a_timestamp_and_an_execution_id_forms_a_batch(folder: str) -> None:
    routes = load_routes(routes_document())
    batch = f"cur-bedrock/ai-cost-export/BILLING_PERIOD=2026-11/{folder}"
    roles = [routes.classify(CUR_BUCKET, key) for key in _execution_keys(folder)]
    assert [found.object_role for found in roles] == [
        "data_file",
        "execution_manifest",
        "execution_manifest",
    ]
    assert {(found.batch_key, found.batch_reason) for found in roles} == {(batch, None)}


@pytest.mark.parametrize("folder", MALFORMED_EXECUTION_FOLDERS)
def test_a_malformed_execution_folder_is_an_unrecognized_object_without_a_batch(
    folder: str,
) -> None:
    routes = load_routes(routes_document())
    for key in _execution_keys(folder):
        found = routes.classify(CUR_BUCKET, key)
        assert found.object_role == "unrecognized_object", key
        assert (found.batch_key, found.batch_reason) == (None, "layout_not_recognized")
        assert (found.scope_kind, found.scope_value) == ("payer_account", PAYER)


# Strict JSON: a configuration that says two things, or a number that is not one, is refused.

REPEATED = {
    "owner_account": (
        '"owner_account": "111122223333"',
        '"owner_account": "111122223333", "owner_account": "999988887777"',
    ),
    "bucket": (
        '"bucket": "amzn-s3-demo-bucket1"',
        '"bucket": "amzn-s3-demo-bucket1", "bucket": "example-cur-bucket"',
    ),
    "key_prefix": ('"key_prefix": "bedrock/"', '"key_prefix": "bedrock/", "key_prefix": "x/"'),
    "scope": ('"scope": {', '"scope": {"kind": "gateway_namespace", "namespace": "n"}, "scope": {'),
    "schema": (
        '"schema": "registration-routes/v1"',
        '"schema": "registration-routes/v1", "schema": "registration-routes/v1"',
    ),
    "routes": ('"routes": [', '"routes": [], "routes": ['),
}


def _edited(old: str, new: str) -> bytes:
    text = routes_document().decode()
    assert old in text
    return text.replace(old, new, 1).encode()


@pytest.mark.parametrize("name", sorted(REPEATED))
def test_a_repeated_key_at_any_level_is_refused(name: str) -> None:
    assert "repeats a key" in _refused(_edited(*REPEATED[name]))


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
@pytest.mark.parametrize("where", ["top", "nested"])
def test_a_number_that_is_not_finite_is_refused_even_where_ignored(number, where) -> None:
    if where == "top":
        document = _edited('"schema": ', f'"unused": {number}, "schema": ')
    else:
        document = _edited('"scope": {', f'"unused": [{{"deep": {number}}}], "scope": {{')
    assert "not finite" in _refused(document)


def test_a_refusal_of_the_json_names_no_value_from_the_document() -> None:
    message = _refused(_edited(*REPEATED["owner_account"]))
    assert "111122223333" not in message and "999988887777" not in message
    assert OWNER not in _refused(b'{"schema": "registration-routes/v1", ' + OWNER.encode())


def test_finite_numbers_still_load_where_they_are_ignored() -> None:
    document = _edited(
        '"schema": ', '"unused": [0, -0.0, 1.5e3, 123456789012345678901234567890], "schema": '
    )
    assert load_routes(document).owner(EVIDENCE_BUCKET) == OWNER
