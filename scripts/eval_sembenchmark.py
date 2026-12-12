"""Replay a public semantic-caching benchmark (vCache SemBenchmark) through the cache policy.

The 60 hand-written pairs of ``eval_semantic_cache.py`` show the policy works; this script
measures it at scale on labeled third-party data. Each SemBenchmark prompt carries an
equivalence-class id: a cached answer is correct for a new prompt only if both prompts belong to
the same class. Prompts are replayed in dataset order, as a stream of requests from one tenant:

- a prompt longer than ``semantic_max_chars`` skips the semantic cache, like in the gateway;
- otherwise its nearest cached neighbour (cosine similarity of the gateway's embedding of
  ``semantic_text``) is served if the similarity reaches the threshold: a **hit**, correct or
  wrong depending on the class ids;
- a miss is stored in the cache, a hit is not (the gateway only stores provider answers).

For every threshold of a sweep it reports the hit rate, the error rate (wrong hits over all
requests, the metric of the vCache paper) and the precision of hits. Nearest neighbours are
computed once (top ``k`` earlier prompts for every prompt), then each threshold is simulated
exactly; a lookup that the top ``k`` cannot settle is counted as ``unresolved`` (a miss).

``--verify N`` adds the gateway's second step on a stratified sample of the candidates at the
configured threshold: half correct, half wrong, each sent to ``LlmHitVerifier``. The acceptance
rates are applied to all candidates to estimate the verified hit and error rates.

Run: ``uv run python scripts/eval_sembenchmark.py --dataset lmarena [--verify 200]``.
"""

import argparse
import asyncio
import json
import math
import random
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np
from numpy.typing import NDArray

from app.config import Settings
from app.domain.ports import HitVerifier
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.providers.openai_compatible import OpenAICompatibleProvider

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "evals" / "results"
CACHE_DIR = ROOT / ".cache" / "datasets"
THRESHOLDS = tuple(round(0.80 + i / 100, 2) for i in range(20))
HF_URL = "https://huggingface.co/datasets/{repo}/resolve/main/train.parquet"

Sleep = Callable[[float], Awaitable[None]]
Vectors = NDArray[np.float32]


@dataclass(frozen=True)
class Benchmark:
    """A SemBenchmark dataset on Hugging Face.

    Attributes:
        repo: Dataset repository.
        label: Column with the equivalence-class id.
        description: What the prompts are.
    """

    repo: str
    label: str
    description: str


BENCHMARKS = {
    "lmarena": Benchmark(
        "vCache/SemBenchmarkLmArena",
        "ID_Set",
        "chatbot prompts from LM Arena, 3,500 classes of paraphrases",
    ),
    "search": Benchmark(
        "vCache/SemBenchmarkSearchQueries",
        "id_set",
        "ORCAS web-search queries, classes from LLM-judged union-find",
    ),
}


class Connection(Protocol):
    """The subset of a DuckDB connection used here."""

    def execute(self, query: str) -> Any:
        """Run SQL.

        Args:
            query: Statement.
        """
        ...


class EmbeddingModel(Protocol):
    """The subset of ``fastembed.TextEmbedding`` used here."""

    def embed(self, documents: list[str], batch_size: int = 256) -> Iterable[Any]:
        """Embed documents.

        Args:
            documents: Texts to embed.
            batch_size: Texts per inference batch.
        """
        ...


@dataclass(frozen=True)
class Neighbours:
    """For every prompt, its most similar earlier prompts, best first.

    Attributes:
        index: ``[n, k]`` row numbers, -1 where there are fewer than ``k`` earlier prompts.
        similarity: ``[n, k]`` cosine similarities, -inf where ``index`` is -1.
    """

    index: NDArray[np.int32]
    similarity: Vectors


