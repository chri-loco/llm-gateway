"""Evaluate the model cascade against always calling the large model: cost, quality, latency.

For every prompt of ``evals/cascade_prompts.jsonl`` the script asks the gateway's real cascade
(``model: auto``) and, as the baseline, the large model directly. When the small tier answered, a
judge (the large model) compares its answer with the baseline answer; large-tier answers come from
the baseline model itself and count as equivalent. The report gives the share of requests resolved
without the large model, the cost saved, the quality parity and the latency, overall and per
difficulty. Results are written to ``evals/results/cascade.json``.

Run: ``uv run python scripts/eval_cascade.py`` (needs the provider key; about 10 minutes on the
Groq free tier, paced to stay under its per-model token limits).
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from app.config import Settings
from app.domain.chat import ChatCompletionRequest, ChatMessage, ProviderReply
from app.domain.ports import ChatProvider, TargetedProvider
from app.domain.pricing import DEFAULT_PRICES, ModelPrice, cost_usd
from app.domain.resilience import RetryPolicy, Target
from app.infra.llm_verifier import parse_yes_no
from app.infra.providers.openai_compatible import OpenAICompatibleProvider
from app.services.cascade import CascadeProvider
from app.services.router import ProviderRouter

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPTS = ROOT / "evals" / "cascade_prompts.jsonl"
DEFAULT_OUT = ROOT / "evals" / "results" / "cascade.json"
JUDGE_TEMPLATE = (
    "You grade answers. Question:\n<question>{question}</question>\n"
    "Reference answer, from a strong model:\n<reference>{reference}</reference>\n"
    "Candidate answer:\n<candidate>{candidate}</candidate>\n"
    "Is the candidate correct and as useful as the reference for the question? Ignore wording, "
    "length and formatting. Reply with exactly one word: YES or NO."
)
PATIENT_POLICY = RetryPolicy(max_attempts=6, base_delay_s=2, max_delay_s=60, budget_s=240)
"""Free-tier rate limits are expected: wait them out instead of falling back."""

Sleep = Callable[[float], Awaitable[None]]


class Prompt(BaseModel):
    """One evaluation prompt.

    Attributes:
        prompt: User message.
        difficulty: ``easy`` or ``hard`` (label, not used by the cascade).
        category: Free-form tag, e.g. ``fact`` or ``trap``.
    """

    model_config = ConfigDict(frozen=True)

    prompt: str
    difficulty: str
    category: str


class Outcome(BaseModel):
    """Result of one prompt.

    Attributes:
        prompt: The prompt.
        difficulty: Its label.
        category: Its tag.
        tier: Tier that answered (``small``/``large``), or ``error``.
        reason: Cascade rule or gate verdict.
        escalated: Whether the small answer was rejected.
        cascade_cost_usd: Cost through the cascade, rejected small answers included.
        baseline_cost_usd: Cost of the large model alone.
        cascade_ms: Cascade latency.
        baseline_ms: Baseline latency.
        equivalent: Judge verdict on a small-tier answer; True for large-tier answers; None if
            the judge failed.
        answer: Start of the cascade answer, for inspection.
    """

    prompt: str
    difficulty: str
    category: str
    tier: str
    reason: str
    escalated: bool
    cascade_cost_usd: float
    baseline_cost_usd: float
    cascade_ms: float
    baseline_ms: float
    equivalent: bool | None
    answer: str


def load_prompts(path: Path) -> list[Prompt]:
    """Read the dataset.

    Args:
        path: JSON Lines file.

    Returns:
        The prompts, blank lines skipped.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    return [Prompt.model_validate_json(line) for line in lines if line.strip()]


def content(body: Mapping[str, Any]) -> str:
    """Assistant text of a chat completion.

    Args:
        body: Provider response.

    Returns:
        The first choice's content, or an empty string.
    """
    try:
        text = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    return text if isinstance(text, str) else ""


def request_for(prompt: str, model: str) -> ChatCompletionRequest:
    """Build the request sent for a prompt (same parameters for cascade and baseline).

    Args:
        prompt: User message.
        model: Model or alias.

    Returns:
        The request.
    """
    return ChatCompletionRequest(
        model=model,
        messages=[ChatMessage(role="user", content=prompt)],
        temperature=0,
        max_tokens=1024,
        reasoning_effort="low",
    )


