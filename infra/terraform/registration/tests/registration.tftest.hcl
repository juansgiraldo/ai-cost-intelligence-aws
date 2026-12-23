# Offline tests of the registration configuration. The AWS provider is mocked, so no run
# contacts AWS or needs credentials: a plan checks what the configuration sets, and an apply
# against the mock checks how resources refer to one another, with made-up identifiers.
# tests/unit/test_iam_policies.py checks every policy document statement by statement.

mock_provider "aws" {}

# The mock makes up identifiers that are not ARNs, which the provider refuses where it expects
# one; each instance gets its own, so equal ARNs in an assertion mean the same resource.
override_resource {
  target = aws_sqs_queue.queue["main"]
  values = { arn = "arn:aws:sqs:us-east-1:111122223333:ai-cost-registration-notifications" }
}

override_resource {
  target = aws_sqs_queue.queue["consumer"]
  values = { arn = "arn:aws:sqs:us-east-1:111122223333:ai-cost-registration-notifications-dlq" }
}

override_resource {
  target = aws_sqs_queue.queue["delivery"]
  values = { arn = "arn:aws:sqs:us-east-1:111122223333:ai-cost-registration-delivery-dlq" }
}

override_resource {
  target = aws_kms_key.registration
  values = { arn = "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-4000-8000-000000000000" }
}

override_resource {
  target = aws_iam_role.function["registration"]
  values = { arn = "arn:aws:iam::111122223333:role/ai-cost-registration-register" }
}

override_resource {
  target = aws_iam_role.function["operator"]
  values = { arn = "arn:aws:iam::111122223333:role/ai-cost-registration-operator" }
}

override_resource {
  target = aws_lambda_function.function["register"]
  values = { arn = "arn:aws:lambda:us-east-1:111122223333:function:ai-cost-registration-register" }
}

override_resource {
  target = aws_iam_policy.operator_access
  values = { arn = "arn:aws:iam::111122223333:policy/ai-cost-registration-operator-access" }
}

override_resource {
  target = aws_iam_policy.validation_writer[0]
  values = { arn = "arn:aws:iam::111122223333:policy/ai-cost-registration-validation-writer" }
}

variables {
  account_id             = "111122223333"
  region                 = "us-east-1"
  evidence_bucket_name   = "example-evidence-bucket"
  cur_bucket_name        = "example-cur-bucket"
  administrator_role_arn = "arn:aws:iam::111122223333:role/registration-administrator"
  deployer_role_arn      = "arn:aws:iam::111122223333:role/registration-deployer"
  operator_role_arn      = "arn:aws:iam::111122223333:role/registration-operator-person"
  package_manifest       = "tests/fixtures/registration-lambda.json"
  routes_file            = "routes.example.json"
}

run "queue_settings_are_the_initial_proposals" {
  command = apply

  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.batch_size == 1
    error_message = "One message per invocation."
  }
  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.maximum_batching_window_in_seconds == 0
    error_message = "No batching window."
  }
  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.function_response_types == toset(["ReportBatchItemFailures"])
    error_message = "Partial batch responses must be enabled."
  }
  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.scaling_config[0].maximum_concurrency == 2
    error_message = "Maximum concurrency starts at Lambda's minimum."
  }
  assert {
    condition     = aws_sqs_queue.queue["main"].visibility_timeout_seconds == 1080
    error_message = "Six times the 180-second registration timeout."
  }
  assert {
    condition     = aws_lambda_function.function["register"].timeout == 180
    error_message = "The registration timeout is 180 seconds."
  }
  assert {
    condition     = jsondecode(aws_sqs_queue_redrive_policy.main.redrive_policy).maxReceiveCount == 5
    error_message = "maxReceiveCount is 5."
  }
  assert {
    condition     = aws_sqs_queue.queue["main"].message_retention_seconds == 345600
    error_message = "The main queue keeps messages 4 days."
  }
  assert {
    condition = alltrue([
      for key in ["consumer", "delivery"] : aws_sqs_queue.queue[key].message_retention_seconds == 1209600
    ])
    error_message = "Both dead-letter queues keep messages 14 days, longer than the main queue."
  }
}

