import argparse
import json
import sys
import types

import duckdb
import numpy as np
import pytest

from app.domain.cache import Verification
from scripts import eval_sembenchmark as ev


async def no_sleep(_):
    return None


def unit(rows):
    vectors = np.asarray(rows, dtype=np.float32)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


class FakeModel:
    def __init__(self):
        self.calls = []

    def embed(self, documents, batch_size=256):
        self.calls.append((documents, batch_size))
        return [np.array([3.0, 4.0]) for _ in documents]


class FakeVerifier:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def verify(self, cached_text, text):
        self.calls.append((cached_text, text))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return Verification(same_answer=outcome, model="small")


def _parquet(path, rows):
    con = duckdb.connect()
    con.execute("CREATE TABLE t (prompt VARCHAR, label BIGINT)")
    con.executemany("INSERT INTO t VALUES (?, ?)", rows)
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT parquet)")


def test_download_selects_two_columns_in_file_order(tmp_path):
    queries = []

    class Conn:
        def execute(self, query):
            queries.append(query)
            (tmp_path / "d" / "x.tmp").write_text("data")

    path = tmp_path / "d" / "x.parquet"
    bench = ev.BENCHMARKS["lmarena"]

    assert ev.download(bench, path, connect=Conn) == path
    assert path.read_text() == "data"
    assert "SELECT prompt, ID_Set AS label" in queries[0]
    assert "vCache/SemBenchmarkLmArena/resolve/main/train.parquet" in queries[0]
    assert "ORDER BY file_row_number" in queries[0]

    ev.download(bench, path, connect=Conn)
    assert len(queries) == 1  # reused


def test_download_uses_duckdb_by_default(tmp_path, monkeypatch):
    seen = []

    class Conn:
        def execute(self, query):
            seen.append(query)
            (tmp_path / "x.tmp").write_text("data")

    monkeypatch.setitem(sys.modules, "duckdb", types.SimpleNamespace(connect=Conn))
    ev.download(ev.BENCHMARKS["search"], tmp_path / "x.parquet")

    assert "id_set AS label" in seen[0]


def test_load_reads_rows_in_order_with_limit(tmp_path):
    path = tmp_path / "x.parquet"
    _parquet(path, [("a", 1), ("b", 2), ("c", 1)])

    prompts, labels = ev.load(path, None)
    assert prompts == ["a", "b", "c"]
    assert labels.tolist() == [1, 2, 1]

    prompts, labels = ev.load(path, 2, connect=duckdb.connect)
    assert prompts == ["a", "b"]


def test_embed_all_normalises():
    model = FakeModel()

    vectors = ev.embed_all(["x", "y"], model, batch_size=8)

    assert vectors.dtype == np.float32
    assert np.allclose(vectors, [[0.6, 0.8], [0.6, 0.8]])
    assert model.calls == [(["x", "y"], 8)]


def test_embed_all_sorts_by_length_chunks_and_skips_none(capsys):
    class Model:
        def __init__(self):
            self.calls = []

        def embed(self, documents, batch_size=32):
            self.calls.append(documents)
            return [np.array([len(d), 1.0]) for d in documents]

    model = Model()

    vectors = ev.embed_all(["ccc", None, "a", "bb"], model, chunk=2)

    assert model.calls == [["a", "bb"], ["ccc"]]
    assert np.allclose(vectors[1], [0, 0])
    assert np.allclose(vectors[0], np.array([3, 1]) / np.sqrt(10))
    assert np.allclose(vectors[2], np.array([1, 1]) / np.sqrt(2))
    assert "embedded 3/3" in capsys.readouterr().err


def test_embed_all_with_nothing_to_embed():
    vectors = ev.embed_all([None, None], FakeModel(), dimensions=3)

    assert vectors.shape == (2, 3)
    assert not vectors.any()


@pytest.mark.parametrize(("n", "k", "block"), [(1, 3, 4), (37, 5, 8), (40, 64, 16)])
def test_earlier_neighbours_match_brute_force(n, k, block):
    rng = np.random.default_rng(n)
    vectors = unit(rng.normal(size=(n, 6)))

    found = ev.earlier_neighbours(vectors, k, block=block)

    sims = vectors @ vectors.T
    for i in range(n):
        expected = np.argsort(-sims[i, :i], kind="stable")[:k]
        got = found.index[i][found.index[i] >= 0]
        assert got.tolist() == expected.tolist()
        assert np.allclose(found.similarity[i][: len(expected)], sims[i, expected])
        assert np.isneginf(found.similarity[i][len(expected) :]).all()


def _neighbours(index, similarity):
    return ev.Neighbours(
        np.asarray(index, dtype=np.int32), np.asarray(similarity, dtype=np.float32)
    )


NEG = -np.inf


