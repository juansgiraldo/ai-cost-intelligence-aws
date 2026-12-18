.PHONY: install install-agent install-bedrock check typecheck format test test-agent test-bedrock demo

install:
	python -m pip install -c constraints/dev.txt -e ".[dev]"

install-agent:
	python -m pip install -c constraints/agent.txt -e ".[dev,agent]"

install-bedrock:
	python -m pip install -c constraints/bedrock.txt -e ".[dev,bedrock]"

check:
	python -m ruff check .
	python -m ruff format --check .

typecheck:
	python -m mypy -p ai_cost_intelligence.ingestion

format:
	python -m ruff format .

test:
	python -m pytest

test-agent:
	REQUIRE_AGENT_TESTS=1 python -m pytest tests/agent

test-bedrock:
	REQUIRE_AGENT_TESTS=1 REQUIRE_BEDROCK_TESTS=1 python -m pytest tests/agent tests/unit/test_bedrock_config.py

demo:
	python -m ai_cost_intelligence demo --output output/demo --force
