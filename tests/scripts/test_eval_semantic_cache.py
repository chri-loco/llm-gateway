import json

import pytest

from app.domain.cache import Verification
from app.domain.chat import ChatMessage, ProviderReply
from scripts import eval_semantic_cache as ev

MSG = [ChatMessage(role="user", content="q")]


async def no_sleep(_):
    return None


def _pair(same=True, cached="a", query="b"):
    return ev.Pair(cached=cached, query=query, same_answer=same, category="x")


class FakeEmbedder:
    dimensions = 2
    vectors = {"user: a": [1.0, 0.0], "user: b": [0.6, 0.8], "user: c": [1.0, 0.0]}

    async def embed(self, text):
        return self.vectors[text]


class FakeProvider:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    @property
    def name(self):
        return "fake"

    async def complete(self, request):
        self.requests.append(request)
        status, content = self.replies.pop(0)
        body = {"choices": [{"message": {"content": content}}]} if content is not None else {}
        return ProviderReply(provider="fake", status_code=status, body=body)


class FakeVerifier:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    async def verify(self, cached_text, text):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return Verification(same_answer=outcome, model="small")


def test_load_pairs_skips_blank_lines(tmp_path):
    path = tmp_path / "p.jsonl"
    line = json.dumps({"cached": "a", "query": "b", "same_answer": True, "category": "x"})
    path.write_text(line + "\n\n", encoding="utf-8")

    assert ev.load_pairs(path) == [_pair()]


def test_bundled_dataset_is_balanced():
    pairs = ev.load_pairs(ev.DEFAULT_PAIRS)

    assert len(pairs) == 60
    assert sum(p.same_answer for p in pairs) == 30


async def test_similarities_use_the_gateway_text_format():
    assert await ev.similarities([_pair()], FakeEmbedder()) == [pytest.approx(0.6)]


def test_sweep_similarity_only_and_verified():
    scores = [0.95, 0.85, 0.97, 0.5]
    truth = [True, True, False, None]

    plain = ev.sweep(scores, truth, thresholds=[0.8, 0.9])
    assert [(r.candidates, r.hits, r.false_hits) for r in plain] == [(3, 2, 1), (2, 1, 1)]
    assert (plain[0].servable, plain[0].unservable) == (2, 1)
    assert plain[0].hit_rate == 1.0
    assert plain[0].false_hit_rate == 1.0

    verified = ev.sweep(scores, truth, [True, True, False, None], thresholds=[0.8])
    assert (verified[0].hits, verified[0].false_hits) == (2, 0)


def test_rates_are_zero_without_pairs():
    row = ev.SweepRow(threshold=0.9, candidates=0, hits=0, servable=0, false_hits=0, unservable=0)

    assert (row.hit_rate, row.false_hit_rate) == (0.0, 0.0)


def test_pick_threshold_prefers_safe_then_hits_then_higher_threshold():
    def row(t, hits, false_hits):
        return ev.SweepRow(
            threshold=t, candidates=0, hits=hits, servable=5, false_hits=false_hits, unservable=5
        )

    rows = [row(0.8, 5, 1), row(0.85, 4, 0), row(0.9, 4, 0), row(0.95, 2, 0)]
    assert ev.pick_threshold(rows).threshold == 0.9
    assert ev.pick_threshold([row(0.8, 5, 1)]) is None


async def test_ask_retries_rate_limits_then_returns_text():
    provider = FakeProvider([(429, None), (200, "hello")])

    assert await ev.ask(provider, "m", MSG, no_sleep, 0) == "hello"
    assert provider.requests[0].model_extra["reasoning_effort"] == "low"


@pytest.mark.parametrize("replies", [[(400, None)], [(503, None)] * 2])
async def test_ask_gives_up(replies):
    with pytest.raises(RuntimeError, match="HTTP"):
        await ev.ask(FakeProvider(replies), "m", MSG, no_sleep, 0, retries=len(replies))


async def test_ask_tolerates_missing_content():
    assert await ev.ask(FakeProvider([(200, None)]), "m", MSG, no_sleep, 0) == ""


async def test_verify_with_retry_measures_latency_and_gives_up():
    ticks = iter([0.0, 1.0, 1.25])
    verdict, ms = await ev.verify_with_retry(
        FakeVerifier([RuntimeError("429"), True]), _pair(), no_sleep, 0, clock=lambda: next(ticks)
    )
    assert (verdict, ms) == (True, 250.0)

    failed = await ev.verify_with_retry(
        FakeVerifier([RuntimeError("x")] * 2), _pair(), no_sleep, 0, retries=2
    )
    assert failed == (None, 0.0)


