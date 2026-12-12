"""Source evidence retained by normalized records."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, kw_only=True)
class RawLineage:
    """Identify the raw evidence from which a record was produced"""

    raw_batch_id: str  # Identifies the batch that supplied the evidence
    raw_object_uri: str  # Locates the original file, locally or in S3
    ingested_at: datetime  # Records when the raw evidence entered ingestion

    raw_object_version: str | None = None  # Identifies a particular object version, when available.
    raw_record_locator: str | None = None  # Locates a record within the file
    raw_record_hash: str | None = None  # Supports checking the original record's contents
    source_schema_version: str | None = None  # Records the source format version, when available

    def __post_init__(self) -> None:
        for name in ("raw_batch_id", "raw_object_uri"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        if not isinstance(self.ingested_at, datetime):
            raise TypeError("ingested_at must be a datetime object")

        if self.ingested_at.utcoffset() is None:
            raise ValueError("ingested_at must include timezone information")