@dataclass(frozen=True)
class Candidate:
    """A lookup that found a cached neighbour at or above the threshold.

    Attributes:
        query: Row of the new prompt.
        cached: Row of the cached prompt it would be served from.
        similarity: Their cosine similarity.
        correct: Both prompts belong to the same class.
    """

    query: int
    cached: int
    similarity: float
    correct: bool


@dataclass(frozen=True)
class Replay:
    """Outcome of replaying the stream at one threshold.

    Attributes:
        threshold: Minimum similarity to serve a cached answer.
        hits: Requests answered from the cache.
        wrong: Hits whose cached prompt belongs to another class.
        unresolved: Misses the top ``k`` neighbours could not settle.
        candidates: Every hit, for the verifier phase.
    """

    threshold: float
    hits: int
    wrong: int
    unresolved: int
    candidates: list[Candidate]


def download(
    benchmark: Benchmark, path: Path, connect: Callable[[], Connection] | None = None
) -> Path:
    """Fetch the prompt and class columns of a benchmark into a small local Parquet file.

    DuckDB reads only those two columns over HTTP (the published files also hold embeddings and
    responses, several GB). The original row order is kept: it is the replay order.

    Args:
        benchmark: Dataset to fetch.
        path: Local file; reused when it exists.
        connect: DuckDB connection factory, injectable for tests.

    Returns:
        ``path``.
    """
    if path.exists():
        return path
    if connect is None:
        import duckdb  # only needed for the first download

        connect = duckdb.connect
    path.parent.mkdir(parents=True, exist_ok=True)
    url = HF_URL.format(repo=benchmark.repo)
    tmp = path.with_suffix(".tmp")
    connect().execute(
        f"COPY (SELECT prompt, {benchmark.label} AS label FROM "  # noqa: S608 - fixed identifiers
        f"read_parquet('{url}', file_row_number = true) ORDER BY file_row_number) "
        f"TO '{tmp.as_posix()}' (FORMAT parquet)"
    )
    tmp.replace(path)
    return path


def load(
    path: Path, limit: int | None, connect: Callable[[], Connection] | None = None
) -> tuple[list[str], NDArray[np.int64]]:
    """Read prompts and class ids, in replay order.

    Args:
        path: File written by ``download``.
        limit: Keep only the first rows; None keeps all.
        connect: DuckDB connection factory, injectable for tests.

    Returns:
        The prompts and their class ids.
    """
    if connect is None:
        import duckdb

        connect = duckdb.connect
    tail = f" LIMIT {int(limit)}" if limit else ""
    rows = connect().execute(f"SELECT prompt, label FROM '{path.as_posix()}'{tail}").fetchall()
    return [str(row[0]) for row in rows], np.array([int(row[1]) for row in rows], dtype=np.int64)


def as_semantic_text(prompt: str) -> str:
    """Render a single-prompt request the way ``domain.cache.semantic_text`` does.

    Args:
        prompt: User prompt.

    Returns:
        The text the gateway would embed and verify.
    """
    return f"user: {prompt}"


def embed_all(
    texts: Sequence[str | None],
    model: EmbeddingModel,
    batch_size: int = 32,
    chunk: int = 2048,
    dimensions: int = 384,
) -> Vectors:
    """Embed every text and L2-normalise, so cosine similarity is a dot product.

    Texts are embedded shortest first: a batch is padded to its longest text, so mixing a long
    prompt with short ones would multiply time and memory.

    Args:
        texts: Texts to embed; None (a prompt that skips the semantic cache) gets a zero vector,
            which is never anyone's neighbour.
        model: Embedding model.
        batch_size: Texts per inference batch.
        chunk: Texts handed to the model per call (progress is printed after each).
        dimensions: Vector length, used when no text is embedded.

    Returns:
        A ``[len(texts), dim]`` float32 matrix of unit (or zero) vectors.
    """
    rows = sorted(
        (i for i, t in enumerate(texts) if t is not None), key=lambda i: len(texts[i] or "")
    )
    parts: list[Vectors] = []
    for start in range(0, len(rows), chunk):
        batch = [texts[i] or "" for i in rows[start : start + chunk]]
        parts.append(np.asarray(list(model.embed(batch, batch_size=batch_size)), dtype=np.float32))
        print(f"embedded {min(start + chunk, len(rows))}/{len(rows)}", file=sys.stderr)
    width = parts[0].shape[1] if parts else dimensions
    vectors = np.zeros((len(texts), width), dtype=np.float32)
    if rows:
        vectors[rows] = np.concatenate(parts)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return np.asarray(vectors / np.maximum(norms, 1e-12), dtype=np.float32)


