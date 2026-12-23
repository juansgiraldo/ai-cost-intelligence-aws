# Registration Infrastructure

This document describes the Terraform configuration and the deployment package for raw object registration, which [Raw Object Registration](raw-object-registration.md) specifies: what each resource is for, who may do what, the settings proposed for a first deployment, and how all of it is checked without AWS.

**Status: written and validated offline; never planned against AWS, applied or deployed.** The configuration is in `infra/terraform/registration/` and the package build in `scripts/build_lambda_package.py`. Every check described here runs with a mocked AWS provider or on rendered documents; no AWS account has been contacted. Statements about AWS behaviour rest on AWS documentation read on 22 December 2026, cited under [Sources](#8-sources), and section 7 lists what only a deployment can show.

## Contents

1. [What It Creates](#1-what-it-creates)
2. [From an Object to a Registration](#2-from-an-object-to-a-registration)
3. [Functions, Roles and Timeouts](#3-functions-roles-and-timeouts)
4. [Encryption and Bucket Protection](#4-encryption-and-bucket-protection)
5. [The Deployment Package](#5-the-deployment-package)
6. [Proposed Settings and Offline Checks](#6-proposed-settings-and-offline-checks)
7. [What Remains Unverified](#7-what-remains-unverified)
8. [Sources](#8-sources)

## 1. What It Creates

One root module, with no backend, creates everything registration uses in one account and Region. The provider refuses any account but `account_id`. Nothing has a default that names a real account, bucket or role.

| Resource | Purpose |
| --- | --- |
| Two raw buckets | The evidence bucket (Bedrock invocation logs and other evidence, SSE-KMS with the customer-managed key and S3 Bucket Keys) and the CUR bucket (AWS Data Exports deliveries, SSE-S3). Both versioned, ACLs disabled, public access blocked, EventBridge notifications on, no lifecycle rule. |
| Registry table | `object_id` as partition key, the sparse `by_batch` index on `batch_key` and `object_id` (keys only), on-demand capacity, point-in-time recovery, deletion protection, the customer-managed key. |
| EventBridge rule and target | `Object Created` events from exactly the two raw buckets, on the default bus, sent to the main queue with a retry policy and a dead-letter queue. |
| Three SQS standard queues | The main queue; the consumer dead-letter queue for notifications registration keeps failing on; the delivery dead-letter queue for events EventBridge could not deliver. All encrypted with the customer-managed key. |
| Three Lambda functions | `register`, fed by the main queue; `repair` and `complete-digest`, invoked only by an operator. One package, three entry points. |
| Two execution roles | One for registration, one shared by the two operator functions. |
| Operator access policy | Attached to the person's operator role: invoke the two operator functions, read registrations, inspect and recover both dead-letter queues. |
| Validation writer policy | Only when `validation_writer_role_arn` is set, for a sandbox validation: lets that role upload objects to the two raw buckets. |
| One KMS key and alias | Rotated yearly; its policy names every use. |
| Log groups, metric filters, alarms | One encrypted log group per function, the metric filters the specification describes, alarms on both dead-letter queues and on the main queue's oldest message, and an alarm on events EventBridge failed to send to the delivery dead-letter queue. |

## 2. From an Object to a Registration

**Events.** Each raw bucket sends every S3 event to the default event bus; S3 needs no permission for that. The rule matches `source` `aws.s3`, `detail-type` `Object Created` and the two bucket names, so deletions and other event types never reach registration. Its target is the main queue, with EventBridge's documented maximum retry policy, 24 hours and 185 attempts, made explicit, and a dead-letter queue of its own: without one, an event still undelivered after its retries is dropped, and an error EventBridge does not retry, such as a missing permission, sends the event there at once. Each queue's policy lets only `events.amazonaws.com` send, and only with the rule's ARN as `aws:SourceArn`, and refuses any request without TLS.

**The queue and the function.** An event source mapping feeds the main queue to `register` with `ReportBatchItemFailures` enabled, which the function requires: it answers with the message ids to retry and raises only when it cannot read the batch or its configuration. A message listed for retry is received again until the main queue's `maxReceiveCount`, then moved to the consumer dead-letter queue, whose redrive-allow policy admits only the main queue. A standard queue's message expires by its original enqueue time even after it moves, so both dead-letter queues keep messages for the 14-day maximum against the main queue's 4 days. The mapping's maximum concurrency bounds how many registrations run at once.

**Signals.** Metric filters on the function logs count dropped events, retried messages (the batch line's `retried_message_ids`, which is 0 for a batch with none), refused batches, refused configurations on each function, and failed operator requests. Alarms fire on any message in either dead-letter queue and on the main queue's oldest message passing an age. An event in the delivery dead-letter queue is one EventBridge could not deliver but kept; an event EventBridge also failed to send to that queue, through a missing permission, an unavailable queue or its size, reaches no queue and is lost, so no queue alarm can see it. EventBridge counts those in `InvocationsFailedToBeSentToDlq`, under the rule's name alone for a rule on the default bus and only when the count is not zero, and a separate alarm fires on any in a five-minute period (`Sum` greater than 0). Every alarm notifies the same alarm actions, an input empty by default.

## 3. Functions, Roles and Timeouts

| Function | Entry point | Role | Timeout |
| --- | --- | --- | --- |
| `register` | `register_raw_object.handler` | registration | 180 s |
| `repair` | `operate_registration.repair` | operator | 180 s |
| `complete-digest` | `operate_registration.complete_digest` | operator | 900 s |

Every function runs Python 3.11 on arm64 from the same package, with `REGISTRATION_TABLE` and `REGISTRATION_ROUTES_FILE` (`routes.json` inside the package) in its environment, and logs in the plain-text format, which passes each JSON line the function writes through as one log event. Registration and repair hash under the same 60-second margin, so they share a timeout; digest completion hashes without bounds, so its timeout is all that limits it and is set separately. No function reserves concurrency unless asked; when registration does, it must reserve at least the mapping's maximum concurrency, as Lambda advises.

**The registration role** may read object versions (`s3:GetObject` for `HeadObject`, `s3:GetObjectVersion` for reads that name a version) in the two raw buckets, list those two buckets so that a missing object is reported as missing rather than denied, use the key to read an evidence object's checksum, get, put and update items in the registry table, receive, delete and inspect messages on the main queue, and write to its own log group. Reading facts sends `HeadObject` with checksum mode enabled, which on an object encrypted with a KMS key needs `kms:Decrypt` and `kms:GenerateDataKey` in both the identity policy and the key policy; the role grants exactly those two, on the registration key only, through S3 in the Region (`kms:ViaService`) and for the evidence bucket only (its ARN as encryption context). **The operator role** has the same reads and the same use of the key, gets and updates items but never creates one, has no queue access, and writes to the two operator log groups. Neither role can write to a bucket, and neither has a wildcard action or resource. No resource policy lets anything invoke the operator functions. Instead the configuration attaches an operator access policy to the person's role, `operator_role_arn`. It grants `lambda:InvokeFunction` on the two operator functions only, `dynamodb:GetItem` on the table, and what [Registration Operations](registration-operations.md) needs to inspect both dead-letter queues, redrive the consumer one and return messages to the main queue; it grants nothing on either bucket. **The validation writer,** set only for a [sandbox validation](sandbox-validation.md), may put objects in the two raw buckets and nothing else; it must be a role of its own, not the administrator, deployer or operator.

## 4. Encryption and Bucket Protection

**One key, one statement per use.** The key policy has no statement for the account root, so no IAM policy can grant the key on its own. Every use is named, and the execution roles' own policies repeat the one use S3 documents as needing both policies, reading an evidence object's checksum:

| Statement | Principal | Actions | Scope |
| --- | --- | --- | --- |
| Administer the key | administrator and deployer roles | Key management only: no encrypt, decrypt, data key, re-encrypt or grant creation | None |
| Select the key for the table | deployer role | The set DynamoDB documents for the principal that selects a key | `kms:ViaService` DynamoDB in the Region |
| Use the table | both execution roles | The same set | `kms:ViaService` DynamoDB in the Region |
| Read evidence objects and their checksums | both execution roles | `kms:Decrypt`, and `kms:GenerateDataKey` for `HeadObject` with checksum mode | `kms:ViaService` S3 and the evidence bucket's ARN as encryption context, which S3 Bucket Keys use |
| Write their own logs | both execution roles | The set CloudWatch Logs documents for writers to an encrypted log group | `kms:ViaService` CloudWatch Logs and the three log group ARNs as encryption context |
| Receive from the main queue | registration role | `kms:Decrypt` | `kms:ViaService` SQS |
| Read and redrive dead letters | operator role (a person's) | `kms:Decrypt`, `kms:GenerateDataKey` | `kms:ViaService` SQS |
| Read registrations | operator role (a person's) | The set DynamoDB documents, bounded by the role's only table permission, `GetItem` | `kms:ViaService` DynamoDB in the Region |
| Encrypt synthetic evidence | validation writer, when set | `kms:GenerateDataKey`, also in its identity policy | `kms:ViaService` S3 and the evidence bucket's ARN as encryption context |
| Send to the queues | `events.amazonaws.com` | `kms:Decrypt`, `kms:GenerateDataKey` | `aws:SourceAccount` |
| Write invocation logs | `bedrock.amazonaws.com` | `kms:GenerateDataKey` | `aws:SourceAccount` and `aws:SourceArn` |
| Encrypt the log groups | `logs.<region>.amazonaws.com` | The documented set | The three log group ARNs as encryption context |

The key administrators hold `kms:PutKeyPolicy`, so they can still change the policy; the separation keeps data use out of everyday administration, not out of reach of an administrator who rewrites it. Lambda environment variables hold no secrets and keep Lambda's own key. The CUR bucket uses SSE-S3 because Data Exports encrypts deliveries that way and documents SSE-KMS only as a step after delivery.

**Bucket policies.** Both bucket policies refuse any request without TLS, and refuse to everyone but the administrator and deployer roles the actions that would weaken evidence: deleting an object version, changing versioning, the bucket policy or its lifecycle, and deleting the policy. The only principal allowed to write is the delivering service, with its documented conditions: Bedrock may put objects only under `<prefix>/AWSLogs/<account>/BedrockModelInvocationLogs/` in the evidence bucket, and Data Exports may put objects in the CUR bucket, each only for this account's own sources.

## 5. The Deployment Package

`python scripts/build_lambda_package.py --routes ROUTES --output DIR` writes `registration-lambda.zip` and its manifest, `registration-lambda.json`. The package holds:

- this project's wheel, built from its git-tracked files only, with the build backend pinned by hash in `constraints/lambda-build.txt`, and unpacked;
- the AWS SDK and its dependencies, each pinned to one wheel by version and SHA-256 in `constraints/lambda-runtime.txt`, at the versions `constraints/aws.txt` tests, so the functions never use the SDK the runtime provides; each wheel is downloaded, checked against its hash and unpacked as published, without its scripts, which a function never runs;
- the route configuration, as `routes.json`, refused if registration would refuse it.

The build refuses any bundled distribution that is not pure Python, and any requirement of a bundled distribution that is not bundled. No wheel is installed by pip, which would write files naming the building machine's interpreter and pip's own version. Entries are stored uncompressed, in path order, with one fixed time and mode, and nothing compiled is included. So the same inputs give the same bytes on any machine, with any pip: about 26 MB, within Lambda's 50 MB limit for a directly uploaded package. The manifest records the package's SHA-256, the route configuration's SHA-256 (the `routes_digest` every registration records) and every bundled version. Building downloads the pinned wheels from the package index and contacts nothing else.

Terraform takes the manifest's path and the route configuration's path. A plan is refused when the package's digest differs from its manifest's, when the route configuration is not the one packaged, when the evidence and CUR buckets are the same bucket, even with a route configuration that lists only that one, when the route configuration lists any buckets but the two raw buckets or any owner but `account_id`, when the Bedrock log prefix holds `*` or `?`, which the evidence bucket's policy would read as wildcards, when the queue's visibility timeout is under six times the registration timeout plus the batching window, when registration's reserved concurrency is below the mapping's maximum, when the administrator, deployer or operator role, or a validation writer when one is named, is not a role in `account_id`, or when any two of them are the same role. A role ARN may carry an IAM path; each is resolved to its role name, which IAM keeps unique in an account whatever the path and the case, so the same name under two paths or in two cases is refused as one role. Names are compared without regard to case and used as spelled. `routes.example.json` is the specification's example and is what the tests use; a deployment uses its own reviewed file.

## 6. Proposed Settings and Offline Checks

These are initial proposals for a first deployment, set as variable defaults, and none has been measured:

| Setting | Value | Basis |
| --- | --- | --- |
| Registration timeout | 180 s | The 60-second hashing margin and a 64 MiB read |
| Repair timeout | 180 s | Repair hashes under registration's bounds |
| Digest-completion timeout | 900 s | Unbounded hashing; Lambda allows up to 1,800 s |
| Batch size, batching window | 1, 0 s | One notification per invocation, none held back |
| Main queue visibility timeout | 1,080 s | Six times the registration timeout plus the window |
| `maxReceiveCount` | 5 | Lambda's recommended minimum |
| Partial batch responses | `ReportBatchItemFailures` | Required by the function |
| Mapping maximum concurrency | 2 | Lambda's minimum |
| Memory | 512 MB per function | Unmeasured; memory also sets CPU for hashing |
| Log retention | 90 days | Unmeasured |
| Oldest-message alarm | 3,600 s | Unmeasured |

The `terraform` CI job runs with no AWS credentials. It builds the package twice and requires identical bytes, imports the three functions from the unpacked package alone, then runs `terraform fmt -check`, `terraform init -backend=false` against the committed lock file, `terraform validate`, `terraform test` and tflint with the pinned AWS ruleset. `terraform test` mocks the AWS provider: it checks the queue settings, the rule's pattern, target, retry policy and dead-letter queue, the redrive and redrive-allow policies, each function's entry point, role, timeout, runtime, environment and log group, the table's key, index, protection and encryption, the buckets' versioning, ownership, public access and encryption, the key's use on every queue and log group, that each role's use of the key names the key itself, the metric filters, that the delivery dead-letter alarm reads the queue the rule sends undeliverable events to while the failed-to-send alarm reads EventBridge's metric for the rule alone, that every alarm notifies the alarm actions, that the operator access policy is attached to the operator role and reaches exactly the two operator functions, both dead-letter queues, the main queue and the table, that the validation writer's policy and key statement exist only when it is named, and that each refused input above is refused. `tests/unit/test_iam_policies.py` renders every policy template as Terraform does and checks each statement's principal, actions, resources and conditions, and that each template is given exactly the values it uses. It also runs the S3 reader on a client that records its requests, derives from each request the permissions AWS documents for it (including the key permissions for `HeadObject` with checksum mode on the evidence bucket, and none for the SSE-S3 CUR bucket), and checks that each role and the key policy grant them, that the key is refused outside S3, for another bucket or for another key, and that neither role can write or delete in either bucket; `tests/unit/test_lambda_package.py` checks the build's pins, that a wheel is unpacked as published without its scripts, the zip's determinism and what it refuses.

## 7. What Remains Unverified

**Prerequisites for any live validation.** The operator's access is now part of the configuration (section 3), and [Registration Operations](registration-operations.md) writes down how a person reads a registration, invokes the operator functions and recovers each dead-letter queue. [Sandbox Validation Plan](sandbox-validation.md) describes the one bounded deployment proposed to show what follows, with its proposed spend ceiling, stop conditions and teardown. Neither has been run.

Only a bounded deployment can show these, and none has been made:

- **Permissions in practice.** That the roles and key policy are sufficient and no broader than needed, in particular that `HeadObject` on a named version needs nothing beyond `s3:GetObject` and `s3:GetObjectVersion`, that its checksum mode sends the evidence bucket's ARN as encryption context, as S3 Bucket Keys do for reads, that the runtime roles' DynamoDB key grant cannot be narrowed further, and that the registration role needs `kms:Decrypt` through SQS for the event source mapping. An evidence object written without S3 Bucket Keys would carry its own ARN as encryption context, which the key grants refuse.
- **EventBridge and the key.** AWS documents the key statement for `events.amazonaws.com` without a condition and mentions `aws:SourceArn` support for encrypted queues without an example, so the statement is scoped by `aws:SourceAccount`. Whether the rule's ARN can scope it, and whether the encrypted delivery dead-letter queue receives events, needs a deployment.
- **Bedrock's delivery.** Bedrock's page grants it only `kms:GenerateDataKey`; whether its deliveries use multipart uploads, which would also need `kms:Decrypt`, is unknown. Bedrock attaches a bucket policy when logging is configured, which the bucket policy here allows only to the administrator and deployer roles.
- **Timing and scale.** Every value in section 6, how often a message is left unstarted and received again, and whether 512 MB hashes a 64 MiB object within the margin.
- **Runtime.** `python3.11` runs on Amazon Linux 2, which Lambda deprecates on 30 June 2027; the project requires Python 3.11, so moving to a newer runtime is a separate change.
- **State.** The configuration has no backend, so state stays wherever it is applied from until a backend is chosen.

## 8. Sources

All read on 22 December 2026.

- Amazon S3: [EventBridge permissions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-permissions.html), [event structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html), [GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html), [HeadObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html), [SSE-KMS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html), [S3 Bucket Keys](https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucket-key.html).
- Amazon EventBridge: [retry policy](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-rule-retry-policy.html), [dead-letter queues](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-rule-dlq.html), [CloudWatch metrics](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-monitoring.html), [resource-based policies](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-use-resource-based.html), [encrypted SQS targets](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-troubleshooting.html).
- Amazon SQS: [key management](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-key-management.html), [dead-letter queues](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html), [queue attributes](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SetQueueAttributes.html).
- AWS Lambda: [resources and conditions for Lambda actions](https://docs.aws.amazon.com/lambda/latest/dg/lambda-api-permissions-ref.html), [SQS event source configuration](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html), [partial batch responses](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html), [SQS scaling](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-scaling.html), [timeout](https://docs.aws.amazon.com/lambda/latest/dg/configuration-timeout.html), [runtimes](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtimes.html).
- AWS KMS: [CreateKey](https://docs.aws.amazon.com/kms/latest/APIReference/API_CreateKey.html); DynamoDB [encryption usage notes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/encryption.usagenotes.html); CloudWatch Logs [log data encryption](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/encrypt-log-data-kms.html).
- Amazon Bedrock: [model invocation logging](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html). AWS Data Exports: [S3 bucket policy](https://docs.aws.amazon.com/cur/latest/userguide/dataexports-s3-bucket.html), [data protection](https://docs.aws.amazon.com/cur/latest/userguide/data-protection.html).
- Terraform: the [AWS provider documentation](https://registry.terraform.io/providers/hashicorp/aws/latest/docs), version 6.75.0.
