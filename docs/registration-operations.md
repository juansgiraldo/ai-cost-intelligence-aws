# Registration Operations

This document is the operator's procedure for raw object registration once [Registration Infrastructure](registration-infrastructure.md) is deployed: reading a registration, repairing one or completing its digest, and recovering notifications from either dead-letter queue or lost before reaching one. [Raw Object Registration](raw-object-registration.md) defines the registrations themselves.

**Status: written, never run.** Every command below was written against AWS documentation read on 22 and 23 December 2026 and the configuration's own outputs, and none has been run against AWS. The [sandbox validation](sandbox-validation.md) is where each procedure is first exercised; [What Remains Unverified](#7-what-remains-unverified) lists what it must confirm.

## Contents

1. [The Operator's Access](#1-the-operators-access)
2. [Reading a Registration](#2-reading-a-registration)
3. [Repairing a Registration or Completing Its Digest](#3-repairing-a-registration-or-completing-its-digest)
4. [Consumer Dead-Letter Queue](#4-consumer-dead-letter-queue)
5. [Delivery Dead-Letter Queue](#5-delivery-dead-letter-queue)
6. [Events EventBridge Failed to Send](#6-events-eventbridge-failed-to-send)
7. [What Remains Unverified](#7-what-remains-unverified)
8. [Sources](#8-sources)

## 1. The Operator's Access

The operator is a person working through one IAM role, `operator_role_arn`, which the deployment does not create. The configuration attaches one policy to it, `<prefix>-operator-access`. The key policy lets the role use the registration key through SQS and DynamoDB only. KMS documents that a key policy alone grants a role in the key's own account, so the access policy holds no KMS statement. Nothing else in the configuration names the role.

| The operator may | On | Why |
| --- | --- | --- |
| `lambda:InvokeFunction` | the `repair` and `complete-digest` functions, unqualified | To repair a registration or complete its digest. An unqualified ARN admits only unqualified invocations, so no version or alias is reachable, and `register` is not reachable at all. |
| Receive, delete, change visibility, read attributes | both dead-letter queues | To inspect dead letters and remove each once it is recovered or recorded. |
| Start, list and cancel a message move task | the consumer dead-letter queue | To redrive it to the main queue. |
| Send, read attributes | the main queue | To return a notification from the delivery dead-letter queue, or a reconstructed one, to registration. |
| `dynamodb:GetItem` | the registry table | To read a registration. The key statement for DynamoDB gives the role the set DynamoDB documents for principals that use a table encrypted with a customer-managed key, usable only through DynamoDB, so the role's only DynamoDB permission, `GetItem`, bounds what it can do with the key. |

The operator cannot register, write or delete a registration, consume the main queue, purge or reconfigure any queue, or read, write or delete any object. Registration never needs a person to write, so every write a person causes goes through the repair and completion functions' conditional operations or through registration itself.

**Files and code:** `infra/terraform/registration/policies/operator-access.json.tftpl`, `iam.tf`, the `OperatorReadsAndRedrivesDeadLetters` and `OperatorReadsRegistrations` statements in `policies/key.json.tftpl`; `scripts/registration_validation.py` (`key`, `event`).

## 2. Reading a Registration

A registration's key is its `object_id`, the identity of the bucket, key and version id. The registration function logs each message's `object_id`; for a known version, `python scripts/registration_validation.py key --bucket B --object-key K --version-id V` prints the key offline. Then:

```sh
aws dynamodb get-item --table-name "$TABLE" --consistent-read --output json \
  --key "$(python scripts/registration_validation.py key --bucket "$BUCKET" --object-key "$KEY" --version-id "$VERSION")"
```

An answer without `Item` means the version was never registered. The table name, queue URLs, function names, rule name and alarm names are the configuration's outputs.

## 3. Repairing a Registration or Completing Its Digest

A request is a JSON object naming exactly `object_id` and `operation_id`, and for a repair also `reason`, the operator's text, which the repair records unchanged. The operation id is the operator's choice, up to 128 letters, digits, `.`, `_`, `:` and `-`; it names one operation on one registration.

```sh
aws lambda invoke --function-name "$PREFIX-complete-digest" \
  --cli-binary-format raw-in-base64-out --payload file://request.json answer.json
```

The function answers with what became of the request even when it did not apply, so `answer.json` is the result: `outcome` is `repaired` or `completed` when it applied, `already_applied` for a repeat of an applied request, and otherwise names why not (`refused`, `invalid_request`, `read_failed_again`, `not_applied`, `contradiction`, `failed` or `not_started`) with a reason code. A `FunctionError` in the CLI's own output means the function could not read its configuration and nothing was attempted. A request that failed, was not started or timed out without an answer is sent again exactly as it was, under the same operation id: it then applies once or answers `already_applied` without reading the object. A new operation id would be a new operation. Only an applied operation is recorded under its id: once one is, the same id sent with another reason, or to the other function, is refused with `operation_id_conflict`. After any other answer the id names nothing yet, so a request under it, with any reason, runs as a new one; a repair that answered `read_failed_again` simply runs again.

## 4. Consumer Dead-Letter Queue

A message reaches the consumer dead-letter queue after registration reported it failed `maxReceiveCount` times, five by default. The registration log names the reason each time, as a reason code against the message id: access denied, S3 or DynamoDB unavailable, a read that ended early, a body that is not one well-formed JSON object, or an event that cannot identify a version. The `consumer-dead-letters` alarm fires on any visible message.

1. **Find the cause.** Read the registration log lines for the message ids, and inspect the messages without consuming them. A received message becomes visible again when its visibility timeout ends, so inspection removes nothing:

   ```sh
   aws sqs receive-message --queue-url "$CONSUMER_DLQ" --max-number-of-messages 10 \
     --visibility-timeout 300 --attribute-names All --output json > dead-letters.json
   ```

2. **Remove the cause.** Restore the permission, wait out the outage, or correct the configuration, then confirm registration works again with the next notification or the main queue's failure metrics.
3. **Record what cannot succeed.** A body that is not an S3 `Object Created` event for a configured bucket will fail again whatever is fixed. Record its message id, the SHA-256 of its body and the logged reason, then delete it with its receipt handle. Nothing else is deleted by hand.
4. **Redrive the rest** to the main queue, naming it explicitly, slowly enough that a remaining fault shows before many messages repeat:

   ```sh
   aws sqs start-message-move-task --source-arn "$CONSUMER_DLQ_ARN" \
     --destination-arn "$MAIN_QUEUE_ARN" --max-number-of-messages-per-second 1
   aws sqs list-message-move-tasks --source-arn "$CONSUMER_DLQ_ARN"
   ```

   A moved message is a new message, with a new message id and its retention restarted. Registration is idempotent, so a notification already registered is answered `already_registered` and only its duplicate counter changes.
5. **Confirm.** The queue's `ApproximateNumberOfMessages` and `ApproximateNumberOfMessagesNotVisible` are 0, the alarm returns to OK, and each affected version has its registration (section 2).

A message expires 14 days after it was first sent to the main queue, whichever queue holds it, so a cause that cannot be removed in that time is a reason to record the notifications (their bodies identify each version) before they expire.

## 5. Delivery Dead-Letter Queue

A message reaches the delivery dead-letter queue when EventBridge could not deliver an event to the main queue: after its retries for a transient error, or at once for a missing permission or a missing queue. EventBridge adds the attributes `ERROR_CODE`, `ERROR_MESSAGE`, `RULE_ARN`, `TARGET_ARN`, `EXHAUSTED_RETRY_CONDITION` and `RETRY_ATTEMPTS`. The `delivery-dead-letters` alarm fires on any visible message. SQS's message move task is documented only for dead-letter queues whose source is an SQS queue, and this queue's source is an EventBridge target, so each message is returned by hand.

1. **Find the cause.** Inspect as in section 4, with `--message-attribute-names All`, and read `ERROR_CODE` and `ERROR_MESSAGE`. `NO_PERMISSIONS` points to the main queue's policy or the key policy's EventBridge statement, `NO_RESOURCE` to a missing queue.
2. **Remove the cause,** and confirm that a new event now reaches the main queue: the rule's `FailedInvocations` stays 0 and the next upload is registered.
3. **Return the messages one at a time.** Each is received alone and hidden for five minutes, its body checked, sent to the main queue unchanged, and deleted only once the send is confirmed:

   ```sh
   aws sqs receive-message --queue-url "$DELIVERY_DLQ" --max-number-of-messages 1 \
     --visibility-timeout 300 --attribute-names All --message-attribute-names All \
     --output json > dead-letter.json
   jq -j '.Messages[0].Body // empty' dead-letter.json > body.json
   ```

   An empty `body.json` means no message is left to return.

   The body must be an S3 `Object Created` event for one of the two raw buckets, from the rule the attributes name. One that is not is recorded and deleted as in section 4 and never sent. A body that is, is sent and then deleted only when SQS has confirmed receiving exactly that body:

   ```sh
   digest='select(type == "string" and test("\\A[0-9a-fA-F]{32}\\z")) | ascii_downcase'
   received="$(jq -r ".Messages[0].MD5OfBody | $digest" dead-letter.json)"
   handle="$(jq -r '.Messages[0].ReceiptHandle | select(type == "string" and length > 0)' dead-letter.json)"
   if [ -s body.json ] && [ -n "$received" ] && [ -n "$handle" ] \
      && AWS_CLI_FILE_ENCODING=UTF-8 aws sqs send-message --queue-url "$MAIN_QUEUE" \
           --message-body file://body.json --output json > sent.json \
      && sent="$(jq -r ".MD5OfMessageBody | $digest" sent.json)" \
      && [ -n "$sent" ] && [ "$sent" = "$received" ]
   then
     aws sqs delete-message --queue-url "$DELIVERY_DLQ" --receipt-handle "$handle"
   else
     echo "not confirmed: the message stays in the delivery dead-letter queue" >&2
   fi
   ```

   Nothing is sent unless the received message has a body, an MD5 digest of it and a receipt handle. Nothing is deleted unless the send exited successfully and SQS answered with a digest equal to the received one. Each digest counts only if it is a string of exactly 32 hexadecimal characters; a missing, `null`, malformed or different digest leaves the message where it is. `jq -j` writes the body without adding a newline, and the file is read as UTF-8, so the bytes sent are the bytes received. The check does not rely on that: SQS answers a send with the MD5 of the body it stored, and the received message carries the MD5 of its own body, so equal digests mean the main queue holds the body unchanged. A send that failed, timed out or answered anything else leaves the original in the delivery dead-letter queue, visible again after five minutes, and the step is repeated for it once the cause is known. If such a send did reach the main queue, the repeat is a duplicate, which registration answers `already_registered`; a lost notification cannot happen this way. The body is never edited: registration reads only the event, and an edited event would record edited facts. Each message is deleted within its five minutes, with the receipt handle of the receive that hid it. `tests/unit/test_registration_runbook.py` runs this block as written, against a stand-in for the AWS CLI.
4. **Repeat** step 3 until `body.json` is empty.
5. **Confirm** as in section 4.

## 6. Events EventBridge Failed to Send

When EventBridge can deliver an event neither to the main queue nor to the delivery dead-letter queue, the event is lost and no queue shows it. The `events-not-sent-to-dead-letter-queue` alarm fires on EventBridge's `InvocationsFailedToBeSentToDlq` for the rule. The cause is usually the same as for the delivery dead-letter queue, together with a fault in that queue's own policy or the key; remove it first, and confirm with a new upload.

The lost notifications are then found from the buckets. A person allowed to list object versions, which the operator is not, lists the versions created in both raw buckets from shortly before the first alarm period to the fix, and the operator reads each version's registration (section 2). For each version with none, `python scripts/registration_validation.py event --account A --region R --bucket B --object-key K --version-id V > body.json` writes a reconstructed `Object Created` event, which is sent to the main queue with the `send-message` command of section 5; there is no dead letter to delete. It carries only what identifies the version and its bucket's owner, so the registration records the event's time, size, ETag, sequencer, requester and reason as `not_in_event`, which marks it as reconstructed, and takes size, ETag and checksum from `HeadObject` as always.

## 7. What Remains Unverified

None of this has been run. The sandbox validation must confirm, at least: that an EventBridge dead-letter message's body is the event exactly as the rule would have delivered it, which EventBridge's page implies but does not state; that a message moved by the move task is registered like any other; that the operator's identity policy and the key policy's SQS and DynamoDB statements are enough for every command here, and whether the operator's DynamoDB statement in the key policy could be narrowed for reads; that `InvocationsFailedToBeSentToDlq` is published under the rule's name alone; and that a resent body's `MD5OfMessageBody` equals the dead letter's `MD5OfBody`, as SQS documents both digests. Recovering lost events relies on someone with `s3:ListBucketVersions`, outside this configuration, and on the time window being known.

## 8. Sources

Read on 22 and 23 December 2026.

- Amazon SQS: [StartMessageMoveTask](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_StartMessageMoveTask.html), [SendMessage](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_SendMessage.html) and [Message](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_Message.html) (`MD5OfMessageBody`, `MD5OfBody`), [dead-letter queue redrive](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-configure-dead-letter-queue-redrive.html).
- Amazon EventBridge: [dead-letter queues](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-rule-dlq.html), [CloudWatch metrics](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-monitoring.html).
- AWS Lambda: [resources and conditions for Lambda actions](https://docs.aws.amazon.com/lambda/latest/dg/lambda-api-permissions-ref.html).
- Amazon DynamoDB: [encryption usage notes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/encryption.usagenotes.html).
- AWS KMS: [controlling access to keys](https://docs.aws.amazon.com/kms/latest/developerguide/control-access.html). Amazon SQS: [key management](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-key-management.html).