run "the_rule_selects_object_created_in_the_raw_buckets_and_retries_into_its_own_dead_letter_queue" {
  command = apply

  assert {
    condition = jsondecode(aws_cloudwatch_event_rule.object_created.event_pattern) == {
      source        = ["aws.s3"]
      "detail-type" = ["Object Created"]
      detail        = { bucket = { name = ["example-cur-bucket", "example-evidence-bucket"] } }
    }
    error_message = "The rule matches Object Created events from exactly the two raw buckets."
  }
  assert {
    condition     = aws_cloudwatch_event_rule.object_created.event_bus_name == "default" && aws_cloudwatch_event_target.main_queue.event_bus_name == "default"
    error_message = "The rule and its target are on the default bus, where S3 sends events."
  }
  assert {
    condition     = aws_cloudwatch_event_target.main_queue.arn == aws_sqs_queue.queue["main"].arn
    error_message = "The rule targets the main queue."
  }
  assert {
    condition     = aws_cloudwatch_event_target.main_queue.dead_letter_config[0].arn == aws_sqs_queue.queue["delivery"].arn
    error_message = "Undeliverable events go to the delivery dead-letter queue."
  }
  assert {
    condition = (
      aws_cloudwatch_event_target.main_queue.retry_policy[0].maximum_event_age_in_seconds == 86400
      && aws_cloudwatch_event_target.main_queue.retry_policy[0].maximum_retry_attempts == 185
    )
    error_message = "EventBridge retries for 24 hours and up to 185 times."
  }
  assert {
    condition     = jsondecode(aws_sqs_queue_redrive_policy.main.redrive_policy).deadLetterTargetArn == aws_sqs_queue.queue["consumer"].arn
    error_message = "Messages registration keeps failing on go to the consumer dead-letter queue."
  }
  assert {
    condition = jsondecode(aws_sqs_queue_redrive_allow_policy.consumer.redrive_allow_policy) == {
      redrivePermission = "byQueue"
      sourceQueueArns   = [aws_sqs_queue.queue["main"].arn]
    }
    error_message = "Only the main queue may use the consumer dead-letter queue."
  }
  assert {
    condition = alltrue([
      for key in ["main", "delivery"] :
      aws_sqs_queue_policy.from_rule[key].queue_url == aws_sqs_queue.queue[key].id
    ])
    error_message = "The rule's send permission is on the main queue and its dead-letter queue."
  }
  assert {
    condition     = aws_s3_bucket_notification.raw["evidence"].eventbridge && aws_s3_bucket_notification.raw["cur"].eventbridge
    error_message = "Both raw buckets send their events to EventBridge."
  }
  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.event_source_arn == aws_sqs_queue.queue["main"].arn
    error_message = "The registration function consumes the main queue."
  }
  assert {
    condition     = aws_lambda_event_source_mapping.main_queue.function_name == aws_lambda_function.function["register"].arn
    error_message = "The queue feeds the registration function only."
  }
}

