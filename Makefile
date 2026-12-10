.PHONY: help env infra dev stop test lint format cascade

help:  ## List targets
	@echo "env      create .env from .env.example with random secrets (never overwrites)"
	@echo "infra    start local infra and wait until healthy"
	@echo "dev      infra + gateway on http://localhost:8000"
	@echo "stop     stop local infra"
	@echo "test     compose config + lint + types + tests"
	@echo "lint     ruff check + format check + mypy"
	@echo "format   auto-format with ruff"
	@echo "cascade  also start Ollama (M5)"

env:
	uv run python scripts/init_env.py

infra: env
	docker compose up -d --wait

dev: infra
	uv run dev

stop:
	docker compose --profile cascade down

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy

format:
	uv run ruff format .
	uv run ruff check --fix .

test: lint env
	docker compose config -q
	uv run pytest --cov

cascade: env
	docker compose --profile cascade up -d --wait
