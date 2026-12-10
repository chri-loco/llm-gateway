.PHONY: help env key infra migrate dev stop test test-integration lint format cascade

help:  ## List targets
	@echo "env               create .env from .env.example with random secrets (never overwrites)"
	@echo "key               store the provider API key from the clipboard into .env (never printed)"
	@echo "infra             start local infra and wait until healthy"
	@echo "migrate           apply database migrations (usage ledger)"
	@echo "dev               infra + migrations + gateway on http://localhost:8000"
	@echo "stop              stop local infra"
	@echo "test              compose config + lint + types + unit tests (what CI runs)"
	@echo "test-integration  tests against real Redis Stack + Postgres (starts infra)"
	@echo "lint              ruff check + format check + mypy"
	@echo "format            auto-format with ruff"
	@echo "cascade           also start Ollama (M5)"

env:
	uv run python scripts/init_env.py

KEY_PREFIX ?= gsk_
key:
	uv run python scripts/set_secret.py LLMGW_PROVIDER_API_KEY --expect-prefix "$(KEY_PREFIX)"

infra: env
	docker compose up -d --wait

migrate: infra
	uv run alembic upgrade head

dev: migrate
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
	uv run pytest --cov -m "not integration"

test-integration: migrate
	uv run pytest -m integration

cascade: env
	docker compose --profile cascade up -d --wait
