"""Evaluate the semantic cache on labeled question pairs: similarity, verifier, and an LLM judge.

Each pair is a question whose answer is already cached and a new question. The script measures,
for a sweep of similarity thresholds, how often the new question would be served the cached
answer (hit rate on pairs that share an answer) and how often wrongly (false-hit rate on pairs
that do not), in two modes:

- **similarity only**: what an embedding threshold alone would do (local, free);
- **verified** (``--llm``): the gateway's real policy, similarity plus ``LlmHitVerifier``.

With ``--llm`` the truth also comes from an LLM judge: a small model answers the cached
question, a larger one judges whether that answer is correct for the new question. Results are
written to ``evals/results/semantic_cache.json``.

Run: ``uv run python scripts/eval_semantic_cache.py [--llm]``.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from app.config import Settings
from app.domain.chat import ChatCompletionRequest, ChatMessage
from app.domain.ports import ChatProvider, Embedder, HitVerifier
from app.infra.embeddings import FastEmbedEmbedder
from app.infra.llm_verifier import LlmHitVerifier, parse_yes_no
from app.infra.providers.openai_compatible import OpenAICompatibleProvider

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PAIRS = ROOT / "evals" / "semantic_cache_pairs.jsonl"
DEFAULT_OUT = ROOT / "evals" / "results" / "semantic_cache.json"
THRESHOLDS = tuple(round(0.80 + i / 100, 2) for i in range(20))
ANSWER_MODEL = "openai/gpt-oss-20b"
JUDGE_MODEL = "openai/gpt-oss-120b"
ANSWER_SYSTEM = "Answer the question correctly and concisely, in at most three sentences."
JUDGE_TEMPLATE = (
    "You are checking a response cache. A user asked:\n<question>{query}</question>\n"
    "The cache returned this answer, originally written for a different wording:\n"
    "<answer>{answer}</answer>\n"
    "Does this answer correctly and fully answer the user's question as asked? "
    "Reply with exactly one word: YES or NO."
)

Sleep = Callable[[float], Awaitable[None]]


class Pair(BaseModel):
    """One labeled example.

    Attributes:
        cached: Question whose answer is in the cache.
        query: New question looked up in the cache.
        same_answer: Human label: the cached answer is right for the new question.
        category: Paraphrase, or how the near-miss differs (entity, number, negation...).
    """

    model_config = ConfigDict(frozen=True)

    cached: str
    query: str
    same_answer: bool
    category: str


class SweepRow(BaseModel):
    """Cache behaviour at one similarity threshold.

    Attributes:
        threshold: Minimum similarity to become a candidate.
        candidates: Pairs at or above the threshold (each costs one verifier call).
        hits: Servable pairs that are served.
        servable: Pairs whose cached answer is right for the new question.
        false_hits: Unservable pairs that are served anyway.
        unservable: Pairs whose cached answer is wrong for the new question.
    """

    threshold: float
    candidates: int
    hits: int
    servable: int
    false_hits: int
    unservable: int

    @property
    def hit_rate(self) -> float:
        """Share of servable pairs that are served.

        Returns:
            A fraction in [0, 1]; 0 when there are no servable pairs.
        """
        return self.hits / self.servable if self.servable else 0.0

    @property
    def false_hit_rate(self) -> float:
        """Share of unservable pairs that are served.

        Returns:
            A fraction in [0, 1]; 0 when there are no unservable pairs.
        """
        return self.false_hits / self.unservable if self.unservable else 0.0


class LlmResult(BaseModel):
    """What the LLM phase measured for one pair.

    Attributes:
        verified: Verifier verdict (the gateway's decision); None if it never answered.
        verifier_ms: Verifier latency of the successful call.
        answer: Answer generated for the cached question.
        judge: Judge verdict: the answer is right for the new question; None if unparseable.
    """

    verified: bool | None
    verifier_ms: float
    answer: str
    judge: bool | None


def load_pairs(path: Path) -> list[Pair]:
    """Read the JSONL dataset.

    Args:
        path: File with one JSON object per line; blank lines are skipped.

    Returns:
        The pairs, in file order.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    return [Pair.model_validate_json(line) for line in lines if line.strip()]


def as_semantic_text(question: str) -> str:
    """Render a single-question request the way ``domain.cache.semantic_text`` does.

    Args:
        question: User question.

    Returns:
        The text the gateway would embed and verify.
    """
    return f"user: {question}"


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    """Dot product, which is the cosine similarity of unit vectors.

    Args:
        a: First vector.
        b: Second vector, same length.

    Returns:
        The dot product.
    """
    return sum(x * y for x, y in zip(a, b, strict=True))


async def similarities(pairs: Sequence[Pair], embedder: Embedder) -> list[float]:
    """Embed both sides of every pair and compare them.

    Args:
        pairs: Labeled pairs.
        embedder: Embedder producing unit vectors.

    Returns:
        One cosine similarity per pair.
    """
    scores = []
    for pair in pairs:
        cached = await embedder.embed(as_semantic_text(pair.cached))
        query = await embedder.embed(as_semantic_text(pair.query))
        scores.append(dot(cached, query))
    return scores


def sweep(
    scores: Sequence[float],
    truth: Sequence[bool | None],
    accepted: Sequence[bool | None] | None = None,
    thresholds: Sequence[float] = THRESHOLDS,
) -> list[SweepRow]:
    """Count candidates, hits and false hits at each threshold.

    A pair is served when its similarity reaches the threshold and, if ``accepted`` is given,
    the verifier accepted it. Pairs whose truth is unknown (None) are left out.

    Args:
        scores: Similarity per pair.
        truth: Whether each pair may be served from the cache.
        accepted: Verifier verdict per pair, or None for similarity only.
        thresholds: Thresholds to evaluate.

    Returns:
        One row per threshold, in the given order.
    """
    verdicts = accepted if accepted is not None else [True] * len(scores)
    rows = [(s, t, bool(a)) for s, t, a in zip(scores, truth, verdicts, strict=True)]
    known = [(s, t, a) for s, t, a in rows if t is not None]
    servable = sum(1 for _, t, _ in known if t)
    result = []
    for th in thresholds:
        served = [(t, a) for s, t, a in known if s >= th]
        result.append(
            SweepRow(
                threshold=th,
                candidates=len(served),
                hits=sum(1 for t, a in served if t and a),
                servable=servable,
                false_hits=sum(1 for t, a in served if not t and a),
                unservable=len(known) - servable,
            )
        )
    return result


def pick_threshold(rows: Sequence[SweepRow]) -> SweepRow | None:
    """Choose a threshold: no false hits, then the best hit rate, then the fewest candidates.

    A wrong answer costs more than a miss, so false hits rule a threshold out. Among the safe
    ones, the highest hit rate wins; ties go to the higher threshold (fewer verifier calls).

    Args:
        rows: Sweep result.

    Returns:
        The chosen row, or None if every threshold has false hits.
    """
    safe = [r for r in rows if r.false_hits == 0]
    if not safe:
        return None
    return max(safe, key=lambda r: (r.hits, r.threshold))


def _content(body: dict[str, Any]) -> str:
    """Extract the assistant text of a chat completion.

    Args:
        body: Provider response.

    Returns:
        The message content, or an empty string if missing.
    """
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    return content if isinstance(content, str) else ""


async def ask(
    provider: ChatProvider,
    model: str,
    messages: list[ChatMessage],
    sleep: Sleep,
    pause_s: float,
    retries: int = 5,
) -> str:
    """Call the provider once, waiting and retrying on rate limits and server errors.

    Args:
        provider: Chat provider.
        model: Model id.
        messages: Conversation.
        sleep: Async sleep, injected for tests.
        pause_s: Pause after every call, to stay under the free-tier rate limits.
        retries: Attempts on 429/5xx before giving up.

    Returns:
        The assistant text.

    Raises:
        RuntimeError: When the provider keeps failing.
    """
    request = ChatCompletionRequest(
        model=model,
        messages=messages,
        temperature=0,
        max_tokens=1024,
        reasoning_effort="low",
    )
    status = 0
    for attempt in range(retries):
        reply = await provider.complete(request)
        await sleep(pause_s)
        status = reply.status_code
        if reply.ok:
            return _content(reply.body)
        if status != 429 and status < 500:
            break
        await sleep(pause_s * (attempt + 2))
    msg = f"{model} failed with HTTP {status}"
    raise RuntimeError(msg)


async def verify_with_retry(
    verifier: HitVerifier,
    pair: Pair,
    sleep: Sleep,
    pause_s: float,
    clock: Callable[[], float] = time.perf_counter,
    retries: int = 5,
) -> tuple[bool | None, float]:
    """Run the production verifier on one pair, retrying transient failures.

    Args:
        verifier: Verifier under test.
        pair: Labeled pair.
        sleep: Async sleep.
        pause_s: Pause after every call.
        clock: Monotonic seconds, for latency.
        retries: Attempts before giving up.

    Returns:
        The verdict (None if every attempt failed) and the latency of the successful call, ms.
    """
    for attempt in range(retries):
        started = clock()
        try:
            result = await verifier.verify(
                as_semantic_text(pair.cached), as_semantic_text(pair.query)
            )
        except Exception as exc:
            print(f"verifier retry {attempt + 1}: {exc}", file=sys.stderr)
            await sleep(pause_s * (attempt + 2))
            continue
        elapsed_ms = (clock() - started) * 1000
        await sleep(pause_s)
        return result.same_answer, elapsed_ms
    return None, 0.0


async def llm_phase(
    pairs: Sequence[Pair],
    provider: ChatProvider,
    verifier: HitVerifier,
    sleep: Sleep = asyncio.sleep,
    pause_s: float = 2.5,
) -> list[LlmResult]:
    """For each pair: verify it, answer the cached question, judge the answer.

    Args:
        pairs: Labeled pairs.
        provider: Chat provider for answers and judgements.
        verifier: The gateway's verifier.
        sleep: Async sleep, injected for tests.
        pause_s: Pause after every call.

    Returns:
        One result per pair.
    """
    results = []
    for i, pair in enumerate(pairs, start=1):
        verified, verifier_ms = await verify_with_retry(verifier, pair, sleep, pause_s)
        answer = await ask(
            provider,
            ANSWER_MODEL,
            [
                ChatMessage(role="system", content=ANSWER_SYSTEM),
                ChatMessage(role="user", content=pair.cached),
            ],
            sleep,
            pause_s,
        )
        prompt = JUDGE_TEMPLATE.format(query=pair.query, answer=answer)
        verdict = await ask(
            provider, JUDGE_MODEL, [ChatMessage(role="user", content=prompt)], sleep, pause_s
        )
        results.append(
            LlmResult(
                verified=verified,
                verifier_ms=verifier_ms,
                answer=answer,
                judge=parse_yes_no(verdict),
            )
        )
        print(f"pair {i}/{len(pairs)} done", file=sys.stderr)
    return results


def _summary(rows: Sequence[SweepRow]) -> dict[str, Any]:
    """Serialise a sweep with its chosen threshold.

    Args:
        rows: Sweep result.

    Returns:
        ``rows`` and ``chosen`` (with rates), ready for JSON.
    """
    chosen = pick_threshold(rows)
    return {
        "rows": [r.model_dump() for r in rows],
        "chosen": None
        if chosen is None
        else chosen.model_dump()
        | {"hit_rate": chosen.hit_rate, "false_hit_rate": chosen.false_hit_rate},
    }


def build_report(
    pairs: Sequence[Pair],
    scores: Sequence[float],
    llm: Sequence[LlmResult] | None,
    embedding_model: str,
    verifier_model: str,
) -> dict[str, Any]:
    """Assemble everything measured into one JSON-serialisable report.

    Args:
        pairs: Labeled pairs.
        scores: Similarity per pair.
        llm: LLM phase results, or None when it was not run.
        embedding_model: Embedding model used.
        verifier_model: Verifier model used.

    Returns:
        The report: per-pair data and one sweep per mode and source of truth.
    """
    labels: list[bool | None] = [p.same_answer for p in pairs]
    report: dict[str, Any] = {
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "embedding_model": embedding_model,
        "pairs": [
            p.model_dump() | {"similarity": round(s, 4)} for p, s in zip(pairs, scores, strict=True)
        ],
        "sweeps": {"similarity_by_label": _summary(sweep(scores, labels))},
    }
    if llm is None:
        return report
    verified = [r.verified for r in llm]
    judged = [r.judge for r in llm]
    for entry, r in zip(report["pairs"], llm, strict=True):
        entry |= r.model_dump()
    latencies = sorted(r.verifier_ms for r in llm if r.verified is not None)
    report["sweeps"] |= {
        "verified_by_label": _summary(sweep(scores, labels, verified)),
        "similarity_by_judge": _summary(sweep(scores, judged)),
        "verified_by_judge": _summary(sweep(scores, judged, verified)),
    }
    report |= {
        "verifier_model": verifier_model,
        "answer_model": ANSWER_MODEL,
        "judge_model": JUDGE_MODEL,
        "verifier_latency_ms": {
            "p50": statistics.median(latencies) if latencies else None,
            "p95": latencies[int(0.95 * (len(latencies) - 1))] if latencies else None,
        },
        "verifier_failures": sum(1 for v in verified if v is None),
        "judge_unparseable": sum(1 for j in judged if j is None),
        "judge_label_agreement": sum(
            1 for p, j in zip(pairs, judged, strict=True) if j == p.same_answer
        )
        / len(pairs),
    }
    return report


def format_table(rows: Sequence[dict[str, Any]]) -> str:
    """Render a sweep as a Markdown table.

    Args:
        rows: Serialised ``SweepRow`` objects.

    Returns:
        The table, one line per threshold.
    """
    lines = ["| threshold | candidates | hit rate | false-hit rate |", "|---|---|---|---|"]
    for data in rows:
        r = SweepRow(**data)
        lines.append(
            f"| {r.threshold:.2f} | {r.candidates} | {r.hit_rate:.0%} ({r.hits}/{r.servable}) "
            f"| {r.false_hit_rate:.0%} ({r.false_hits}/{r.unservable}) |"
        )
    return "\n".join(lines)


async def run(
    pairs_path: Path,
    out_path: Path,
    embedder: Embedder,
    embedding_model: str,
    llm: tuple[ChatProvider, HitVerifier, str] | None,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any]:
    """Run the evaluation and write the report.

    Args:
        pairs_path: Dataset.
        out_path: Where the JSON report is written.
        embedder: Embedder under test.
        embedding_model: Its model id, for the report.
        llm: Provider, verifier and verifier model for the LLM phase; None skips it.
        sleep: Async sleep used to pace provider calls.

    Returns:
        The report.
    """
    pairs = load_pairs(pairs_path)
    scores = await similarities(pairs, embedder)
    results = None
    verifier_model = ""
    if llm is not None:
        provider, verifier, verifier_model = llm
        results = await llm_phase(pairs, provider, verifier, sleep)
    report = build_report(pairs, scores, results, embedding_model, verifier_model)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


async def _main_async(args: argparse.Namespace) -> None:
    """Wire real components from the settings, run, and print the sweeps.

    Args:
        args: Parsed command line.
    """
    settings = Settings()
    embedder = FastEmbedEmbedder(
        settings.embedding_model, settings.embedding_dimensions, settings.embedding_cache_dir
    )
    async with httpx.AsyncClient(timeout=settings.provider_timeout_s) as client:
        llm = None
        if args.llm:
            key = settings.provider_api_key
            provider = OpenAICompatibleProvider(
                settings.provider_name,
                settings.provider_base_url,
                key.get_secret_value() if key else None,
                client,
            )
            verifier = LlmHitVerifier(provider, settings.semantic_verifier_model)
            llm = (provider, verifier, settings.semantic_verifier_model)
        report = await run(args.pairs, args.out, embedder, settings.embedding_model, llm)
    for name, data in report["sweeps"].items():
        print(f"\n{name}:\n{format_table(data['rows'])}\nchosen: {data['chosen']}")
    if "verifier_latency_ms" in report:
        print(f"\nverifier latency ms: {report['verifier_latency_ms']}")
        print(f"judge/label agreement: {report['judge_label_agreement']:.0%}")
    print(f"\nReport: {args.out}")


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Evaluate the semantic cache.")
    parser.add_argument("--pairs", type=Path, default=DEFAULT_PAIRS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--llm", action="store_true", help="also run the verifier and the LLM judge (provider)"
    )
    asyncio.run(_main_async(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
