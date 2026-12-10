# Response cache (exact + verified semantic)

A repeated or equivalent request is answered from Redis instead of the provider: no tokens billed,
answer in milliseconds instead of seconds. Two layers, tried in order:

1. **Exact**: same scope and byte-identical messages → stored answer.
2. **Semantic**: same scope, a cached request whose embedding is close enough **and** a small LLM
   confirms that the cached answer is also correct for the new request.

Embedding similarity alone is not a safe reason to reuse an answer. The evaluation below shows
"Convert 10 kilometers to miles" and "Convert 10 miles to kilometers" at 0.995 cosine similarity,
"return an item after 30 days" vs "within 30 days" at 0.986. No threshold separates them from real
paraphrases, so every semantic candidate goes through a verifier before it is served.

## Flow (`app/services/chat.py`)

```text
request ── not cacheable / X-LLMGW-Cache: bypass ─────────────────────────► provider   (bypass)
   │
   ├─ exact key in Redis? ───────────────────────────────────── yes ──────► cached     (hit-exact)
   │
   ├─ semantic text > LLMGW_SEMANTIC_MAX_CHARS? ─ yes ─► provider, store exact only     (miss)
   │
   ├─ embed (local, ~8 ms) → KNN-1 in the same scope ≥ LLMGW_SEMANTIC_MIN_SIMILARITY?
   │        no ──► provider, store exact + semantic                                    (miss)
   │
   └─ verifier (gpt-oss-20b): same correct answer?
            YES ─► cached                                                         (hit-semantic)
            NO / error ─► provider, store exact + semantic                             (miss)
```

- **Never fails a request.** Redis, embedding and verifier errors are logged (`WARNING`, without the
  prompt) and the request goes to the provider: a miss is always safe, a wrong answer is not.
- **Only good answers are stored** (`is_storable`): 2xx, at least one choice, no choice cut by
  `finish_reason: length`. Errors and truncated answers are never replayed.
- **Bypass** when the request is not cacheable (`stream`, `n > 1`) or the client sends
  `X-LLMGW-Cache: bypass` (neither read nor written). Any other header value is a 400.
- The response carries `X-LLMGW-Cache: hit-exact | hit-semantic | miss | bypass`, plus
  `X-LLMGW-Cache-Similarity` on semantic hits.

## Keys and scope (`app/domain/cache.py`)

| Function | Logic |
|---|---|
| `cache_scope(request, tenant, prompt_version)` | SHA-256 of canonical JSON of the tenant, prompt version, model and **every** generation parameter (temperature, tools, response format, max tokens, unknown extras...). Left out: `messages` and fields that never change the answer (`stream`, `stream_options`, `user`, `metadata`). Two requests can share an answer only within one scope, so a tenant never receives another tenant's answer (invariant) and an answer generated at `temperature=1` is never served for `temperature=0`. |
| `exact_key(scope, request)` | SHA-256 of the scope plus the messages. |
| `semantic_text(request)` | `role: content` lines; non-text content (images, tool calls) as canonical JSON. This is what gets embedded and verified, so the system prompt and the whole conversation count, not only the last message. |
| `is_cacheable`, `is_storable` | The rules above. |
| `CacheHit`, `SemanticEntry`, `Verification` | Value objects: a hit (kind, body, similarity, cached request text), what the semantic index stores (vector + text), and a verifier verdict with the tokens it cost. |

The ports (`app/domain/ports.py`) are `ResponseCache`, `Embedder` and `HitVerifier`; the service
never sees Redis, fastembed or the verifier prompt.

## Storage (`app/infra/redis_cache.py`)

`RedisResponseCache` on Redis Stack:

- `llmgw:exact:<key>` → JSON answer, `SET ... EX ttl`.
- `llmgw:sem:<key>` → hash `scope` (TAG), `vector` (FLOAT32 bytes), `text`, `body`, with the same TTL,
  indexed by `llmgw-semantic` (HNSW, cosine). `ensure_index` creates it at startup and is idempotent.
- `find_similar` runs `FT.SEARCH` with `(@scope:{<scope>})=>[KNN 1 @vector $vec AS distance]`:
  the scope filter runs **inside** the vector search, so a tenant's request is only ever compared with
  the same tenant's entries. The scope is validated as lowercase hex before it enters the query, so it
  cannot inject query syntax. Similarity = 1 − cosine distance.
- Replies are parsed in both RESP3 (redis-py 8 default, a map) and RESP2 (a flat list).
- Both entries are written in one pipeline; TTL (`LLMGW_CACHE_TTL_S`) bounds staleness and memory.

Stored data includes the request text (needed to verify later candidates) and the answer, for at
most the TTL. Redis is password-protected and bound to `127.0.0.1` locally.

## Embeddings (`app/infra/embeddings.py`)

