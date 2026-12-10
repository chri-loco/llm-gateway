"""Measure the gateway's throughput under concurrency with Locust, per request path.

For every scenario (``hit``, ``bypass``, ``miss``; see ``bench/locustfile.py``) and every number of
concurrent users, Locust runs headless as a subprocess for a fixed time with no think time, and the
aggregated row of its CSV report is kept: requests per second, failures, latency percentiles.

The gateway must be pointed at ``scripts/mock_provider.py`` (``LLMGW_PROVIDER_BASE_URL=
http://127.0.0.1:9100/v1``), so the numbers measure the gateway, not a provider's rate limits. A
virtual key with a very high ``rpm_limit`` is created through the admin API for the run and revoked
at the end; it is handed to Locust through the environment and never printed.

Locust runs in a subprocess because importing it monkey-patches the standard library (gevent).
Results go to ``evals/results/throughput.json``.

Run: ``uv run python scripts/bench_throughput.py [--users 10 50] [--duration 30]``.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
LOCUSTFILE = ROOT / "bench" / "locustfile.py"
DEFAULT_OUT = ROOT / "evals" / "results" / "throughput.json"
SCENARIOS = ("hit", "bypass", "miss")

Runner = Callable[..., Any]


def locust_command(users: int, duration_s: int, host: str, csv_prefix: Path) -> list[str]:
    """Build the headless Locust command line.

    Args:
        users: Concurrent users, all spawned at once.
        duration_s: Run time in seconds.
        host: Gateway base URL.
        csv_prefix: Prefix of the CSV reports Locust writes.

    Returns:
        The command, run with the current Python interpreter.
    """
    return [
        sys.executable,
        "-m",
        "locust",
        "-f",
        str(LOCUSTFILE),
        "--headless",
        "--only-summary",
        "-u",
        str(users),
        "-r",
        str(users),
        "-t",
        f"{duration_s}s",
        "--host",
        host,
        "--csv",
        str(csv_prefix),
    ]


def parse_stats(path: Path) -> dict[str, Any]:
    """Read the aggregated row of a Locust ``*_stats.csv`` report.

    Args:
        path: The CSV file.

    Returns:
        Requests, failures, requests per second and latency percentiles (ms).

    Raises:
        ValueError: The file has no ``Aggregated`` row.
    """
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["Name"] == "Aggregated":
                return {
                    "requests": int(row["Request Count"]),
                    "failures": int(row["Failure Count"]),
                    "rps": round(float(row["Requests/s"]), 1),
                    "p50_ms": float(row["50%"]),
                    "p95_ms": float(row["95%"]),
                    "p99_ms": float(row["99%"]),
                }
    raise ValueError(f"no Aggregated row in {path}")


def run_locust(
    scenario: str,
    users: int,
    duration_s: int,
    host: str,
    key: str,
    workdir: Path,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Run one scenario at one concurrency and return its aggregated stats.

    Args:
        scenario: ``hit``, ``bypass`` or ``miss``.
        users: Concurrent users.
        duration_s: Run time in seconds.
        host: Gateway base URL.
        key: Virtual key, passed to Locust through the environment only.
        workdir: Directory for the CSV reports.
        runner: ``subprocess.run`` (injected in tests).

    Returns:
        The stats of the run.
    """
    prefix = workdir / f"{scenario}_{users}"
    env = os.environ | {"LLMGW_BENCH_KEY": key, "LLMGW_BENCH_SCENARIO": scenario}
    runner(
        locust_command(users, duration_s, host, prefix),
        env=env,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return parse_stats(Path(f"{prefix}_stats.csv"))


def benchmark(
    client: httpx.Client,
    gateway: str,
    admin_token: str,
    users: Sequence[int],
    duration_s: int,
    runner: Runner = subprocess.run,
) -> dict[str, dict[str, Any]]:
    """Create a key, run every scenario at every concurrency, revoke the key.

    Args:
        client: HTTP client for the admin API.
        gateway: Gateway base URL.
        admin_token: Admin token (``LLMGW_ADMIN_TOKEN``).
        users: Concurrency levels.
        duration_s: Run time of each run, in seconds.
        runner: ``subprocess.run`` (injected in tests).

    Returns:
        Stats per scenario, then per number of users.
    """
    admin = {"X-LLMGW-Admin-Token": admin_token}
    created = client.post(
        f"{gateway}/admin/keys",
        json={"tenant": "benchmark", "name": "bench_throughput", "rpm_limit": 10_000_000},
        headers=admin,
    )
    created.raise_for_status()
    key = created.json()
    results: dict[str, dict[str, Any]] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for scenario in SCENARIOS:
                results[scenario] = {}
                for count in users:
                    stats = run_locust(
                        scenario, count, duration_s, gateway, key["key"], Path(tmp), runner
                    )
                    results[scenario][str(count)] = stats
                    print(scenario, count, "users:", json.dumps(stats))
    finally:
        client.delete(f"{gateway}/admin/keys/{key['id']}", headers=admin)
    return results


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Measure the gateway's throughput with Locust.")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--users", type=int, nargs="+", default=[10, 50])
    parser.add_argument("--duration", type=int, default=30)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    token = Settings().admin_token.get_secret_value()
    with httpx.Client(timeout=30) as client:
        results = benchmark(client, args.gateway, token, args.users, args.duration)
    report = {"duration_s": args.duration, "users": args.users, "scenarios": results}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
