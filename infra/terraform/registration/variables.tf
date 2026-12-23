# Deployment identity. Nothing has a default that could name a real account or bucket.

variable "account_id" {
  description = "The AWS account that owns every resource here and both raw buckets. The provider refuses to run against any other."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "region" {
  description = "The Region of every resource, the raw buckets included."
  type        = string
}

variable "name_prefix" {
  description = "Prefix of every name this configuration gives, except the buckets'."
  type        = string
  default     = "ai-cost-registration"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,39}$", var.name_prefix))
    error_message = "name_prefix must be 3 to 40 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "evidence_bucket_name" {
  description = "The raw bucket for Bedrock invocation logs and other evidence, encrypted with the customer-managed key."
  type        = string
}

variable "cur_bucket_name" {
  description = "The raw bucket AWS Data Exports delivers CUR 2.0 files to, encrypted with SSE-S3 as Data Exports requires."
  type        = string
}

variable "bedrock_log_prefix" {
  description = "The key prefix, without a trailing slash, under which Bedrock model invocation logging writes to the evidence bucket."
  type        = string
  default     = "bedrock"

  # The prefix becomes part of the bucket policy's resource ARN, where * and ? are wildcards.
  validation {
    condition     = can(regex("^[A-Za-z0-9!_.'()-]+(/[A-Za-z0-9!_.'()-]+)*$", var.bedrock_log_prefix))
    error_message = "bedrock_log_prefix must be a key prefix without leading or trailing slashes or the wildcard characters * and ?."
  }
}

variable "administrator_role_arn" {
  description = "The role that administers the key and is the only principal, with the deployer, allowed to change bucket versioning, policies and lifecycle or delete object versions. Like every role input, it must be a role in account_id, with or without an IAM path, and different from the deployer, operator and validation writer roles."
  type        = string
}

variable "deployer_role_arn" {
  description = "The role that applies this configuration. It administers the key and selects it for the table, and nothing else."
  type        = string
}

variable "operator_role_arn" {
  description = "The role a person uses to invoke the repair and digest-completion functions, read registrations, and inspect and recover the dead-letter queues. This configuration attaches its operator access policy to the role, and the key policy lets it use the key through SQS and DynamoDB only."
  type        = string
}

variable "validation_writer_role_arn" {
  description = "For a sandbox validation only: the role that uploads synthetic objects to both raw buckets. When set, a policy allowing s3:PutObject in the two buckets is attached to it, and the key lets it encrypt evidence-bucket objects through S3. Leave unset in every other deployment, where only Bedrock and Data Exports write."
  type        = string
  default     = null
}

# The package scripts/build_lambda_package.py builds, and the routes it packaged.

variable "package_manifest" {
  description = "Path to registration-lambda.json, written by scripts/build_lambda_package.py beside the package it describes."
  type        = string
}

variable "routes_file" {
  description = "Path to the route configuration the package was built with. Its SHA-256 must equal the manifest's, and its buckets must be exactly the two raw buckets, owned by account_id."
  type        = string
}

# Initial proposals, to be validated on AWS before they are relied on.

variable "registration_timeout_seconds" {
  description = "Initial proposal: the registration function's timeout. Registration hashes with a 60-second margin, so this bounds a 64 MiB read at about two minutes."
  type        = number
  default     = 180

  validation {
    condition     = var.registration_timeout_seconds >= 120 && var.registration_timeout_seconds <= 900
    error_message = "registration_timeout_seconds must be between 120 and 900."
  }
}

variable "repair_timeout_seconds" {
  description = "Initial proposal: the repair function's timeout. Repair hashes under registration's bounds, so it matches registration's."
  type        = number
  default     = 180

  validation {
    condition     = var.repair_timeout_seconds >= 120 && var.repair_timeout_seconds <= 900
    error_message = "repair_timeout_seconds must be between 120 and 900."
  }
}

variable "completion_timeout_seconds" {
  description = "Initial proposal: the digest-completion function's timeout, which is all that bounds a completion's hashing."
  type        = number
  default     = 900

  validation {
    condition     = var.completion_timeout_seconds >= 120 && var.completion_timeout_seconds <= 1800
    error_message = "completion_timeout_seconds must be between 120 and Lambda's maximum of 1800."
  }
}

variable "memory_size_mb" {
  description = "Initial proposal: memory for each function, which also sets its share of CPU for hashing."
  type        = number
  default     = 512
}

variable "batch_size" {
  description = "Initial proposal: messages per invocation of the registration function."
  type        = number
  default     = 1

  validation {
    condition     = var.batch_size >= 1 && var.batch_size <= 10
    error_message = "batch_size must be between 1 and 10."
  }
}

variable "maximum_batching_window_seconds" {
  description = "Initial proposal: how long Lambda gathers messages before invoking registration."
  type        = number
  default     = 0

  validation {
    condition     = var.maximum_batching_window_seconds >= 0 && var.maximum_batching_window_seconds <= 300
    error_message = "maximum_batching_window_seconds must be between 0 and 300."
  }
}

variable "queue_visibility_timeout_seconds" {
  description = "Initial proposal: the main queue's visibility timeout, at least six times the registration timeout plus the batching window, as Lambda recommends."
  type        = number
  default     = 1080
}

variable "max_receive_count" {
  description = "Initial proposal: receipts of a message before SQS moves it to the consumer dead-letter queue. Lambda recommends at least 5."
  type        = number
  default     = 5

  validation {
    condition     = var.max_receive_count >= 5
    error_message = "max_receive_count must be at least 5."
  }
}

variable "maximum_concurrency" {
  description = "Initial proposal: the most registration invocations the queue's event source mapping runs at once. Lambda's minimum is 2."
  type        = number
  default     = 2

  validation {
    condition     = var.maximum_concurrency >= 2 && var.maximum_concurrency <= 1000
    error_message = "maximum_concurrency must be between 2 and 1000."
  }
}

variable "registration_reserved_concurrency" {
  description = "Optional reserved concurrency for the registration function. When set it must be at least maximum_concurrency, or Lambda may throttle the queue's messages."
  type        = number
  default     = null
}

variable "operator_reserved_concurrency" {
  description = "Optional reserved concurrency for each operator function."
  type        = number
  default     = null
}

variable "eventbridge_maximum_event_age_seconds" {
  description = "How long EventBridge retries delivering an event to the main queue: its documented default and maximum, 24 hours."
  type        = number
  default     = 86400
}

variable "eventbridge_maximum_retry_attempts" {
  description = "How many times EventBridge retries delivering an event to the main queue: its documented default and maximum, 185."
  type        = number
  default     = 185
}

variable "log_retention_days" {
  description = "Initial proposal: retention of each function's log group."
  type        = number
  default     = 90
}

variable "oldest_message_alarm_seconds" {
  description = "Initial proposal: the age of the main queue's oldest message at which its alarm fires."
  type        = number
  default     = 3600
}

variable "alarm_actions" {
  description = "ARNs notified when an alarm fires, such as an SNS topic. None by default."
  type        = list(string)
  default     = []
}