run "each_function_has_its_entry_point_role_timeout_and_log_group" {
  command = apply

  assert {
    condition = {
      for key, function in aws_lambda_function.function : key => function.handler
      } == {
      register          = "ai_cost_intelligence.entrypoints.aws_lambda.register_raw_object.handler"
      repair            = "ai_cost_intelligence.entrypoints.aws_lambda.operate_registration.repair"
      "complete-digest" = "ai_cost_intelligence.entrypoints.aws_lambda.operate_registration.complete_digest"
    }
    error_message = "Each function runs its own handler."
  }
  assert {
    condition = {
      for key, function in aws_lambda_function.function : key => function.timeout
    } == { register = 180, repair = 180, "complete-digest" = 900 }
    error_message = "Registration and repair hash under the same bounds; completion only under its timeout."
  }
  assert {
    condition     = aws_lambda_function.function["register"].role == aws_iam_role.function["registration"].arn
    error_message = "Registration runs as its own role."
  }
  assert {
    condition = alltrue([
      for key in ["repair", "complete-digest"] :
      aws_lambda_function.function[key].role == aws_iam_role.function["operator"].arn
    ])
    error_message = "Both operator functions run as the operator role."
  }
  assert {
    condition     = aws_iam_role.function["registration"].arn != aws_iam_role.function["operator"].arn
    error_message = "The registration and operator roles are separate."
  }
  assert {
    condition = alltrue([
      for function in aws_lambda_function.function :
      function.runtime == "python3.11" && function.architectures == tolist(["arm64"])
      && function.source_code_hash == jsondecode(file("tests/fixtures/registration-lambda.json")).package_sha256_base64
      && function.environment[0].variables == tomap({
        REGISTRATION_TABLE       = "ai-cost-registration-raw-objects"
        REGISTRATION_ROUTES_FILE = "routes.json"
      })
      && function.logging_config[0].log_format == "Text"
    ])
    error_message = "Every function runs the manifest's package on python3.11 and arm64, configured by its environment."
  }
  assert {
    condition = alltrue([
      for key, function in aws_lambda_function.function :
      function.logging_config[0].log_group == "/aws/lambda/ai-cost-registration-${key}"
    ])
    error_message = "Each function logs to its own log group."
  }
  assert {
    condition = alltrue([
      for function in aws_lambda_function.function : contains([-1, null], function.reserved_concurrent_executions)
    ])
    error_message = "No function reserves concurrency unless asked."
  }
}

