.PHONY: install install-agent install-bedrock install-aws check typecheck typecheck-aws format test test-agent test-bedrock test-aws demo

install:
	python -m pip install -c constraints/dev.txt -e ".[dev]"

install-agent:
	python -m pip install -c constraints/agent.txt -e ".[dev,agent]"

install-bedrock:
	python -m pip install -c constraints/bedrock.txt -e ".[dev,bedrock]"

install-aws:
	python -m pip install -c constraints/aws.txt -e ".[dev,aws]"

check:
	python -m ruff check .
	python -m ruff format --check .

# Every storage module but clients, the one that imports boto3, which typecheck-aws adds.
STORAGE_WITHOUT_SDK = -m ai_cost_intelligence.storage \
	-m ai_cost_intelligence.storage.attributes -m ai_cost_intelligence.storage.dynamodb \
	-m ai_cost_intelligence.storage.errors -m ai_cost_intelligence.storage.expressions \
	-m ai_cost_intelligence.storage.s3 -m ai_cost_intelligence.storage.timing

typecheck:
	python -m mypy -p ai_cost_intelligence.ingestion -p ai_cost_intelligence.processing \
		$(STORAGE_WITHOUT_SDK)

typecheck-aws:
	python -m mypy -p ai_cost_intelligence.ingestion -p ai_cost_intelligence.storage \
		-p ai_cost_intelligence.entrypoints

format:
	python -m ruff format .

test:
	python -m pytest

test-agent:
	REQUIRE_AGENT_TESTS=1 python -m pytest tests/agent

test-bedrock:
	REQUIRE_AGENT_TESTS=1 REQUIRE_BEDROCK_TESTS=1 python -m pytest tests/agent tests/unit/test_bedrock_config.py

test-aws:
	REQUIRE_AWS_TESTS=1 python -m pytest tests/aws_adapters tests/storage

demo:
	python -m ai_cost_intelligence demo --output output/demo --force
