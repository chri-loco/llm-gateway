"""Scripted traffic for the demo video: normal load, a provider outage, then recovery.

Three tenants send chat completions concurrently through the gateway while the script moves
through phases:

1. ``normal``: repeated FAQ questions (exact-cache hits), new questions (misses), ``model: auto``
   requests (cascade) and a few prompts carrying an e-mail address (PII masking). The
   ``batch-jobs`` key has a low ``rpm_limit``, so some of its requests are refused (governance).
2. ``outage``: chaos takes the primary model down (``{"mode": "down"}`` on
   ``openai/gpt-oss-120b``). Retries fail, the circuit breaker opens and requests fall back to
   ``gpt-oss-20b``: clients keep getting answers.
3. ``recovery``: chaos is turned off; after the cool-down the breaker probes and closes again.

Point the gateway at ``scripts/mock_provider.py`` (any ``--delay-ms``) with chaos enabled, so the
demo is free, repeatable and independent of provider rate limits. Keys are created through the
admin API and revoked at the end. ``scripts/record_demo.py`` runs this while it records Grafana.

Run alone: ``uv run python scripts/demo_traffic.py [--speed 1.0]``.
"""

import argparse
import asyncio
import random
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings

PRIMARY = "openai/gpt-oss-120b"
FAQ = [
    "What is your refund policy?",
    "How do I reset my password?",
    "Which payment methods do you accept?",
    "How long does shipping to Italy take?",
    "Can I change my order after paying?",
    "Do you offer student discounts?",
]
TENANTS = {"search": 1000, "support": 1000, "batch-jobs": 20}


@dataclass(frozen=True)
class Phase:
    """One step of the demo.

    Attributes:
        name: Short name.
        caption: Text shown on screen while the phase runs.
        duration_s: How long it lasts.
        chaos: Chaos setting for the ``groq`` provider; None turns chaos off.
    """

    name: str
    caption: str
    duration_s: float
    chaos: dict[str, Any] | None = None


PHASES = (
    Phase(
        "normal",
        "Normal traffic: 3 tenants, exact cache hits, model cascade, PII masking, rate limits",
        60,
    ),
    Phase(
        "outage",
        "Chaos: gpt-oss-120b is down. Retries, circuit breaker opens, fallback to gpt-oss-20b",
        60,
        {"mode": "down", "models": [PRIMARY]},
    ),
    Phase(
        "recovery",
        "Chaos off: the breaker probes the primary model again and closes",
        60,
    ),
)


@dataclass
class Stats:
    """What the clients saw.

    Attributes:
        status: Responses per HTTP status code (0 for transport errors).
        fallback: Responses served by a fallback model.
    """

    status: Counter[int] = field(default_factory=Counter)
    fallback: int = 0


def request_body(i: int, run_id: str, rng: random.Random) -> dict[str, Any]:
    """Pick the request a client sends next.

    Args:
        i: Request number of this client.
        run_id: Unique per run, so "new" questions are new on every run.
        rng: Random source.

    Returns:
        A chat completion request.
    """
    roll = rng.random()
    if roll < 0.55:
        content, model = rng.choice(FAQ), PRIMARY
    elif roll < 0.75:
        content, model = f"Summarize ticket {run_id}-{i} in one sentence.", PRIMARY
    elif roll < 0.92:
        content, model = f"What is the capital of country number {i % 50}? ({run_id})", "auto"
    else:
        content, model = f"Reply to mario.rossi{i}@example.com about order {run_id}-{i}", PRIMARY
    return {"model": model, "max_tokens": 32, "messages": [{"role": "user", "content": content}]}