def reply_cost(reply: ProviderReply, prices: Mapping[str, ModelPrice]) -> float:
    """List-price cost of a reply, including a rejected small-tier answer.

    Args:
        reply: Provider reply.
        prices: Price table.

    Returns:
        USD; unknown prices count as zero.
    """
    total = cost_usd(reply.served_model or "", reply.usage, prices) or Decimal(0)
    trace = reply.cascade
    if trace is not None and trace.escalated:
        discarded = cost_usd(trace.discarded_model or "", trace.discarded_usage, prices)
        total += discarded or Decimal(0)
    return float(total)


async def judge(
    router: TargetedProvider, judge_target: Target, prompt: str, reference: str, candidate: str
) -> bool | None:
    """Ask the judge whether the candidate answer is as good as the reference.

    Args:
        router: Provider router.
        judge_target: Judge model.
        prompt: Question.
        reference: Large-model answer.
        candidate: Small-tier answer.

    Returns:
        The verdict, or None if the judge failed or answered something else.
    """
    text = JUDGE_TEMPLATE.format(question=prompt, reference=reference, candidate=candidate)
    reply = await router.complete_on(judge_target, request_for(text, judge_target.model))
    if not reply.ok:
        return None
    return parse_yes_no(content(reply.body))


async def evaluate_one(
    item: Prompt,
    cascade: ChatProvider,
    router: TargetedProvider,
    alias: str,
    large: Target,
    prices: Mapping[str, ModelPrice],
    timer: Callable[[], float] = time.perf_counter,
) -> Outcome:
    """Run one prompt through the cascade and the baseline, and judge small-tier answers.

    Args:
        item: The prompt.
        cascade: Cascade under test.
        router: Router used for the baseline and the judge.
        alias: Cascade alias model.
        large: Large tier (baseline and judge).
        prices: Price table.
        timer: Monotonic seconds.

    Returns:
        The outcome.
    """
    started = timer()
    reply = await cascade.complete(request_for(item.prompt, alias))
    cascade_ms = (timer() - started) * 1000
    started = timer()
    baseline = await router.complete_on(large, request_for(item.prompt, large.model))
    baseline_ms = (timer() - started) * 1000
    trace = reply.cascade
    tier = trace.tier if trace is not None and reply.ok else "error"
    equivalent: bool | None = True
    if tier == "small":
        equivalent = await judge(
            router, large, item.prompt, content(baseline.body), content(reply.body)
        )
    elif tier == "error":
        equivalent = None
    return Outcome(
        prompt=item.prompt,
        difficulty=item.difficulty,
        category=item.category,
        tier=tier,
        reason=trace.reason if trace is not None else "",
        escalated=trace.escalated if trace is not None else False,
        cascade_cost_usd=reply_cost(reply, prices),
        baseline_cost_usd=reply_cost(baseline, prices),
        cascade_ms=cascade_ms,
        baseline_ms=baseline_ms,
        equivalent=equivalent,
        answer=content(reply.body)[:300],
    )


