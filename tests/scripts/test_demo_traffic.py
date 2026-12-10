import json
import random

import httpx
import pytest

from scripts import demo_traffic as demo
from scripts.demo_traffic import Phase, Stats


def test_phases_tell_the_outage_story():
    names = [p.name for p in demo.PHASES]

    assert names == ["normal", "outage", "recovery"]
    assert demo.PHASES[0].chaos is None and demo.PHASES[2].chaos is None
    assert demo.PHASES[1].chaos == {"mode": "down", "models": [demo.PRIMARY]}
    assert all(p.caption for p in demo.PHASES)


def test_request_mix_covers_cache_cascade_and_pii():
    rng = random.Random(1)
    bodies = [demo.request_body(i, "run", rng) for i in range(400)]
    contents = [b["messages"][0]["content"] for b in bodies]

    assert any(c in demo.FAQ for c in contents)  # exact-cache hits
    assert any(c.startswith("Summarize ticket run-") for c in contents)  # misses
    assert any(b["model"] == "auto" for b in bodies)  # cascade
    assert any("@example.com" in c for c in contents)  # PII masking
    assert {b["model"] for b in bodies} == {demo.PRIMARY, "auto"}


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


async def test_client_loop_counts_statuses_fallbacks_and_errors():
    replies = iter(
        [
            httpx.Response(200, headers={"x-llmgw-fallback": "true"}),
            httpx.Response(200),
            httpx.Response(429),
            None,  # transport error
        ]
    )
    seen = []

    def handler(request):
        seen.append(request)
        reply = next(replies)
        if reply is None:
            raise httpx.ConnectError("down")
        return reply

    clock, stats = FakeClock(), Stats()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await demo.client_loop(
            client, "http://g", "k", "search", 4.0, stats, random.Random(0), 1.0, clock, clock.sleep
        )

    assert stats.status == {200: 2, 429: 1, 0: 1}
    assert stats.fallback == 1
    assert seen[0].headers["authorization"] == "Bearer k"
    assert seen[0].headers["x-llmgw-feature"] == "demo-search"


def _gateway(calls, fail_chaos=False):
    def handler(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path == "/admin/keys":
            return httpx.Response(201, json={"id": len(calls), "key": f"k{len(calls)}"})
        if request.url.path.startswith("/admin/chaos") and fail_chaos:
            return httpx.Response(409)
        return httpx.Response(200, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_set_chaos_puts_or_resets():
    calls = []
    async with _gateway(calls) as client:
        await demo.set_chaos(client, "http://g", {}, {"mode": "down"})
        await demo.set_chaos(client, "http://g", {}, None)

    assert calls == [
        ("PUT", "/admin/chaos/groq", {"mode": "down"}),
        ("DELETE", "/admin/chaos", None),
    ]


async def test_set_chaos_fails_loudly_when_chaos_is_disabled():
    async with _gateway([], fail_chaos=True) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await demo.set_chaos(client, "http://g", {}, None)


async def test_run_demo_creates_keys_runs_phases_and_cleans_up(monkeypatch):
    calls, started, loops = [], [], []

    async def fake_loop(client, gateway, key, tenant, stop_at, stats, rng):
        loops.append(tenant)
        stats.status[200] += 1

    async def on_phase(phase):
        started.append(phase.name)

    monkeypatch.setattr(demo, "client_loop", fake_loop)
    phases = [Phase("a", "A", 0.0), Phase("b", "B", 0.0, {"mode": "down"})]
    async with _gateway(calls) as client:
        results = await demo.run_demo(
            client, "http://g", "adm", phases, clients_per_tenant=1, on_phase=on_phase
        )

    assert started == ["a", "b"]
    assert results["a"].status == {200: 3}
    assert sorted(loops) == sorted(list(demo.TENANTS) * 2)
    created = [c[2] for c in calls if c[:2] == ("POST", "/admin/keys")]
    assert [c["tenant"] for c in created] == list(demo.TENANTS)
    assert created[2]["rpm_limit"] == demo.TENANTS["batch-jobs"]
    assert ("PUT", "/admin/chaos/groq", {"mode": "down"}) in calls
    assert calls[-4][:2] == ("DELETE", "/admin/chaos")  # chaos off before keys are revoked
    assert [c[1] for c in calls[-3:]] == ["/admin/keys/1", "/admin/keys/2", "/admin/keys/3"]


async def test_run_demo_cleans_up_after_a_failure(monkeypatch):
    calls = []

    async def broken_loop(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(demo, "client_loop", broken_loop)
    async with _gateway(calls) as client:
        with pytest.raises(RuntimeError):
            await demo.run_demo(client, "http://g", "adm", [Phase("a", "A", 0.0)])

    assert calls[-4][:2] == ("DELETE", "/admin/chaos")
    assert all(c[0] == "DELETE" for c in calls[-3:])


def test_main_runs_the_demo(monkeypatch):
    settings_cls = demo.Settings
    monkeypatch.setattr(demo, "Settings", lambda: settings_cls(_env_file=None, admin_token="adm"))
    seen = {}

    async def fake_run(client, gateway, token, speed):
        seen.update(gateway=gateway, token=token, speed=speed)
        return {}

    monkeypatch.setattr(demo, "run_demo", fake_run)

    demo.main(["--gateway", "http://g", "--speed", "3"])

    assert seen == {"gateway": "http://g", "token": "adm", "speed": 3.0}
