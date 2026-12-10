import json
import sys
from pathlib import Path

import httpx
import pytest

from scripts import bench_throughput as bench

HEADER = "Type,Name,Request Count,Failure Count,Requests/s,50%,95%,99%\n"


def _write_stats(prefix, rps="140.6"):
    Path(f"{prefix}_stats.csv").write_text(
        HEADER + f"POST,bypass,10,0,1.0,60,120,160\n,Aggregated,4153,2,{rps},64,120,160\n",
        encoding="utf-8",
    )


def test_locust_command_is_headless_and_uses_this_interpreter(tmp_path):
    cmd = bench.locust_command(50, 30, "http://g", tmp_path / "x")

    assert cmd[:3] == [sys.executable, "-m", "locust"]
    assert str(bench.LOCUSTFILE) in cmd
    assert "--headless" in cmd
    assert cmd[cmd.index("-u") + 1] == cmd[cmd.index("-r") + 1] == "50"
    assert cmd[cmd.index("-t") + 1] == "30s"
    assert cmd[cmd.index("--csv") + 1] == str(tmp_path / "x")


def test_parse_stats_reads_the_aggregated_row(tmp_path):
    _write_stats(tmp_path / "r")

    assert bench.parse_stats(tmp_path / "r_stats.csv") == {
        "requests": 4153,
        "failures": 2,
        "rps": 140.6,
        "p50_ms": 64.0,
        "p95_ms": 120.0,
        "p99_ms": 160.0,
    }


def test_parse_stats_without_aggregated_row_fails(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text(HEADER, encoding="utf-8")

    with pytest.raises(ValueError, match="no Aggregated row"):
        bench.parse_stats(path)


def test_run_locust_passes_key_and_scenario_by_environment(tmp_path):
    seen = {}

    def runner(cmd, env, **kwargs):
        seen.update(cmd=cmd, env=env, kwargs=kwargs)
        _write_stats(cmd[cmd.index("--csv") + 1])

    stats = bench.run_locust("miss", 10, 5, "http://g", "llmgw_secret", tmp_path, runner)

    assert stats["rps"] == 140.6
    assert seen["env"]["LLMGW_BENCH_KEY"] == "llmgw_secret"
    assert seen["env"]["LLMGW_BENCH_SCENARIO"] == "miss"
    assert "llmgw_secret" not in seen["cmd"]  # never on the command line
    assert seen["kwargs"]["check"] is False


def _admin_client(requests, fail_create=False):
    def handler(request):
        token = request.headers.get("x-llmgw-admin-token")
        requests.append((request.method, request.url.path, token))
        if request.url.path == "/admin/keys":
            if fail_create:
                return httpx.Response(401)
            return httpx.Response(201, json={"id": 7, "key": "llmgw_x"})
        return httpx.Response(200, json={})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_benchmark_runs_every_scenario_and_revokes_the_key():
    requests, runs = [], []

    def runner(cmd, env, **kwargs):
        runs.append((env["LLMGW_BENCH_SCENARIO"], cmd[cmd.index("-u") + 1]))
        _write_stats(cmd[cmd.index("--csv") + 1])

    with _admin_client(requests) as client:
        results = bench.benchmark(client, "http://g", "adm", [1, 2], 3, runner)

    assert runs == [(s, u) for s in ("hit", "bypass", "miss") for u in ("1", "2")]
    assert set(results) == {"hit", "bypass", "miss"}
    assert results["miss"]["2"]["requests"] == 4153
    assert requests == [("POST", "/admin/keys", "adm"), ("DELETE", "/admin/keys/7", "adm")]


def test_benchmark_revokes_the_key_when_a_run_fails():
    requests = []

    def runner(cmd, env, **kwargs):
        return None  # no CSV written: parse fails

    with _admin_client(requests) as client, pytest.raises(FileNotFoundError):
        bench.benchmark(client, "http://g", "adm", [1], 3, runner)

    assert requests[-1][:2] == ("DELETE", "/admin/keys/7")


def test_benchmark_stops_when_the_key_cannot_be_created():
    requests = []

    with _admin_client(requests, fail_create=True) as client, pytest.raises(httpx.HTTPStatusError):
        bench.benchmark(client, "http://g", "bad", [1], 3, lambda *a, **k: None)

    assert [r[0] for r in requests] == ["POST"]


def test_main_writes_the_report(monkeypatch, tmp_path):
    settings_cls = bench.Settings
    monkeypatch.setattr(bench, "Settings", lambda: settings_cls(_env_file=None, admin_token="adm"))

    def fake_benchmark(client, gateway, token, users, duration):
        assert (gateway, token, users, duration) == ("http://g", "adm", [5], 2)
        return {"hit": {"5": {"rps": 1.0}}}

    monkeypatch.setattr(bench, "benchmark", fake_benchmark)
    out = tmp_path / "t.json"

    bench.main(["--gateway", "http://g", "--users", "5", "--duration", "2", "--out", str(out)])

    report = json.loads(out.read_text(encoding="utf-8"))
    assert report == {"duration_s": 2, "users": [5], "scenarios": {"hit": {"5": {"rps": 1.0}}}}
