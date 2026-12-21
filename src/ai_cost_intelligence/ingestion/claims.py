"""The conditions every later claim on a registration must meet.

Registration claims nothing, but it defines what a claim requires, so that its holds and
digests are respected: the version is `registered`, at the `state_version` the claimant read,
without a hold, with a verified digest, and with a recognized role. An `unrecognized_object`
is recorded but never processed automatically.

A hold can be set after a claim succeeds, because recording a conflict does not look at the
state. The operation that commits a claim's results must therefore again require no hold,
at the state and `state_version` its claim set, so that nothing moves an unclaimed
registration straight to a committed state. Writes to one item are serialized, so either the hold
or the commit comes first, and a hold that lands mid-processing stops the commit.
"""

from ai_cost_intelligence.ingestion.records import Condition, DigestState, Equals, NotEquals, State
from ai_cost_intelligence.ingestion.routes import UNRECOGNIZED_OBJECT


def claim_conditions(seen_state_version: int) -> tuple[Condition, ...]:
    return (
        Equals("processing_state", State.REGISTERED.value),
        Equals("state_version", seen_state_version),
        Equals("review_hold", False),
        Equals("digest_state", DigestState.VERIFIED.value),
        NotEquals("object_role", UNRECOGNIZED_OBJECT),
    )


def commit_conditions(claimed_state_version: int, claimed_state: str) -> tuple[Condition, ...]:
    """The conditions for committing a claim's results: the item is still in the state the
    claim set, at the `state_version` the claim set, and without a hold. A claimed state is
    never one registration sets, so these conditions never hold for an unclaimed item."""
    if not claimed_state or claimed_state in {state.value for state in State}:
        raise ValueError(f"{claimed_state!r} is not a claimed state")
    return (
        Equals("processing_state", claimed_state),
        Equals("state_version", claimed_state_version),
        Equals("review_hold", False),
    )
