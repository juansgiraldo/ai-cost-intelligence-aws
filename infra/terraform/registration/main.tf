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

  # A role in account_id, with or without an IAM path: the path is any printable characters
  # ending in "/", and the role name, which IAM keeps unique in an account whatever the path
  # and the case, is what follows it. Every role given as input is resolved to its name, the form IAM and
  # an AWS Budgets stop action name it by; an ARN that is not such a role resolves to null.
  role_arn_pattern = "^arn:${local.partition}:iam::${var.account_id}:role/(?:[!-~]*/)?([A-Za-z0-9_+=,.@-]{1,64})$"
  role_inputs = merge(
    {
      administrator = var.administrator_role_arn
      deployer      = var.deployer_role_arn
      operator      = var.operator_role_arn
    },
    var.validation_writer_role_arn == null ? {} : { validation_writer = var.validation_writer_role_arn },
  )
  role_input_names       = { for role, arn in local.role_inputs : role => try(regex(local.role_arn_pattern, arn)[0], null) }
  role_input_keys        = [for name in values(local.role_input_names) : lower(name) if name != null]
  operator_role          = local.role_input_names.operator
  validation_writer_role = lookup(local.role_input_names, "validation_writer", null)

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
      condition     = alltrue([for name in values(local.role_input_names) : name != null])
      error_message = "administrator_role_arn, deployer_role_arn, operator_role_arn and validation_writer_role_arn, when set, must each be the ARN of a role in account_id."
    }
    precondition {
      # Compared by name, since IAM keeps role names unique in an account whatever the path,
      # and without regard to case, since IAM does not tell two names apart by case alone.
      condition     = length(distinct(local.role_input_keys)) == length(local.role_input_keys)
      error_message = "The administrator, deployer, operator and validation writer roles must all be different roles."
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