run "the_registry_table_and_buckets_are_protected_and_encrypted" {
  command = apply

  assert {
    condition = (
      aws_dynamodb_table.registry.hash_key == "object_id"
      && aws_dynamodb_table.registry.billing_mode == "PAY_PER_REQUEST"
      && aws_dynamodb_table.registry.deletion_protection_enabled
      && aws_dynamodb_table.registry.point_in_time_recovery[0].enabled
    )
    error_message = "The table is keyed by object_id, on demand, protected from deletion and recoverable."
  }
  assert {
    condition = [
      for index in aws_dynamodb_table.registry.global_secondary_index : {
        name = index.name, projection = index.projection_type
        keys = [for key in index.key_schema : [key.attribute_name, key.key_type]]
      }
      ] == [{
        name = "by_batch", projection = "KEYS_ONLY"
        keys = [["batch_key", "HASH"], ["object_id", "RANGE"]]
    }]
    error_message = "One by_batch index keyed by batch_key and object_id."
  }
  assert {
    condition     = aws_dynamodb_table.registry.server_side_encryption[0].kms_key_arn == aws_kms_key.registration.arn
    error_message = "The table is encrypted with the customer-managed key."
  }
  assert {
    condition = alltrue([
      for versioning in aws_s3_bucket_versioning.raw :
      versioning.versioning_configuration[0].status == "Enabled"
    ])
    error_message = "Both raw buckets are versioned."
  }
  assert {
    condition = alltrue(flatten([
      [for controls in aws_s3_bucket_ownership_controls.raw : controls.rule[0].object_ownership == "BucketOwnerEnforced"],
      [for block in aws_s3_bucket_public_access_block.raw : block.block_public_acls && block.block_public_policy && block.ignore_public_acls && block.restrict_public_buckets],
    ]))
    error_message = "Both raw buckets have ACLs disabled and all public access blocked."
  }
  assert {
    condition = anytrue([
      for rule in aws_s3_bucket_server_side_encryption_configuration.evidence.rule :
      rule.bucket_key_enabled && one(rule.apply_server_side_encryption_by_default).sse_algorithm == "aws:kms"
      && one(rule.apply_server_side_encryption_by_default).kms_master_key_id == aws_kms_key.registration.arn
    ])
    error_message = "The evidence bucket uses the customer-managed key with S3 Bucket Keys."
  }
  assert {
    condition = anytrue([
      for rule in aws_s3_bucket_server_side_encryption_configuration.cur.rule :
      one(rule.apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    ])
    error_message = "The CUR bucket keeps SSE-S3, which Data Exports delivers with."
  }
  assert {
    condition = alltrue(flatten([
      [for queue in aws_sqs_queue.queue : queue.kms_master_key_id == aws_kms_key.registration.arn],
      [for group in aws_cloudwatch_log_group.function : group.kms_key_id == aws_kms_key.registration.arn && group.retention_in_days == 90],
    ]))
    error_message = "Every queue and log group is encrypted with the customer-managed key."
  }
  assert {
    condition     = aws_kms_key.registration.enable_key_rotation
    error_message = "The key rotates."
  }
  assert {
    condition = alltrue([
      for policy in [
        aws_kms_key.registration.policy, aws_s3_bucket_policy.evidence.policy, aws_s3_bucket_policy.cur.policy,
        aws_iam_role_policy.registration.policy, aws_iam_role_policy.operator.policy,
        aws_sqs_queue_policy.from_rule["main"].policy, aws_iam_role.function["registration"].assume_role_policy,
      ] : can(jsondecode(policy).Statement[0])
    ])
    error_message = "Every rendered policy is a JSON policy document."
  }
  assert {
    condition = alltrue([
      for policy in [aws_iam_role_policy.registration.policy, aws_iam_role_policy.operator.policy] : [
        for statement in jsondecode(policy).Statement : [statement.Resource, statement.Condition]
        if statement.Sid == "ReadChecksumsOfEncryptedEvidence"
        ] == [[aws_kms_key.registration.arn, {
          StringEquals = {
            "kms:ViaService"                   = "s3.us-east-1.amazonaws.com"
            "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::example-evidence-bucket"
          }
      }]]
    ])
    error_message = "Each role reads evidence checksums with the registration key only, through S3, for the evidence bucket."
  }
}

run "alarms_tell_an_event_in_the_dead_letter_queue_from_one_eventbridge_failed_to_send_there" {
  command = apply

  variables {
    alarm_actions = ["arn:aws:sns:us-east-1:111122223333:registration-alarms"]
  }

  assert {
    condition = {
      for key, filter in aws_cloudwatch_log_metric_filter.function : key => [filter.log_group_name, filter.metric_transformation[0].name, filter.metric_transformation[0].value]
      } == {
      "dropped-events"                        = ["/aws/lambda/ai-cost-registration-register", "DroppedEvents", "1"]
      "retried-messages"                      = ["/aws/lambda/ai-cost-registration-register", "RetriedMessages", "$.retried_message_ids"]
      "refused-batches"                       = ["/aws/lambda/ai-cost-registration-register", "RefusedBatches", "1"]
      "register-configuration-refused"        = ["/aws/lambda/ai-cost-registration-register", "ConfigurationRefused", "1"]
      "repair-configuration-refused"          = ["/aws/lambda/ai-cost-registration-repair", "ConfigurationRefused", "1"]
      "complete-digest-configuration-refused" = ["/aws/lambda/ai-cost-registration-complete-digest", "ConfigurationRefused", "1"]
      "repair-failed"                         = ["/aws/lambda/ai-cost-registration-repair", "OperatorRequestsFailed", "1"]
      "complete-digest-failed"                = ["/aws/lambda/ai-cost-registration-complete-digest", "OperatorRequestsFailed", "1"]
    }
    error_message = "One metric filter per documented signal, on the log group that writes it."
  }
  assert {
    condition = {
      for key, alarm in aws_cloudwatch_metric_alarm.queue : key => [alarm.dimensions.QueueName, alarm.metric_name, alarm.threshold]
      } == {
      "delivery-dead-letters" = ["ai-cost-registration-delivery-dlq", "ApproximateNumberOfMessagesVisible", 0]
      "consumer-dead-letters" = ["ai-cost-registration-notifications-dlq", "ApproximateNumberOfMessagesVisible", 0]
      "oldest-notification"   = ["ai-cost-registration-notifications", "ApproximateAgeOfOldestMessage", 3600]
    }
    error_message = "An alarm on each dead-letter queue and on the age of the main queue's oldest message."
  }
  assert {
    condition = alltrue([
      for alarm in aws_cloudwatch_metric_alarm.queue :
      alarm.namespace == "AWS/SQS" && alarm.statistic == "Maximum" && keys(alarm.dimensions) == tolist(["QueueName"])
    ])
    error_message = "Every queue alarm reads a queue's own metric, by the queue's name alone."
  }
  # A message that reached the delivery dead-letter queue is visible in the queue the rule
  # names as its dead-letter queue; an event EventBridge failed to send there never reaches
  # any queue, so only the rule's own metric counts it.
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.queue["delivery-dead-letters"].dimensions.QueueName == aws_sqs_queue.queue["delivery"].name
      && aws_cloudwatch_event_target.main_queue.dead_letter_config[0].arn == aws_sqs_queue.queue["delivery"].arn
    )
    error_message = "The delivery dead-letter alarm watches the queue the rule sends undeliverable events to."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.undeliverable_events.namespace == "AWS/Events"
      && aws_cloudwatch_metric_alarm.undeliverable_events.metric_name == "InvocationsFailedToBeSentToDlq"
      && aws_cloudwatch_metric_alarm.undeliverable_events.dimensions == tomap({ RuleName = aws_cloudwatch_event_rule.object_created.name })
    )
    error_message = "The alarm on failures to send to the dead-letter queue reads EventBridge's metric for this rule alone, not a queue's."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.undeliverable_events.statistic == "Sum"
      && aws_cloudwatch_metric_alarm.undeliverable_events.comparison_operator == "GreaterThanThreshold"
      && aws_cloudwatch_metric_alarm.undeliverable_events.threshold == 0
      && aws_cloudwatch_metric_alarm.undeliverable_events.treat_missing_data == "notBreaching"
    )
    error_message = "Any event EventBridge failed to send to the dead-letter queue in a period raises the alarm."
  }
  assert {
    condition = alltrue([
      for alarm in concat(values(aws_cloudwatch_metric_alarm.queue), [aws_cloudwatch_metric_alarm.undeliverable_events]) :
      tolist(alarm.alarm_actions) == var.alarm_actions && tolist(alarm.ok_actions) == var.alarm_actions
    ])
    error_message = "Every alarm notifies the configured alarm actions."
  }
}

