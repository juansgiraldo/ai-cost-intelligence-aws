"""Object identity is bucket, key and version id, and nothing else."""

import hashlib
import json

from registration_support import BEDROCK_KEY, World, derived_event

from ai_cost_intelligence.ingestion.identity import identity_holds, object_identity
from ai_cost_intelligence.ingestion.registration import Outcome


def _expected(bucket: str, key: str, version_id: str) -> str:
    """The identity document hashed independently of the code under test."""
    document = {
        "components": {"bucket": bucket, "key": key, "version_id": version_id},
        "identity_version": 1,
        "namespace": "raw-object",
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


def test_the_documented_event_has_its_golden_identity() -> None:
    world = World()
    result = world.register(derived_event())
    bucket, key, version = "amzn-s3-demo-bucket1", "example-key", "IYV3p45BT0ac8hjHg1houSdS1a.Mro8e"
    assert result.object_id == _expected(bucket, key, version)
    assert result.object_id == "6398f2c0bd003cba750a406aa4d7e6aa981004810ece06d93042e663649e2041"


def test_identity_ignores_the_event_id_the_request_id_and_the_sequencer() -> None:
    world = World()
    first = world.register(derived_event())
    event = derived_event(event_id="00000000-0000-0000-0000-000000000000", sequencer="0000000001")
    event["detail"]["request-id"] = "ANOTHERREQUEST"
    second = world.register(event)
    assert first.object_id == second.object_id
    assert second.outcome is Outcome.ALREADY_REGISTERED
    assert len(world.memory.items()) == 1


def test_a_new_version_of_the_same_key_is_a_new_registration() -> None:
    world = World()
    first_location = world.store(BEDROCK_KEY, b"first", version_id="v1")
    second_location = world.store(BEDROCK_KEY, b"first", version_id="v2")
    first = world.register(world.event(first_location))
    second = world.register(world.event(second_location))
    assert first.outcome is second.outcome is Outcome.REGISTERED
    assert first.object_id != second.object_id
    one, two = world.item(first_location), world.item(second_location)
    assert one["content_sha256"] == two["content_sha256"]
    assert one["discovered_at"] != two["discovered_at"]


def test_keys_differing_only_by_encoding_are_different_identities() -> None:
    assert object_identity("b", "red flower.jpg", "v") != object_identity(
        "b", "red+flower.jpg", "v"
    )


def test_an_item_identity_recomputes_from_its_stored_location() -> None:
    world = World()
    result = world.register(derived_event())
    assert result.object_id is not None
    item = world.item(result.object_id)
    assert identity_holds(item)
    assert not identity_holds({**item, "key": "another-key"})
    assert not identity_holds({**item, "object_id": "0" * 64})
    assert not identity_holds({name: v for name, v in item.items() if name != "version_id"})
