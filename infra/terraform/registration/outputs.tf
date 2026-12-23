output "function_names" {
  description = "The registration function and the two operator functions, by key."
  value       = { for key, function in aws_lambda_function.function : key => function.function_name }
}

output "queue_urls" {
  description = "The main queue and the consumer and delivery dead-letter queues."
  value       = { for key, queue in aws_sqs_queue.queue : key => queue.url }
}

output "table_name" {
  value = aws_dynamodb_table.registry.name
}

output "bucket_names" {
  value = local.raw_buckets
}

output "key_arn" {
  value = aws_kms_key.registration.arn
}

output "package_sha256" {
  description = "The SHA-256 of the deployed package, as its manifest records it."
  value       = local.package.package_sha256
}

output "rule_name" {
  description = "The EventBridge rule, the dimension of its InvocationsFailedToBeSentToDlq metric."
  value       = aws_cloudwatch_event_rule.object_created.name
}

output "alarm_names" {
  description = "Every alarm, by what it watches."
  value = merge(
    { for key, alarm in aws_cloudwatch_metric_alarm.queue : key => alarm.alarm_name },
    { undeliverable-events = aws_cloudwatch_metric_alarm.undeliverable_events.alarm_name },
  )
}

output "operator_access_policy_arn" {
  description = "The policy attached to operator_role_arn."
  value       = aws_iam_policy.operator_access.arn
}
