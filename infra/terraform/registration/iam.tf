# Two execution roles: one for the registration function and one shared by the two operator
# functions. Neither has write access to a bucket, a wildcard action or a wildcard resource,
# and neither is granted the key here: the key policy names each use itself.

resource "aws_iam_role" "function" {
  for_each = local.role_names

  name               = each.value
  assume_role_policy = file("${path.module}/policies/lambda-trust.json")
}

resource "aws_iam_role_policy" "registration" {
  name = "registration"
  role = aws_iam_role.function["registration"].id
  policy = templatefile("${path.module}/policies/registration-role.json.tftpl", {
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
    evidence_bucket_arn      = local.bucket_arns.evidence
    cur_bucket_arn           = local.bucket_arns.cur
    table_arn                = local.table_arn
    repair_log_group_arn     = local.log_group_arns["repair"]
    completion_log_group_arn = local.log_group_arns["complete-digest"]
  })
}
