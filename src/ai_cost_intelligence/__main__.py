"""Allow `python -m ai_cost_intelligence`, equivalent to the `ai-cost-intelligence` command."""

from ai_cost_intelligence.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
