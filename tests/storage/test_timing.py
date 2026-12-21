"""The modeled time after the margin's last check, and the settings it justifies."""

import pytest

from ai_cost_intelligence.ingestion.registration import Settings
from ai_cost_intelligence.storage import timing

MARGIN = Settings(handler_version="test").time_margin_seconds


def test_each_retry_waits_at_most_its_backoff_and_five_seconds_more() -> None:
    assert [timing.retry_delay_allowance(n) for n in (1, 2, 3, 5, 6, 9)] == [
        6.0,
        7.0,
        9.0,
        21.0,
        25.0,
        25.0,
    ]
    with pytest.raises(ValueError):
        timing.retry_delay_allowance(0)


def test_each_call_is_modeled_at_every_timeout_and_the_longest_delays() -> None:
    assert timing.s3_call_allowance() == 2 * (2 + 5) + 6 == 20
    assert timing.dynamodb_call_allowance() == 2 * (2 + 4) + 6 == 18
    with pytest.raises(ValueError):
        timing.call_allowance(1, 1, 0)


def test_the_margin_covers_opening_the_stream_then_two_writes() -> None:
    assert timing.allowance_after_last_check() == 20 + 2 * 18 == 56 <= MARGIN


def test_a_stalled_chunk_then_two_writes_is_within_the_allowance() -> None:
    assert timing.S3_READ_TIMEOUT_SECONDS + 2 * timing.dynamodb_call_allowance() == 41
    assert timing.S3_READ_TIMEOUT_SECONDS <= timing.s3_call_allowance()


def test_a_third_write_or_a_third_dynamodb_attempt_would_not_fit() -> None:
    """What the allowance leaves out: a further write after a concurrent change of the
    conflict map, and the attempt count the settings reduced from."""
    assert timing.allowance_after_last_check(writes=3) == 74 > MARGIN
    third_attempt = timing.call_allowance(2, 4, 3)
    assert third_attempt == 3 * 6 + 6 + 7 == 31
    assert 2 * third_attempt > MARGIN


def test_a_message_starts_only_with_time_for_two_reads_and_two_writes() -> None:
    assert timing.message_start_allowance() == 2 * 20 + 2 * 18 == 76
    assert timing.message_start_allowance() >= MARGIN
    # A version that is found, then deferred at the check, needs less.
    assert timing.s3_call_allowance() + 2 * timing.dynamodb_call_allowance() == 56