# Inputs the configuration refuses.

run "the_operator_role_may_invoke_the_operator_functions_read_registrations_and_recover_dead_letters" {
  command = apply

  assert {
    condition = (
      aws_iam_role_policy_attachment.operator_access.role == "registration-operator-person"
      && aws_iam_role_policy_attachment.operator_access.policy_arn == aws_iam_policy.operator_access.arn
    )
    error_message = "The operator access policy is attached to the operator role, named from its ARN."
  }
  assert {
    condition = {
      for statement in jsondecode(aws_iam_policy.operator_access.policy).Statement : statement.Sid => statement.Resource
      } == {
      InvokeTheOperatorFunctions = [
        "arn:aws:lambda:us-east-1:111122223333:function:${aws_lambda_function.function["repair"].function_name}",
        "arn:aws:lambda:us-east-1:111122223333:function:${aws_lambda_function.function["complete-digest"].function_name}",
      ]
      InspectTheDeadLetterQueues        = [aws_sqs_queue.queue["consumer"].arn, aws_sqs_queue.queue["delivery"].arn]
      RedriveTheConsumerDeadLetterQueue = aws_sqs_queue.queue["consumer"].arn
      ReturnMessagesToTheMainQueue      = aws_sqs_queue.queue["main"].arn
      ReadRegistrations                 = "arn:aws:dynamodb:us-east-1:111122223333:table/${aws_dynamodb_table.registry.name}"
    }
    error_message = "The operator reaches exactly the two operator functions, both dead-letter queues, the main queue and the table."
  }
  assert {
    condition = [
      for statement in jsondecode(aws_kms_key.registration.policy).Statement : statement.Condition.StringEquals["kms:ViaService"]
      if try(statement.Principal.AWS, null) == var.operator_role_arn
    ] == ["sqs.us-east-1.amazonaws.com", "dynamodb.us-east-1.amazonaws.com"]
    error_message = "The key lets the operator use it through SQS and DynamoDB only."
  }
  assert {
    condition = (
      length(aws_iam_policy.validation_writer) == 0
      && length(aws_iam_role_policy_attachment.validation_writer) == 0
      && !contains([for statement in jsondecode(aws_kms_key.registration.policy).Statement : statement.Sid], "ValidationWriterEncryptsEvidence")
    )
    error_message = "Without a validation writer, nothing but Bedrock and Data Exports may write to the buckets."
  }
  assert {
    condition     = output.alarm_names["undeliverable-events"] == aws_cloudwatch_metric_alarm.undeliverable_events.alarm_name && output.rule_name == aws_cloudwatch_event_rule.object_created.name
    error_message = "The outputs name the rule and every alarm the validation reads."
  }
}