def test_replay_serves_cached_neighbours_and_stores_misses():
    labels = np.array([1, 1, 2, 1])
    eligible = np.array([True, True, True, True])
    nb = _neighbours(
        [[-1, -1], [0, -1], [1, 0], [2, 1]],
        [[NEG, NEG], [0.95, NEG], [0.9, 0.85], [0.92, 0.91]],
    )

    result = ev.replay(labels, eligible, nb, 0.9)

    # 1 hits 0 (correct); 2 skips 1 (a hit, not cached) and 0 is below the threshold: miss;
    # 3 is served by 2 (cached miss, other class): wrong hit.
    assert (result.hits, result.wrong, result.unresolved) == (2, 1, 0)
    assert result.candidates == [
        ev.Candidate(1, 0, pytest.approx(0.95), True),
        ev.Candidate(3, 2, pytest.approx(0.92), False),
    ]


def test_replay_skips_long_prompts_and_counts_unresolved():
    labels = np.array([1, 1, 1])
    eligible = np.array([False, True, True])
    nb = _neighbours([[-1], [0], [1]], [[NEG], [0.99], [0.97]])

    result = ev.replay(labels, eligible, nb, 0.9)

    # 0 is never cached (too long); 1 cannot settle its lookup within k=1 -> miss, stored;
    # 2 is served by 1.
    assert (result.hits, result.wrong, result.unresolved) == (1, 0, 1)


def test_ceiling_counts_repeats_of_eligible_classes():
    labels = np.array([1, 1, 2, 2, 3])
    eligible = np.array([True, True, False, True, True])

    assert ev.ceiling(labels, eligible) == 1


def test_conflicting_labels_counts_identical_prompts_in_several_classes():
    prompts = ["a", "a ", "b", "b", "c"]
    labels = np.array([1, 2, 3, 3, 4])

    assert ev.conflicting_labels(prompts, labels) == (1, 2)


def _cands(right, wrong):
    return [ev.Candidate(i, 0, 0.9, True) for i in range(right)] + [
        ev.Candidate(100 + i, 0, 0.9, False) for i in range(wrong)
    ]


@pytest.mark.parametrize(
    ("right", "wrong", "size", "expected"),
    [(10, 10, 6, (3, 3)), (10, 1, 6, (5, 1)), (2, 10, 6, (2, 4)), (1, 1, 6, (1, 1))],
)
def test_sample_is_stratified(right, wrong, size, expected):
    picked = ev.sample(_cands(right, wrong), size)

    assert (sum(c.correct for c in picked), sum(not c.correct for c in picked)) == expected
    assert picked == ev.sample(_cands(right, wrong), size)  # reproducible


def test_wilson_interval():
    assert ev.wilson(0, 0) == (0.0, 1.0)
    low, high = ev.wilson(50, 100)
    assert low == pytest.approx(0.4038, abs=1e-3)
    assert high == pytest.approx(0.5962, abs=1e-3)


async def test_verify_sample_retries_then_gives_up(capsys):
    picked = [ev.Candidate(1, 0, 0.9, True), ev.Candidate(2, 0, 0.9, False)]
    verifier = FakeVerifier([RuntimeError("429"), True, *[RuntimeError("down")] * 2])

    verdicts = await ev.verify_sample(picked, ["a", "b", "c"], verifier, no_sleep, retries=2)

    assert verdicts == [True, None]
    assert verifier.calls[1] == ("user: a", "user: b")
    assert "verifier retry 1: 429" in capsys.readouterr().err


def test_verified_estimate_applies_acceptance_rates():
    result = ev.Replay(0.86, hits=100, wrong=20, unresolved=0, candidates=[])
    picked = _cands(4, 4) + [ev.Candidate(9, 0, 0.9, True)]
    verdicts = [True, True, True, False, False, False, False, True, None]

    estimate = ev.verified_estimate(result, picked, verdicts, total=1000)

    assert estimate["failed_calls"] == 1
    assert estimate["acceptance"]["correct"]["rate"] == 0.75
    assert estimate["acceptance"]["wrong"]["rate"] == 0.25
    # 80 correct * 0.75 + 20 wrong * 0.25 = 65 hits, 5 of them wrong
    assert estimate["hit_rate"] == 0.065
    assert estimate["error_rate"] == 0.005
    assert estimate["precision"] == pytest.approx(60 / 65, abs=1e-4)


def test_verified_estimate_with_nothing_accepted():
    result = ev.Replay(0.86, hits=0, wrong=0, unresolved=0, candidates=[])

    estimate = ev.verified_estimate(result, [], [], total=0)

    assert estimate["hit_rate"] == estimate["error_rate"] == estimate["precision"] == 0.0
    assert estimate["acceptance"]["wrong"]["ci95"] == [0.0, 1.0]


def test_row_and_table():
    result = ev.Replay(0.9, hits=10, wrong=1, unresolved=2, candidates=[])

    summary = ev.row(result, 100)

    assert summary == {
        "threshold": 0.9,
        "hits": 10,
        "wrong": 1,
        "unresolved": 2,
        "hit_rate": 0.1,
        "error_rate": 0.01,
        "precision": 0.9,
    }
    assert ev.row(ev.Replay(0.9, 0, 0, 0, []), 0)["precision"] == 0.0
    table = ev.format_table([summary])
    assert "0.90     10.0%       1.00%      90.0%" in table


