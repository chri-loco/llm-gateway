import asyncio

import numpy as np
import pytest

from app.config import Settings
from app.infra.embeddings import FastEmbedEmbedder


class FakeModel:
    def __init__(self, vector):
        self.vector = vector
        self.calls = []

    def embed(self, documents):
        self.calls.append(documents)
        yield np.asarray(self.vector, dtype=np.float32)


def _embedder(vector, dims=3):
    loads = []
    model = FakeModel(vector)

    def loader(name, cache_dir):
        loads.append((name, cache_dir))
        return model

    return FastEmbedEmbedder("fake-model", dims, "/data/cache", loader), loads, model


async def test_embed_normalises_and_loads_model_once():
    embedder, loads, model = _embedder([3.0, 4.0, 0.0])

    first = await embedder.embed("a")
    await embedder.embed("b")

    assert first == pytest.approx([0.6, 0.8, 0.0])
    assert loads == [("fake-model", "/data/cache")]
    assert model.calls == [["a"], ["b"]]
    assert embedder.dimensions == 3


async def test_concurrent_first_calls_load_the_model_once():
    embedder, loads, _ = _embedder([1.0, 0.0, 0.0])

    await asyncio.gather(*(embedder.embed(str(i)) for i in range(5)))

    assert len(loads) == 1


async def test_zero_vector_is_returned_unchanged():
    embedder, _, _ = _embedder([0.0, 0.0, 0.0])

    assert await embedder.embed("x") == [0.0, 0.0, 0.0]


async def test_wrong_dimensions_raise():
    embedder, _, _ = _embedder([1.0, 0.0], dims=3)

    with pytest.raises(ValueError, match="expected 3 dimensions"):
        await embedder.embed("x")


async def test_warm_up_loads_and_runs_once():
    embedder, loads, model = _embedder([1.0, 0.0, 0.0])

    await embedder.warm_up()

    assert len(loads) == 1
    assert model.calls == [["warm up"]]


@pytest.mark.integration
async def test_real_model_separates_paraphrases_from_different_questions():
    settings = Settings()
    embedder = FastEmbedEmbedder(
        settings.embedding_model, settings.embedding_dimensions, settings.embedding_cache_dir
    )

    a = np.asarray(await embedder.embed("user: What is the capital of France?"))
    b = np.asarray(await embedder.embed("user: Which city is the capital of France?"))
    c = np.asarray(await embedder.embed("user: How do I bake sourdough bread?"))

    assert len(a) == settings.embedding_dimensions
    assert float(np.linalg.norm(a)) == pytest.approx(1.0, abs=1e-5)
    assert float(a @ b) > float(a @ c)
