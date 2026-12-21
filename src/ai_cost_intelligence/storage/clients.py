"""The boto3 clients behind the S3 reader and the DynamoDB registry.

This is the only module in the package that imports boto3 or botocore, from the optional
`aws` extra. Creating a client sends no request to S3 or DynamoDB, but it does resolve
credentials, through AWS's standard provider chain: the environment, the shared
configuration and credential files, and, where configured, a container or instance
metadata endpoint, which is a network call. In Lambda the credentials come from the
environment. The offline tests supply dummy credentials in the environment and disable the
metadata endpoint, so building a client there contacts nothing. Endpoint URLs configured
in the environment are ignored, and S3 requests go to the Region's own endpoint, us-east-1
included, rather than to the global one.

Each client has explicit connect and read timeouts and a bounded number of attempts in
botocore's standard retry mode, because the registration time margin is cooperative: it
is checked between reads and cannot interrupt a call that is already blocked. The values,
and what they do and do not bound, are in `storage.timing`.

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
from ai_cost_intelligence.storage.timing import (
    DYNAMODB_CONNECT_TIMEOUT_SECONDS,
    DYNAMODB_MAX_ATTEMPTS,
    DYNAMODB_READ_TIMEOUT_SECONDS,
    S3_CONNECT_TIMEOUT_SECONDS,
    S3_MAX_ATTEMPTS,
    S3_READ_TIMEOUT_SECONDS,
)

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
