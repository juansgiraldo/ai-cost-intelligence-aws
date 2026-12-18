"""The conditions every later claim on a registration must meet.

Registration claims nothing, but it defines what a claim requires, so that its holds and
digests are respected: the version is `registered`, at the `state_version` the claimant read,
without a hold, with a verified digest, and with a recognized role. An `unrecognized_object`
is recorded but never processed automatically.

A hold can be set after a claim succeeds, because recording a conflict does not look at the
state. The operation that commits a claim's results must therefore again require no hold,
at the `state_version` its claim set. Writes to one item are serialized, so either the hold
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


def commit_conditions(claimed_state_version: int) -> tuple[Condition, ...]:
    return (
        Equals("state_version", claimed_state_version),
        Equals("review_hold", False),
    )
