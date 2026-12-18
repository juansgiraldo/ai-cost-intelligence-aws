"""Object identity: an object version is its bucket, key and version id, and nothing else.

Event ids, request ids and sequencers identify notifications, not versions, and change
between redeliveries. A content hash alone would merge two deliveries of identical bytes, and
an ETag is neither unique nor in general a digest. None of them is part of the identity.
"""

from ai_cost_intelligence.ingestion.records import Item, text
from ai_cost_intelligence.normalization.identity import stable_id

NAMESPACE = "raw-object"


def object_identity(bucket: str, key: str, version_id: str) -> str:
    """The versioned, namespaced SHA-256 identity of one object version.

    The key is used exactly as the event delivered it.
    """
    return stable_id(NAMESPACE, bucket=bucket, key=key, version_id=version_id)


def identity_holds(item: Item) -> bool:
    """Whether the item's `object_id` recomputes from its stored bucket, key and version id."""
    object_id, bucket = text(item, "object_id"), text(item, "bucket")
    key, version_id = text(item, "key"), text(item, "version_id")
    if object_id is None or bucket is None or key is None or version_id is None:
        return False
    try:
        return object_identity(bucket, key, version_id) == object_id
    except ValueError:
        return False
