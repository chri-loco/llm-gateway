.PHONY: help infra dev stop test lint format cascade

help:  ## List targets
	@echo "infra    start local infra and wait until healthy"
	@echo "dev      infra + gateway on http://localhost:8000"
	@echo "stop     stop local infra"
	@echo "test     compose config + lint + types + tests"
	@echo "lint     ruff check + format check + mypy"
	@echo "format   auto-format with ruff"
	@echo "cascade  also start Ollama (M5)"

infra:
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

test: lint
	docker compose config -q
	uv run pytest --cov

cascade:
	docker compose --profile cascade up -d --wait
