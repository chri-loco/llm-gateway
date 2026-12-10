"""Usage record: one row of the ledger per gateway request."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CacheStatus = Literal["bypass", "hit", "miss"]


class RequestContext(BaseModel):
    """Who is calling and why, taken from the request headers.

    Attributes:
        request_id: Unique id, also returned to the client as ``X-Request-ID``.
        tenant: Team or app the cost is attributed to.
        feature: Product feature inside the tenant.
        prompt_version: Version of the prompt template, if the client sends one.
    """

    model_config = ConfigDict(frozen=True)

    request_id: str = Field(min_length=1)
    tenant: str = Field(min_length=1, max_length=128)
    feature: str = Field(min_length=1, max_length=128)
    prompt_version: str | None = Field(default=None, max_length=64)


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
        cost_usd: Cost at list price; None if the model has no known price.
        latency_ms: Time spent waiting for the provider.
        cache_status: ``bypass`` until the cache exists (M2).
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
