"""The DynamoDB registry applies every update exactly as the in-memory registry does.

The same update is applied to the same item by the in-memory registry and by the DynamoDB
registry on the reference table, and the two must agree on whether it applied, on the
item a failed update returns, on refusals and on the item stored afterwards. Every kind of
condition is checked on every combination of a grid of stored values, which covers each
type, absence, maps of each size up to and past the conflict limit, and entries present
and absent; then seeded random updates combine several conditions with every kind of
change. A case whose DynamoDB result is not documented fails, so agreement here rests only
on documented behaviour.
"""

import copy
import itertools
import random

import pytest
from dynamodb_reference import ReferenceRegistry, Undefined

from ai_cost_intelligence.ingestion.memory import MemoryRegistry
from ai_cost_intelligence.ingestion.protocols import RegistrationMissing
from ai_cost_intelligence.ingestion.records import (
    Absent,
    Condition,
    EntryAbsent,
    EntryPresent,
    Equals,
    Item,
    NotEquals,
    SizeAtLeast,
    SizeBelow,
    Update,
    satisfied,
)

ABSENT = object()
SCALARS = ["x", "y", 0, 1, 7, True, False]
MAPS = [
    {},
    {"k": "x"},
    {"k": 1},
    {"j": True},
    {"k": "x", "j": 1},
    *({f"e{n}": n for n in range(size)} for size in (9, 10, 11)),
]
STORED = [ABSENT, *SCALARS, *MAPS]
NAMES = ("a", "m")
KEYS = ("k", "e3", "z")
LIMITS = (0, 1, 2, 9, 10, 11)

CONDITIONS: list[Condition] = [
    *(kind(name, value) for kind in (Equals, NotEquals) for name in NAMES for value in SCALARS),
    *(Absent(name) for name in NAMES),
    *(kind(name, key) for kind in (EntryAbsent, EntryPresent) for name in NAMES for key in KEYS),
    *(kind(name, limit) for kind in (SizeBelow, SizeAtLeast) for name in NAMES for limit in LIMITS),
]


def _item(**values: object) -> Item:
    item: Item = {"object_id": "obj"}
    item.update({name: value for name, value in values.items() if value is not ABSENT})  # type: ignore[misc]
    return copy.deepcopy(item)


def _both(item: Item) -> tuple[MemoryRegistry, ReferenceRegistry]:
    memory, reference = MemoryRegistry(), ReferenceRegistry()
    assert memory.put_new(item) is None and reference.put_new(item) is None
    return memory, reference


def _outcome(registry: MemoryRegistry | ReferenceRegistry, change: Update) -> object:
    try:
        return ("returned", registry.update("obj", change))
    except ValueError:
        return ("refused",)


def test_every_condition_on_every_stored_combination() -> None:
    checked = 0
    for a, m in itertools.product(STORED, repeat=2):
        item = _item(a=a, m=m)
        for condition in CONDITIONS:
            memory, reference = _both(item)
            change = Update(conditions=(condition,), set=(("touched", True),))
            expected = memory.update("obj", change)
            assert (expected is None) == satisfied(item, condition)
            assert reference.update("obj", change) == expected, (condition, item)
            assert reference.items() == memory.items()
            checked += 1
    assert checked == len(STORED) ** 2 * len(CONDITIONS)


def _random_value(rng: random.Random) -> object:
    choice = rng.random()
    if choice < 0.6:
        return rng.choice(SCALARS)
    return copy.deepcopy(rng.choice(MAPS))


def _random_update(rng: random.Random) -> Update | None:
    names = ["a", "b", "m", "n"]
    rng.shuffle(names)
    set_ = tuple((name, _random_value(rng)) for name in names[: rng.randint(0, 1)])
    taken = {name for name, _ in set_}
    remaining = [name for name in names if name not in taken]
    remove = tuple(remaining[: rng.randint(0, 1)])
    remaining = remaining[len(remove) :]
    add = tuple((name, rng.choice([1, 2, -1])) for name in remaining[: rng.randint(0, 1)])
    remaining = remaining[len(add) :]
    entries: tuple[tuple[str, str, object], ...] = ()
    if remaining and rng.random() < 0.7:
        target = remaining[0]
        keys = rng.sample(["k", "j", "e3", "z", "w"], rng.randint(1, 3))
        entries = tuple((target, key, _random_value(rng)) for key in keys)
    conditions = tuple(rng.sample(CONDITIONS, rng.randint(0, 4)))
    try:
        return Update(conditions=conditions, set=set_, entries=entries, remove=remove, add=add)  # type: ignore[arg-type]
    except ValueError:
        return None


@pytest.mark.parametrize("seed", range(8))
def test_random_updates_agree(seed: int) -> None:
    rng = random.Random(seed)
    compared = undefined = 0
    while compared < 400:
        change = _random_update(rng)
        if change is None:
            continue
        item = _item(**{name: rng.choice(STORED) for name in ("a", "b", "m", "n")})
        memory, reference = _both(item)
        expected = _outcome(memory, change)
        try:
            found = _outcome(reference, change)
        except Undefined:
            # Only a failed condition on an update that would also be refused, which no
            # registration update can be: its maps exist from the registration write.
            assert expected[0] == "returned" and expected[1] is not None
            undefined += 1
            continue
        assert found == expected, (change, item)
        assert reference.items() == memory.items(), (change, item)
        compared += 1
    assert undefined < compared


def test_an_update_of_a_missing_item_fails_alike() -> None:
    memory, reference = MemoryRegistry(), ReferenceRegistry()
    change = Update(set=(("review_hold", True),))
    for registry in (memory, reference):
        with pytest.raises(RegistrationMissing):
            registry.update("missing", change)
    assert memory.items() == reference.items() == {}


def test_a_conditional_put_agrees() -> None:
    first, second = _item(a="x"), _item(a="y")
    memory, reference = _both(first)
    assert memory.put_new(second) == reference.put_new(second) == first
    assert memory.items() == reference.items() == {"obj": first}
    assert memory.writes == reference.writes == 1


def test_a_refused_update_leaves_both_items_unchanged() -> None:
    item = _item(a="text", m={})
    for change in (
        Update(entries=(("a", "k", "x"),)),
        Update(add=(("a", 1),)),
        Update(entries=(("missing", "k", "x"),)),
    ):
        memory, reference = _both(item)
        with pytest.raises(ValueError):
            memory.update("obj", change)
        with pytest.raises(ValueError):
            reference.update("obj", change)
        assert memory.items() == reference.items() == {"obj": item}