`FastEmbedEmbedder`: fastembed (ONNX Runtime, CPU) with `BAAI/bge-small-en-v1.5`, 384 dimensions,
67 MB, about 8 ms per request on a 2-core laptop CPU, no GPU and no API cost. The model is loaded
lazily once (an `asyncio.Lock` prevents concurrent loads), inference runs in a worker thread so the
event loop is never blocked, and vectors are L2-normalised so the dot product is the cosine. The
gateway warms it up at startup (first run downloads the weights to `LLMGW_EMBEDDING_CACHE_DIR`).
The model truncates input at 512 tokens, so requests longer than `LLMGW_SEMANTIC_MAX_CHARS` skip
the semantic layer: two long conversations that differ only at the end would otherwise look identical.

## Verifier (`app/infra/llm_verifier.py`)

`LlmHitVerifier` asks a small model, at `temperature=0` and `reasoning_effort=low`, whether one
correct answer to the cached question is also a correct and complete answer to the new one, stating
that differences in numbers, units, direction, negation, entities or scope mean NO, and expects one
word. Anything other than YES or NO, or a provider error, raises `VerifierError` and the candidate
is rejected. It runs on the same provider as normal traffic but on a different model, which on
Groq's free tier has its own quota. Its tokens and list-price cost are recorded on the request
(`verifier_tokens`, `verifier_cost_usd`) whether it accepts or rejects, so the ledger shows what
the semantic layer costs, next to what it saves (`tokens_saved`, `cost_saved_usd`).

## Wiring and configuration

`app/main.py` (`_create_cache`) builds the Redis client, the index, the embedder and the verifier.
If Redis or the model is unavailable at startup the gateway still starts, with the exact cache only
or none, and logs why. Variables: `LLMGW_CACHE_*`, `LLMGW_SEMANTIC_*`, `LLMGW_EMBEDDING_*`,
`LLMGW_REDIS_*` in [configuration.md](../configuration.md).

## Evaluation (`scripts/eval_semantic_cache.py`)

`evals/semantic_cache_pairs.jsonl` holds 60 hand-labeled pairs: a question whose answer is cached
and a new question. 30 are paraphrases (same answer) and 30 are near-misses (different answer),
labelled by how they differ: entity, number, negation, direction, antonym, attribute, scope, intent.

```bash
uv run python scripts/eval_semantic_cache.py         # similarity sweep only (local, free)
uv run python scripts/eval_semantic_cache.py --llm   # + production verifier + LLM judge
```

For each similarity threshold from 0.80 to 0.99 the script counts **candidates** (verifier calls),
**hits** on servable pairs and **false hits** on unservable ones, in two modes: similarity only, and
verified (the gateway's real policy). Truth comes from the human labels and, with `--llm`, from an
LLM judge: `gpt-oss-20b` answers the cached question, then `gpt-oss-120b` judges whether that
answer is correct for the new question. The chosen threshold has zero false hits, the most hits,
and, on ties, the fewest verifier calls. Results: `evals/results/semantic_cache.json`.

### Results (2026-12-10, `bge-small-en-v1.5`, verifier `gpt-oss-20b`, judge `gpt-oss-120b`)

Hit rate on servable pairs / false-hit rate on unservable pairs. Truth from the LLM judge
(31 servable, 29 unservable; the judge agrees with the human labels on 98% of pairs):

| threshold | similarity only | verified (gateway policy) | verifier calls |
|---|---|---|---|
| 0.80 | 100% / 83% | 94% / **0%** | 55 / 60 |
| 0.86 | 100% / 48% | **94% / 0%** ← default | 45 / 60 |
| 0.90 | 90% / 31% | 84% / 0% | 37 / 60 |
| 0.95 | 48% / 10% | 42% / 0% | 18 / 60 |
| 0.99 | 3% / 3% | 3% / 0% | 2 / 60 |

- **Similarity alone is never safe**: no threshold reaches zero false hits; at 0.99 only one
  paraphrase in 31 still hits and the km→miles / miles→km pair still passes.
- **With the verifier, no threshold produces a false hit**, so the threshold only trades hit rate
  against verifier calls. 0.86 is the highest threshold that keeps the best hit rate (94% by the
  judge, 97% by the labels); below it nothing more is gained.
- **Verifier cost**: p50 373 ms, p95 480 ms, about 200 tokens (≈ $0.00004 at list price) per
  candidate, against 1-3 s and the full answer's tokens for a large-model call.
- The verifier errs on the safe side: it rejected one true paraphrase ("cancel my subscription" vs
  "steps to cancel my subscription", a lost hit), and it rejected "after 30 days" vs "within 30 days",
  which the judge accepted only because that generated answer happened to cover both cases.
- Tried and discarded: a Quora-duplicate cross-encoder (`cross-encoder/quora-distilroberta-base`,
  ONNX, 21 ms/pair) as a local verifier. It scored obvious paraphrases near 0 and the km/miles swap
  at 0.98, worse than the embedding alone.

Caveat: 60 short single-turn questions is a small, hand-made set; it measures the policy's failure
modes (near-misses), not the hit rate of real traffic, which depends on how repetitive it is.
