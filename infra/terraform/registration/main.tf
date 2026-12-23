# Raw object registration: two versioned raw buckets send Object Created events through
# EventBridge to an SQS queue, which a Lambda function consumes in batches, registering each
# object version in a DynamoDB table. Two further functions, invoked only by an operator,
# repair a registration or complete a deferred digest. docs/registration-infrastructure.md
# describes every resource and the choices behind it.

locals {
  partition = "aws"

  package      = jsondecode(file(var.package_manifest))
  package_file = "${dirname(var.package_manifest)}/${local.package.package}"
  routes       = jsondecode(file(var.routes_file))
  route_owners = { for bucket in local.routes.buckets : bucket.name => bucket.owner_account }

  raw_buckets = {
    evidence = var.evidence_bucket_name
    cur      = var.cur_bucket_name
  }
  bucket_arns = { for role, name in local.raw_buckets : role => "arn:${local.partition}:s3:::${name}" }

  table_name = "${var.name_prefix}-raw-objects"
  table_arn  = "arn:${local.partition}:dynamodb:${var.region}:${var.account_id}:table/${local.table_name}"

  queue_names = {
    main     = "${var.name_prefix}-notifications"
    consumer = "${var.name_prefix}-notifications-dlq"
    delivery = "${var.name_prefix}-delivery-dlq"
  }
  queue_arns = { for role, name in local.queue_names : role => "arn:${local.partition}:sqs:${var.region}:${var.account_id}:${name}" }

  rule_name = "${var.name_prefix}-object-created"
  rule_arn  = "arn:${local.partition}:events:${var.region}:${var.account_id}:rule/${local.rule_name}"

  # Each function, its entry point in the package, the role it runs as and its timeout.
  functions = {
    register = {
      handler  = "ai_cost_intelligence.entrypoints.aws_lambda.register_raw_object.handler"
      role     = "registration"
      timeout  = var.registration_timeout_seconds
      reserved = var.registration_reserved_concurrency
    }
    repair = {
      handler  = "ai_cost_intelligence.entrypoints.aws_lambda.operate_registration.repair"
      role     = "operator"
      timeout  = var.repair_timeout_seconds
      reserved = var.operator_reserved_concurrency
    }
    complete-digest = {
      handler  = "ai_cost_intelligence.entrypoints.aws_lambda.operate_registration.complete_digest"
      role     = "operator"
      timeout  = var.completion_timeout_seconds
      reserved = var.operator_reserved_concurrency
    }
  }
  function_names  = { for key, _ in local.functions : key => "${var.name_prefix}-${key}" }
  log_group_names = { for key, name in local.function_names : key => "/aws/lambda/${name}" }
  log_group_arns  = { for key, name in local.log_group_names : key => "arn:${local.partition}:logs:${var.region}:${var.account_id}:log-group:${name}" }

  role_names = {
    registration = "${var.name_prefix}-register"
    operator     = "${var.name_prefix}-operator"
  }
  role_arns = { for role, name in local.role_names : role => "arn:${local.partition}:iam::${var.account_id}:role/${name}" }

  function_arns = { for key, name in local.function_names : key => "arn:${local.partition}:lambda:${var.region}:${var.account_id}:function:${name}" }

  # The role name is the last segment of a role ARN, after any path.
  role_arn_pattern = "^arn:${local.partition}:iam::${var.account_id}:role/(?:[^/]+/)*([^/]+)$"
  operator_role    = one(regexall(local.role_arn_pattern, var.operator_role_arn))
  validation_writer_role = (
    var.validation_writer_role_arn == null ? null : one(regexall(local.role_arn_pattern, var.validation_writer_role_arn))
  )

  # The six-fold rule Lambda documents for a queue its event source mapping consumes.
  minimum_visibility_timeout = 6 * var.registration_timeout_seconds + var.maximum_batching_window_seconds
}

# Every check on the inputs, in one place, so a plan with a mismatched package, route
# configuration or queue setting fails before anything else is considered.
resource "terraform_data" "checked_inputs" {
  input = local.package.package_sha256

  lifecycle {
    precondition {
      condition     = local.package.runtime == "python3.11" && local.package.architecture == "arm64"
      error_message = "The package manifest is not for python3.11 on arm64."
    }
    precondition {
      condition     = filebase64sha256(local.package_file) == local.package.package_sha256_base64
      error_message = "The package's SHA-256 differs from the one its manifest records."
    }
    precondition {
      condition     = filesha256(var.routes_file) == local.package.routes_sha256
      error_message = "routes_file is not the route configuration the package was built with."
    }
    precondition {
      condition     = local.operator_role != null
      error_message = "operator_role_arn must be the ARN of a role in account_id."
    }
    precondition {
      condition     = var.validation_writer_role_arn == null || local.validation_writer_role != null
      error_message = "validation_writer_role_arn, when set, must be the ARN of a role in account_id."
    }
    precondition {
      condition = var.validation_writer_role_arn == null || !contains(
        [var.administrator_role_arn, var.deployer_role_arn, var.operator_role_arn],
        coalesce(var.validation_writer_role_arn, "none"),
      )
      error_message = "validation_writer_role_arn must be a role of its own, not the administrator, deployer or operator role."
    }
    precondition {
      condition     = var.evidence_bucket_name != var.cur_bucket_name
      error_message = "evidence_bucket_name and cur_bucket_name must name two different buckets."
    }
    precondition {
      condition     = toset(keys(local.route_owners)) == toset(values(local.raw_buckets))
      error_message = "The route configuration must list exactly the evidence and CUR buckets."
    }
    precondition {
      condition     = alltrue([for owner in values(local.route_owners) : owner == var.account_id])
      error_message = "Every bucket in the route configuration must be owned by account_id."
    }
    precondition {
      condition     = var.queue_visibility_timeout_seconds >= local.minimum_visibility_timeout
      error_message = "queue_visibility_timeout_seconds must be at least six times registration_timeout_seconds plus maximum_batching_window_seconds."
    }
    precondition {
      condition     = var.registration_reserved_concurrency == null || coalesce(var.registration_reserved_concurrency, 0) >= var.maximum_concurrency
      error_message = "registration_reserved_concurrency, when set, must be at least maximum_concurrency."
    }
  }
}