run "a_named_validation_writer_may_upload_both_buckets_and_encrypt_evidence_only" {
  command = apply

  variables {
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/sandbox/registration-validation-writer"
  }

  assert {
    condition = (
      aws_iam_role_policy_attachment.validation_writer[0].role == "registration-validation-writer"
      && aws_iam_role_policy_attachment.validation_writer[0].policy_arn == aws_iam_policy.validation_writer[0].arn
    )
    error_message = "The writer policy is attached to the named role, whose name follows its path."
  }
  assert {
    condition = {
      for statement in jsondecode(aws_iam_policy.validation_writer[0].policy).Statement : statement.Sid => [statement.Action, statement.Resource]
      } == {
      WriteSyntheticObjects    = ["s3:PutObject", ["arn:aws:s3:::example-evidence-bucket/*", "arn:aws:s3:::example-cur-bucket/*"]]
      EncryptSyntheticEvidence = ["kms:GenerateDataKey", aws_kms_key.registration.arn]
    }
    error_message = "The writer may put objects in the two raw buckets and encrypt with the registration key."
  }
  assert {
    condition = [
      for statement in jsondecode(aws_kms_key.registration.policy).Statement : [statement.Action, statement.Condition]
      if try(statement.Principal.AWS, null) == var.validation_writer_role_arn
      ] == [["kms:GenerateDataKey", {
        StringEquals = {
          "kms:ViaService"                   = "s3.us-east-1.amazonaws.com"
          "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::example-evidence-bucket"
        }
    }]]
    error_message = "The key lets the writer generate data keys only through S3 for the evidence bucket."
  }
}

run "role_arns_with_iam_paths_resolve_to_their_role_names" {
  command = apply

  variables {
    administrator_role_arn     = "arn:aws:iam::111122223333:role/sandbox/admins/registration-administrator"
    deployer_role_arn          = "arn:aws:iam::111122223333:role/sandbox/registration-deployer"
    operator_role_arn          = "arn:aws:iam::111122223333:role/people/registration-operator-person"
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/sandbox/registration-validation-writer"
  }

  assert {
    condition = local.role_input_names == {
      administrator     = "registration-administrator"
      deployer          = "registration-deployer"
      operator          = "registration-operator-person"
      validation_writer = "registration-validation-writer"
    }
    error_message = "Each role ARN resolves to the role name after its path."
  }
  assert {
    condition = (
      aws_iam_role_policy_attachment.operator_access.role == "registration-operator-person"
      && aws_iam_role_policy_attachment.validation_writer[0].role == "registration-validation-writer"
    )
    error_message = "Policies are attached by role name, whatever the path."
  }
  assert {
    condition     = jsondecode(aws_kms_key.registration.policy).Statement[0].Principal.AWS == [var.administrator_role_arn, var.deployer_role_arn]
    error_message = "The key policy names the administrators by their full ARNs, path included."
  }
}

