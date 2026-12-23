# Lint rules for this configuration. CI installs the tflint version named in its workflow and
# this ruleset version; neither contacts AWS (deep checking is off).
plugin "terraform" {
  enabled = true
  preset  = "recommended"
}

plugin "aws" {
  enabled = true
  version = "0.50.0"
  source  = "github.com/terraform-linters/tflint-ruleset-aws"
}