def earlier_neighbours(vectors: Vectors, k: int, block: int = 512) -> Neighbours:
    """Find, for every row, the ``k`` most similar rows that come before it.

    Blocked matrix products: memory stays at ``block x n`` similarities.

    Args:
        vectors: Unit vectors in replay order.
        k: Neighbours kept per row.
        block: Rows per matrix product.

    Returns:
        Neighbour rows and similarities, best first.
    """
    n = len(vectors)
    index = np.full((n, k), -1, dtype=np.int32)
    similarity = np.full((n, k), -np.inf, dtype=np.float32)
    for start in range(0, n, block):
        end = min(start + block, n)
        if end == 1:
            continue
        sims = vectors[start:end] @ vectors[:end].T
        own = sims[:, start:end]
        own[np.triu(np.ones(own.shape, dtype=bool))] = -np.inf
        keep = min(k, end)
        top = np.argpartition(-sims, keep - 1, axis=1)[:, :keep]
        top_sims = np.take_along_axis(sims, top, axis=1)
        order = np.argsort(-top_sims, axis=1, kind="stable")
        top = np.take_along_axis(top, order, axis=1)
        top_sims = np.take_along_axis(top_sims, order, axis=1)
        top[np.isneginf(top_sims)] = -1
        index[start:end, :keep] = top
        similarity[start:end, :keep] = top_sims
    return Neighbours(index, similarity)


def replay(
    labels: NDArray[np.int64], eligible: NDArray[np.bool_], neighbours: Neighbours, threshold: float
) -> Replay:
    """Replay the request stream against a cache with one similarity threshold.

    Args:
        labels: Class id of every prompt.
        eligible: Prompts short enough for the semantic cache.
        neighbours: Output of ``earlier_neighbours``.
        threshold: Minimum similarity to serve a cached answer.

    Returns:
        Hits, wrong hits, unresolved lookups and the hit candidates.
    """
    cached = np.zeros(len(labels), dtype=bool)
    candidates: list[Candidate] = []
    wrong = unresolved = 0
    for query in range(len(labels)):
        if not eligible[query]:
            continue
        hit = None
        row_sims = neighbours.similarity[query]
        for slot, row in enumerate(neighbours.index[query]):
            if row < 0 or row_sims[slot] < threshold:
                break
            if cached[row]:
                hit = (int(row), float(row_sims[slot]))
                break
        else:
            unresolved += int(row_sims[-1] >= threshold)
        if hit is None:
            cached[query] = True
            continue
        correct = bool(labels[hit[0]] == labels[query])
        wrong += not correct
        candidates.append(Candidate(query, hit[0], hit[1], correct))
    return Replay(threshold, len(candidates), wrong, unresolved, candidates)


def ceiling(labels: NDArray[np.int64], eligible: NDArray[np.bool_]) -> int:
    """Most hits any cache could get: every eligible prompt but the first of its class.

    Args:
        labels: Class id of every prompt.
        eligible: Prompts short enough for the semantic cache.

    Returns:
        The number of eligible prompts whose class appeared before among eligible prompts.
    """
    kept = labels[eligible]
    return int(len(kept) - len(np.unique(kept)))


