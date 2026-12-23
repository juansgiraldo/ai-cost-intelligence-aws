# One customer-managed key for every resource here that supports one, except the CUR bucket.
# Its policy has one statement per use, each scoped by service or encryption context, and no
# statement for the account root, so IAM policies alone can never grant its use. A validation
# writer, when one is named, adds one statement: encrypting the objects it uploads to the
# evidence bucket.

locals {
  key_policy = jsondecode(templatefile("${path.module}/policies/key.json.tftpl", {
    account_id          = var.account_id
    region              = var.region
    administrators      = [var.administrator_role_arn, var.deployer_role_arn]
    deployer            = var.deployer_role_arn
    runtime_roles       = [local.role_arns.registration, local.role_arns.operator]
    registration_role   = local.role_arns.registration
    operator            = var.operator_role_arn
    evidence_bucket_arn = local.bucket_arns.evidence
    log_group_arns      = values(local.log_group_arns)
  }))

  validation_writer_key_use = var.validation_writer_role_arn == null ? [] : [
    jsondecode(templatefile("${path.module}/policies/key-validation-writer.json.tftpl", {
      validation_writer   = var.validation_writer_role_arn
      region              = var.region
      evidence_bucket_arn = local.bucket_arns.evidence
    }))
  ]
}

resource "aws_kms_key" "registration" {
  description             = "Raw object registration: evidence bucket, queues, registry table and logs"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode(merge(local.key_policy, {
    Statement = concat(local.key_policy.Statement, local.validation_writer_key_use)
  }))

  # KMS refuses a policy naming a principal that does not exist yet.
  depends_on = [aws_iam_role.function]
}

resource "aws_kms_alias" "registration" {
  name          = "alias/${var.name_prefix}"
  target_key_id = aws_kms_key.registration.key_id
}
