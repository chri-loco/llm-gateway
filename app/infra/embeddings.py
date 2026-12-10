"""Local text embeddings with fastembed (ONNX on CPU): no API calls, no per-token cost."""

import asyncio
from collections.abc import Callable, Sequence
from typing import Any, Protocol

import numpy as np


class _EmbeddingModel(Protocol):
    """The subset of ``fastembed.TextEmbedding`` used here."""

    def embed(self, documents: list[str]) -> Any:
        """Embed documents.

        Args:
            documents: Texts to embed.
        """
        ...


def _load_fastembed(model_name: str, cache_dir: str) -> _EmbeddingModel:
    """Load a fastembed model, downloading it into ``cache_dir`` on first use.

    Args:
        model_name: fastembed model id, e.g. ``BAAI/bge-small-en-v1.5``.
        cache_dir: Directory for the ONNX weights.

    Returns:
        The loaded model.
    """
    from fastembed import TextEmbedding  # heavy import (onnxruntime): only when actually used

    model: _EmbeddingModel = TextEmbedding(model_name, cache_dir=cache_dir)
    return model


class FastEmbedEmbedder:
    """``Embedder`` backed by fastembed; the model is loaded lazily on the first call.

    Inference runs in a worker thread so the event loop keeps serving other requests.
    Vectors are L2-normalised, so cosine similarity is a dot product.
    """

    def __init__(
        self,
        model_name: str,
        dimensions: int,
        cache_dir: str,
        loader: Callable[[str, str], _EmbeddingModel] = _load_fastembed,
    ) -> None:
        """Configure the embedder without loading the model yet.

        Args:
            model_name: fastembed model id.
            dimensions: Vector length the model produces (must match the Redis index).
            cache_dir: Where the model weights are stored (keep it on the data disk).
            loader: Model factory, injectable for tests.
        """
        self._model_name = model_name
        self._dimensions = dimensions
        self._cache_dir = cache_dir
        self._loader = loader
        self._model: _EmbeddingModel | None = None
        self._lock = asyncio.Lock()

    @property
    def dimensions(self) -> int:
        """Vector length.

        Returns:
            The configured number of dimensions.
        """
        return self._dimensions

    async def _get_model(self) -> _EmbeddingModel:
        """Load the model once, even under concurrent first calls.

        Returns:
            The loaded model.
        """
        async with self._lock:
            if self._model is None:
                self._model = await asyncio.to_thread(
                    self._loader, self._model_name, self._cache_dir
                )
        return self._model

    async def warm_up(self) -> None:
        """Load the model and run one inference, so the first real request is not slow."""
        await self.embed("warm up")

    async def embed(self, text: str) -> Sequence[float]:
        """Embed one text.

        Args:
            text: Text to embed.

        Returns:
            A unit-length vector of ``dimensions`` floats.

        Raises:
            ValueError: If the model returns a vector of the wrong length.
        """
        model = await self._get_model()

        def _run() -> list[float]:
            """Run inference synchronously in the worker thread.

            Returns:
                The normalised vector.
            """
            vector = np.asarray(next(iter(model.embed([text]))), dtype=np.float32)
            norm = float(np.linalg.norm(vector))
            normalised: list[float] = (vector / norm if norm > 0 else vector).tolist()
            return normalised

        vector = await asyncio.to_thread(_run)
        if len(vector) != self._dimensions:
            raise ValueError(f"expected {self._dimensions} dimensions, got {len(vector)}")
        return vector
