"""Deterministic identities scoped to the originating source."""

import json
from hashlib import sha256


def stable_id(namespace: str, **components: str) -> str:
    """Hash a versioned identity document with named string components."""
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("namespace must be a non-empty string")

    if not components:
        raise ValueError("identity requires at least one component")

    for name, value in components.items():
        if not name.strip() or not isinstance(value, str) or not value.strip():
            raise ValueError(f"identity component {name!r} must be a non-empty string")

    document = {
        "identity_version": 1,
        "namespace": namespace,
        "components": components,
    }

    encoded = json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )

    return sha256(encoded.encode("utf-8")).hexdigest()


def bedrock_usage_id(
    *,
    account_id: str,
    region: str,
    request_id: str,
) -> str:
    """Identify one provider-side Bedrock invocation observation."""
    return stable_id(
        "bedrock.invocation", account_id=account_id, region=region, request_id=request_id
    )


def litellm_usage_id(
    *,
    gateway_deployment_id: str,
    gateway_event_id: str,
) -> str:
    """Identify one gateway event within a LiteLLM deployment."""
    return stable_id(
        "litellm.gateway_event",
        gateway_deployment_id=gateway_deployment_id,
        gateway_event_id=gateway_event_id,
    )
