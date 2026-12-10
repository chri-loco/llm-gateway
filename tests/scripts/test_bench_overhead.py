import json

import httpx
import pytest

from scripts import bench_overhead as bench
from scripts.mock_provider import create_mock


def _ticks(step_s=0.001):
    t = {"now": 0.0}

    def timer():
        t["now"] += step_s / 2
        return t["now"]

    return timer


def test_percentile_and_summary():
    values = [float(v) for v in range(1, 101)]

    assert bench.percentile(values, 50) == 50.0
    assert bench.percentile(values, 95) == 95.0
    assert bench.percentile(values, 100) == 100.0
    assert bench.percentile([], 50) == 0.0
    assert bench.percentile([3.0], 1) == 3.0
    assert bench.summarize(values)["mean_ms"] == 50.5
    assert bench.summarize([])["mean_ms"] == 0.0


def test_overhead_subtracts_direct_except_for_hits():
    report = {
        "direct": {"p50_ms": 1.0, "p95_ms": 2.0, "p99_ms": 3.0},
        "bypass": {"p50_ms": 4.0, "p95_ms": 6.0, "p99_ms": 9.0},
        "hit": {"p50_ms": 2.5, "p95_ms": 3.0, "p99_ms": 4.0},
    }

    assert bench.overhead(report) == {
        "bypass": {"p50_ms": 3.0, "p95_ms": 4.0, "p99_ms": 6.0},
        "hit": {"p50_ms": 2.5, "p95_ms": 3.0, "p99_ms": 4.0},
    }


def _client(record):
    mock = create_mock()

    async def handler(request: httpx.Request) -> httpx.Response:
        record.append((request.url.host, request.headers.get("x-llmgw-cache"), request.content))
        transport = httpx.ASGITransport(app=mock)
        async with httpx.AsyncClient(transport=transport, base_url="http://m") as inner:
            resp = await inner.post(
                "/v1/chat/completions",
                content=request.content,
                headers={"Content-Type": "application/json"},
            )
        return httpx.Response(resp.status_code, content=resp.content)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_run_measures_every_scenario():
    calls = []
    async with _client(calls) as client:
        result = await bench.run(
            client, "http://gw", "http://mock", "k", n=3, warmup=1, timer=_ticks()
        )

    assert set(result["scenarios"]) == {"direct", "bypass", "miss", "hit"}
    assert all(s["n"] == 3 for s in result["scenarios"].values())
    assert set(result["overhead"]) == {"bypass", "miss", "hit"}
    assert len(calls) == 16
    hosts = [c[0] for c in calls]
    assert hosts[:4] == ["mock"] * 4 and hosts[4:] == ["gw"] * 12
    assert {c[1] for c in calls[4:8]} == {"bypass"}
    miss_bodies = {c[2] for c in calls[8:12]}
    assert len(miss_bodies) == 4  # a new prompt per miss request
    assert len({c[2] for c in calls[12:]}) == 1


async def test_non_200_aborts():
    async def handler(request):
        return httpx.Response(429, text="slow down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="429"):
            await bench.measure(client, "http://x", {}, lambda i: {}, n=1, warmup=0)


def test_machine_info():
    info = bench.machine()

    assert info["cpus"] >= 1 and info["python"].startswith("3.12")


def test_main_creates_and_revokes_the_key(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/admin/keys":
            return httpx.Response(201, json={"id": 5, "key": "llmgw_x"})
        return httpx.Response(200, json={})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        bench.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    settings_cls = bench.Settings
    monkeypatch.setattr(bench, "Settings", lambda: settings_cls(_env_file=None, admin_token="adm"))

    seen = {}

    async def fake_run(client, gateway, mock, key, n, warmup, padding):
        seen["padding"] = padding
        assert (gateway, mock, key, n, warmup) == (
            "http://g",
            "http://127.0.0.1:9100",
            "llmgw_x",
            2,
            0,
        )
        return {"scenarios": {}, "overhead": {}}

    monkeypatch.setattr(bench, "run", fake_run)
    out = tmp_path / "o.json"

    bench.main(["--gateway", "http://g", "--n", "2", "--warmup", "0", "--out", str(out)])

    assert requests == [("POST", "/admin/keys"), ("DELETE", "/admin/keys/5")]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert (report["n"], report["prompt_chars"], seen["padding"]) == (2, 0, "")

    requests.clear()
    bench.main(["--gateway", "http://g", "--n", "2", "--warmup", "0", "--out", str(out),
                "--prompt-chars", "500"])  # fmt: skip

    assert 500 <= len(seen["padding"]) < 600
    assert json.loads(out.read_text(encoding="utf-8"))["prompt_chars"] == 500


async def test_padding_is_appended_to_every_gateway_prompt():
    calls = []
    async with _client(calls) as client:
        await bench.run(
            client, "http://gw", "http://mock", "k", n=1, warmup=0, timer=_ticks(), padding="PAD"
        )

    assert len(calls) == 4 and all(b"PAD" in c[2] for c in calls)
