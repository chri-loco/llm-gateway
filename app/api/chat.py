"""``POST /v1/chat/completions``: OpenAI-compatible entry point of the gateway."""

import uuid
from collections.abc import Sequence
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from fastapi.responses import JSONResponse
from opentelemetry import trace

from app.api.deps import authorize, get_chat_service, get_usage_sinks
from app.domain.chat import ChatCompletionRequest, openai_error
from app.domain.ports import UsageSink
from app.domain.usage import RequestContext, UsageRecord
from app.services.access import AccessGrant
from app.services.chat import ChatService
from app.services.usage import record_usage

router = APIRouter()


def cache_headers(record: UsageRecord) -> dict[str, str]:
    """Describe how the request used the cache, for the client.

    Args:
        record: Usage record of the request.

    Returns:
        ``X-LLMGW-Cache`` (``hit-exact``, ``hit-semantic``, ``miss`` or ``bypass``) and, on
        semantic hits, ``X-LLMGW-Cache-Similarity``.
    """
    if record.cache_status != "hit":
        return {"X-LLMGW-Cache": record.cache_status}
    headers = {"X-LLMGW-Cache": f"hit-{record.cache_kind}"}
    if record.cache_kind == "semantic" and record.cache_similarity is not None:
        headers["X-LLMGW-Cache-Similarity"] = f"{record.cache_similarity:.4f}"
    return headers


def routing_headers(record: UsageRecord) -> dict[str, str]:
    """Describe which target answered, for the client (nothing on cache hits).

    Args:
        record: Usage record of the request.

    Returns:
        ``X-LLMGW-Served-By`` (``provider:model``), ``X-LLMGW-Attempts`` and, after a fallback,
        ``X-LLMGW-Fallback: true``; empty when no provider was called.
    """
    if record.attempts == 0 or record.served_model is None:
        return {}
    headers = {
        "X-LLMGW-Served-By": f"{record.provider}:{record.served_model}",
        "X-LLMGW-Attempts": str(record.attempts),
    }
    if record.fallback:
        headers["X-LLMGW-Fallback"] = "true"
    return headers


def cascade_headers(record: UsageRecord) -> dict[str, str]:
    """Describe what the model cascade did, for the client (nothing when it did not run).

    Args:
        record: Usage record of the request.

    Returns:
        ``X-LLMGW-Cascade`` (``small``, ``large`` or ``escalated``) and ``X-LLMGW-Cascade-Reason``.
    """
    if record.cascade_tier is None:
        return {}
    tier = "escalated" if record.escalated else record.cascade_tier
    return {"X-LLMGW-Cascade": tier, "X-LLMGW-Cascade-Reason": record.cascade_reason or ""}


@router.post("/v1/chat/completions", tags=["openai"])
async def chat_completions(
    request: ChatCompletionRequest,
    background: BackgroundTasks,
    service: Annotated[ChatService, Depends(get_chat_service)],
    sinks: Annotated[Sequence[UsageSink], Depends(get_usage_sinks)],
    grant: Annotated[AccessGrant | None, Depends(authorize)],
    x_llmgw_tenant: Annotated[str, Header(min_length=1, max_length=128)] = "anonymous",
    x_llmgw_feature: Annotated[str, Header(min_length=1, max_length=128)] = "unknown",
    x_llmgw_prompt_version: Annotated[str | None, Header(max_length=64)] = None,
    x_llmgw_cache: Annotated[Literal["bypass"] | None, Header()] = None,
) -> JSONResponse:
    """Answer a chat completion from the cache or the provider and record its usage.

    With authentication on, the virtual key (``Authorization: Bearer``) is checked first and its
    tenant is billed; ``X-LLMGW-Tenant`` is then ignored. Otherwise attribution comes from optional
    headers: ``X-LLMGW-Tenant``, ``X-LLMGW-Feature``, ``X-LLMGW-Prompt-Version``;
    ``X-LLMGW-Cache: bypass`` skips the cache. The usage record is queued after the response
    and written in batches (``BufferedUsageSink``).

    Args:
        request: OpenAI chat-completion body.
        background: Runs the usage sinks after the response.
        service: Chat use case.
        sinks: Usage destinations.
        grant: Authenticated caller and rate-limit headers; None when auth is off.
        x_llmgw_tenant: Team or app to attribute the cost to (ignored when auth is on).
        x_llmgw_feature: Feature to attribute the cost to.
        x_llmgw_prompt_version: Prompt template version.
        x_llmgw_cache: ``bypass`` to neither read nor write the cache.

    Returns:
        The status and body, with ``X-Request-ID``, ``X-LLMGW-Cache``, routing, cascade and
        rate-limit headers.
    """
    request_id = uuid.uuid4().hex
    headers = {"X-Request-ID": request_id}
    if grant is not None:
        headers |= grant.headers
    if request.stream:
        body = openai_error(
            "stream=true is not supported yet; send stream=false",
            "invalid_request_error",
            "stream_unsupported",
        )
        return JSONResponse(body, status_code=400, headers=headers)

    ctx = RequestContext(
        request_id=request_id,
        tenant=grant.principal.tenant if grant is not None else x_llmgw_tenant,
        feature=x_llmgw_feature,
        prompt_version=x_llmgw_prompt_version,
        key_id=grant.principal.key_id if grant is not None else None,
    )
    outcome = await service.complete(request, ctx, use_cache=x_llmgw_cache is None)
    record = outcome.record
    headers |= cache_headers(record) | routing_headers(record) | cascade_headers(record)

    span = trace.get_current_span()
    span.set_attribute("llmgw.request_id", record.request_id)
    span.set_attribute("llmgw.tenant", record.tenant)
    span.set_attribute("llmgw.feature", record.feature)
    span.set_attribute("llmgw.provider", record.provider)
    span.set_attribute("llmgw.model", record.model)
    span.set_attribute("llmgw.tokens.prompt", record.prompt_tokens)
    span.set_attribute("llmgw.tokens.completion", record.completion_tokens)
    if record.cost_usd is not None:
        span.set_attribute("llmgw.cost_usd", float(record.cost_usd))
    span.set_attribute("llmgw.attempts", record.attempts)
    span.set_attribute("llmgw.fallback", record.fallback)
    if record.served_model is not None:
        span.set_attribute("llmgw.served_model", record.served_model)
    span.set_attribute("llmgw.cache.status", record.cache_status)
    if record.cache_kind is not None:
        span.set_attribute("llmgw.cache.kind", record.cache_kind)
    if record.cache_similarity is not None:
        span.set_attribute("llmgw.cache.similarity", record.cache_similarity)
    span.set_attribute("llmgw.cache.tokens_saved", record.tokens_saved)
    if record.verifier_tokens:
        span.set_attribute("llmgw.cache.verifier_tokens", record.verifier_tokens)
    if record.key_id is not None:
        span.set_attribute("llmgw.key_id", record.key_id)
    span.set_attribute("llmgw.pii.entities", record.pii_entities)
    if record.cascade_tier is not None:
        span.set_attribute("llmgw.cascade.tier", record.cascade_tier)
        span.set_attribute("llmgw.cascade.reason", record.cascade_reason or "")
        span.set_attribute("llmgw.cascade.escalated", record.escalated)

    background.add_task(record_usage, sinks, record)
    return JSONResponse(outcome.body, status_code=outcome.status_code, headers=headers)
