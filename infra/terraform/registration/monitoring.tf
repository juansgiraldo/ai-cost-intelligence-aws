# Metrics from the functions' JSON log lines, as docs/raw-object-registration.md section 8
# describes, and alarms on both failure paths.

locals {
  metric_namespace = var.name_prefix

  metric_filters = merge(
    {
      dropped-events = {
        log_group = "register"
        pattern   = "{ ($.event = \"registration_message\") && ($.outcome = \"dropped\") }"
        metric    = "DroppedEvents"
        value     = "1"
      }
      # One batch line per invocation; its count of distinct message ids listed for retry,
      # which is 0 for a batch with none.
      retried-messages = {
        log_group = "register"
        pattern   = "{ $.event = \"registration_batch\" }"
        metric    = "RetriedMessages"
        value     = "$.retried_message_ids"
      }
      refused-batches = {
        log_group = "register"
        pattern   = "{ $.event = \"registration_batch_refused\" }"
        metric    = "RefusedBatches"
        value     = "1"
      }
    },
    {
      for key in keys(local.functions) : "${key}-configuration-refused" => {
        log_group = key
        pattern   = "{ $.event = \"registration_configuration_refused\" }"
        metric    = "ConfigurationRefused"
        value     = "1"
      }
    },
    {
      for key in ["repair", "complete-digest"] : "${key}-failed" => {
        log_group = key
        pattern   = "{ ($.event = \"registration_operation\") && ($.outcome = \"failed\") }"
        metric    = "OperatorRequestsFailed"
        value     = "1"
      }
    },
  )
}

resource "aws_cloudwatch_log_metric_filter" "function" {
  for_each = local.metric_filters

  name           = "${var.name_prefix}-${each.key}"
  log_group_name = aws_cloudwatch_log_group.function[each.value.log_group].name
  pattern        = each.value.pattern

  metric_transformation {
    namespace     = local.metric_namespace
    name          = each.value.metric
    value         = each.value.value
    default_value = "0"
  }
}

locals {
  alarms = {
    # Any message here is an event EventBridge could not deliver to the main queue.
    delivery-dead-letters = {
      queue     = "delivery"
      metric    = "ApproximateNumberOfMessagesVisible"
      threshold = 0
    }
    # Any message here is a notification registration failed on max_receive_count times.
    consumer-dead-letters = {
      queue     = "consumer"
      metric    = "ApproximateNumberOfMessagesVisible"
      threshold = 0
    }
    oldest-notification = {
      queue     = "main"
      metric    = "ApproximateAgeOfOldestMessage"
      threshold = var.oldest_message_alarm_seconds
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "queue" {
  for_each = local.alarms

  alarm_name          = "${var.name_prefix}-${each.key}"
  namespace           = "AWS/SQS"
  metric_name         = each.value.metric
  dimensions          = { QueueName = aws_sqs_queue.queue[each.value.queue].name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.threshold
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_actions
  ok_actions          = var.alarm_actions
}
