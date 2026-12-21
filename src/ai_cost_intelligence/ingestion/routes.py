"""The route configuration that classifies each object, never the event's own claims.

Whoever writes an object chooses its key, so a key can name any account or period. A
reviewed configuration, `registration-routes/v1`, lists every raw bucket with its owner and
the routes that give each key its source profile, role, scope and batch. Its SHA-256 is
recorded in every registration.

A value the configuration cannot establish is left unknown with a reason, never guessed and
never taken from the event. No route, or an unknown scope, leaves an object unrouted. A key
outside its route's documented layout is an `unrecognized_object`: recorded, but never
claimed by batch processing.
"""

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256

from ai_cost_intelligence.ingestion import strict_json
from ai_cost_intelligence.ingestion.strict_json import StrictJsonError
from ai_cost_intelligence.scenario.declarations import (
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE,
    CUR_DELIVERY_PROFILE,
    LITELLM_PAYLOAD_PROFILE,
)

SCHEMA = "registration-routes/v1"

BEDROCK_LAYOUT = "bedrock-invocation-logs"
CUR_LAYOUT = "cur2-create-new"
UNBATCHED_LAYOUT = "unbatched"

USAGE_ACCOUNT = "usage_account"
PAYER_ACCOUNT = "payer_account"
GATEWAY_NAMESPACE = "gateway_namespace"

LAYOUT_FOR_PROFILE = {
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE: BEDROCK_LAYOUT,
    CUR_DELIVERY_PROFILE: CUR_LAYOUT,
    LITELLM_PAYLOAD_PROFILE: UNBATCHED_LAYOUT,
}
SCOPE_FOR_PROFILE = {
    BEDROCK_MODEL_INVOCATION_LOG_PROFILE: USAGE_ACCOUNT,
    CUR_DELIVERY_PROFILE: PAYER_ACCOUNT,
    LITELLM_PAYLOAD_PROFILE: GATEWAY_NAMESPACE,
}

INVOCATION_LOG = "invocation_log"
DATA_FILE = "data_file"
EXECUTION_MANIFEST = "execution_manifest"
LATEST_MANIFEST_POINTER = "latest_manifest_pointer"
GATEWAY_PAYLOAD = "gateway_payload"
UNRECOGNIZED_OBJECT = "unrecognized_object"

NO_ROUTE = "no_route"
LAYOUT_NOT_RECOGNIZED = "layout_not_recognized"
ACCOUNT_NOT_ALLOWED = "account_not_allowed"
ACCOUNT_SEGMENT_MISSING = "account_segment_missing"
OVERWRITE_MODE_UNSUPPORTED = "overwrite_mode_unsupported"
NO_BATCH_RULE = "no_batch_rule"

KEY_SEGMENT_ALLOWED = "key_segment_allowed"
CONFIGURED = "configured"

_ACCOUNT = re.compile(r"[0-9]{12}")
_BEDROCK_FOLDER = re.compile(r"AWSLogs/(?P<account>[^/]+)/BedrockModelInvocationLogs/(?P<rest>.*)")
_BEDROCK_FILE = re.compile(
    r"(?P<region>[a-z0-9-]+)/(?P<year>[0-9]{4})/(?P<month>[0-9]{2})/(?P<day>[0-9]{2})/"
    r"(?P<hour>[0-9]{2})/[^/]+\.json\.gz"
)
_PERIOD = r"BILLING_PERIOD=(?P<period>[0-9]{4}-(?:0[1-9]|1[0-2]))"
_EXECUTION = r"(?P<execution>(?P<timestamp>[0-9]{8}T[0-9]{6}Z)-[^/]+)"
"""`{timestamp}-{execution-id}`. AWS documents the folder as the time the export ran and the
execution's unique id, without a format for either; the timestamp is recognized in the form
the delivered CUR profile already reads, and the id is any non-empty folder-name remainder."""
_EXECUTION_TIMESTAMP = "%Y%m%dT%H%M%SZ"
_CUR_EXECUTION_DATA = re.compile(rf"data/{_PERIOD}/{_EXECUTION}/[^/]+")
_CUR_EXECUTION_MANIFEST = re.compile(rf"metadata/{_PERIOD}/{_EXECUTION}/(?P<file>[^/]+)")
_CUR_LATEST_MANIFEST = re.compile(rf"metadata/{_PERIOD}/(?P<file>[^/]+)")
_CUR_OVERWRITE_DATA = re.compile(rf"data/{_PERIOD}/[^/]+")


class RoutesError(ValueError):
    """The route configuration is refused.

    `json_problem` is set when the document itself cannot be read as one JSON value: a fixed
    description from `strict_json` that quotes nothing from the document. Other refusals
    name the routes, buckets or accounts at fault, so they are for the person reviewing
    the configuration, not for a log."""

    def __init__(self, message: str, *, json_problem: str | None = None) -> None:
        super().__init__(message)
        self.json_problem = json_problem


