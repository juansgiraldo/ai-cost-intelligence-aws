# The two raw buckets and the registry table.

resource "aws_s3_bucket" "raw" {
  for_each = local.raw_buckets

  bucket = each.value
}

# Versioning is enabled from creation and never suspended: registration identifies an object
# by its bucket, key and version id.
resource "aws_s3_bucket_versioning" "raw" {
  for_each = local.raw_buckets

  bucket = aws_s3_bucket.raw[each.key].id

  versioning_configuration {
    status = "Enabled"
  }
}

# Bedrock and Data Exports both require bucket ACLs disabled.
resource "aws_s3_bucket_ownership_controls" "raw" {
  for_each = local.raw_buckets

  bucket = aws_s3_bucket.raw[each.key].id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "raw" {
  for_each = local.raw_buckets

  bucket                  = aws_s3_bucket.raw[each.key].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# The evidence bucket uses the customer-managed key with S3 Bucket Keys, so S3 asks KMS for
# the bucket's ARN as encryption context. The CUR bucket keeps SSE-S3, the encryption AWS Data
# Exports delivers with.
resource "aws_s3_bucket_server_side_encryption_configuration" "evidence" {
  bucket = aws_s3_bucket.raw["evidence"].id

  rule {
    bucket_key_enabled = true

    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.registration.arn
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "cur" {
  bucket = aws_s3_bucket.raw["cur"].id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "evidence" {
  bucket = aws_s3_bucket.raw["evidence"].id
  policy = templatefile("${path.module}/policies/evidence-bucket.json.tftpl", {
    bucket_arn         = local.bucket_arns.evidence
    protected_by       = [var.administrator_role_arn, var.deployer_role_arn]
    bedrock_log_prefix = var.bedrock_log_prefix
    account_id         = var.account_id
    region             = var.region
  })

  depends_on = [aws_s3_bucket_public_access_block.raw]
}

resource "aws_s3_bucket_policy" "cur" {
  bucket = aws_s3_bucket.raw["cur"].id
  policy = templatefile("${path.module}/policies/cur-bucket.json.tftpl", {
    bucket_arn   = local.bucket_arns.cur
    protected_by = [var.administrator_role_arn, var.deployer_role_arn]
    account_id   = var.account_id
  })

  depends_on = [aws_s3_bucket_public_access_block.raw]
}

# Every S3 event type for the bucket goes to the default event bus; the rule selects.
resource "aws_s3_bucket_notification" "raw" {
  for_each = local.raw_buckets

  bucket      = aws_s3_bucket.raw[each.key].id
  eventbridge = true
}

# No lifecycle configuration: noncurrent versions are never expired.

resource "aws_dynamodb_table" "registry" {
  name                        = local.table_name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "object_id"
  deletion_protection_enabled = true

  attribute {
    name = "object_id"
    type = "S"
  }

  attribute {
    name = "batch_key"
    type = "S"
  }

  # Sparse: a registration without a batch_key is absent from it.
  global_secondary_index {
    name            = "by_batch"
    projection_type = "KEYS_ONLY"

    key_schema {
      attribute_name = "batch_key"
      key_type       = "HASH"
    }

    key_schema {
      attribute_name = "object_id"
      key_type       = "RANGE"
    }
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.registration.arn
  }
}
