# Sandbox Validation Plan

This plan describes one bounded deployment of [Registration Infrastructure](registration-infrastructure.md) to a sandbox account, to show on AWS what the offline checks cannot: that a synthetic object is traced from its upload to the registry row predicted for it, that the key grants are enough and no broader than written, that both dead-letter paths and their alarms behave as described and can be recovered by [Registration Operations](registration-operations.md), and that everything is torn down afterwards. It also fixes, before anything starts, the proposed spend ceiling, the conditions that stop the run and the teardown, including the teardown after a fault or a partial apply.

**Status: a plan for review. Nothing in it has been run, and no AWS account has been contacted.** It is carried out only after it and its proposed spend ceiling are approved, and every step that contacts AWS is listed in [The Run](#5-the-run).

## Contents

1. [What It Shows, and What It Does Not](#1-what-it-shows-and-what-it-does-not)
2. [Before Anything Is Created](#2-before-anything-is-created)
3. [Proposed Spend Ceiling](#3-proposed-spend-ceiling)
4. [Stop Conditions](#4-stop-conditions)
5. [The Run](#5-the-run)
6. [Teardown](#6-teardown)
7. [Recording the Results](#7-recording-the-results)
8. [Sources](#8-sources)

## 1. What It Shows, and What It Does Not

It shows, in one account and Region, that the configuration applies as planned; that each synthetic object, uploaded by a dedicated validation role, produces exactly the registry row `scripts/registration_validation.py` predicts, the prediction itself being checked offline against the real registration code; that the registration role reads an evidence object's checksum through the key with the evidence bucket's ARN as encryption context, as S3 Bucket Keys document; that EventBridge delivers to the encrypted queue and, when the main queue refuses it, to the encrypted delivery dead-letter queue; that a notification registration keeps failing on reaches the consumer dead-letter queue after five receives; that both are recovered by the written procedures and registered exactly once; that the operator can invoke the two operator functions and read registrations but cannot invoke registration; and what EventBridge delivers for a key holding a space, a plus sign, parentheses and a non-ASCII letter, which AWS does not document.

It does not show Bedrock's own delivery path, because producing a real invocation log needs a paid model invocation, which this run leaves out. The synthetic objects validate the registration path from S3 onwards. How Bedrock itself writes, and with which encryption context, remains a separate test, outlined in [A Separate Test of Bedrock's Delivery](#a-separate-test-of-bedrocks-delivery) for its own approval. Nor does the run show real Data Exports deliveries; behaviour at volume, concurrency or timing beyond single objects; or any choice about state storage, which stays local and is deleted with the deployment.

## 2. Before Anything Is Created

**Account and Region.** A sandbox account holding no production data and no other workload, so its bill and its CloudTrail history are this run's alone, in one Region where Lambda offers `python3.11` on arm64.

**Four roles,** created by the account's administrator before the run and named in the inputs. Each step below names the role it uses.

| Role | Used for |
| --- | --- |
| Administrator | The key's and buckets' administrator (`administrator_role_arn`); creating the budget and its stop action; the induced faults; listing object versions; **the whole teardown**, in every case. The budget's stop action never names it. |
| Deployer | `terraform plan` and `apply` (`deployer_role_arn`). |
| Operator | Reading registrations, invoking `repair` and `complete-digest`, inspecting and recovering dead letters (`operator_role_arn`). |
| Validation writer | Uploading the synthetic objects (`validation_writer_role_arn`), and nothing else. |

The four must be four different roles of the sandbox account. IAM keeps a role's name unique in an account whatever its path, and does not tell two names apart by case alone, so two ARNs whose names differ only in path or case are one role. The configuration resolves each role ARN, path or not, to its name and refuses a plan in which any two coincide when compared without regard to case, and the budget-action command below refuses the same.

**Inputs, prepared and checked offline:**

- A route configuration for the sandbox: the two bucket names, the sandbox account as owner of both and as the Bedrock route's allowed account, the Bedrock prefix matching `bedrock_log_prefix`, and the CUR route with any payer account, since no real export is read. `scripts/registration_validation.py fixtures` refuses a configuration the fixtures cannot be traced through.
- The package, built from the commit under validation with that route configuration: `python scripts/build_lambda_package.py --routes ROUTES --output build/`. The manifest's `package_sha256` is recorded, and it must equal the digest the CI job printed for the same commit when the route configuration is the example's, or be rebuilt twice with identical bytes when it is not.
- A variables file naming the account, Region, buckets, roles, package manifest and route configuration, with `alarm_actions` empty: alarms are read with `aws cloudwatch describe-alarms`, so no notification service is created.
- The fixtures, written for the hour of the run: `python scripts/registration_validation.py fixtures --routes ROUTES --account ACCOUNT --region REGION --hour YYYY-MM-DDTHH --out fixtures/`. They are five objects: a small Bedrock-shaped log (`evidence-small`), the same under an awkward key (`evidence-awkward-key`), one just over the 64 MiB digest limit (`evidence-large`), a CUR-shaped data file in the CUR bucket (`cur-data`), and an object no route matches (`unrouted`). `plan.json` names each one's bucket, key, SHA-256 and the registration it must produce; a sixth entry, `missing-version`, predicts the registration of a notification for a version the small object's key never had.
- A results sheet, outside the repository (section 7).

**Approval.** The run starts only when this plan, its variables file, its spend ceiling and the commit under validation are approved. Nothing above contacts AWS.

## 3. Proposed Spend Ceiling

**Proposed ceiling: USD 10 for the whole run, including anything that outlives it, for approval with the plan.** The ceiling leaves room for an error, not for a larger run.

**The workload is fixed.** The fixtures make the run eight single-part uploads, about 67 MB in all, most of it one object. They give at most a dozen notifications and about 30 function invocations: one registration per notification, five failing receives in D3, and fewer than ten operator requests. Mapping concurrency is 2. No function reserves concurrency, and no model is invoked. Even if every invocation ran to its timeout, at most 900 seconds at 0.5 GB, the run would use under 14,000 GB-seconds against Lambda's free 400,000. Beyond the fixtures, the run creates only the budget, its stop policy and execution role, and the induced faults' temporary policies.

| What is charged | Price, as AWS publishes it | This run |
| --- | --- | --- |
| The registration key | USD 1 a month, prorated hourly; nothing while pending deletion | About one day, then scheduled for deletion |
| Alarms | USD 0.10 per alarm a month, prorated hourly | Four alarms for about one day |
| Metric-filter metrics | USD 0.30 per custom metric a month, prorated hourly and only for hours with data | A few metrics for a few hours |
| SQS, Lambda and KMS requests | Free tiers of 1 million SQS requests, 1 million Lambda requests and 400,000 GB-seconds, and 20,000 KMS requests a month | Far below each |
| S3, DynamoDB, CloudWatch Logs, EventBridge | Not confirmed from AWS's pricing pages for this plan | About 70 MB stored for a day, tens of requests, kilobytes of logs |
| The table's system backup on deletion | No additional cost, kept 35 days | One |
| Budgets | Free, and the first two action-enabled budgets free | One |

**Same-day teardown bounds what can accrue.** After the run, nothing grows with use. Only the items charged by the hour keep accruing until teardown, so the exposure from AWS's confirmed prices is:

| Charged by the hour | Torn down the same day | Teardown forgotten for 30 days |
| --- | --- | --- |
| The registration key | under USD 0.04 | USD 1.00 |
| Four alarms | under USD 0.02 | USD 0.40 |
| Up to eight metric-filter metrics, only for hours with log lines | under USD 0.08 | at most USD 2.40, and far less, since nothing logs after the run |
| **Total, confirmed prices** | **under USD 0.15** | **at most USD 3.80** |

S3, DynamoDB and CloudWatch Logs storage for 67 MB, a few items and kilobytes of logs are not priced here, and neither are EventBridge's S3 events. They are small at this volume, and the ceiling covers them. The event source mapping polls the main queue for as long as it exists, at a rate AWS does not state. The run measures it, as the main queue's `NumberOfEmptyReceives`, and it stays within SQS's free tier unless it runs to many thousands of requests an hour.

**How the ceiling is held.** AWS Budgets is not a hard limit: its data is updated up to three times a day, typically 8–12 hours apart, and AWS states that costs can exceed a threshold before it notifies. So the ceiling rests first on the run's own bounds, and the budget is only a backstop:

- **Bounds.** The fixed workload above. The ceiling relies on this first.
- **Time box.** The run and its teardown finish the same working day. If they cannot, the run stops and is torn down anyway (section 6).
- **Budget, a backstop.** Before the apply, the administrator creates a monthly cost budget of USD 10 for the sandbox account, with notifications at USD 1 and USD 5 actual and USD 10 forecast. With it goes one stop action. At USD 10 actual it automatically applies `stop-policy.json`, a policy denying every action, to the deployer, operator and validation writer roles by name. The action type is `APPLY_IAM_POLICY`, never `APPLY_SCP_POLICY`, which would bind every principal in the account, the administrator included. The action needs an execution role for AWS Budgets, created with it. Because budget data can lag by hours, the action may fire only after the run is over; it bounds a forgotten teardown, not the run.
- **The stop action cannot block the cleanup.** Teardown is the administrator's alone (section 6), and the stop action names only the three working roles. It is rendered from the run's actual role ARNs, never filled in by hand:

  ```sh
  python scripts/registration_validation.py budget-action --account ACCOUNT \
    --administrator-role-arn ARN --deployer-role-arn ARN --operator-role-arn ARN \
    --validation-writer-role-arn ARN --execution-role-arn ARN \
    --notification-address ADDRESS > budget-action.json
  ```

  The command accepts only roles of the sandbox account, with or without an IAM path, and resolves each ARN to the role name the action takes, since IAM attaches a policy to a role by its name alone. It refuses the action if any two of the administrator, deployer, operator, validation writer and execution role are the same role, by ARN or by a name that differs only in path or case, and writes each name into the action as spelled, and it checks that the rendered roles are exactly the three working roles and not the administrator. The configuration refuses the same overlaps among its four role inputs before any plan. Offline tests check the template (`APPLY_IAM_POLICY`, automatic, on actual cost, exactly the three working roles), the rendering for role ARNs with paths, the refusal of an administrator equal to each working role and of an execution role equal to any role, also when the names differ only in path or case, and that no bucket, key or queue policy refuses the administrator an action the teardown takes. AWS documents the action's roles as role names; that a fired action reaches a role with a path is not shown, because the run does not intend to fire it.
- **Preflight.** The administrator's own IAM permissions are outside this configuration. So before the apply, `aws iam simulate-principal-policy` for the administrator role must allow every action section 6 takes, by either of its paths: emptying and deleting the buckets, lifting the table's deletion protection and deleting it, deleting the event source mapping, the rule and its target, the functions, log groups, alarms and queues, detaching and deleting the two IAM policies, deleting the two function roles and their inline policies, deleting the key's alias and scheduling the key's deletion, and running `terraform destroy`. A denied action is a stop before anything is created.
- **Check.** The administrator reads Cost Explorer for the sandbox account the next day and 30 days later, after the key's deletion, and records both amounts.

## 4. Stop Conditions

The run stops, records what it saw, and goes to teardown (section 6) when any of these happens. A stop is not retried in the same run.

- A plan that would do anything other than what its step allows. The initial plan (Apply, step 2) creates exactly the configuration's resources and changes or destroys nothing. D2's restoring plan updates in place exactly one resource, the main queue's policy, `aws_sqs_queue_policy.from_rule["main"]`. D4's updates in place exactly two, `aws_sqs_queue_policy.from_rule["main"]` and `aws_sqs_queue_policy.from_rule["delivery"]`. D3 changes nothing in Terraform: its inline policy is outside the configuration and is removed with IAM's own command. Every other plan during the run shows no changes. Each restoring plan is saved, compared with this list, and only then applied.
- An apply that fails or stops part-way. What it created is torn down from where it stopped (section 6); it is not repaired or completed.
- Any AWS error the step does not predict, in particular an `AccessDenied` in a function log or a CLI answer outside the negative checks.
- A registry row differs from its prediction in any field, except T2's, which is recorded as delivered unchanged, delivered encoded or inconclusive ([T2](#trace)).
- A message in either dead-letter queue, or the failed-to-send alarm, outside the step that induces it.
- A Lambda error metric above zero (the functions answer failures rather than raising, so an error means a refused configuration or batch), or a function log line holding an object key, object bytes or an operator's reason text.
- A budget notification, or any cost the next day above USD 2.
- The time box running out, or any doubt that an induced fault has been fully removed.

## 5. The Run

Each step names its role. Values come from the configuration's outputs and from `fixtures/plan.json`; `put-<name>.json` keeps each upload's answer, whose `VersionId` names the version. The commands for reading a registration, invoking an operator function and recovering dead letters are those in [Registration Operations](registration-operations.md).

### Apply

1. **Budget and teardown rights** (administrator), as in section 3: the budget, its notifications and its stop action, then the simulation showing the administrator can carry out every teardown step.
2. **Plan** (deployer): `terraform init -backend=false` against the committed lock file, then `terraform plan -var-file=sandbox.tfvars -out=sandbox.plan`. The plan must create exactly the configuration's resources, including the operator access policy and its attachment and the validation writer's policy and attachment, and change nothing else. Its output is kept.
3. **Apply** (deployer) the saved plan, then confirm without changing anything: `terraform plan` shows no changes; the event source mapping is `Enabled` with `ReportBatchItemFailures`; every alarm is `OK` or `INSUFFICIENT_DATA`; both dead-letter queues are empty.

### Trace

Each upload is a single `PutObject` that sends the fixture's SHA-256 for S3 to check, so S3 records a full-object SHA-256 checksum, and relies on the bucket's default encryption (validation writer):

```sh
aws s3api put-object --bucket "$BUCKET" --key "$KEY" --body "fixtures/$FILE" \
  --checksum-sha256 "$CHECKSUM_SHA256" --output json > "put-$NAME.json"
```

After each upload the operator reads the registration and checks it, which exits 0 only when every compared field matches:

```sh
python scripts/registration_validation.py key --plan fixtures/plan.json --name "$NAME" --version-id "$VERSION" > key.json
aws dynamodb get-item --table-name "$TABLE" --consistent-read --key file://key.json --output json > "item-$NAME.json"
python scripts/registration_validation.py check --plan fixtures/plan.json --name "$NAME" --version-id "$VERSION" --item "item-$NAME.json"
```

- **T1 `evidence-small`:** `registered`, digest `verified`, S3's SHA-256 recorded and in agreement, the Bedrock route, scope and batch.
- **T2 `evidence-awkward-key`:** the same, under the awkward key, if EventBridge delivers the key as uploaded. What it delivers is observed in the registry, never in a log: the registration log names each message's `object_id`, outcome and reason but no key, and the run adds no logging that would.
  - **Delivered unchanged:** the row under the predicted `object_id` exists and `check` passes.
  - **Delivered encoded:** no row exists under the predicted `object_id`. The administrator reads the registration log lines written from the upload to two minutes after it, `aws logs filter-log-events --log-group-name "/aws/lambda/$PREFIX-register" --start-time MS --end-time MS`, which in a run with one upload at a time hold this notification's line. The operator reads the row under the `object_id` that line names. When that row's `bucket` is the evidence bucket and its `version_id` is the upload's `VersionId`, its `key` attribute is the key EventBridge delivered, and its outcome, `unreadable` with `key_not_found` or otherwise, shows what registration made of it. The delivered key is written only to the results sheet, outside the repository, and registration must handle it before any deployment that matters.
  - **Inconclusive:** no line in that window names an `object_id`, or the row it names has another bucket or version id. Nothing is concluded about the encoding, and the result is recorded as inconclusive.
- **T3 `cur-data`:** `registered` in the CUR bucket, with the configured payer scope and the execution's batch, read without the key.
- **T4 `unrouted`:** `unrouted` with `no_route`, its digest still verified.
- **T5 `evidence-large`:** `registered` with its digest `deferred` for `exceeds_digest_limit`; completed in [O1](#operator-checks).

### Key

- **K1, checksums under the key.** T1, T2 and T5 already show the registration role reading an evidence object's checksum. CloudTrail's event history, which records KMS calls at no charge for 90 days, must show `GenerateDataKey` or `Decrypt` for the registration role's session through S3 with `aws:s3:arn` equal to the evidence bucket's ARN, and none with an object's ARN. Bucket Keys are cached, so one such event per requester is enough.
- **K2, the writer's encryption.** The same history shows the validation writer's `GenerateDataKey` with the bucket's ARN as context. The writer's `aws s3api get-object` of `evidence-small` is refused: it can write evidence, never read it.
- **K3, encrypted queues.** T1 shows EventBridge writing to the encrypted main queue, under a key statement scoped by `aws:SourceAccount`; D2 shows the same for the delivery dead-letter queue.
- **K4, the operator's table read.** Every `get-item` above shows the operator reading the encrypted table through its key statement.
- **K5, what the operator's key statements are used for.** For the operator role's sessions, the event history shows which KMS actions DynamoDB called for its reads (K4), and which SQS called for D2's and D3's inspections, the redrive and the resent message. Each is recorded with its `kms:ViaService`. The DynamoDB statement grants the whole set AWS documents for principals using an encrypted table, and only this measurement can show how far it could be narrowed. A refused KMS call is a stop.

### Delivery

- **D1, a repeated notification** (operator). Send the reconstructed event for `evidence-small`'s version (`registration_validation.py event --plan fixtures/plan.json --name evidence-small --version-id V`) to the main queue. The registration log answers `already_registered`, the row's `duplicate_notifications` becomes 1, and `check` still passes.
- **D2, the delivery dead-letter queue** (administrator, then operator). Replace the main queue's policy with one that keeps only its TLS statement, so EventBridge is refused at once; upload a new version of `evidence-small`. Within minutes the event is in the delivery dead-letter queue with `ERROR_CODE` `NO_PERMISSIONS`, its alarm fires, and `InvocationsFailedToBeSentToDlq` stays absent. Record whether the body is the event exactly as the rule delivers it. Restore (deployer) by saving a plan, `terraform plan -var-file=sandbox.tfvars -out=restore.plan`, which must update exactly `aws_sqs_queue_policy.from_rule["main"]` (section 4), and applying that saved plan; then recover by [section 5 of the runbook](registration-operations.md#5-delivery-dead-letter-queue) and check the new version's row.
- **D3, the consumer dead-letter queue** (administrator, then operator). Add to the registration role a separate inline policy, `sandbox-validation-deny-put`, denying `dynamodb:PutItem` on the table; upload a new version of `cur-data`. Registration fails at each receive, and after five, about 90 minutes at the 1,080-second visibility timeout, the message is in the consumer dead-letter queue and its alarm fires. Delete the inline policy, confirm it is gone with `aws iam list-role-policies`, then recover by [section 4 of the runbook](registration-operations.md#4-consumer-dead-letter-queue) and check the row.
- **D4, a lost event** (administrator, then operator). Replace both the main queue's and the delivery dead-letter queue's policies as in D2 and upload a new version of `unrouted`. The event reaches no queue, and the failed-to-send alarm fires on the rule's metric. Restore (deployer) as in D2, with a saved plan that must update exactly `aws_sqs_queue_policy.from_rule["main"]` and `aws_sqs_queue_policy.from_rule["delivery"]`; then recover by [section 6 of the runbook](registration-operations.md#6-events-eventbridge-failed-to-send): the administrator lists the bucket's versions, and the operator sends the reconstructed event and checks the row.

### Operator Checks

- **O1, digest completion** (operator). Invoke `complete-digest` for `evidence-large` with operation id `sandbox-validation-complete-1`. The answer is `completed`, and `check --after-completion` passes. Sending the same request again answers `already_applied`. Then a `repair` request for the same object, under the same operation id and with a reason, answers `refused` with `operation_id_conflict`: the id now names an applied digest completion, so it cannot also name a repair. The row is unchanged, and `check --after-completion` still passes.
- **O2, repair of a missing version** (operator). Send the reconstructed event for the `missing-version` entry, naming the awkward-key object's version id, which S3 issued but never for this key. Its row is `unreadable` with `version_not_found`, and `check` passes. A repair request with operation id `sandbox-validation-repair-1` and a reason answers `read_failed_again` for `version_not_found` and writes nothing: the row is unchanged and its `repairs` stays empty, because only an applied operation is recorded under its id. So the same operation id with another reason is not a conflict. The repair runs again, answers `read_failed_again` for `version_not_found` again, and the row is still unchanged. A request without `reason` answers `invalid_request`. S3 is expected to answer a version id it issued for another key as a missing version. If it refuses the request instead, the notification fails and reaches the consumer dead-letter queue. That is recorded as a finding, and the message is deleted as one that cannot succeed (runbook section 4, step 3).
- **O3, what the operator cannot do** (operator). Invoking `register`, or `repair` with a version qualifier, is refused with `AccessDenied`. So is `dynamodb:PutItem` on the table.
### A Separate Test of Bedrock's Delivery

This test is not part of this run, its ceiling or its approval. It needs a paid model invocation and is proposed separately, after this run's results are reviewed. It would enable model invocation logging to the evidence bucket under `bedrock_log_prefix` and make one minimal invocation of the least expensive text model. The resulting log object must register like T1. CloudTrail must show Bedrock's `GenerateDataKey` with the bucket's ARN as context, and no `Decrypt`, which would mean a multipart upload the key policy does not grant. Until it runs, the encryption context of Bedrock's own writes remains unverified.

## 6. Teardown

Teardown runs at the end of the run, after a stop, after an apply that failed part-way, or when the time box runs out, whichever comes first. It is complete only when its last check passes. The administrator carries out every step, with the deployer's state file and variables, so a fired budget stop action, which denies only the three working roles, never blocks it. It starts from whatever exists: nothing is restored first, no induced fault needs undoing beyond step 1, and no plan has to show no changes.

1. **Remove what Terraform does not know** (administrator). Delete the `sandbox-validation-deny-put` inline policy from the registration role if it is present, since IAM refuses to delete a role that still has one. A queue policy replaced in D2 or D4 is not restored: it is deleted with its queue.
2. **Empty both buckets** (administrator). Delete every object version and delete marker, which the bucket policies allow only the administrator and deployer to do, with `aws s3api list-object-versions` and `delete-objects`. A bucket that was never created is recorded as absent.
3. **Lift the table's deletion protection** (administrator), if the table exists: `aws dynamodb update-table --table-name "$TABLE" --no-deletion-protection-enabled`.
4. **Destroy** (administrator): `terraform destroy -var-file=sandbox.tfvars`, from the state file as the run or the failed apply left it. It destroys what the state records and needs no resource to match the configuration first. Its plan is reviewed before it is confirmed and must only destroy. If there is no state file, the destroy cannot be planned, or it fails twice on the same resource, the administrator deletes what remains by name, below, and the state file is kept with the results as a record only.
5. **Remove the rest** (administrator). Delete the budget, its stop action, the stop policy and the action's execution role. Delete or keep the four roles, as the account's owner decides.
6. **Check** (administrator). `aws resourcegroupstaggingapi get-resources --tag-filters Key=component,Values=raw-object-registration` lists nothing but the key pending deletion. Both buckets are gone, and no log group named for the functions remains. The local state file and saved plans are kept with the results until the key's deletion completes, then deleted.

**Deleting by name.** Every name derives from `name_prefix` and the two bucket names in the variables file, so what exists is found without the state. The deletions run in this order, each whether or not its resource is found; a resource not found is recorded as absent and is not a stop.

| Resource | Found by | Deleted with |
| --- | --- | --- |
| Event source mapping | `aws lambda list-event-source-mappings --function-name "$PREFIX-register"` | `aws lambda delete-event-source-mapping --uuid`, for each |
| Rule and its target | `aws events list-targets-by-rule --rule "$PREFIX-object-created"` | `aws events remove-targets` with each target id, then `delete-rule` |
| Functions | `$PREFIX-register`, `$PREFIX-repair`, `$PREFIX-complete-digest` | `aws lambda delete-function` |
| Log groups, with their metric filters | `/aws/lambda/` followed by each function's name | `aws logs delete-log-group` |
| Alarms | `aws cloudwatch describe-alarms --alarm-name-prefix "$PREFIX-"` | `aws cloudwatch delete-alarms` |
| Queues | `$PREFIX-notifications`, `$PREFIX-notifications-dlq`, `$PREFIX-delivery-dlq`, with `aws sqs get-queue-url` | `aws sqs delete-queue` |
| Attached policies | `$PREFIX-operator-access`, `$PREFIX-validation-writer`, with `aws iam list-entities-for-policy` | `detach-role-policy` from each role, then `delete-policy` |
| Function roles | `$PREFIX-register` with inline policy `registration`, `$PREFIX-operator` with inline policy `operator` | `aws iam delete-role-policy`, then `delete-role` |
| Buckets | the two bucket names | emptied as in step 2, then `aws s3api delete-bucket` |
| Table | `$PREFIX-raw-objects` | step 3, then `aws dynamodb delete-table` |
| Key | `aws kms describe-key --key-id "alias/$PREFIX"`, or without the alias the tag search of step 6; its key id recorded first | `aws kms delete-alias`, then `schedule-key-deletion --pending-window-in-days 30` |

## 7. Recording the Results

The results sheet records, for each step, its time, the role used, the command's answer or the check's output, and pass, fail or stop. It also records the package digest, the commit, the plan's resource count, the two cost readings and any difference found. The sheet and every saved answer stay outside the repository. They hold account ids, ARNs and bucket names, which are removed from anything published. What the run shows is then written back into the unverified sections of [Registration Infrastructure](registration-infrastructure.md#7-what-remains-unverified), [Registration Operations](registration-operations.md#7-what-remains-unverified) and [Raw Object Registration](raw-object-registration.md), in a reviewed change.

**Files and code:** `scripts/registration_validation.py`, `tests/unit/test_registration_validation.py`; `infra/sandbox-validation/budget-action.json`, `stop-policy.json`, checked in `tests/unit/test_iam_policies.py`; `infra/terraform/registration/` (`validation_writer_role_arn`, `policies/validation-writer.json.tftpl`, `policies/key-validation-writer.json.tftpl`, the `rule_name` and `alarm_names` outputs).

## 8. Sources

Read on 22 and 23 December 2026.

- AWS KMS: [pricing](https://aws.amazon.com/kms/pricing/), [deleting keys](https://docs.aws.amazon.com/kms/latest/developerguide/deleting-keys.html), [logging with CloudTrail](https://docs.aws.amazon.com/kms/latest/developerguide/logging-using-cloudtrail.html).
- AWS Budgets: [pricing](https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/), [budget actions](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-controls.html), [CreateBudgetAction](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_budgets_CreateBudgetAction.html), [managing costs with budgets](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html).
- Amazon CloudWatch, Amazon SQS, AWS Lambda: [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/), [SQS pricing](https://aws.amazon.com/sqs/pricing/), [Lambda pricing](https://aws.amazon.com/lambda/pricing/).
- AWS Lambda: [SQS scaling](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-scaling.html).
- AWS CloudTrail: [event history](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html).
- Amazon S3: [SSE-KMS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html), [S3 Bucket Keys](https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucket-key.html), [EventBridge event structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html).
- Amazon DynamoDB: [point-in-time recovery](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/PointInTimeRecovery_Howitworks.html).
