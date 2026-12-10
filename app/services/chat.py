"""Chat-completion use case: PII masking, cache lookup, provider call, pricing, usage record.

With PII masking on, the request is masked first, so the cache, the semantic verifier and the
provider all see placeholders only; the answer is unmasked just before it goes back to the client.
Two requests that differ only in their PII values therefore share a cache entry, which is safe:
the provider never saw the values, so its answer cannot depend on them.
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.domain.cache import (
    CacheHit,
    SemanticEntry,
    Verification,
    cache_scope,
    exact_key,
    is_cacheable,
    is_storable,
    semantic_text,
)
from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage
from app.domain.pii import PiiVault, mask_request, unmask_body
from app.domain.ports import ChatProvider, Embedder, HitVerifier, PiiMasker, ResponseCache
from app.domain.pricing import DEFAULT_PRICES, ModelPrice, cost_usd
from app.domain.usage import CacheStatus, RequestContext, UsageRecord

logger = logging.getLogger(__name__)

CACHE_PROVIDER = "cache"
"""``provider`` value recorded for requests answered from the cache."""


class ChatOutcome(BaseModel):
    """Result of one chat completion through the gateway.

    Attributes:
        status_code: HTTP status for the client.
        body: OpenAI-format response or error.
        record: Usage record to send to the sinks.
    """

    model_config = ConfigDict(frozen=True)

    status_code: int
    body: dict[str, Any]
    record: UsageRecord


@dataclass(frozen=True)
class SemanticCacheConfig:
    """How the semantic cache is used.

    Attributes:
        embedder: Turns the request text into a vector.
        verifier: Confirms a candidate before it is served; similarity alone is not enough.
        min_similarity: Cosine similarity needed to become a candidate.
        max_chars: Longer request texts skip the semantic cache: the embedding model truncates
            its input, so long conversations differing only at the end would look identical.
    """

    embedder: Embedder
    verifier: HitVerifier
    min_similarity: float
    max_chars: int


@dataclass(frozen=True)
class _Lookup:
    """Outcome of a cache lookup.

    Attributes:
        scope: Cache scope of the request.
        key: Exact key of the request.
        hit: The cached answer, if found (and verified, for semantic hits).
        semantic: Request embedding and text, reused when storing; None when not computed.
        verification: Verifier verdict on a semantic candidate, if one ran.
    """

    scope: str
    key: str
    hit: CacheHit | None
    semantic: SemanticEntry | None = None
    verification: Verification | None = None


class ChatService:
    """Serve chat completions: cache first, then the provider."""

    def __init__(
        self,
        provider: ChatProvider,
        clock: Callable[[], datetime],
        timer: Callable[[], float] = time.perf_counter,
        prices: Mapping[str, ModelPrice] = DEFAULT_PRICES,
        cache: ResponseCache | None = None,
        semantic: SemanticCacheConfig | None = None,
        pii_masking: bool = False,
        pii_vault: Callable[[], PiiMasker] = PiiVault,
    ) -> None:
        """Wire the service.

        Args:
            provider: Provider that serves every cache miss.
            clock: Returns the current UTC time, for ``created_at``.
            timer: Monotonic seconds, for latency measurement.
            prices: Price table used for cost attribution.
            cache: Response cache; None disables caching.
            semantic: Semantic lookup settings; None limits the cache to exact matches.
            pii_masking: Mask PII in requests before they leave the gateway.
            pii_vault: Creates the masking vault of one request (Python or native engine).
        """
        self._provider = provider
        self._clock = clock
        self._timer = timer
        self._prices = prices
        self._cache = cache
        self._semantic = semantic
        self._pii_masking = pii_masking
        self._pii_vault = pii_vault

    async def complete(
        self, request: ChatCompletionRequest, ctx: RequestContext, use_cache: bool = True
    ) -> ChatOutcome:
        """Answer from the cache when possible, else from the provider; never raises.

        Args:
            request: Validated client request.
            ctx: Caller identity and attribution.
            use_cache: False when the client opted out (``X-LLMGW-Cache: bypass``).

        Returns:
            The status and body for the client, plus the usage record.
        """
        if not self._pii_masking:
            return await self._complete(request, ctx, use_cache)
        vault = self._pii_vault()
        outcome = await self._complete(mask_request(request, vault), ctx, use_cache)
        if not vault.entities:
            return outcome
        return outcome.model_copy(
            update={
                "body": unmask_body(outcome.body, vault),
                "record": outcome.record.model_copy(update={"pii_entities": vault.entities}),
            }
        )

    async def _complete(
        self, request: ChatCompletionRequest, ctx: RequestContext, use_cache: bool
    ) -> ChatOutcome:
        """Serve an (already masked) request from the cache or the provider.

        Args:
            request: Request as the provider will see it.
            ctx: Caller identity and attribution.
            use_cache: Whether the cache may be read and written.

        Returns:
            The status and body, plus the usage record.
        """
        created_at = self._clock()
        started = self._timer()
        if self._cache is None or not use_cache or not is_cacheable(request):
            reply = await self._provider.complete(request)
            return self._provider_outcome(request, ctx, created_at, started, reply, "bypass")

        lookup = await self._lookup(self._cache, request, ctx)
        if lookup.hit is not None:
            return self._hit_outcome(
                request, ctx, created_at, started, lookup.hit, lookup.verification
            )

        reply = await self._provider.complete(request)
        # A fallback answer comes from a different (usually weaker) model: serve it, never cache it.
        if is_storable(reply.status_code, reply.body) and not reply.fallback:
            await self._store(self._cache, lookup, reply.body)
        return self._provider_outcome(
            request, ctx, created_at, started, reply, "miss", lookup.verification
        )

    async def _lookup(
        self, cache: ResponseCache, request: ChatCompletionRequest, ctx: RequestContext
    ) -> _Lookup:
        """Look the request up exactly, then by similarity plus verification.

        Cache, embedding and verifier errors count as misses: the request then goes to the
        provider, which is always safe.

        Args:
            cache: The response cache.
            request: Client request.
            ctx: Caller identity; the tenant and prompt version scope the cache.

        Returns:
            The scope, key, hit (if any), and the embedding and verdict computed on the way.
        """
        scope = cache_scope(request, ctx.tenant, ctx.prompt_version)
        key = exact_key(scope, request)
        try:
            hit = await cache.get_exact(key)
        except Exception:
            logger.warning("exact cache lookup failed", exc_info=True)
            hit = None
        if hit is not None or self._semantic is None:
            return _Lookup(scope, key, hit)

        semantic = self._semantic
        text = semantic_text(request)
        if len(text) > semantic.max_chars:
            return _Lookup(scope, key, None)
        try:
            vector = await semantic.embedder.embed(text)
        except Exception:
            logger.warning("embedding failed", exc_info=True)
            return _Lookup(scope, key, None)
        entry = SemanticEntry(vector=list(vector), text=text)
        try:
            candidate = await cache.find_similar(scope, vector, semantic.min_similarity)
        except Exception:
            logger.warning("semantic cache lookup failed", exc_info=True)
            candidate = None
        if candidate is None or candidate.cached_text is None:
            return _Lookup(scope, key, None, entry)
        try:
            verification = await semantic.verifier.verify(candidate.cached_text, text)
        except Exception:
            logger.warning("semantic candidate verification failed", exc_info=True)
            return _Lookup(scope, key, None, entry)
        hit = candidate if verification.same_answer else None
        return _Lookup(scope, key, hit, entry, verification)

    @staticmethod
    async def _store(cache: ResponseCache, lookup: _Lookup, body: dict[str, Any]) -> None:
        """Store a fresh answer; failures are logged, the client still gets the answer.

        Args:
            cache: The response cache.
            lookup: Scope, key and semantic entry from the lookup.
            body: Provider answer.
        """
        try:
            await cache.store(lookup.key, lookup.scope, body, lookup.semantic)
        except Exception:
            logger.warning("cache store failed", exc_info=True)

    def _elapsed_ms(self, started: float) -> float:
        """Milliseconds since ``started``, never negative.

        Args:
            started: Timer value at the start of the request.

        Returns:
            Elapsed milliseconds.
        """
        return max(0.0, (self._timer() - started) * 1000)

    def _verifier_fields(self, verification: Verification | None) -> dict[str, Any]:
        """Usage-record fields for the verifier call, if one ran.

        Args:
            verification: Verdict, or None.

        Returns:
            ``verifier_tokens`` and ``verifier_cost_usd``, or an empty dict.
        """
        if verification is None:
            return {}
        return {
            "verifier_tokens": verification.usage.total_tokens,
            "verifier_cost_usd": cost_usd(verification.model, verification.usage, self._prices),
        }

    def _cascade_fields(self, reply: ProviderReply) -> dict[str, Any]:
        """Usage-record fields describing the model cascade, if it ran.

        Args:
            reply: Provider reply.

        Returns:
            Tier, reason and, after an escalation, the rejected small answer's tokens and cost.
        """
        trace = reply.cascade
        if trace is None:
            return {}
        fields: dict[str, Any] = {
            "cascade_tier": trace.tier,
            "cascade_reason": trace.reason,
            "escalated": trace.escalated,
        }
        if trace.escalated:
            model = trace.discarded_model or ""
            fields["escalation_tokens"] = trace.discarded_usage.total_tokens
            fields["escalation_cost_usd"] = cost_usd(model, trace.discarded_usage, self._prices)
        return fields

    def _provider_outcome(
        self,
        request: ChatCompletionRequest,
        ctx: RequestContext,
        created_at: datetime,
        started: float,
        reply: ProviderReply,
        cache_status: CacheStatus,
        verification: Verification | None = None,
    ) -> ChatOutcome:
        """Build the outcome of a request served by the provider.

        Args:
            request: Client request.
            ctx: Caller identity.
            created_at: Request start time.
            started: Timer value at the start.
            reply: Provider reply.
            cache_status: ``miss`` or ``bypass``.
            verification: Verdict on a rejected semantic candidate, if one ran.

        Returns:
            The provider's answer and its usage record.
        """
        record = UsageRecord(
            request_id=ctx.request_id,
            created_at=created_at,
            tenant=ctx.tenant,
            feature=ctx.feature,
            prompt_version=ctx.prompt_version,
            key_id=ctx.key_id,
            provider=reply.provider,
            model=request.model,
            status_code=reply.status_code,
            prompt_tokens=reply.usage.prompt_tokens,
            completion_tokens=reply.usage.completion_tokens,
            cost_usd=cost_usd(reply.served_model or request.model, reply.usage, self._prices),
            latency_ms=self._elapsed_ms(started),
            cache_status=cache_status,
            served_model=reply.served_model or request.model,
            attempts=reply.attempts,
            fallback=reply.fallback,
            **self._verifier_fields(verification),
            **self._cascade_fields(reply),
        )
        return ChatOutcome(status_code=reply.status_code, body=reply.body, record=record)

    def _hit_outcome(
        self,
        request: ChatCompletionRequest,
        ctx: RequestContext,
        created_at: datetime,
        started: float,
        hit: CacheHit,
        verification: Verification | None,
    ) -> ChatOutcome:
        """Build the outcome of a cache hit: only the verifier billed, the cached usage saved.

        Args:
            request: Client request.
            ctx: Caller identity.
            created_at: Request start time.
            started: Timer value at the start.
            hit: The cached answer.
            verification: Verdict that accepted a semantic hit; None for exact hits.

        Returns:
            The cached answer and its usage record.
        """
        saved = TokenUsage.from_response(hit.body)
        record = UsageRecord(
            request_id=ctx.request_id,
            created_at=created_at,
            tenant=ctx.tenant,
            feature=ctx.feature,
            prompt_version=ctx.prompt_version,
            key_id=ctx.key_id,
            provider=CACHE_PROVIDER,
            model=request.model,
            status_code=200,
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=Decimal(0),
            latency_ms=self._elapsed_ms(started),
            cache_status="hit",
            cache_kind=hit.kind,
            cache_similarity=hit.similarity,
            tokens_saved=saved.total_tokens,
            cost_saved_usd=cost_usd(request.model, saved, self._prices),
            **self._verifier_fields(verification),
        )
        return ChatOutcome(status_code=200, body=hit.body, record=record)
