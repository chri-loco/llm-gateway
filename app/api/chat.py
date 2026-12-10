"""``POST /v1/chat/completions``: OpenAI-compatible entry point of the gateway."""

import uuid
from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header
from fastapi.responses import JSONResponse
from opentelemetry import trace

from app.api.deps import get_chat_service, get_usage_sinks
from app.domain.chat import ChatCompletionRequest, openai_error
from app.domain.ports import UsageSink
from app.domain.usage import RequestContext
from app.services.chat import ChatService
from app.services.usage import record_usage

router = APIRouter()


@router.post("/v1/chat/completions", tags=["openai"])
async def chat_completions(
    request: ChatCompletionRequest,
    background: BackgroundTasks,
    service: Annotated[ChatService, Depends(get_chat_service)],
    sinks: Annotated[Sequence[UsageSink], Depends(get_usage_sinks)],
    x_llmgw_tenant: Annotated[str, Header(min_length=1, max_length=128)] = "anonymous",
    x_llmgw_feature: Annotated[str, Header(min_length=1, max_length=128)] = "unknown",
    x_llmgw_prompt_version: Annotated[str | None, Header(max_length=64)] = None,
) -> JSONResponse:
    """Forward a chat completion to the provider and record its usage.

    Attribution comes from optional headers: ``X-LLMGW-Tenant``, ``X-LLMGW-Feature``,
    ``X-LLMGW-Prompt-Version``. The usage record is written after the response is sent.

    Args:
        request: OpenAI chat-completion body.
        background: Runs the usage sinks after the response.
        service: Chat use case.
        sinks: Usage destinations.
        x_llmgw_tenant: Team or app to attribute the cost to.
        x_llmgw_feature: Feature to attribute the cost to.
        x_llmgw_prompt_version: Prompt template version.

    Returns:
        The provider's status and body, with an ``X-Request-ID`` header.
    """
    request_id = uuid.uuid4().hex
    headers = {"X-Request-ID": request_id}
    if request.stream:
        body = openai_error(
            "stream=true is not supported yet; send stream=false",
            "invalid_request_error",
            "stream_unsupported",
        )
        return JSONResponse(body, status_code=400, headers=headers)

    ctx = RequestContext(
        request_id=request_id,
        tenant=x_llmgw_tenant,
        feature=x_llmgw_feature,
        prompt_version=x_llmgw_prompt_version,
    )
    outcome = await service.complete(request, ctx)
    record = outcome.record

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

    background.add_task(record_usage, sinks, record)
    return JSONResponse(outcome.body, status_code=outcome.status_code, headers=headers)
