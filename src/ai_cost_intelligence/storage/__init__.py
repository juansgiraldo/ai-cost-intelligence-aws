"""Adapters that give registration its object reader and registry on AWS.

`s3` reads object versions from Amazon S3, and `dynamodb` keeps registrations in a DynamoDB
table, through the protocols in `ingestion.protocols`. They talk to clients through the few
methods they call, so they import no AWS library: `clients` builds the real boto3 clients
from the optional `aws` extra and is the only module here that imports it. `attributes` and
`expressions` translate items and conditional updates into DynamoDB's request format.
"""
