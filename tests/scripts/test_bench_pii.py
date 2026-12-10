import json

import pytest

from app.domain.pii import PiiVault
from scripts import bench_pii as bench


def test_document_is_deterministic_sized_and_contains_pii():
    text = bench.document(5_000)

    assert text == bench.document(5_000)
    assert 5_000 <= len(text) < 5_100
    assert PiiVault().mask(text) != text
    assert bench.document(5_000, seed=2) != text


def test_time_mask_uses_a_fresh_vault_per_run():
    made = []

    def factory():
        made.append(PiiVault())
        return made[-1]

    assert bench.time_mask(factory, "a@b.io", 3) >= 0
    assert len(made) == 3


def test_compare_reports_parity_and_speedup():
    rows = bench.compare(PiiVault, [500, 2_000], budget_chars=1_000)

    assert [r["chars"] for r in rows] == [500, 2_000]
    assert all(r["python_ms"] > 0 and r["native_ms"] > 0 and r["speedup"] > 0 for r in rows)


def test_compare_refuses_to_time_engines_that_disagree():
    class Wrong(PiiVault):
        def mask(self, text):
            return text

    with pytest.raises(AssertionError, match="engines disagree on the 3000-character document"):
        bench.compare(Wrong, [3_000])


def test_main_writes_results(monkeypatch, tmp_path):
    monkeypatch.setattr(bench, "native_vault_factory", lambda: PiiVault)
    out = tmp_path / "pii.json"

    bench.main(["--sizes", "300", "--out", str(out)])

    [row] = json.loads(out.read_text(encoding="utf-8"))["sizes"]
    assert row["chars"] == 300


def test_main_requires_the_native_package(monkeypatch):
    monkeypatch.setattr(bench, "native_vault_factory", lambda: None)

    with pytest.raises(SystemExit, match="uv sync --group native"):
        bench.main(["--sizes", "300"])