async def client_loop(
    client: httpx.AsyncClient,
    gateway: str,
    key: str,
    tenant: str,
    stop_at: float,
    stats: Stats,
    rng: random.Random,
    pause_s: float = 0.2,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Send requests for one tenant until ``stop_at``.

    Args:
        client: HTTP client.
        gateway: Gateway base URL.
        key: The tenant's virtual key.
        tenant: Tenant name, used as the feature label.
        stop_at: ``clock()`` value at which to stop.
        stats: Updated with every response.
        rng: Random source.
        pause_s: Pause between requests.
        clock: Monotonic clock (injected in tests).
        sleep: Async sleep (injected in tests).
    """
    run_id = uuid.uuid4().hex[:6]
    headers = {"Authorization": f"Bearer {key}", "X-LLMGW-Feature": f"demo-{tenant}"}
    i = 0
    while clock() < stop_at:
        try:
            reply = await client.post(
                f"{gateway}/v1/chat/completions",
                json=request_body(i, run_id, rng),
                headers=headers,
            )
        except httpx.HTTPError:
            stats.status[0] += 1
        else:
            stats.status[reply.status_code] += 1
            if reply.headers.get("x-llmgw-fallback") == "true":
                stats.fallback += 1
        i += 1
        await sleep(pause_s)


async def set_chaos(
    client: httpx.AsyncClient, gateway: str, admin: dict[str, str], chaos: dict[str, Any] | None
) -> None:
    """Apply a phase's chaos setting.

    Args:
        client: HTTP client.
        gateway: Gateway base URL.
        admin: Admin token header.
        chaos: Setting for provider ``groq``; None resets chaos.
    """
    if chaos is None:
        reply = await client.delete(f"{gateway}/admin/chaos", headers=admin)
    else:
        reply = await client.put(f"{gateway}/admin/chaos/groq", json=chaos, headers=admin)
    reply.raise_for_status()


async def run_demo(
    client: httpx.AsyncClient,
    gateway: str,
    admin_token: str,
    phases: Sequence[Phase] = PHASES,
    speed: float = 1.0,
    clients_per_tenant: int = 2,
    on_phase: Callable[[Phase], Awaitable[None]] | None = None,
    seed: int = 7,
) -> dict[str, Stats]:
    """Create keys, drive every phase, then reset chaos and revoke the keys.

    Args:
        client: HTTP client.
        gateway: Gateway base URL.
        admin_token: Admin token (``LLMGW_ADMIN_TOKEN``).
        phases: The script.
        speed: Divides every phase duration (2.0 = twice as fast).
        clients_per_tenant: Concurrent clients per tenant.
        on_phase: Called when a phase starts (the recorder updates its caption).
        seed: Random seed, for a repeatable mix.

    Returns:
        Client-side stats per phase name.
    """
    admin = {"X-LLMGW-Admin-Token": admin_token}
    keys: dict[str, dict[str, Any]] = {}
    rng = random.Random(seed)
    results: dict[str, Stats] = {}
    try:
        for tenant, rpm in TENANTS.items():
            created = await client.post(
                f"{gateway}/admin/keys",
                json={"tenant": tenant, "name": "demo", "rpm_limit": rpm},
                headers=admin,
            )
            created.raise_for_status()
            keys[tenant] = created.json()
        for phase in phases:
            await set_chaos(client, gateway, admin, phase.chaos)
            if on_phase is not None:
                await on_phase(phase)
            stats = Stats()
            stop_at = time.monotonic() + phase.duration_s / speed
            await asyncio.gather(
                *(
                    client_loop(client, gateway, key["key"], tenant, stop_at, stats, rng)
                    for tenant, key in keys.items()
                    for _ in range(clients_per_tenant)
                )
            )
            results[phase.name] = stats
            print(phase.name, dict(stats.status), "fallbacks:", stats.fallback)
    finally:
        await set_chaos(client, gateway, admin, None)
        for key in keys.values():
            await client.delete(f"{gateway}/admin/keys/{key['id']}", headers=admin)
    return results


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Drive the demo traffic through the gateway.")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args(argv)
    token = Settings().admin_token.get_secret_value()

    async def _run() -> None:
        """Run the demo with a fresh client."""
        async with httpx.AsyncClient(timeout=60) as client:
            await run_demo(client, args.gateway, token, speed=args.speed)

    asyncio.run(_run())


if __name__ == "__main__":
    main()