async def test_run_without_llm_writes_label_sweep(tmp_path):
    pairs = tmp_path / "p.jsonl"
    rows = [_pair(True, "a", "c"), _pair(False, "a", "b")]
    pairs.write_text("\n".join(p.model_dump_json() for p in rows), encoding="utf-8")
    out = tmp_path / "out" / "r.json"

    report = await ev.run(pairs, out, FakeEmbedder(), "emb", None)

    assert json.loads(out.read_text(encoding="utf-8")) == report
    assert set(report["sweeps"]) == {"similarity_by_label"}
    # Every threshold is safe with one hit: the tie goes to the highest threshold.
    assert report["sweeps"]["similarity_by_label"]["chosen"]["threshold"] == 0.99
    assert report["pairs"][0]["similarity"] == 1.0


async def test_run_with_llm_adds_verified_and_judge_sweeps(tmp_path):
    pairs = tmp_path / "p.jsonl"
    rows = [_pair(True, "a", "c"), _pair(False, "a", "b")]
    pairs.write_text("\n".join(p.model_dump_json() for p in rows), encoding="utf-8")
    # Per pair: answer, then judge.
    provider = FakeProvider([(200, "ans1"), (200, "YES"), (200, "ans2"), (200, "maybe")])

    llm = (provider, FakeVerifier([True, False]), "small")

    report = await ev.run(pairs, tmp_path / "r.json", FakeEmbedder(), "emb", llm, no_sleep)

    assert set(report["sweeps"]) == {
        "similarity_by_label",
        "verified_by_label",
        "similarity_by_judge",
        "verified_by_judge",
    }
    assert (report["pairs"][0]["verified"], report["pairs"][0]["judge"]) == (True, True)
    assert report["pairs"][1]["judge"] is None
    assert report["judge_unparseable"] == 1
    assert report["judge_label_agreement"] == 0.5
    assert report["verifier_failures"] == 0
    assert report["verifier_latency_ms"]["p50"] is not None
    assert report["sweeps"]["verified_by_label"]["chosen"]["false_hits"] == 0
    assert "ans1" in report["pairs"][0]["answer"]


def test_format_table_renders_rates():
    row = ev.SweepRow(threshold=0.9, candidates=3, hits=1, servable=2, false_hits=0, unservable=1)

    table = ev.format_table([row.model_dump()])

    assert "| 0.90 | 3 | 50% (1/2) | 0% (0/1) |" in table


def test_main_parses_arguments(monkeypatch, tmp_path):
    seen = {}

    async def fake_main_async(args):
        seen["args"] = args

    monkeypatch.setattr(ev, "_main_async", fake_main_async)

    ev.main(["--llm", "--out", str(tmp_path / "r.json")])

    assert seen["args"].llm is True
    assert seen["args"].pairs == ev.DEFAULT_PAIRS


@pytest.mark.parametrize("llm", [False, True])
async def test_main_async_wires_settings_and_prints_report(monkeypatch, tmp_path, capsys, llm):
    captured = {}

    async def fake_run(pairs, out, embedder, embedding_model, llm_parts):
        captured["llm"] = llm_parts
        report = {"sweeps": {"similarity_by_label": {"rows": [], "chosen": None}}}
        if llm_parts is not None:
            report |= {"verifier_latency_ms": {"p50": 1}, "judge_label_agreement": 1.0}
        return report

    monkeypatch.setattr(ev, "run", fake_run)
    monkeypatch.setattr(ev, "FastEmbedEmbedder", lambda *args: FakeEmbedder())
    monkeypatch.setenv("LLMGW_PROVIDER_API_KEY", "test-key")
    args = ev.argparse.Namespace(pairs=ev.DEFAULT_PAIRS, out=tmp_path / "r.json", llm=llm)

    await ev._main_async(args)

    out = capsys.readouterr().out
    assert "similarity_by_label" in out
    assert "test-key" not in out
    if llm:
        provider, verifier, model = captured["llm"]
        assert isinstance(verifier, ev.LlmHitVerifier)
        assert model == ev.Settings().semantic_verifier_model
        assert "judge/label agreement: 100%" in out
    else:
        assert captured["llm"] is None
