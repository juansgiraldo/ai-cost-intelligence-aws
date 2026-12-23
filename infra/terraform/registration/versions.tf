terraform {
  # The version CI installs. Nothing here has been planned against AWS or applied.
  required_version = "~> 1.17.3"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

# No backend block: state is local until a reviewed change chooses where it is kept.
provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      application = "ai-cost-intelligence"
      component   = "raw-object-registration"
    }
  }
}