run "an_administrator_that_is_the_deployer_is_refused" {
  command = plan
  variables {
    deployer_role_arn = "arn:aws:iam::111122223333:role/registration-administrator"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "an_administrator_that_is_the_operator_is_refused" {
  command = plan
  variables {
    operator_role_arn = "arn:aws:iam::111122223333:role/registration-administrator"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "an_administrator_that_is_the_validation_writer_is_refused" {
  command = plan
  variables {
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/registration-administrator"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "the_same_role_name_under_another_path_is_the_same_role" {
  command = plan
  variables {
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/elsewhere/registration-administrator"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "the_same_role_name_in_another_case_is_the_same_role" {
  command = plan
  variables {
    deployer_role_arn = "arn:aws:iam::111122223333:role/Registration-Administrator"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "the_same_role_name_in_another_case_and_path_is_the_same_role" {
  command = plan
  variables {
    administrator_role_arn     = "arn:aws:iam::111122223333:role/ValidationAdmin"
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/team/validationadmin"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "role_names_keep_their_spelling" {
  command = apply

  variables {
    operator_role_arn          = "arn:aws:iam::111122223333:role/People/Registration-Operator"
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/Sandbox-Validation-Writer"
  }

  assert {
    condition = (
      aws_iam_role_policy_attachment.operator_access.role == "Registration-Operator"
      && aws_iam_role_policy_attachment.validation_writer[0].role == "Sandbox-Validation-Writer"
    )
    error_message = "Names are compared without case but used as spelled."
  }
}

run "a_validation_writer_that_is_the_operator_is_refused" {
  command = plan
  variables {
    validation_writer_role_arn = "arn:aws:iam::111122223333:role/registration-operator-person"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "a_validation_writer_that_is_not_a_role_is_refused" {
  command = plan
  variables {
    validation_writer_role_arn = "arn:aws:iam::111122223333:user/registration-validation-writer"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "an_operator_role_in_another_account_is_refused" {
  command = plan
  variables {
    operator_role_arn = "arn:aws:iam::444455556666:role/registration-operator-person"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "a_package_whose_digest_differs_from_its_manifest_is_refused" {
  command = plan
  variables {
    package_manifest = "tests/fixtures/mismatched-package/registration-lambda.json"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "a_route_configuration_other_than_the_packaged_one_is_refused" {
  command = plan
  variables {
    routes_file = "tests/fixtures/routes-edited.json"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "routes_naming_other_buckets_are_refused" {
  command = plan
  variables {
    evidence_bucket_name = "another-evidence-bucket"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "routes_owned_by_another_account_are_refused" {
  command = plan
  variables {
    account_id             = "444455556666"
    administrator_role_arn = "arn:aws:iam::444455556666:role/registration-administrator"
    deployer_role_arn      = "arn:aws:iam::444455556666:role/registration-deployer"
    operator_role_arn      = "arn:aws:iam::444455556666:role/registration-operator-person"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "a_visibility_timeout_below_six_function_timeouts_is_refused" {
  command = plan
  variables {
    queue_visibility_timeout_seconds = 1079
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "reserved_concurrency_below_the_queues_maximum_is_refused" {
  command = plan
  variables {
    registration_reserved_concurrency = 1
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "fewer_than_five_receives_is_refused" {
  command = plan
  variables {
    max_receive_count = 4
  }
  expect_failures = [var.max_receive_count]
}

run "a_completion_timeout_beyond_lambdas_maximum_is_refused" {
  command = plan
  variables {
    completion_timeout_seconds = 1801
  }
  expect_failures = [var.completion_timeout_seconds]
}

run "one_bucket_for_both_evidence_and_cur_is_refused_even_when_the_routes_agree" {
  command = plan
  variables {
    cur_bucket_name  = "example-evidence-bucket"
    package_manifest = "tests/fixtures/one-bucket/registration-lambda.json"
    routes_file      = "tests/fixtures/one-bucket/routes.json"
  }
  expect_failures = [terraform_data.checked_inputs]
}

run "a_bedrock_log_prefix_with_an_asterisk_is_refused" {
  command = plan
  variables {
    bedrock_log_prefix = "bedrock/*"
  }
  expect_failures = [var.bedrock_log_prefix]
}

run "a_bedrock_log_prefix_with_a_question_mark_is_refused" {
  command = plan
  variables {
    bedrock_log_prefix = "bedrock/logs?"
  }
  expect_failures = [var.bedrock_log_prefix]
}