def _quantile(values: Sequence[float], q: float) -> float:
    """Nearest-rank quantile.

    Args:
        values: Samples.
        q: Quantile in [0, 1].

    Returns:
        The value, or 0 for no samples.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered)) - 1))]


def summarize(outcomes: Sequence[Outcome]) -> dict[str, Any]:
    """Aggregate outcomes.

    Args:
        outcomes: Results of some prompts.

    Returns:
        Counts, rates, costs, quality parity and latency.
    """
    n = len(outcomes)
    small = [o for o in outcomes if o.tier == "small"]
    judged = [o for o in small if o.equivalent is not None]
    answered = [o for o in outcomes if o.equivalent is not None]
    cascade_cost = sum(o.cascade_cost_usd for o in outcomes)
    baseline_cost = sum(o.baseline_cost_usd for o in outcomes)
    return {
        "prompts": n,
        "resolved_by_small": len(small),
        "resolved_by_small_rate": len(small) / n if n else 0.0,
        "escalated": sum(o.escalated for o in outcomes),
        "routed_large_by_rules": sum(o.tier == "large" and not o.escalated for o in outcomes),
        "errors": sum(o.tier == "error" for o in outcomes),
        "cascade_cost_usd": cascade_cost,
        "baseline_cost_usd": baseline_cost,
        "cost_saved_rate": 1 - cascade_cost / baseline_cost if baseline_cost else 0.0,
        "small_answer_parity": (
            sum(bool(o.equivalent) for o in judged) / len(judged) if judged else None
        ),
        "overall_parity": (
            sum(bool(o.equivalent) for o in answered) / len(answered) if answered else None
        ),
        "cascade_ms_p50": statistics.median([o.cascade_ms for o in outcomes]) if n else 0.0,
        "cascade_ms_p95": _quantile([o.cascade_ms for o in outcomes], 0.95),
        "baseline_ms_p50": statistics.median([o.baseline_ms for o in outcomes]) if n else 0.0,
        "baseline_ms_p95": _quantile([o.baseline_ms for o in outcomes], 0.95),
    }


def build_report(outcomes: Sequence[Outcome], config: Mapping[str, Any]) -> dict[str, Any]:
    """Assemble the JSON report.

    Args:
        outcomes: Every prompt's result.
        config: Tiers and settings used, for the record.

    Returns:
        Overall and per-difficulty summaries, the reasons seen, and every outcome.
    """
    difficulties = sorted({o.difficulty for o in outcomes})
    reasons: dict[str, int] = {}
    for o in outcomes:
        key = f"{o.tier}:{o.reason}" + (" (escalated)" if o.escalated else "")
        reasons[key] = reasons.get(key, 0) + 1
    return {
        "config": dict(config),
        "overall": summarize(outcomes),
        "by_difficulty": {
            d: summarize([o for o in outcomes if o.difficulty == d]) for d in difficulties
        },
        "reasons": dict(sorted(reasons.items())),
        "outcomes": [o.model_dump() for o in outcomes],
    }


async def run(
    prompts: Sequence[Prompt],
    cascade: ChatProvider,
    router: TargetedProvider,
    alias: str,
    large: Target,
    out_path: Path,
    config: Mapping[str, Any],
    sleep: Sleep = asyncio.sleep,
    pause_s: float = 6.0,
    prices: Mapping[str, ModelPrice] = DEFAULT_PRICES,
) -> dict[str, Any]:
    """Evaluate every prompt, pacing the calls, and write the report.

    Args:
        prompts: Dataset.
        cascade: Cascade under test.
        router: Router for baseline and judge.
        alias: Cascade alias.
        large: Large tier.
        out_path: Report path.
        config: Settings recorded in the report.
        sleep: Async sleep, injected in tests.
        pause_s: Pause between prompts (free-tier tokens-per-minute limits).
        prices: Price table.

    Returns:
        The report.
    """
    outcomes = []
    for index, item in enumerate(prompts, start=1):
        outcome = await evaluate_one(item, cascade, router, alias, large, prices)
        outcomes.append(outcome)
        print(
            f"[{index}/{len(prompts)}] {outcome.tier:<5} {outcome.reason:<10} "
            f"eq={outcome.equivalent} {item.prompt[:60]!r}",
            file=sys.stderr,
        )
        await sleep(pause_s)
    report = build_report(outcomes, config)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


async def _main_async(args: argparse.Namespace) -> None:
    """Wire the real provider, router and cascade from the settings, run and print the summary.

    Args:
        args: Parsed command line.
    """
    settings = Settings()
    small = Target.parse(settings.cascade_small_target)
    large = Target.parse(settings.cascade_large_target)
    async with httpx.AsyncClient(timeout=settings.provider_timeout_s * 2) as client:
        key = settings.provider_api_key
        provider = OpenAICompatibleProvider(
            settings.provider_name,
            settings.provider_base_url,
            key.get_secret_value() if key else None,
            client,
        )
        router = ProviderRouter(
            {settings.provider_name: provider},
            primary=settings.provider_name,
            fallbacks={},
            policy=PATIENT_POLICY,
        )
        alias = settings.cascade_alias
        cascade = CascadeProvider(router, alias, small, large, settings.cascade_max_small_chars)
        config = {
            "small": small.key,
            "large": large.key,
            "max_small_chars": settings.cascade_max_small_chars,
        }
        prompts = load_prompts(args.prompts)[: args.limit or None]
        report = await run(
            prompts, cascade, router, alias, large, args.out, config, pause_s=args.pause
        )
    print(json.dumps({"overall": report["overall"], "reasons": report["reasons"]}, indent=2))
    print(f"\nReport: {args.out}")


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Evaluate the model cascade.")
    parser.add_argument("--prompts", type=Path, default=DEFAULT_PROMPTS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--limit", type=int, default=0, help="only the first N prompts")
    parser.add_argument("--pause", type=float, default=6.0, help="seconds between prompts")
    asyncio.run(_main_async(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