@dataclass(frozen=True)
class Route:
    route_id: str
    bucket: str
    key_prefix: str
    source_profile: str
    layout: str
    scope_kind: str
    allowed_accounts: frozenset[str] = frozenset()
    account: str | None = None
    namespace: str | None = None
    export_name: str | None = None


@dataclass(frozen=True)
class Classification:
    """What the configuration establishes about one key. Each `None` value has a reason."""

    route_id: str | None
    source_profile: str | None
    object_role: str | None
    scope_kind: str | None
    scope_value: str | None
    scope_basis: str | None
    batch_key: str | None
    route_reason: str | None = None
    scope_reason: str | None = None
    batch_reason: str | None = None


@dataclass(frozen=True)
class RouteConfiguration:
    owners: dict[str, str]
    routes: tuple[Route, ...]
    digest: str

    def owner(self, bucket: str) -> str | None:
        """The configured owner account of a raw bucket, or None for an unlisted bucket."""
        return self.owners.get(bucket)

    def classify(self, bucket: str, key: str) -> Classification:
        for route in self.routes:
            if route.bucket == bucket and key.startswith(route.key_prefix):
                return _classify(route, key[len(route.key_prefix) :])
        return Classification(
            None, None, None, None, None, None, None, NO_ROUTE, NO_ROUTE, NO_ROUTE
        )


def load_routes(document: bytes) -> RouteConfiguration:
    """Load a reviewed route configuration, refusing anything that could match a key twice,
    and a document that could be read two ways: a key repeated in any object, or a number
    that is not finite (`strict_json`)."""
    problem: str | None = None
    try:
        data = strict_json.loads(document)
    except StrictJsonError as error:
        problem = error.problem
    if problem is not None:
        raise RoutesError(f"the route configuration {problem}", json_problem=problem)
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise RoutesError(f"the route configuration must have schema {SCHEMA!r}")
    owners = _owners(data.get("buckets"))
    routes = data.get("routes")
    if not isinstance(routes, list) or not routes:
        raise RoutesError("routes must be a non-empty list")
    loaded = tuple(_route(entry, owners) for entry in routes)
    ids = [route.route_id for route in loaded]
    if len(set(ids)) != len(ids):
        raise RoutesError("route ids must be unique")
    for first in loaded:
        for second in loaded:
            if (
                first is not second
                and first.bucket == second.bucket
                and second.key_prefix.startswith(first.key_prefix)
            ):
                raise RoutesError(
                    f"routes {first.route_id!r} and {second.route_id!r} overlap in bucket "
                    f"{first.bucket!r}"
                )
    return RouteConfiguration(owners, loaded, sha256(document).hexdigest())


def _owners(buckets: object) -> dict[str, str]:
    if not isinstance(buckets, list) or not buckets:
        raise RoutesError("buckets must be a non-empty list")
    owners: dict[str, str] = {}
    for entry in buckets:
        if not isinstance(entry, dict):
            raise RoutesError("each bucket must be an object")
        name = _required_text(entry, "name", "bucket")
        if name in owners:
            raise RoutesError(f"bucket {name!r} is listed twice")
        owners[name] = _account(entry.get("owner_account"), f"owner of bucket {name!r}")
    return owners


def _route(entry: object, owners: dict[str, str]) -> Route:
    if not isinstance(entry, dict):
        raise RoutesError("each route must be an object")
    route_id = _required_text(entry, "route_id", "route")
    where = f"route {route_id!r}"
    bucket = _required_text(entry, "bucket", where)
    if bucket not in owners:
        raise RoutesError(f"{where} names unlisted bucket {bucket!r}")
    prefix = _required_text(entry, "key_prefix", where)
    if not prefix.endswith("/"):
        raise RoutesError(f"{where}: key_prefix must end with '/'")
    profile = _required_text(entry, "source_profile", where)
    if profile not in LAYOUT_FOR_PROFILE:
        raise RoutesError(f"{where}: unknown source profile {profile!r}")
    layout = _required_text(entry, "layout", where)
    if layout != LAYOUT_FOR_PROFILE[profile]:
        raise RoutesError(f"{where}: layout {layout!r} does not suit profile {profile!r}")
    scope = entry.get("scope")
    if not isinstance(scope, dict):
        raise RoutesError(f"{where}: scope must be an object")
    kind = _required_text(scope, "kind", where)
    if kind != SCOPE_FOR_PROFILE[profile]:
        raise RoutesError(f"{where}: scope kind {kind!r} does not suit profile {profile!r}")
    route = Route(route_id, bucket, prefix, profile, layout, kind)
    if kind == USAGE_ACCOUNT:
        allowed = scope.get("allowed_accounts")
        if not isinstance(allowed, list) or not allowed:
            raise RoutesError(f"{where}: allowed_accounts must be a non-empty list")
        accounts = frozenset(_account(a, f"{where} allowed account") for a in allowed)
        return replace(route, allowed_accounts=accounts)
    if kind == PAYER_ACCOUNT:
        export_name = _required_text(entry, "export_name", where)
        if "/" in export_name:
            raise RoutesError(f"{where}: export_name must not contain '/'")
        account = _account(scope.get("account"), f"{where} payer account")
        return replace(route, account=account, export_name=export_name)
    return replace(route, namespace=_required_text(scope, "namespace", where))


