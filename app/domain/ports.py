"""Ports: interfaces the services need, implemented in ``app/infra``."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from app.domain.access import ApiKey, Tenant
from app.domain.cache import CacheHit, SemanticEntry, Verification
from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.domain.ratelimit import RateDecision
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
class TargetedProvider(ChatProvider, Protocol):
    """A ``ChatProvider`` that can also serve a request on a chosen ``provider:model``."""

    async def complete_on(self, target: Target, request: ChatCompletionRequest) -> ProviderReply:
        """Serve the request on ``target`` (and its fallbacks).

        Args:
            target: Provider and model to use; replaces ``request.model``.
            request: Client request.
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
class BatchUsageSink(UsageSink, Protocol):
    """A usage sink that can also store many records in one round trip."""

    async def record_many(self, records: Sequence[UsageRecord]) -> None:
        """Persist or export several records at once.

        Args:
            records: The records to store.
        """
        ...


@runtime_checkable
class PiiMasker(Protocol):
    """Reversible PII masking for one request (``PiiVault`` in Python, or the native engine)."""

    @property
    def entities(self) -> int:
        """Distinct values masked so far.

        Returns:
            The number of placeholders handed out.
        """
        ...

    def mask(self, text: str) -> str:
        """Replace every detected value with its placeholder.

        Args:
            text: Original text.

        Returns:
            The masked text.
        """
        ...

    def unmask(self, text: str) -> str:
        """Put the original values back.

        Args:
            text: Text containing placeholders.

        Returns:
            The text with known placeholders replaced by their values.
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


@runtime_checkable
class KeyStore(Protocol):
    """Virtual keys and tenants (stored hashed; the plaintext key never reaches the store)."""

    async def find_key(self, key_hash: str) -> tuple[ApiKey, Tenant] | None:
        """Look a key up by hash, revoked keys included.

        Args:
            key_hash: ``domain.access.hash_key`` of the presented key.
        """
        ...

    async def create_key(
        self,
        tenant: str,
        name: str,
        prefix: str,
        key_hash: str,
        rpm_limit: int | None,
        created_at: datetime,
    ) -> ApiKey:
        """Store a new key, creating its tenant (without budget) if needed.

        Args:
            tenant: Tenant billed for the key.
            name: Human label.
            prefix: Display prefix of the key.
            key_hash: Hash of the key.
            rpm_limit: Per-key requests per minute; None for the gateway default.
            created_at: Creation time.
        """
        ...

    async def list_keys(self, tenant: str | None) -> list[ApiKey]:
        """List keys, newest first.

        Args:
            tenant: Only this tenant's keys; None for all.
        """
        ...

    async def revoke_key(self, key_id: int, revoked_at: datetime) -> ApiKey | None:
        """Revoke a key (idempotent: an already revoked key keeps its first revocation time).

        Args:
            key_id: Key to revoke.
            revoked_at: Revocation time.
        """
        ...

    async def get_tenant(self, name: str) -> Tenant | None:
        """Return a tenant, if it exists.

        Args:
            name: Tenant name.
        """
        ...

    async def set_budget(self, tenant: str, monthly_budget_usd: Decimal | None) -> Tenant:
        """Create or update a tenant's monthly budget.

        Args:
            tenant: Tenant name.
            monthly_budget_usd: New budget; None removes the cap.
        """
        ...


@runtime_checkable
class RateLimiter(Protocol):
    """Shared request counters, atomic across gateway instances."""

    async def take(self, key: str, rpm: int) -> RateDecision:
        """Take one request from a key's bucket.

        Args:
            key: Bucket id (the virtual key id).
            rpm: Requests per minute allowed.
        """
        ...


@runtime_checkable
class SpendStore(Protocol):
    """Running spend per tenant and budget period."""

    async def spent(self, tenant: str, period: str) -> Decimal:
        """Spending of a tenant in a period, at list price.

        Args:
            tenant: Tenant name.
            period: ``YYYY-MM``.
        """
        ...


@runtime_checkable
class AccessEvents(Protocol):
    """Receives refused requests, for metrics; must be fast and never raise."""

    def denied(self, code: str, tenant: str | None) -> None:
        """A request was refused before reaching a provider.

        Args:
            code: OpenAI error code, e.g. ``rate_limit_exceeded``.
            tenant: Tenant of the key, or None when the key was not recognised.
        """
        ...
