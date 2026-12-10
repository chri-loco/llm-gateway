"""Compare the PII masking engines: Python reference (``PiiVault``) vs native (``llmgw-native``).

For each text size it builds a deterministic document (prose with numbers, dates, order ids and a
sprinkle of e-mails, phones, cards, IBANs and IPs), checks that both engines produce exactly the
same masked text and placeholder counts, then times ``mask`` with a fresh vault per run.
Results go to ``evals/results/pii_engines.json``.

Run (needs the native package): ``uv sync --group native``, then
``uv run python scripts/bench_pii.py [--sizes 1000 10000 100000]``.
"""

import argparse
import json
import random
import statistics
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app.domain.pii import PiiVault
from app.domain.ports import PiiMasker
from app.infra.native import native_vault_factory

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "evals" / "results" / "pii_engines.json"
WORDS = [
    *("the", "order", "invoice", "shipped", "customer", "account", "reference", "amount"),
    *("total", "delivered", "on", "version", "build", "release", "ticket", "status"),
    *("refund", "please", "check", "attached", "summary"),
]


def document(chars: int, seed: int = 1) -> str:
    """Build a realistic, deterministic text of about ``chars`` characters.

    Args:
        chars: Target length.
        seed: Random seed.

    Returns:
        The text.
    """
    rng = random.Random(seed)
    parts: list[str] = []
    size = 0
    while size < chars:
        roll = rng.random()
        if roll < 0.003:
            part = f"mario.rossi{rng.randint(1, 99)}@example.com"
        elif roll < 0.005:
            part = f"+39 347 {rng.randint(100, 999)} {rng.randint(1000, 9999)}"
        elif roll < 0.006:
            part = "4111 1111 1111 1111"
        elif roll < 0.007:
            part = "IT60 X054 2811 1010 0000 0123 456"
        elif roll < 0.009:
            part = f"10.0.{rng.randint(0, 255)}.{rng.randint(0, 255)}"
        elif roll < 0.03:
            part = str(rng.randint(1, 10**6))
        elif roll < 0.035:
            part = f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
        else:
            part = rng.choice(WORDS)
        parts.append(part)
        size += len(part) + 1
    return " ".join(parts)


def time_mask(factory: Callable[[], PiiMasker], text: str, runs: int) -> float:
    """Median time of masking ``text`` with a fresh vault.

    Args:
        factory: Creates a vault.
        text: Text to mask.
        runs: Repetitions.

    Returns:
        Median milliseconds.
    """
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        factory().mask(text)
        samples.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(samples), 4)


def compare(
    native: Callable[[], PiiMasker], sizes: Sequence[int], budget_chars: int = 2_000_000
) -> list[dict[str, Any]]:
    """Check parity and time both engines at every size.

    Args:
        native: Native vault factory.
        sizes: Text sizes, in characters.
        budget_chars: Characters masked per engine and size (sets the repetitions, min 5).

    Returns:
        One row per size.

    Raises:
        AssertionError: The engines disagree on some text (never publish such numbers).
    """
    rows = []
    for size in sizes:
        text = document(size)
        reference, fast = PiiVault(), native()
        masked = reference.mask(text)
        if fast.mask(text) != masked or fast.entities != reference.entities:
            raise AssertionError(f"engines disagree on the {size}-character document")
        runs = max(5, budget_chars // size)
        python_ms = time_mask(PiiVault, text, runs)
        native_ms = time_mask(native, text, runs)
        rows.append(
            {
                "chars": size,
                "entities": reference.entities,
                "python_ms": python_ms,
                "native_ms": native_ms,
                "speedup": round(python_ms / native_ms, 1),
            }
        )
    return rows


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.

    Raises:
        SystemExit: ``llmgw-native`` is not installed.
    """
    parser = argparse.ArgumentParser(description="Compare the Python and native PII engines.")
    parser.add_argument("--sizes", type=int, nargs="+", default=[1_000, 10_000, 100_000, 500_000])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    native = native_vault_factory()
    if native is None:
        raise SystemExit("llmgw-native is not installed: run `uv sync --group native`")
    rows = compare(native, args.sizes)
    for row in rows:
        print(json.dumps(row))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"sizes": rows}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
