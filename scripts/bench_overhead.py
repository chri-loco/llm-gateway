"""Measure the latency the gateway adds on top of the provider, per request path.

The gateway is pointed at ``scripts/mock_provider.py`` (zero-delay mock), and the script times
sequential requests, one at a time over a keep-alive connection:

- ``direct``: the mock itself, without the gateway: the baseline;
- ``bypass``: through the gateway with ``X-LLMGW-Cache: bypass``: virtual key check, rate limit,
  budget, PII masking, router, usage record (after the response) and telemetry;
- ``miss``: a new prompt every time: the same plus exact lookup, local embedding, KNN search, the
  semantic verifier call (the mock always says ``NO``) and the cache write;
- ``hit``: the same prompt every time: answered from the exact cache, no provider call.

Overhead = gateway percentile − direct percentile. Results go to ``evals/results/overhead.json``.
``--prompt-chars N`` appends an N-character document (``scripts/bench_pii.document``: prose with
numbers and some PII) to every prompt, to measure how the overhead grows with long prompts.

Run (gateway started with ``LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1``):
``uv run python scripts/bench_overhead.py [--n 300] [--warmup 30]``.
"""

import argparse
import asyncio
import json
import os
import platform
import statistics
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from scripts.bench_pii import document

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "evals" / "results" / "overhead.json"
MODEL = "openai/gpt-oss-120b"
CHAT_PATH = "/v1/chat/completions"


def payload(prompt: str, model: str = MODEL) -> dict[str, Any]:
    """Body of a benchmark request.

    Args:
        prompt: User message.
        model: Model requested.

    Returns:
        A deterministic, cacheable chat completion request.
    """
    return {
        "model": model,
        "temperature": 0,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": prompt}],
    }


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile.

    Args:
        values: Samples.
        q: Percentile in [0, 100].

    Returns:
        The value, or 0 for no samples.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, round(q / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def summarize(samples_ms: Sequence[float]) -> dict[str, float]:
    """Latency statistics of one scenario.

    Args:
        samples_ms: Request latencies.

    Returns:
        Count, mean and p50/p95/p99, rounded to 0.01 ms.
    """
    return {
        "n": len(samples_ms),
        "mean_ms": round(statistics.fmean(samples_ms), 2) if samples_ms else 0.0,
        "p50_ms": round(percentile(samples_ms, 50), 2),
        "p95_ms": round(percentile(samples_ms, 95), 2),
        "p99_ms": round(percentile(samples_ms, 99), 2),
    }


async def measure(
    client: httpx.AsyncClient,
    url: str,
    headers: Mapping[str, str],
    body: Callable[[int], dict[str, Any]],
    n: int,
    warmup: int,
    timer: Callable[[], float] = time.perf_counter,
) -> list[float]:
    """Time ``n`` sequential requests after ``warmup`` untimed ones.

    Args:
        client: HTTP client (keep-alive).
        url: Endpoint.
        headers: Request headers.
        body: Request body for the i-th request.
        n: Timed requests.
        warmup: Untimed requests first (connection pools, JIT-free warm caches).
        timer: Monotonic seconds.

    Returns:
        Latencies in milliseconds.

    Raises:
        RuntimeError: On any non-200 answer (the benchmark would be meaningless).
    """
    samples = []
    for i in range(warmup + n):
        started = timer()
        response = await client.post(url, json=body(i), headers=dict(headers))
        elapsed = (timer() - started) * 1000
        if response.status_code != 200:
            msg = f"{url} answered {response.status_code}: {response.text[:200]}"
            raise RuntimeError(msg)
        if i >= warmup:
            samples.append(elapsed)
    return samples


def overhead(report: Mapping[str, Mapping[str, float]]) -> dict[str, dict[str, float]]:
    """Gateway latency minus direct latency, per scenario and percentile.

    Args:
        report: Scenario → summary, including ``direct``.

    Returns:
        Scenario → ``p50_ms``/``p95_ms``/``p99_ms`` overhead (hit: total latency, no provider).
    """
    direct = report["direct"]
    result = {}
    for name, summary in report.items():
        if name == "direct":
            continue
        result[name] = {
            q: round(summary[q] - (0.0 if name == "hit" else direct[q]), 2)
            for q in ("p50_ms", "p95_ms", "p99_ms")
        }
    return result


async def run(
    client: httpx.AsyncClient,
    gateway: str,
    mock: str,
    key: str,
    n: int,
    warmup: int,
    timer: Callable[[], float] = time.perf_counter,
    padding: str = "",
) -> dict[str, Any]:
    """Run every scenario.

    Args:
        client: HTTP client.
        gateway: Gateway root URL.
        mock: Mock provider root URL.
        key: Virtual key for the gateway.
        n: Timed requests per scenario.
        warmup: Untimed requests per scenario.
        timer: Monotonic seconds.
        padding: Text appended to every prompt, to measure long prompts.

    Returns:
        ``scenarios`` (summaries) and ``overhead``.
    """
    auth = {"Authorization": f"Bearer {key}", "X-LLMGW-Feature": "benchmark"}
    run_id = uuid.uuid4().hex[:8]
    tail = f" {padding}" if padding else ""
    fixed = payload(f"benchmark {run_id}{tail}")
    plans: dict[str, tuple[str, dict[str, str], Callable[[int], dict[str, Any]]]] = {
        "direct": (mock + CHAT_PATH, {}, lambda i: fixed),
        "bypass": (gateway + CHAT_PATH, auth | {"X-LLMGW-Cache": "bypass"}, lambda i: fixed),
        "miss": (
            gateway + CHAT_PATH,
            auth,
            lambda i: payload(f"benchmark {run_id} unique request number {i}{tail}"),
        ),
        "hit": (gateway + CHAT_PATH, auth, lambda i: payload(f"benchmark {run_id} cached{tail}")),
    }
    scenarios = {}
    for name, (url, headers, body) in plans.items():
        samples = await measure(client, url, headers, body, n, warmup, timer)
        scenarios[name] = summarize(samples)
    return {"scenarios": scenarios, "overhead": overhead(scenarios)}


def machine() -> dict[str, Any]:
    """Describe where the benchmark ran.

    Returns:
        OS, CPU and Python details.
    """
    return {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
    }


async def _main_async(args: argparse.Namespace) -> dict[str, Any]:
    """Create a benchmark key, run the scenarios, revoke the key, write the report.

    Args:
        args: Parsed command line.

    Returns:
        The report.
    """
    admin = {"X-LLMGW-Admin-Token": Settings().admin_token.get_secret_value()}
    async with httpx.AsyncClient(timeout=30) as client:
        created = await client.post(
            f"{args.gateway}/admin/keys",
            json={"tenant": "benchmark", "name": "bench_overhead", "rpm_limit": 10_000_000},
            headers=admin,
        )
        created.raise_for_status()
        key = created.json()
        try:
            padding = document(args.prompt_chars) if args.prompt_chars else ""
            result = await run(
                client, args.gateway, args.mock, key["key"], args.n, args.warmup, padding=padding
            )
        finally:
            await client.delete(f"{args.gateway}/admin/keys/{key['id']}", headers=admin)
    report = {
        "machine": machine(),
        "n": args.n,
        "warmup": args.warmup,
        "prompt_chars": args.prompt_chars,
        **result,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return report


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Measure the gateway's latency overhead.")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--mock", default="http://127.0.0.1:9100")
    parser.add_argument("--n", type=int, default=300)
    parser.add_argument("--warmup", type=int, default=30)
    parser.add_argument("--prompt-chars", type=int, default=0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    asyncio.run(_main_async(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