def _required_text(entry: dict[str, object], name: str, where: str) -> str:
    value = entry.get(name)
    if not isinstance(value, str) or not value:
        raise RoutesError(f"{where}: {name} must be a non-empty string")
    return value


def _account(value: object, what: str) -> str:
    if not isinstance(value, str) or not _ACCOUNT.fullmatch(value):
        raise RoutesError(f"{what} must be a twelve-digit account id")
    return value


def _classify(route: Route, relative: str) -> Classification:
    if route.layout == BEDROCK_LAYOUT:
        return _classify_bedrock(route, relative)
    if route.layout == CUR_LAYOUT:
        return _classify_cur(route, relative)
    return _classified(route, GATEWAY_PAYLOAD, route.namespace, CONFIGURED, None, NO_BATCH_RULE)


def _classified(
    route: Route,
    role: str,
    scope_value: str | None,
    scope_basis_or_reason: str,
    batch_key: str | None,
    batch_reason: str | None,
) -> Classification:
    known = scope_value is not None
    return Classification(
        route_id=route.route_id,
        source_profile=route.source_profile,
        object_role=role,
        scope_kind=route.scope_kind,
        scope_value=scope_value,
        scope_basis=scope_basis_or_reason if known else None,
        batch_key=batch_key,
        scope_reason=None if known else scope_basis_or_reason,
        batch_reason=batch_reason,
    )


def _classify_bedrock(route: Route, relative: str) -> Classification:
    folder = _BEDROCK_FOLDER.fullmatch(relative)
    if folder is None:
        return _classified(
            route, UNRECOGNIZED_OBJECT, None, ACCOUNT_SEGMENT_MISSING, None, LAYOUT_NOT_RECOGNIZED
        )
    account = folder.group("account")
    allowed = account in route.allowed_accounts
    scope_value = account if allowed else None
    scope = KEY_SEGMENT_ALLOWED if allowed else ACCOUNT_NOT_ALLOWED
    log = _BEDROCK_FILE.fullmatch(folder.group("rest"))
    day = _day(log.group("year"), log.group("month"), log.group("day")) if log else None
    if log is None or day is None or int(log.group("hour")) > 23:
        return _classified(
            route, UNRECOGNIZED_OBJECT, scope_value, scope, None, LAYOUT_NOT_RECOGNIZED
        )
    batch = f"{route.route_id}/{account}/{log.group('region')}/{day}"
    return _classified(route, INVOCATION_LOG, scope_value, scope, batch, None)


def _day(year: str, month: str, day: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _classify_cur(route: Route, relative: str) -> Classification:
    def classified(role: str, batch: str | None, reason: str | None) -> Classification:
        return _classified(route, role, route.account, CONFIGURED, batch, reason)

    manifests = {f"{route.export_name}-Manifest.json", "Manifest.json"}
    if match := _execution(_CUR_EXECUTION_DATA, relative):
        return classified(DATA_FILE, _cur_batch(route, match), None)
    if match := _execution(_CUR_EXECUTION_MANIFEST, relative):
        if match.group("file") in manifests:
            return classified(EXECUTION_MANIFEST, _cur_batch(route, match), None)
    elif match := _CUR_LATEST_MANIFEST.fullmatch(relative):
        if match.group("file") in manifests:
            return classified(LATEST_MANIFEST_POINTER, None, LATEST_MANIFEST_POINTER)
    elif _CUR_OVERWRITE_DATA.fullmatch(relative):
        return classified(DATA_FILE, None, OVERWRITE_MODE_UNSUPPORTED)
    return classified(UNRECOGNIZED_OBJECT, None, LAYOUT_NOT_RECOGNIZED)


def _execution(pattern: re.Pattern[str], relative: str) -> re.Match[str] | None:
    """A match of an execution folder whose timestamp is a real UTC date and time."""
    match = pattern.fullmatch(relative)
    if match is None:
        return None
    try:
        datetime.strptime(match.group("timestamp"), _EXECUTION_TIMESTAMP)
    except ValueError:
        return None
    return match


def _cur_batch(route: Route, match: re.Match[str]) -> str:
    period, execution = match.group("period"), match.group("execution")
    return f"{route.route_id}/{route.export_name}/BILLING_PERIOD={period}/{execution}"
