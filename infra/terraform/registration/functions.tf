# The three Lambda functions, all built from the same package, each with its own timeout and
# log group, and the event source mapping that feeds the registration function.

resource "aws_cloudwatch_log_group" "function" {
  for_each = local.log_group_names

  name              = each.value
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.registration.arn
}

resource "aws_lambda_function" "function" {
  for_each = local.functions

  function_name                  = local.function_names[each.key]
  role                           = aws_iam_role.function[each.value.role].arn
  handler                        = each.value.handler
  runtime                        = local.package.runtime
  architectures                  = [local.package.architecture]
  filename                       = local.package_file
  source_code_hash               = local.package.package_sha256_base64
  timeout                        = each.value.timeout
  memory_size                    = var.memory_size_mb
  reserved_concurrent_executions = each.value.reserved

  environment {
    variables = {
      REGISTRATION_TABLE       = aws_dynamodb_table.registry.name
      REGISTRATION_ROUTES_FILE = local.package.routes_file
    }
  }

  # The functions write their own JSON lines to standard output; the plain-text format
  # passes each through as one log event.
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.function[each.key].name
  }

  depends_on = [
    terraform_data.checked_inputs,
    aws_iam_role_policy.registration,
    aws_iam_role_policy.operator,
  ]
}

resource "aws_lambda_event_source_mapping" "main_queue" {
  event_source_arn                   = aws_sqs_queue.queue["main"].arn
  function_name                      = aws_lambda_function.function["register"].arn
  batch_size                         = var.batch_size
  maximum_batching_window_in_seconds = var.maximum_batching_window_seconds

  # Mandatory: the function answers with the messages to retry and never raises for one.
  function_response_types = ["ReportBatchItemFailures"]

  scaling_config {
    maximum_concurrency = var.maximum_concurrency
  }
}