def _config(verify=0, max_chars=100):
    return ev.Config("lmarena", None, 4, max_chars, 0.955, verify)


@pytest.mark.parametrize("with_verifier", [False, True])
async def test_run_writes_report(tmp_path, with_verifier):
    prompts = ["a", "a again", "b", "x" * 200]
    labels = np.array([1, 1, 2, 3])
    vectors = unit([[1, 0], [1, 0.01], [0, 1], [1, 0]])
    verifier = (FakeVerifier([True]), "small") if with_verifier else None
    out = tmp_path / "r" / "report.json"

    report = await ev.run(
        _config(verify=2), prompts, labels, vectors, "emb", verifier, out, no_sleep
    )

    assert json.loads(out.read_text()) == report
    assert report["requests"] == 4
    assert report["classes"] == 3
    assert report["skipped_too_long"] == 1
    assert report["max_hit_rate"] == 0.25
    assert report["identical_prompts_with_several_classes"] == {"texts": 0, "rows": 0}
    at = next(r for r in report["rows"] if r["threshold"] == 0.955)
    assert (at["hits"], at["wrong"]) == (1, 0)
    assert len(report["rows"]) == len(ev.THRESHOLDS) + 1
    if with_verifier:
        assert report["verified"]["model"] == "small"
        assert report["verified"]["hit_rate"] == 0.25
    else:
        assert "verified" not in report


async def test_run_with_no_requests(tmp_path):
    report = await ev.run(
        _config(),
        [],
        np.array([], dtype=np.int64),
        np.zeros((0, 2), dtype=np.float32),
        "emb",
        None,
        tmp_path / "r.json",
    )

    assert report["max_hit_rate"] == 0.0


def test_cached_embeddings_reuse_and_refresh(tmp_path):
    path = tmp_path / "v.npy"
    model = FakeModel()

    first = ev.cached_embeddings(path, ["a", "b"], lambda: model)
    again = ev.cached_embeddings(path, ["a", "b"], lambda: pytest.fail("reloaded"))
    longer = ev.cached_embeddings(path, ["a", "b", "c"], lambda: model)

    assert np.array_equal(first, again)
    assert len(longer) == 3
    assert len(model.calls) == 2


def test_load_model_uses_settings(monkeypatch):
    seen = {}

    class TextEmbedding:
        def __init__(self, name, cache_dir):
            seen.update(name=name, cache_dir=cache_dir)

    fake = types.SimpleNamespace(TextEmbedding=TextEmbedding)
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    settings = types.SimpleNamespace(embedding_model="m", embedding_cache_dir="d")

    assert isinstance(ev._load_model(settings), TextEmbedding)
    assert seen == {"name": "m", "cache_dir": "d"}


def test_main_parses_arguments(monkeypatch):
    seen = {}

    async def fake_main_async(args):
        seen["args"] = args

    monkeypatch.setattr(ev, "_main_async", fake_main_async)
    ev.main(["--dataset", "search", "--limit", "10", "--verify", "4"])

    args = seen["args"]
    assert (args.dataset, args.limit, args.verify, args.k) == ("search", 10, 4, 64)
    assert args.verify_threshold is None


@pytest.mark.parametrize("verify", [0, 3])
async def test_main_async_wires_everything(monkeypatch, tmp_path, capsys, verify):
    data = tmp_path / "x.parquet"
    _parquet(data, [("a", 1), ("b", 1)])
    seen = {}

    async def fake_run(config, prompts, labels, vectors, model, verifier, out):
        seen.update(config=config, prompts=prompts, verifier=verifier, out=out, vectors=vectors)
        report = {"rows": [ev.row(ev.Replay(0.9, 1, 0, 0, []), 2)], "max_hit_rate": 0.5}
        if verifier:
            report["verified"] = {"hit_rate": 0.5}
        return report

    monkeypatch.setattr(ev, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(ev, "download", lambda bench, path: data)
    monkeypatch.setattr(ev, "_load_model", lambda settings: FakeModel())
    monkeypatch.setattr(ev, "run", fake_run)
    monkeypatch.setenv("LLMGW_PROVIDER_API_KEY", "test-key")
    args = argparse.Namespace(
        dataset="lmarena", limit=None, k=4, verify=verify, verify_threshold=None, out=None
    )

    await ev._main_async(args)

    assert seen["prompts"] == ["a", "b"]
    assert seen["config"].verify_threshold == pytest.approx(0.86)
    assert seen["out"] == ev.RESULTS / "sembenchmark_lmarena.json"
    assert seen["vectors"].shape == (2, 2)
    assert (seen["verifier"] is not None) == bool(verify)
    printed = capsys.readouterr().out
    assert "max possible hit rate: 50.0%" in printed
    assert ("verified:" in printed) == bool(verify)
