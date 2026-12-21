"""The registration tests run on the registry `REGISTRY_UNDER_TEST` names."""

import os

from registration_support import World


def test_the_world_uses_the_registry_under_test() -> None:
    expected = {"memory": "MemoryRegistry", "dynamodb": "ReferenceRegistry"}
    chosen = type(World().memory).__name__
    assert chosen == expected[os.environ.get("REGISTRY_UNDER_TEST", "memory")]
    print(f"registry under test: {chosen}")
