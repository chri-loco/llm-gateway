"""Locust load test of ``POST /v1/chat/completions``, for throughput under concurrency.

Configured by environment variables, so the same file serves every scenario:

- ``LLMGW_BENCH_KEY``: virtual key (create one with ``POST /admin/keys``, high ``rpm_limit``);
- ``LLMGW_BENCH_SCENARIO``: ``bypass`` (full path, no cache), ``hit`` (exact cache hits) or
  ``miss`` (a new prompt per request: embedding, KNN, verifier, cache write).

Run headless against a gateway pointed at ``scripts/mock_provider.py``, e.g.:
``uv run locust -f bench/locustfile.py --headless -u 20 -r 20 -t 60s --host http://127.0.0.1:8000``.
Kept out of ``scripts/`` on purpose: importing locust monkey-patches the standard library (gevent),
which must never happen inside the test suite.
"""

import itertools
import os
import uuid
from typing import Any

from locust import FastHttpUser, constant, task

SCENARIO = os.environ.get("LLMGW_BENCH_SCENARIO", "bypass")
RUN_ID = uuid.uuid4().hex[:8]
_counter = itertools.count()


def body(prompt: str) -> dict[str, Any]:
    """Benchmark request body.

    Args:
        prompt: User message.

    Returns:
        A deterministic chat completion request.
    """
    return {
        "model": "openai/gpt-oss-120b",
        "temperature": 0,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": prompt}],
    }


class GatewayUser(FastHttpUser):
    """A client sending requests back to back (no think time)."""

    wait_time = constant(0)

    @task
    def chat(self) -> None:
        """Send one chat completion for the configured scenario."""
        headers = {
            "Authorization": f"Bearer {os.environ['LLMGW_BENCH_KEY']}",
            "X-LLMGW-Feature": f"locust-{SCENARIO}",
        }
        if SCENARIO == "bypass":
            headers["X-LLMGW-Cache"] = "bypass"
            prompt = f"locust {RUN_ID}"
        elif SCENARIO == "miss":
            prompt = f"locust {RUN_ID} unique request number {next(_counter)}"
        else:
            prompt = f"locust {RUN_ID} cached"
        self.client.post("/v1/chat/completions", json=body(prompt), headers=headers, name=SCENARIO)
