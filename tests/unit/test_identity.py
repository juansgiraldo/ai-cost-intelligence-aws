"""Protect identity stability, scope, and component boundaries."""

import pytest

from ai_cost_intelligence.normalization.identity import (
    bedrock_usage_id,
    litellm_usage_id,
    stable_id,
)


def test_identity_encoding_remains_compatible():
    result = stable_id(
        "example.record",
        account_id="acct-001",
        record_id="record-001",
    )

    assert result == ("f2ad64fa98ae14736226767d5e9efa45e6441e64e508f7b2be9d3a86f9b6836e")


def test_argument_order_does_not_change_identity():
    assert stable_id("example", account="a", record="b") == stable_id(
        "example", record="b", account="a"
    )


def test_component_boundaries_are_preserved():
    assert stable_id("example", left="a|b", right="c") != stable_id(
        "example", left="a", right="b|c"
    )


def test_component_names_are_part_of_identity():
    assert stable_id("example", request_id="123") != stable_id("example", event_id="123")


def test_namespace_is_part_of_identity():
    assert stable_id("source_a", record_id="123") != stable_id("source_b", record_id="123")


@pytest.mark.parametrize("field", ["account_id", "region", "request_id"])
def test_bedrock_identity_includes_source_scope(field):
    original = {"account_id": "111111111111", "region": "us-east-1", "request_id": "request-001"}
    changed = {**original, field: "different-value"}

    assert bedrock_usage_id(**original) != bedrock_usage_id(**changed)


@pytest.mark.parametrize("field", ["gateway_deployment_id", "gateway_event_id"])
def test_gateway_identity_includes_deployment_and_event(field):
    original = {
        "gateway_deployment_id": "gateway-001",
        "gateway_event_id": "event-001",
    }
    changed = {**original, field: "different-value"}

    assert litellm_usage_id(**original) != litellm_usage_id(**changed)


@pytest.mark.parametrize("value", [None, "", "  ", 123])
def test_rejects_missing_or_invalid_identity_component(value):
    with pytest.raises(ValueError, match="identity component"):
        stable_id("example", request_id=value)


def test_rejects_identity_without_components():
    with pytest.raises(ValueError, match="at least one component"):
        stable_id("example")


@pytest.mark.parametrize("namespace", ["", "  "])
def test_rejects_blank_namespace(namespace):
    with pytest.raises(ValueError, match="namespace"):
        stable_id(namespace, record_id="123")
