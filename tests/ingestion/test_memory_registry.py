"""The in-memory registry refuses what DynamoDB refuses, and stores items as DynamoDB does.

Registration is tested against the in-memory registry, so it must not accept an item or
update that DynamoDB would refuse, or apply one differently: then a test could pass here
and the same operation fail on AWS.
"""

import pytest

from ai_cost_intelligence.ingestion.memory import MemoryRegistry
from ai_cost_intelligence.ingestion.records import (
    EntryAbsent,
    Equals,
    Item,
    NotEquals,
    Update,
    check_attributes,
)


def _registry(**attributes: object) -> MemoryRegistry:
    registry = MemoryRegistry()
    item: Item = {"object_id": "obj", **attributes}  # type: ignore[dict-item]
    assert registry.put_new(item) is None
    return registry


def test_two_attributes_written_from_one_map_stay_separate() -> None:
    shared: dict = {}
    registry = _registry(conflicts=shared, repairs=shared)
    registry.update("obj", Update(entries=(("repairs", "op", "done"),)))
    assert registry.get("obj") == {"object_id": "obj", "conflicts": {}, "repairs": {"op": "done"}}


def test_an_item_read_back_shares_no_map_with_the_registry() -> None:
    registry = _registry(conflicts={})
    item = registry.get("obj")
    assert item is not None
    item["conflicts"]["x"] = "changed"  # type: ignore[index]
    assert registry.get("obj") == {"object_id": "obj", "conflicts": {}}


def test_a_number_is_added_only_to_a_number_or_to_nothing() -> None:
    registry = _registry(review_hold=True, label="text")
    for name in ("review_hold", "label"):
        with pytest.raises(ValueError, match="not a number"):
            registry.update("obj", Update(add=((name, 1),)))
    registry.update("obj", Update(add=(("duplicate_notifications", 1),)))
    assert registry.get("obj") == {
        "object_id": "obj",
        "review_hold": True,
        "label": "text",
        "duplicate_notifications": 1,
    }
    assert registry.writes == 2


@pytest.mark.parametrize(
    "attributes",
    [
        {"conflicts": {"": "x"}},
        {"key": "\ud800"},
        {"\ud800": "x"},
        {"count": 10**38},
        {"count": -(10**38)},
        {"nested": {"inner": {"": 1}}},
    ],
)
def test_an_item_dynamodb_would_refuse_is_refused(attributes: dict) -> None:
    with pytest.raises(ValueError):
        check_attributes({"object_id": "obj", **attributes})
    with pytest.raises(ValueError):
        MemoryRegistry().put_new({"object_id": "obj", **attributes})


@pytest.mark.parametrize("attributes", [{"note": ""}, {"conflicts": {"entry": ""}}])
def test_an_empty_string_is_refused_by_registration_s_own_rule(attributes: dict) -> None:
    """DynamoDB accepts an empty string in any attribute but a key. Registration never
    stores one, because an absent value is omitted with its reason, so the in-memory
    registry refuses it, more strictly than DynamoDB."""
    with pytest.raises(ValueError, match="empty string"):
        MemoryRegistry().put_new({"object_id": "obj", **attributes})


def test_the_largest_number_dynamodb_keeps_is_accepted() -> None:
    check_attributes({"object_id": "obj", "count": 10**38 - 1, "low": -(10**38 - 1)})


def test_an_addition_beyond_38_digits_is_refused_and_changes_nothing() -> None:
    registry = _registry(count=10**38 - 1)
    with pytest.raises(ValueError, match="38 digits"):
        registry.update("obj", Update(add=(("count", 1),)))
    assert registry.get("obj") == {"object_id": "obj", "count": 10**38 - 1}


@pytest.mark.parametrize(
    "build",
    [
        lambda: Update(),
        lambda: Update(conditions=(Equals("review_hold", False),)),
        lambda: Update(set=(("", True),)),
        lambda: Update(set=(("label", ""),)),
        lambda: Update(entries=(("conflicts", "", "x"),)),
        lambda: Update(remove=("",)),
        lambda: Update(add=(("count", True),)),
        lambda: Update(conditions=(EntryAbsent("repairs", ""),), set=(("x", 1),)),
        lambda: Update(conditions=(Equals("", 1),), set=(("x", 1),)),
    ],
)
def test_an_update_dynamodb_would_refuse_cannot_be_built(build) -> None:
    with pytest.raises((ValueError, TypeError)):
        build()


@pytest.mark.parametrize("kind", [Equals, NotEquals])
def test_conditions_compare_scalars_only(kind) -> None:
    with pytest.raises(TypeError, match="never maps"):
        kind("conflicts", {})
    kind("review_hold", False)
    kind("state_version", 3)
    kind("processing_state", "registered")
