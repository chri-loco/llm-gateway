.PHONY: help env key infra migrate dev stop test test-integration lint format cascade mock bench demo native bench-pii eval-sembenchmark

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
	@echo "mock              mock provider on :9100 for benchmarks (M6)"
	@echo "bench             overhead + throughput benchmarks (gateway must use the mock)"
	@echo "demo              record the Grafana demo video into docs/media (gateway must use the mock)"
	@echo "native            build the optional Rust PII engine (needs a Rust toolchain)"
	@echo "bench-pii         compare the Python and Rust PII engines"
	@echo "eval-sembenchmark replay vCache SemBenchmarkLmArena through the semantic cache"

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

mock:
	uv run python scripts/mock_provider.py

bench:
	uv run python scripts/bench_overhead.py --n 1000 --warmup 50
	uv run python scripts/bench_throughput.py --users 10 50 --duration 30

demo:
	uv run python scripts/record_demo.py

native:
	uv sync --group native
	cargo fmt --manifest-path native/Cargo.toml --check
	cargo clippy --manifest-path native/Cargo.toml --release -- -D warnings

bench-pii: native
	uv run python scripts/bench_pii.py

eval-sembenchmark:
	uv run python scripts/eval_sembenchmark.py --dataset lmarena
