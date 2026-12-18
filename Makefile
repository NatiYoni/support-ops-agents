.PHONY: install test lint eval-rule eval-claude
install:
	pip install -e ".[dev]"
test:
	pytest -q
lint:
	ruff check src tests
eval-rule:
	python -m opsagent.evaluation --model rule
eval-claude:   # needs ANTHROPIC_API_KEY or `ant auth login`; ~18 tickets, a few cents to a dollar depending on model
	python -m opsagent.evaluation --model claude
