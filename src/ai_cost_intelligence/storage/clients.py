"""The boto3 clients behind the S3 reader and the DynamoDB registry.

This is the only module in the package that imports boto3 or botocore, from the optional
`aws` extra. Creating a client sends nothing: credentials come from AWS's standard chain
when the first request is signed, for the Region given, and endpoint URLs configured in
the environment are ignored. S3 requests go to the Region's own endpoint, us-east-1
included, rather than to the global one.

Each client has explicit connect and read timeouts and a bounded number of attempts in
botocore's standard retry mode, because the registration time margin is cooperative: it
is checked between reads and cannot interrupt a call that is already blocked. The values
are chosen so that the 60-second margin covers one chunk read that stalls until its read
timeout (10 seconds) and then two registry writes that each use every attempt (3 attempts
of at most 2 + 4 seconds, with backoff, about 21 seconds each). Opening a stream that
stalls as well can exceed the margin; the function's own timeout then ends the invocation
and the notification is retried, so nothing is lost. These timeouts are proposals until
they are validated on AWS.

Response checksum validation is limited to requests that ask for it, so a `GetObject`
returns the stored bytes as they are and registration itself compares them with the
checksum `HeadObject` reported. Retries are safe: a retried request whose first attempt
was applied finds its own write, which every registration operation tolerates.
"""

import boto3  # type: ignore[import-untyped]
from botocore import exceptions as aws  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]

from ai_cost_intelligence.storage.dynamodb import DynamoClient, DynamoRegistry
from ai_cost_intelligence.storage.s3 import S3Client, S3Reader

S3_CONNECT_TIMEOUT_SECONDS = 5
S3_READ_TIMEOUT_SECONDS = 10
S3_MAX_ATTEMPTS = 2
DYNAMODB_CONNECT_TIMEOUT_SECONDS = 2
DYNAMODB_READ_TIMEOUT_SECONDS = 4
DYNAMODB_MAX_ATTEMPTS = 3

TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    aws.ConnectionError,
    aws.HTTPClientError,
    aws.IncompleteReadError,
)
"""Failed or interrupted connections and reads, including a body that ends early."""


def client_config(region: str, *, connect: float, read: float, attempts: int) -> Config:
    if not region:
        raise ValueError("a Region is required")
    return Config(
        region_name=region,
        connect_timeout=connect,
        read_timeout=read,
        retries={"mode": "standard", "total_max_attempts": attempts},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        ignore_configured_endpoint_urls=True,
        s3={"us_east_1_regional_endpoint": "regional"},
    )


def s3_client(region: str) -> S3Client:
    config = client_config(
        region,
        connect=S3_CONNECT_TIMEOUT_SECONDS,
        read=S3_READ_TIMEOUT_SECONDS,
        attempts=S3_MAX_ATTEMPTS,
    )
    client: S3Client = boto3.session.Session(region_name=region).client("s3", config=config)
    return client


def dynamodb_client(region: str) -> DynamoClient:
    config = client_config(
        region,
        connect=DYNAMODB_CONNECT_TIMEOUT_SECONDS,
        read=DYNAMODB_READ_TIMEOUT_SECONDS,
        attempts=DYNAMODB_MAX_ATTEMPTS,
    )
    session = boto3.session.Session(region_name=region)
    client: DynamoClient = session.client("dynamodb", config=config)
    return client


def s3_reader(region: str) -> S3Reader:
    """The object reader for the raw buckets in `region`."""
    return S3Reader(s3_client(region), transient=TRANSIENT_ERRORS)


def dynamodb_registry(table: str, region: str) -> DynamoRegistry:
    """The registry on `table` in `region`."""
    return DynamoRegistry(dynamodb_client(region), table, transient=TRANSIENT_ERRORS)
