"""The longest registration can wait after its last check of the time margin, as botocore
itself would wait.

Every attempt is answered with throttling that carries `x-amz-retry-after`, asking for a
minute, and botocore's random jitter is pinned at its maximum, so each delay is the longest
botocore's standard retry mode allows: its exponential backoff plus at most five seconds
more for the server's request. Each attempt is counted at its connect and read timeouts.
"""

import pytest
from aws_support import Transport, dynamodb_error, s3_error
from botocore.retries import standard

from ai_cost_intelligence.ingestion.protocols import (
    ObjectLocation,
    ReadUnavailable,
    RegistryUnavailable,
)
from ai_cost_intelligence.ingestion.records import Update
from ai_cost_intelligence.ingestion.registration import Settings
from ai_cost_intelligence.storage import clients, timing

RETRY_AFTER = {"x-amz-retry-after": "60000"}
LOCATION = ObjectLocation("amzn-s3-demo-bucket1", "gateway/payload.json", "IYV3p45BT0ac8hjH")
OWNER = "111122223333"


@pytest.fixture
def slowest_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make botocore's backoff draw the largest random factor for clients built from now."""
    init = standard.ExponentialBackoff.__init__
    code = init.__code__
    names = code.co_varnames[1 : code.co_argcount]
    defaults = dict(zip(names[-len(init.__defaults__) :], init.__defaults__, strict=True))
    defaults["random"] = lambda: 1.0
    monkeypatch.setattr(init, "__defaults__", tuple(defaults.values()))


def _attempts(client) -> int:
    return int(client.meta.config.retries["total_max_attempts"])


def _per_attempt(client) -> float:
    return float(client.meta.config.connect_timeout + client.meta.config.read_timeout)


def _dynamodb_write(backoff: list[float]) -> tuple[float, list[float]]:
    registry = clients.dynamodb_registry("registrations", "eu-west-1")
    client = registry._client
    throttled = dynamodb_error("ThrottlingException", headers=RETRY_AFTER)
    transport = Transport(client, *[throttled] * _attempts(client))
    backoff.clear()
    with pytest.raises(RegistryUnavailable):
        registry.update("obj", Update(set=(("review_hold", True),)))
    assert len(transport.sent) == _attempts(client)
    delays = list(backoff)
    return _attempts(client) * _per_attempt(client) + sum(delays), delays


def _s3_open(backoff: list[float]) -> tuple[float, list[float], float]:
    reader = clients.s3_reader("eu-west-1")
    client = reader._client
    throttled = s3_error("SlowDown", 503, headers=RETRY_AFTER)
    transport = Transport(client, *[throttled] * _attempts(client))
    backoff.clear()
    with pytest.raises(ReadUnavailable):
        reader.stream(LOCATION, OWNER, 1024 * 1024)
    assert len(transport.sent) == _attempts(client)
    delays = list(backoff)
    chunk = float(client.meta.config.read_timeout)
    return _attempts(client) * _per_attempt(client) + sum(delays), delays, chunk


def test_a_server_requested_delay_extends_each_retry_by_up_to_five_seconds(
    backoff, slowest_jitter
) -> None:
    _, write_delays = _dynamodb_write(backoff)
    _, open_delays, _ = _s3_open(backoff)
    for attempt, delay in enumerate([*write_delays], start=1):
        assert delay == min(2 ** (attempt - 1), 20) + 5
    for attempt, delay in enumerate([*open_delays], start=1):
        assert delay == min(2 ** (attempt - 1), 20) + 5


def test_the_margin_covers_the_longest_wait_after_its_last_check(backoff, slowest_jitter) -> None:
    """After the last check that passes, registration can still open the stream or read
    one chunk, and then make the two registry writes every notification may need: the
    conditional put, and the update that records a duplicate or its conflicts."""
    write, _ = _dynamodb_write(backoff)
    opening, _, chunk = _s3_open(backoff)
    assert write == timing.dynamodb_call_allowance()
    assert opening == timing.s3_call_allowance() and chunk == timing.S3_READ_TIMEOUT_SECONDS
    longest = max(opening, chunk) + 2 * write
    assert longest == timing.allowance_after_last_check()
    margin = Settings(handler_version="test").time_margin_seconds
    assert longest <= margin, (
        f"opening the stream {opening:g} s or a chunk {chunk:g} s, then two writes of "
        f"{write:g} s each: {longest:g} s, beyond the {margin:g}-second margin"
    )
