import json
from decimal import Decimal

import pytest

from app.domain.chat import CascadeTrace, ProviderReply, TokenUsage
from app.domain.pricing import ModelPrice
from app.domain.resilience import Target
from scripts import eval_cascade as ev

LARGE = Target(provider="groq", model="large")
PRICES = {
    "large": ModelPrice(input_per_million=Decimal("10"), output_per_million=Decimal("10")),
    "small": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("1")),
}


def _reply(text, model, tokens=100_000, cascade=None, status=200):
    body = {"choices": [{"message": {"content": text}}]} if status == 200 else {"error": {}}
    return ProviderReply(
        provider="groq",
        status_code=status,
        body=body,
        usage=TokenUsage(prompt_tokens=tokens) if status == 200 else TokenUsage(),
        served_model=model,
        cascade=cascade,
    )


class FakeCascade:
    def __init__(self, replies):
        self.replies = iter(replies)

    @property
    def name(self):
        return "groq"

    async def complete(self, request):
        assert request.model == "auto"
        return next(self.replies)


class FakeRouter:
    def __init__(self, verdicts=("YES",)):
        self.verdicts = iter(verdicts)
        self.judge_prompts = []

    @property
    def name(self):
        return "groq"

    async def complete(self, request):
        raise AssertionError("not used")

    async def complete_on(self, target, request):
        text = request.messages[0].content
        if text.startswith("You grade answers"):
            self.judge_prompts.append(text)
            verdict = next(self.verdicts)
            if verdict is None:
                return _reply(None, "large", status=503)
            return _reply(verdict, "large", tokens=0)
        return _reply("baseline answer", "large")


def test_load_prompts(tmp_path):
    path = tmp_path / "p.jsonl"
    path.write_text(
        '{"prompt": "q", "difficulty": "easy", "category": "fact"}\n\n', encoding="utf-8"
    )

    assert ev.load_prompts(path) == [ev.Prompt(prompt="q", difficulty="easy", category="fact")]


def test_dataset_is_balanced():
    prompts = ev.load_prompts(ev.DEFAULT_PROMPTS)

    assert len(prompts) == 60
    assert {p.difficulty for p in prompts} == {"easy", "hard"}


def test_content_and_reply_cost():
    assert ev.content({}) == ""
    assert ev.content({"choices": [{"message": {"content": None}}]}) == ""
    trace = CascadeTrace(
        tier="large",
        reason="escalate",
        escalated=True,
        discarded_model="small",
        discarded_usage=TokenUsage(prompt_tokens=1_000_000),
    )
    escalated = _reply("a", "large", tokens=1_000_000, cascade=trace)

    assert ev.reply_cost(escalated, PRICES) == 11.0
    assert ev.reply_cost(_reply("a", "unpriced"), PRICES) == 0.0


async def test_run_judges_only_small_answers_and_reports(tmp_path):
    prompts = [
        ev.Prompt(prompt="easy one", difficulty="easy", category="fact"),
        ev.Prompt(prompt="easy two", difficulty="easy", category="fact"),
        ev.Prompt(prompt="hard", difficulty="hard", category="proof"),
        ev.Prompt(prompt="broken", difficulty="hard", category="x"),
    ]
    cascade = FakeCascade(
        [
            _reply("small ok", "small", cascade=CascadeTrace(tier="small", reason="simple")),
            _reply("small bad", "small", cascade=CascadeTrace(tier="small", reason="simple")),
            _reply("large", "large", cascade=CascadeTrace(tier="large", reason="proof")),
            _reply(None, "large", status=503),
        ]
    )
    router = FakeRouter(verdicts=["YES", "NO"])
    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    out = tmp_path / "r.json"
    report = await ev.run(
        prompts, cascade, router, "auto", LARGE, out, {"small": "s"}, sleep, 0.5, PRICES
    )

    overall = report["overall"]
    assert overall["prompts"] == 4
    assert overall["resolved_by_small"] == 2
    assert overall["routed_large_by_rules"] == 1
    assert overall["errors"] == 1
    assert overall["small_answer_parity"] == 0.5
    assert overall["overall_parity"] == pytest.approx(2 / 3)
    assert overall["baseline_cost_usd"] == pytest.approx(4.0)
    assert overall["cascade_cost_usd"] == pytest.approx(1.2)
    assert overall["cost_saved_rate"] == pytest.approx(0.7)
    assert report["by_difficulty"]["easy"]["resolved_by_small_rate"] == 1.0
    assert report["reasons"] == {"error:": 1, "large:proof": 1, "small:simple": 2}
    assert len(router.judge_prompts) == 2
    assert "baseline answer" in router.judge_prompts[0]
    assert sleeps == [0.5] * 4
    assert json.loads(out.read_text(encoding="utf-8"))["config"] == {"small": "s"}


async def test_failed_judge_counts_as_unknown():
    outcome = await ev.evaluate_one(
        ev.Prompt(prompt="q", difficulty="easy", category="c"),
        FakeCascade([_reply("x", "small", cascade=CascadeTrace(tier="small", reason="simple"))]),
        FakeRouter(verdicts=[None]),
        "auto",
        LARGE,
        PRICES,
    )

    assert outcome.equivalent is None


def test_summary_of_nothing_and_quantile():
    empty = ev.summarize([])

    assert empty["prompts"] == 0 and empty["cost_saved_rate"] == 0.0
    assert empty["small_answer_parity"] is None and empty["overall_parity"] is None
    assert ev._quantile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0


def test_main_wires_settings(monkeypatch, tmp_path):
    seen = {}

    async def fake_run(prompts, cascade, router, alias, large, out, config, pause_s):
        seen.update(n=len(prompts), alias=alias, large=large.key, config=config, pause=pause_s)
        return {"overall": {}, "reasons": {}}

    monkeypatch.setattr(ev, "run", fake_run)
    settings_cls = ev.Settings
    monkeypatch.setattr(ev, "Settings", lambda: settings_cls(_env_file=None, provider_api_key="k"))

    ev.main(["--limit", "3", "--pause", "0", "--out", str(tmp_path / "r.json")])

    assert seen == {
        "n": 3,
        "alias": "auto",
        "large": "groq:openai/gpt-oss-120b",
        "config": {
            "small": "groq:openai/gpt-oss-20b",
            "large": "groq:openai/gpt-oss-120b",
            "max_small_chars": 4000,
        },
        "pause": 0.0,
    }
