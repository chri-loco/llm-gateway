"""Chat-completion use case: call the provider, measure it, price it, describe it as a record."""

import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.domain.chat import ChatCompletionRequest
from app.domain.ports import ChatProvider
from app.domain.pricing import DEFAULT_PRICES, ModelPrice, cost_usd
from app.domain.usage import RequestContext, UsageRecord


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


class ChatService:
    """Serve chat completions through one provider (pass-through, no cache yet)."""

    def __init__(
        self,
        provider: ChatProvider,
        clock: Callable[[], datetime],
        timer: Callable[[], float] = time.perf_counter,
        prices: Mapping[str, ModelPrice] = DEFAULT_PRICES,
    ) -> None:
        """Wire the service.

        Args:
            provider: Provider that serves every request.
            clock: Returns the current UTC time, for ``created_at``.
            timer: Monotonic seconds, for latency measurement.
            prices: Price table used for cost attribution.
        """
        self._provider = provider
        self._clock = clock
        self._timer = timer
        self._prices = prices

    async def complete(self, request: ChatCompletionRequest, ctx: RequestContext) -> ChatOutcome:
        """Forward the request and build the usage record, for successes and failures alike.

        Args:
            request: Validated client request.
            ctx: Caller identity and attribution.

        Returns:
            The provider's status and body, plus the usage record.
        """
        created_at = self._clock()
        started = self._timer()
        reply = await self._provider.complete(request)
        latency_ms = max(0.0, (self._timer() - started) * 1000)
        record = UsageRecord(
            request_id=ctx.request_id,
            created_at=created_at,
            tenant=ctx.tenant,
            feature=ctx.feature,
            prompt_version=ctx.prompt_version,
            provider=reply.provider,
            model=request.model,
            status_code=reply.status_code,
            prompt_tokens=reply.usage.prompt_tokens,
            completion_tokens=reply.usage.completion_tokens,
            cost_usd=cost_usd(request.model, reply.usage, self._prices),
            latency_ms=latency_ms,
        )
        return ChatOutcome(status_code=reply.status_code, body=reply.body, record=record)
