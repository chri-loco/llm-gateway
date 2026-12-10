"""Ports: interfaces the services need, implemented in ``app/infra``."""

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from app.domain.cache import CacheHit, SemanticEntry, Verification
from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.domain.resilience import Target
from app.domain.usage import UsageRecord


@runtime_checkable
class ChatProvider(Protocol):
    """An LLM provider that serves OpenAI-format chat completions."""

    @property
    def name(self) -> str:
        """Short provider name used in records and metrics, e.g. ``groq``."""
        ...

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Send one non-streaming chat completion.

        Implementations never raise for HTTP or network failures: they return a reply with
        the status code and an OpenAI-format error body.

        Args:
            request: The validated client request.
        """
        ...


@runtime_checkable
class Embedder(Protocol):
    """Turns text into a unit-length vector for the semantic cache."""

    @property
    def dimensions(self) -> int:
        """Length of the vectors produced."""
        ...

    async def embed(self, text: str) -> Sequence[float]:
        """Embed one text.

        Args:
            text: Text to embed.
        """
        ...


@runtime_checkable
class ResponseCache(Protocol):
    """Stores provider answers, looked up exactly or by similarity within a scope."""

    async def get_exact(self, key: str) -> CacheHit | None:
        """Return the answer stored under ``key``, if any.

        Args:
            key: Result of ``domain.cache.exact_key``.
        """
        ...

    async def find_similar(
        self, scope: str, vector: Sequence[float], min_similarity: float
    ) -> CacheHit | None:
        """Return the most similar answer of the same scope above ``min_similarity``, if any.

        Args:
            scope: Result of ``domain.cache.cache_scope``.
            vector: Embedding of the request.
            min_similarity: Cosine similarity threshold.
        """
        ...

    async def store(
        self, key: str, scope: str, body: dict[str, Any], semantic: SemanticEntry | None
    ) -> None:
        """Store an answer for exact lookups and, when ``semantic`` is given, semantic lookups.

        Args:
            key: Exact key.
            scope: Scope of the request.
            body: Provider response to replay.
            semantic: Embedding and text of the request, or None to skip the semantic index.
        """
        ...


@runtime_checkable
class HitVerifier(Protocol):
    """Decides whether a semantic candidate's answer is also right for the new request."""

    async def verify(self, cached_text: str, text: str) -> Verification:
        """Compare the request that produced the cached answer with the new one.

        Args:
            cached_text: ``semantic_text`` of the cached request.
            text: ``semantic_text`` of the new request.
        """
        ...


@runtime_checkable
class UsageSink(Protocol):
    """A destination for usage records: database ledger, metrics..."""

    async def record(self, record: UsageRecord) -> None:
        """Persist or export one usage record.

        Args:
            record: The record to store.
        """
        ...


@runtime_checkable
class ResilienceEvents(Protocol):
    """Receives what the router does, for metrics; must be fast and never raise."""

    def attempt(self, target: Target, status_code: int) -> None:
        """One provider call finished.

        Args:
            target: Provider and model called.
            status_code: Status of the reply.
        """
        ...

    def fallback(self, source: Target, destination: Target) -> None:
        """The router gave up on ``source`` and moves on to ``destination``.

        Args:
            source: Target that failed or was skipped.
            destination: Next target.
        """
        ...