def conflicting_labels(prompts: Sequence[str], labels: NDArray[np.int64]) -> tuple[int, int]:
    """Measure label noise: identical prompts filed under different classes.

    A hit between two such prompts is scored wrong although any cache would serve it, so these
    rows put a floor under the measured error rate.

    Args:
        prompts: Prompts in replay order.
        labels: Their class ids.

    Returns:
        Distinct texts that carry more than one class id, and the rows holding them.
    """
    classes: dict[str, set[int]] = {}
    for prompt, label in zip(prompts, labels, strict=True):
        classes.setdefault(prompt.strip(), set()).add(int(label))
    noisy = {text for text, ids in classes.items() if len(ids) > 1}
    return len(noisy), sum(prompt.strip() in noisy for prompt in prompts)


def sample(candidates: Sequence[Candidate], size: int, seed: int = 7) -> list[Candidate]:
    """Pick up to ``size`` candidates, half correct and half wrong (stratified).

    Args:
        candidates: Hits at the verified threshold.
        size: Total sample size.
        seed: Random seed, for a reproducible sample.

    Returns:
        The sample; a stratum smaller than half is taken whole and the other fills the rest.
    """
    rng = random.Random(seed)
    right = [c for c in candidates if c.correct]
    wrong = [c for c in candidates if not c.correct]
    take_wrong = min(len(wrong), max(size // 2, size - len(right)))
    take_right = min(len(right), size - take_wrong)
    return rng.sample(right, take_right) + rng.sample(wrong, take_wrong)


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval of a proportion.

    Args:
        successes: Positive outcomes.
        total: Trials.
        z: Normal quantile.

    Returns:
        Lower and upper bound; ``(0, 1)`` with no trials.
    """
    if total == 0:
        return 0.0, 1.0
    p = successes / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    denominator = 1 + z * z / total
    return (centre - spread) / denominator, (centre + spread) / denominator


async def verify_sample(
    picked: Sequence[Candidate],
    prompts: Sequence[str],
    verifier: HitVerifier,
    sleep: Sleep = asyncio.sleep,
    pause_s: float = 2.0,
    retries: int = 5,
) -> list[bool | None]:
    """Ask the production verifier about each sampled candidate.

    Args:
        picked: Candidates to verify.
        prompts: All prompts, by row.
        verifier: Verifier under test.
        sleep: Async sleep.
        pause_s: Pause after every call (free-tier rate limits).
        retries: Attempts per candidate before giving up.

    Returns:
        One verdict per candidate; None when every attempt failed.
    """
    verdicts: list[bool | None] = []
    for number, candidate in enumerate(picked, 1):
        verdict = None
        for attempt in range(retries):
            try:
                result = await verifier.verify(
                    as_semantic_text(prompts[candidate.cached]),
                    as_semantic_text(prompts[candidate.query]),
                )
            except Exception as exc:
                print(f"verifier retry {attempt + 1}: {exc}", file=sys.stderr)
                await sleep(pause_s * (attempt + 2))
                continue
            verdict = result.same_answer
            await sleep(pause_s)
            break
        verdicts.append(verdict)
        print(f"verified {number}/{len(picked)}", file=sys.stderr)
    return verdicts


def verified_estimate(
    result: Replay, picked: Sequence[Candidate], verdicts: Sequence[bool | None], total: int
) -> dict[str, Any]:
    """Apply the sampled acceptance rates to every candidate at the threshold.

    Args:
        result: Replay at the verified threshold.
        picked: Sampled candidates.
        verdicts: Verifier verdict for each sampled candidate.
        total: Requests in the stream.

    Returns:
        Acceptance rates with 95% intervals and the estimated verified hit and error rates.
    """
    answered = [(c, v) for c, v in zip(picked, verdicts, strict=True) if v is not None]
    stats: dict[str, dict[str, Any]] = {}
    rates: dict[str, float] = {}
    for name, correct in (("correct", True), ("wrong", False)):
        group = [v for c, v in answered if c.correct is correct]
        accepted = sum(group)
        low, high = wilson(accepted, len(group))
        rates[name] = accepted / len(group) if group else 0.0
        stats[name] = {
            "sampled": len(group),
            "accepted": accepted,
            "rate": round(rates[name], 4),
            "ci95": [round(low, 4), round(high, 4)],
        }
    right = result.hits - result.wrong
    hits = right * rates["correct"] + result.wrong * rates["wrong"]
    errors = result.wrong * rates["wrong"]
    return {
        "threshold": result.threshold,
        "failed_calls": len(verdicts) - len(answered),
        "acceptance": stats,
        "hit_rate": round(hits / total, 4) if total else 0.0,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "precision": round((hits - errors) / hits, 4) if hits else 0.0,
    }


def row(result: Replay, total: int) -> dict[str, Any]:
    """Summarise one replay.

    Args:
        result: Replay at one threshold.
        total: Requests in the stream.

    Returns:
        Counts and rates (hit rate and error rate over all requests, precision over hits).
    """
    return {
        "threshold": result.threshold,
        "hits": result.hits,
        "wrong": result.wrong,
        "unresolved": result.unresolved,
        "hit_rate": round(result.hits / total, 4) if total else 0.0,
        "error_rate": round(result.wrong / total, 4) if total else 0.0,
        "precision": round(1 - result.wrong / result.hits, 4) if result.hits else 0.0,
    }


def format_table(rows: Sequence[dict[str, Any]]) -> str:
    """Render sweep rows as a plain-text table.

    Args:
        rows: Output of ``row``.

    Returns:
        One line per threshold.
    """
    lines = ["thr   hit rate  error rate  precision"]
    lines += [
        f"{r['threshold']:.2f}  {r['hit_rate']:8.1%}  {r['error_rate']:10.2%}"
        f"  {r['precision']:9.1%}"
        for r in rows
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class Config:
    """What to evaluate.

    Attributes:
        name: Key of ``BENCHMARKS``.
        limit: Replay only the first prompts; None replays all.
        k: Neighbours kept per prompt.
        max_chars: Longer prompts skip the semantic cache.
        verify_threshold: Threshold of the verifier phase.
        verify: Sample size of the verifier phase (0 skips it).
    """

    name: str
    limit: int | None
    k: int
    max_chars: int
    verify_threshold: float
    verify: int


async def run(
    config: Config,
    prompts: Sequence[str],
    labels: NDArray[np.int64],
    vectors: Vectors,
    embedding_model: str,
    verifier: tuple[HitVerifier, str] | None,
    out_path: Path,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any]:
    """Replay the stream at every threshold, optionally verify a sample, write the report.

    Args:
        config: What to evaluate.
        prompts: Prompts in replay order.
        labels: Their class ids.
        vectors: Their unit embeddings.
        embedding_model: Name recorded in the report.
        verifier: Verifier and its model name, or None to skip the verifier phase.
        out_path: Report file.
        sleep: Async sleep, for the verifier pauses.

    Returns:
        The report.
    """
    started = time.perf_counter()
    eligible = np.array([len(as_semantic_text(p)) <= config.max_chars for p in prompts], dtype=bool)
    neighbours = earlier_neighbours(vectors, config.k)
    thresholds = sorted({*THRESHOLDS, config.verify_threshold})
    replays = {t: replay(labels, eligible, neighbours, t) for t in thresholds}
    total = len(prompts)
    benchmark = BENCHMARKS[config.name]
    report: dict[str, Any] = {
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset": benchmark.repo,
        "description": benchmark.description,
        "requests": total,
        "classes": len(np.unique(labels)),
        "skipped_too_long": int((~eligible).sum()),
        "embedding_model": embedding_model,
        "neighbours_k": config.k,
        "max_hit_rate": round(ceiling(labels, eligible) / total, 4) if total else 0.0,
        "identical_prompts_with_several_classes": dict(
            zip(("texts", "rows"), conflicting_labels(prompts, labels), strict=True)
        ),
        "rows": [row(replays[t], total) for t in thresholds],
    }
    if verifier is not None and config.verify:
        at = replays[config.verify_threshold]
        picked = sample(at.candidates, config.verify)
        verdicts = await verify_sample(picked, prompts, verifier[0], sleep)
        report["verified"] = {"model": verifier[1]} | verified_estimate(at, picked, verdicts, total)
    report["seconds"] = round(time.perf_counter() - started, 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def cached_embeddings(
    path: Path, texts: Sequence[str | None], load_model: Callable[[], EmbeddingModel]
) -> Vectors:
    """Embed the texts once and keep the matrix next to the dataset.

    Args:
        path: ``.npy`` file; reused when it holds one vector per text.
        texts: Texts to embed (None: zero vector, see ``embed_all``).
        load_model: Embedding model factory, called only on a cache miss.

    Returns:
        The unit vectors.
    """
    if path.exists():
        vectors = np.load(path)
        if len(vectors) == len(texts):
            return np.asarray(vectors, dtype=np.float32)
    vectors = embed_all(texts, load_model())
    np.save(path, vectors)
    return vectors


def _load_model(settings: Settings) -> EmbeddingModel:
    """Load the gateway's embedding model.

    Args:
        settings: Gateway settings (model id and weights directory).

    Returns:
        The fastembed model.
    """
    from fastembed import TextEmbedding

    model: EmbeddingModel = TextEmbedding(
        settings.embedding_model, cache_dir=settings.embedding_cache_dir
    )
    return model


async def _main_async(args: argparse.Namespace) -> None:
    """Download, embed, replay, print the sweep.

    Args:
        args: Parsed command line.
    """
    settings = Settings()
    config = Config(
        args.dataset,
        args.limit,
        args.k,
        settings.semantic_max_chars,
        args.verify_threshold or settings.semantic_min_similarity,
        args.verify,
    )
    benchmark = BENCHMARKS[config.name]
    data = download(benchmark, CACHE_DIR / f"sembenchmark_{config.name}.parquet")
    prompts, labels = load(data, config.limit)
    slug = settings.embedding_model.replace("/", "_")
    vectors = cached_embeddings(
        CACHE_DIR / f"sembenchmark_{config.name}_{slug}.npy",
        [text if len(text := as_semantic_text(p)) <= config.max_chars else None for p in prompts],
        lambda: _load_model(settings),
    )
    out = args.out or RESULTS / f"sembenchmark_{config.name}.json"
    async with httpx.AsyncClient(timeout=settings.provider_timeout_s) as client:
        verifier = None
        if config.verify:
            key = settings.provider_api_key
            provider = OpenAICompatibleProvider(
                settings.provider_name,
                settings.provider_base_url,
                key.get_secret_value() if key else None,
                client,
            )
            model = settings.semantic_verifier_model
            verifier = (LlmHitVerifier(provider, model), model)
        report = await run(
            config, prompts, labels, vectors, settings.embedding_model, verifier, out
        )
    print(format_table(report["rows"]))
    print(f"max possible hit rate: {report['max_hit_rate']:.1%}")
    if "verified" in report:
        print(f"verified: {json.dumps(report['verified'])}")
    print(f"Report: {out}")


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Replay a vCache SemBenchmark dataset.")
    parser.add_argument("--dataset", choices=sorted(BENCHMARKS), default="lmarena")
    parser.add_argument("--limit", type=int, default=None, help="replay only the first prompts")
    parser.add_argument("--k", type=int, default=64, help="neighbours kept per prompt")
    parser.add_argument("--verify", type=int, default=0, help="verifier sample size (provider)")
    parser.add_argument("--verify-threshold", type=float, default=None)
    parser.add_argument("--out", type=Path, default=None)
    asyncio.run(_main_async(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
