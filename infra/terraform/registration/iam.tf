# Two execution roles: one for the registration function and one shared by the two operator
# functions. Neither has write access to a bucket, a wildcard action or a wildcard resource.
# The key policy names each use of the key. The roles' own policies also grant the one use
# S3 documents as needing both: reading an evidence object's checksum, which HeadObject with
# checksum mode does with kms:Decrypt and kms:GenerateDataKey, through S3 and for the
# evidence bucket only.

resource "aws_iam_role" "function" {
  for_each = local.role_names

  name               = each.value
  assume_role_policy = file("${path.module}/policies/lambda-trust.json")
}

resource "aws_iam_role_policy" "registration" {
  name = "registration"
  role = aws_iam_role.function["registration"].id
  policy = templatefile("${path.module}/policies/registration-role.json.tftpl", {
    region              = var.region
    key_arn             = aws_kms_key.registration.arn
    evidence_bucket_arn = local.bucket_arns.evidence
    cur_bucket_arn      = local.bucket_arns.cur
    table_arn           = local.table_arn
    queue_arn           = local.queue_arns.main
    log_group_arn       = local.log_group_arns["register"]
  })
}

resource "aws_iam_role_policy" "operator" {
  name = "operator"
  role = aws_iam_role.function["operator"].id
  policy = templatefile("${path.module}/policies/operator-role.json.tftpl", {
    region                   = var.region
    key_arn                  = aws_kms_key.registration.arn
    evidence_bucket_arn      = local.bucket_arns.evidence
    cur_bucket_arn           = local.bucket_arns.cur
    table_arn                = local.table_arn
    repair_log_group_arn     = local.log_group_arns["repair"]
    completion_log_group_arn = local.log_group_arns["complete-digest"]
  })
}

# What the operator, a person, may do: invoke the two operator functions, read a registration,
# and inspect and recover both dead-letter queues. Neither bucket and no registry write is in
# it. The role itself is managed elsewhere; this configuration only attaches the policy.

resource "aws_iam_policy" "operator_access" {
  name        = "${var.name_prefix}-operator-access"
  description = "Invoke the registration operator functions, read registrations and recover dead letters"
  policy = templatefile("${path.module}/policies/operator-access.json.tftpl", {
    operator_function_arns = [local.function_arns["repair"], local.function_arns["complete-digest"]]
    consumer_queue_arn     = local.queue_arns.consumer
    delivery_queue_arn     = local.queue_arns.delivery
    main_queue_arn         = local.queue_arns.main
    table_arn              = local.table_arn
  })
}

resource "aws_iam_role_policy_attachment" "operator_access" {
  role       = local.operator_role[0]
  policy_arn = aws_iam_policy.operator_access.arn

  depends_on = [terraform_data.checked_inputs]
}

# A sandbox validation's writer of synthetic objects, only when one is named.

resource "aws_iam_policy" "validation_writer" {
  count = var.validation_writer_role_arn == null ? 0 : 1

  name        = "${var.name_prefix}-validation-writer"
  description = "Sandbox validation only: upload synthetic objects to the raw buckets"
  policy = templatefile("${path.module}/policies/validation-writer.json.tftpl", {
    evidence_bucket_arn = local.bucket_arns.evidence
    cur_bucket_arn      = local.bucket_arns.cur
    key_arn             = aws_kms_key.registration.arn
    region              = var.region
  })
}

resource "aws_iam_role_policy_attachment" "validation_writer" {
  count = var.validation_writer_role_arn == null ? 0 : 1

  role       = local.validation_writer_role[0]
  policy_arn = aws_iam_policy.validation_writer[0].arn

  depends_on = [terraform_data.checked_inputs]
}
