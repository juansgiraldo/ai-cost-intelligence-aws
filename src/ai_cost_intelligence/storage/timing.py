"""The clients' timeouts and attempts, and the time they allow after the margin's last check.

Registration checks the time left in its invocation against a cooperative margin, 60
seconds unless configured otherwise, before opening a version's stream and before every
chunk. After the last check that passes, it can still block twice over: in opening the
stream (one `GetObject`, retried by the SDK) or in reading one chunk, and then in the
registry writes that follow. The settings here are chosen so that the longest those can
take, as modeled below, stays within the margin:

- one S3 call, at most 2 attempts of 2 + 5 seconds with one retry delay of at most 6
  seconds: 20 seconds; one chunk read: 5 seconds;
- one DynamoDB call, at most 2 attempts of 2 + 4 seconds with one retry delay of at most
  6 seconds: 18 seconds;
- so opening the stream, then two writes: 20 + 2 x 18 = 56 seconds.

A batch of notifications starts each one only while enough time remains for what a
notification can do before that check, or without reaching it: `HeadObject`, then, for a
missing version, the `GetObject` that names it, then two writes, 2 x 20 + 2 x 18 = 76
seconds. A notification that reaches the check and passes it is covered by the margin from
then on, and one that does not pass it defers its digest and only writes.

Two writes cover every notification's usual path: the conditional put, and the update that
records a duplicate or the notification's conflicts. Some paths need more. Recording
conflicts is retried when another operation changed the conflict map meanwhile, and a
repair that loses its update then records what it found; each further write can take
another 18 seconds and is not covered. Digest completion hashes without the margin, so
only the function's own timeout bounds it.

Each retry delay is botocore's standard backoff, at most min(2^(n-1), 20) seconds after
attempt n, which throttling reaches, extended when the response carries
`x-amz-retry-after` to at most five seconds more. A third DynamoDB attempt would add up to
6 + 7 seconds to each write, 31 seconds in all, and two such writes alone exceed the
margin.

This is a modeled allowance, not a wall-clock guarantee. The read timeout bounds each wait
for data, not a whole response, so a response that arrives slowly but steadily can take
longer; name resolution is not bounded by the connect timeout; and time spent outside the
SDK, such as hashing or a paused execution environment, is not counted. The function's
own timeout is the only hard bound. When it ends an invocation the notification is
retried, and every write is conditional and tolerates its own earlier application, so
nothing is lost or applied twice. All of these values are proposals until measured on AWS.
"""

S3_CONNECT_TIMEOUT_SECONDS = 2
S3_READ_TIMEOUT_SECONDS = 5
S3_MAX_ATTEMPTS = 2
DYNAMODB_CONNECT_TIMEOUT_SECONDS = 2
DYNAMODB_READ_TIMEOUT_SECONDS = 4
DYNAMODB_MAX_ATTEMPTS = 2

MAX_BACKOFF_SECONDS = 20
"""botocore's cap on the exponential backoff in standard retry mode."""
THROTTLING_BASE_SECONDS = 1
"""botocore's backoff base for throttling, the largest of its bases."""
RETRY_AFTER_EXTRA_SECONDS = 5
"""How much longer than its backoff botocore waits for a server's `x-amz-retry-after`."""

WRITES_AFTER_LAST_CHECK = 2
"""The registry writes the allowance covers after the margin's last check."""
READS_BEFORE_FIRST_CHECK = 2
"""The S3 calls a notification can make before the margin's first check, or without one:
`HeadObject`, and the `GetObject` that names a missing version or key."""


def retry_delay_allowance(attempt: int) -> float:
    """The longest botocore waits after failed attempt `attempt`, counted from 1."""
    if attempt < 1:
        raise ValueError("attempts are counted from 1")
    backoff = min(THROTTLING_BASE_SECONDS * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
    return float(backoff + RETRY_AFTER_EXTRA_SECONDS)


def call_allowance(connect: float, read: float, attempts: int) -> float:
    """The longest one SDK call can take: every attempt at its connect and read timeouts,
    and the longest delay before each retry."""
    if attempts < 1:
        raise ValueError("a call makes at least one attempt")
    delays = sum(retry_delay_allowance(attempt) for attempt in range(1, attempts))
    return attempts * (connect + read) + delays


def s3_call_allowance() -> float:
    return call_allowance(S3_CONNECT_TIMEOUT_SECONDS, S3_READ_TIMEOUT_SECONDS, S3_MAX_ATTEMPTS)


def dynamodb_call_allowance() -> float:
    return call_allowance(
        DYNAMODB_CONNECT_TIMEOUT_SECONDS, DYNAMODB_READ_TIMEOUT_SECONDS, DYNAMODB_MAX_ATTEMPTS
    )


def allowance_after_last_check(writes: int = WRITES_AFTER_LAST_CHECK) -> float:
    """The longest registration can block after the margin's last check that passes:
    opening the stream or reading one chunk, whichever is longer, then `writes` writes."""
    reading = max(s3_call_allowance(), float(S3_READ_TIMEOUT_SECONDS))
    return reading + writes * dynamodb_call_allowance()


def message_start_allowance() -> float:
    """The longest a notification can take without passing a check of the margin: its reads
    before the first check, or both reads of a missing version, then its writes. A batch
    starts a message only while more than this remains; a message that does pass a check is
    covered by `allowance_after_last_check` from then on."""
    reads = READS_BEFORE_FIRST_CHECK * s3_call_allowance()
    return reads + WRITES_AFTER_LAST_CHECK * dynamodb_call_allowance()
