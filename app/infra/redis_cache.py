"""Response cache on Redis Stack: exact keys plus a RediSearch vector index for semantic lookups.

Layout:

- ``llmgw:exact:<key>``: JSON response, with TTL.
- ``llmgw:sem:<key>``: hash with ``scope`` (TAG), ``vector`` (FLOAT32 bytes), ``text`` (the
  request text, for verification) and ``body`` (JSON), with TTL, indexed by ``llmgw-semantic``
  (HNSW, cosine).

Semantic search is a KNN-1 query **filtered by scope**, so only requests with the same tenant,
model and parameters are ever compared.
"""

import json
from collections.abc import Sequence
from typing import Any

import numpy as np
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.domain.cache import CacheHit, SemanticEntry

EXACT_PREFIX = "llmgw:exact:"
SEMANTIC_PREFIX = "llmgw:sem:"
INDEX_NAME = "llmgw-semantic"


def to_vector_bytes(vector: Sequence[float]) -> bytes:
    """Pack a vector as little-endian FLOAT32, the format RediSearch expects.

    Args:
        vector: The embedding.

    Returns:
        Raw bytes, 4 per dimension.
    """
    return np.asarray(vector, dtype="<f4").tobytes()


def knn_query(scope: str) -> str:
    """Build the RediSearch query: nearest neighbour among entries of one scope.

    Args:
        scope: Hex scope digest (only ``[0-9a-f]``, so it needs no TAG escaping).

    Returns:
        The query string, with the vector passed as the ``$vec`` parameter.

    Raises:
        ValueError: If the scope is not a hex digest (would break or inject into the query).
    """
    if not scope or any(c not in "0123456789abcdef" for c in scope):
        raise ValueError("scope must be a lowercase hex digest")
    return f"(@scope:{{{scope}}})=>[KNN 1 @vector $vec AS distance]"


class RedisResponseCache:
    """``ResponseCache`` on Redis Stack."""

    def __init__(self, redis: Redis, dimensions: int, ttl_s: int) -> None:
        """Bind the cache to a Redis connection.

        Args:
            redis: Async client (``decode_responses=False``: vectors are binary).
            dimensions: Embedding length, fixed in the index schema.
            ttl_s: Time to live of every entry, in seconds.
        """
        self._redis = redis
        self._dimensions = dimensions
        self._ttl_s = ttl_s

    async def ensure_index(self) -> bool:
        """Create the vector index if it does not exist yet.

        Returns:
            True if the index was created, False if it already existed.

        Raises:
            ResponseError: For Redis errors other than "index already exists".
        """
        try:
            await self._redis.execute_command(  # type: ignore[no-untyped-call]
                "FT.CREATE", INDEX_NAME, "ON", "HASH", "PREFIX", "1", SEMANTIC_PREFIX,
                "SCHEMA",
                "scope", "TAG",
                "vector", "VECTOR", "HNSW", "6",
                "TYPE", "FLOAT32", "DIM", str(self._dimensions), "DISTANCE_METRIC", "COSINE",
            )  # fmt: skip
        except ResponseError as exc:
            if "already exists" in str(exc).lower():
                return False
            raise
        return True

    async def get_exact(self, key: str) -> CacheHit | None:
        """Return the answer stored under ``key``, if any.

        Args:
            key: Exact key.

        Returns:
            An exact hit, or None.
        """
        raw = await self._redis.get(EXACT_PREFIX + key)
        if raw is None:
            return None
        return CacheHit(kind="exact", body=json.loads(raw), similarity=1.0)

    async def find_similar(
        self, scope: str, vector: Sequence[float], min_similarity: float
    ) -> CacheHit | None:
        """Return the nearest answer of the same scope if similar enough (a candidate to verify).

        Args:
            scope: Scope digest.
            vector: Unit-length embedding of the request.
            min_similarity: Cosine similarity threshold (1 - cosine distance).

        Returns:
            A semantic hit carrying the cached request text, or None.
        """
        result = await self._redis.execute_command(  # type: ignore[no-untyped-call]
            "FT.SEARCH", INDEX_NAME, knn_query(scope),
            "PARAMS", "2", "vec", to_vector_bytes(vector),
            "SORTBY", "distance", "RETURN", "3", "body", "text", "distance",
            "LIMIT", "0", "1", "DIALECT", "2",
        )  # fmt: skip
        fields = _first_document(result)
        if fields is None:
            return None
        similarity = 1.0 - float(fields[b"distance"])
        if similarity < min_similarity:
            return None
        similarity = max(-1.0, min(1.0, similarity))
        text = fields.get(b"text")
        return CacheHit(
            kind="semantic",
            body=json.loads(fields[b"body"]),
            similarity=similarity,
            cached_text=text.decode() if text is not None else None,
        )

    async def store(
        self, key: str, scope: str, body: dict[str, Any], semantic: SemanticEntry | None
    ) -> None:
        """Store an answer under its exact key and, with ``semantic``, in the semantic index.

        Args:
            key: Exact key.
            scope: Scope digest.
            body: Provider response.
            semantic: Embedding and request text, or None to skip the semantic index.
        """
        payload = json.dumps(body, separators=(",", ":"))
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.set(EXACT_PREFIX + key, payload, ex=self._ttl_s)
            if semantic is not None:
                sem_key = SEMANTIC_PREFIX + key
                mapping = {
                    "scope": scope,
                    "vector": to_vector_bytes(semantic.vector),
                    "text": semantic.text,
                    "body": payload,
                }
                pipe.hset(sem_key, mapping=mapping)  # type: ignore[arg-type]
                pipe.expire(sem_key, self._ttl_s)
            await pipe.execute()


def _first_document(result: Any) -> dict[bytes, bytes] | None:
    """Extract the fields of the first document of an ``FT.SEARCH`` reply.

    redis-py 8 speaks RESP3 by default (a map), older setups RESP2 (a flat list), so both
    shapes are accepted.

    Args:
        result: RESP3 ``{b"results": [{b"extra_attributes": {...}}, ...], ...}`` or
            RESP2 ``[total, doc_id, [field, value, ...], ...]``.

    Returns:
        The first document's fields, or None if there are no results.
    """
    if isinstance(result, dict):
        docs = result.get(b"results") or []
        if not docs:
            return None
        fields: dict[bytes, bytes] = docs[0].get(b"extra_attributes") or {}
        return fields
    if not result or int(result[0]) == 0 or len(result) < 3:
        return None
    flat = result[2]
    return {flat[i]: flat[i + 1] for i in range(0, len(flat), 2)}
