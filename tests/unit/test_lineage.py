"""Validate the minimum evidence required for record lineage."""

from datetime import UTC, datetime

import pytest

from ai_cost_intelligence.contracts.lineage import RawLineage


def test_accepts_local_source_evidence():
    lineage = RawLineage(
        raw_batch_id="bedrock-sample-001",
        raw_object_uri="file:///fixtures/bedrock/invocations.jsonl",
        raw_record_locator="line:1",
        ingested_at=datetime(2026, 11, 14, 12, tzinfo=UTC),
    )

    assert lineage.raw_record_locator == "line:1"
    assert lineage.raw_object_version is None


@pytest.mark.parametrize(
    ("raw_batch_id", "raw_object_uri"),
    [
        ("", "file:///fixtures/invocations.jsonl"),
        ("  ", "file:///fixtures/invocations.jsonl"),
        ("batch-001", ""),
        ("batch-001", "  "),
    ],
)
def test_rejects_missing_source_reference(raw_batch_id, raw_object_uri):
    with pytest.raises(ValueError, match="must be a non-empty string"):
        RawLineage(
            raw_batch_id=raw_batch_id,
            raw_object_uri=raw_object_uri,
            ingested_at=datetime(2026, 11, 14, 12, tzinfo=UTC),
        )


def test_rejects_timestamp_without_timezone():
    with pytest.raises(ValueError, match="timezone"):
        RawLineage(
            raw_batch_id="batch-001",
            raw_object_uri="file:///fixtures/invocations.jsonl",
            ingested_at=datetime(2026, 11, 14, 12),
        )
