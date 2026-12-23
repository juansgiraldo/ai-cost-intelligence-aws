# The path from the buckets to the registration function: an EventBridge rule on the default
# bus, an SQS standard queue, and a dead-letter queue for each of the two ways delivery can
# fail.

resource "aws_cloudwatch_event_rule" "object_created" {
  # S3 sends its events to the default bus.
  event_bus_name = "default"
  name           = local.rule_name
  description    = "Object Created events from the raw buckets, for registration"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = sort(values(local.raw_buckets)) }
    }
  })
}

resource "aws_cloudwatch_event_target" "main_queue" {
  event_bus_name = aws_cloudwatch_event_rule.object_created.event_bus_name
  rule           = aws_cloudwatch_event_rule.object_created.name
  arn            = aws_sqs_queue.queue["main"].arn

  retry_policy {
    maximum_event_age_in_seconds = var.eventbridge_maximum_event_age_seconds
    maximum_retry_attempts       = var.eventbridge_maximum_retry_attempts
  }

  # An event EventBridge cannot deliver, after its retries or at once for an error that is
  # not retried, such as a missing permission, is kept here instead of dropped.
  dead_letter_config {
    arn = aws_sqs_queue.queue["delivery"].arn
  }
}

locals {
  queues = {
    main = {
      retention  = 345600 # 4 days, the SQS default
      visibility = var.queue_visibility_timeout_seconds
    }
    # A message's expiry follows its original enqueue time, so both dead-letter queues keep
    # messages longer than the main queue: the 14-day maximum.
    consumer = {
      retention  = 1209600
      visibility = 30
    }
    delivery = {
      retention  = 1209600
      visibility = 30
    }
  }
}

resource "aws_sqs_queue" "queue" {
  for_each = local.queues

  name                              = local.queue_names[each.key]
  message_retention_seconds         = each.value.retention
  visibility_timeout_seconds        = each.value.visibility
  kms_master_key_id                 = aws_kms_key.registration.arn
  kms_data_key_reuse_period_seconds = 300
}

# A message the registration function fails on is received again until max_receive_count,
# then moved to the consumer dead-letter queue.
resource "aws_sqs_queue_redrive_policy" "main" {
  queue_url = aws_sqs_queue.queue["main"].id
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.queue["consumer"].arn
    maxReceiveCount     = var.max_receive_count
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "consumer" {
  queue_url = aws_sqs_queue.queue["consumer"].id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.queue["main"].arn]
  })
}

# Only the rule may send to the main queue and to its own dead-letter queue.
resource "aws_sqs_queue_policy" "from_rule" {
  for_each = toset(["main", "delivery"])

  queue_url = aws_sqs_queue.queue[each.key].id
  policy = templatefile("${path.module}/policies/queue-from-rule.json.tftpl", {
    queue_arn = local.queue_arns[each.key]
    rule_arn  = local.rule_arn
  })
}
