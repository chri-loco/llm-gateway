"""Usage record: one row of the ledger per gateway request."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.cache import CacheKind

CacheStatus = Literal["bypass", "hit", "miss"]


class RequestContext(BaseModel):
    """Who is calling and why, taken from the request headers.

    Attributes:
        request_id: Unique id, also returned to the client as ``X-Request-ID``.
        tenant: Team or app the cost is attributed to.
        feature: Product feature inside the tenant.
        prompt_version: Version of the prompt template, if the client sends one.
        key_id: Virtual key used, when authentication is on.
    """

    model_config = ConfigDict(frozen=True)

    request_id: str = Field(min_length=1)
    tenant: str = Field(min_length=1, max_length=128)
    feature: str = Field(min_length=1, max_length=128)
    prompt_version: str | None = Field(default=None, max_length=64)
    key_id: int | None = None


class UsageRecord(BaseModel):
    """Everything the gateway records about one request.

    Attributes:
        request_id: Same id as ``RequestContext.request_id``.
        created_at: When the request started (UTC).
        tenant: Cost attribution: team or app.
        feature: Cost attribution: feature.
        prompt_version: Prompt template version, if any.
        provider: Provider that served the request.
        model: Model requested by the client.
        status_code: HTTP status returned to the client.
        prompt_tokens: Input tokens billed.
        completion_tokens: Output tokens billed.
        cost_usd: Cost at list price; None if the model has no known price. Zero on cache hits.
        latency_ms: Time spent waiting for the provider, or for the cache on a hit.
        cache_status: ``hit``, ``miss``, or ``bypass`` (not cacheable, disabled, or opted out).
        cache_kind: ``exact`` or ``semantic`` on hits, else None.
        cache_similarity: Cosine similarity of a semantic hit (1.0 for exact hits), else None.
        tokens_saved: Tokens of the cached answer that the provider did not have to produce again.
        cost_saved_usd: List-price cost of those tokens; None if the model has no known price.
        verifier_tokens: Tokens spent verifying a semantic candidate (hit or rejected).
        verifier_cost_usd: Their list-price cost; None if no verification ran or no known price.
        served_model: Model that actually answered (differs from ``model`` after a fallback);
            None on cache hits.
        attempts: Provider calls made, retries and fallbacks included; 0 on cache hits.
        fallback: True if a fallback target answered.
        key_id: Virtual key used, when authentication is on.
        pii_entities: Distinct PII values masked in the request before it left the gateway.
        cascade_tier: ``small`` or ``large`` when the model cascade answered (``model: auto``).
        cascade_reason: Rule or gate verdict behind the tier (see ``domain.cascade``).
        escalated: True if a small-tier answer was rejected and the large tier answered.
        escalation_tokens: Tokens of that rejected small-tier answer.
        escalation_cost_usd: Their list-price cost; None without escalation or known price.
    """

    model_config = ConfigDict(frozen=True)

    request_id: str
    created_at: datetime
    tenant: str
    feature: str
    prompt_version: str | None
    provider: str
    model: str
    status_code: int
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    cost_usd: Decimal | None
    latency_ms: float = Field(ge=0)
    cache_status: CacheStatus = "bypass"
    cache_kind: CacheKind | None = None
    cache_similarity: float | None = None
    tokens_saved: int = Field(default=0, ge=0)
    cost_saved_usd: Decimal | None = None
    verifier_tokens: int = Field(default=0, ge=0)
    verifier_cost_usd: Decimal | None = None
    served_model: str | None = None
    attempts: int = Field(default=0, ge=0)
    fallback: bool = False
    key_id: int | None = None
    pii_entities: int = Field(default=0, ge=0)
    cascade_tier: str | None = None
    cascade_reason: str | None = None
    escalated: bool = False
    escalation_tokens: int = Field(default=0, ge=0)
    escalation_cost_usd: Decimal | None = None
