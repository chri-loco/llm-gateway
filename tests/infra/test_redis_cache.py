import uuid

import numpy as np
import pytest
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.config import Settings
from app.domain.cache import SemanticEntry
from app.infra import redis_cache
from app.infra.redis_cache import RedisResponseCache, _first_document, knn_query, to_vector_bytes

DIMS = 4


def _unit(*values):
    v = np.asarray(values, dtype=np.float32)
    return (v / np.linalg.norm(v)).tolist()


def test_vector_bytes_are_little_endian_float32():
    raw = to_vector_bytes([1.0, -2.5])

    assert len(raw) == 8
    assert np.frombuffer(raw, dtype="<f4").tolist() == [1.0, -2.5]


def test_knn_query_filters_by_scope():
    assert knn_query("ab12") == "(@scope:{ab12})=>[KNN 1 @vector $vec AS distance]"


@pytest.mark.parametrize("scope", ["", "AB12", "ab 12", "x} | @scope:{*"])
def test_knn_query_rejects_non_hex_scope(scope):
    with pytest.raises(ValueError):
        knn_query(scope)


def test_first_document_parsing_resp3():
    assert _first_document({b"results": [], b"total_results": 0}) is None
    reply = {b"results": [{b"id": b"k", b"extra_attributes": {b"body": b"{}"}}]}
    assert _first_document(reply) == {b"body": b"{}"}


def test_first_document_parsing_resp2():
    assert _first_document([0]) is None
    assert _first_document([]) is None
    reply = [1, b"llmgw:sem:k", [b"body", b"{}", b"distance", b"0.1"]]
    assert _first_document(reply) == {b"body": b"{}", b"distance": b"0.1"}


class FakeRedis:
    def __init__(self, error=None):
        self.error = error

    async def execute_command(self, *args):
        if self.error:
            raise self.error
        return b"OK"


async def test_ensure_index_tolerates_existing_index_only():
    assert await RedisResponseCache(FakeRedis(), DIMS, 60).ensure_index() is True
    exists = ResponseError("Index already exists")
    assert await RedisResponseCache(FakeRedis(exists), DIMS, 60).ensure_index() is False
    with pytest.raises(ResponseError):
        await RedisResponseCache(FakeRedis(ResponseError("boom")), DIMS, 60).ensure_index()


# --- integration: real Redis Stack ----------------------------------------------------------


@pytest.fixture
async def cache(monkeypatch):
    settings = Settings()
    client = Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password.get_secret_value() or None,
    )
    suffix = uuid.uuid4().hex[:8]
    # Isolate each test run: its own prefixes and index.
    monkeypatch.setattr(redis_cache, "EXACT_PREFIX", f"test:{suffix}:exact:")
    monkeypatch.setattr(redis_cache, "SEMANTIC_PREFIX", f"test:{suffix}:sem:")
    monkeypatch.setattr(redis_cache, "INDEX_NAME", f"test-{suffix}")
    cache = RedisResponseCache(client, DIMS, ttl_s=60)
    await cache.ensure_index()
    yield cache, client
    await client.execute_command("FT.DROPINDEX", f"test-{suffix}", "DD")
    async for key in client.scan_iter(match=f"test:{suffix}:*"):
        await client.delete(key)
    await client.aclose()


@pytest.mark.integration
async def test_exact_roundtrip_with_ttl(cache):
    cache, client = cache
    body = {"id": "c1", "choices": [{"message": {"content": "hi"}}]}

    assert await cache.get_exact("k1") is None
    await cache.store("k1", "aa", body, None)

    hit = await cache.get_exact("k1")
    assert hit.kind == "exact"
    assert hit.body == body
    assert 0 < await client.ttl(redis_cache.EXACT_PREFIX + "k1") <= 60


@pytest.mark.integration
async def test_semantic_hit_only_within_scope_and_above_threshold(cache):
    cache, _ = cache
    await cache.store(
        "k1", "aa", {"answer": "A"}, SemanticEntry(vector=_unit(1, 0, 0, 0), text="qa")
    )
    await cache.store(
        "k2", "bb", {"answer": "B"}, SemanticEntry(vector=_unit(1, 0, 0, 0), text="qb")
    )

    hit = await cache.find_similar("aa", _unit(1, 0.1, 0, 0), min_similarity=0.9)
    assert hit.kind == "semantic"
    assert hit.body == {"answer": "A"}
    assert hit.cached_text == "qa"
    assert hit.similarity == pytest.approx(0.995, abs=1e-3)

    assert await cache.find_similar("aa", _unit(0, 1, 0, 0), min_similarity=0.9) is None
    assert await cache.find_similar("cc", _unit(1, 0, 0, 0), min_similarity=0.5) is None


@pytest.mark.integration
async def test_ensure_index_is_idempotent(cache):
    cache, _ = cache

    assert await cache.ensure_index() is False


@pytest.mark.integration
async def test_semantic_entry_without_text_has_no_cached_text(cache):
    cache, client = cache
    await client.hset(
        redis_cache.SEMANTIC_PREFIX + "old",
        mapping={"scope": "aa", "vector": to_vector_bytes(_unit(1, 0, 0, 0)), "body": "{}"},
    )

    hit = await cache.find_similar("aa", _unit(1, 0, 0, 0), min_similarity=0.9)

    assert hit.cached_text is None
