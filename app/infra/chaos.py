"""``ChaosProvider``: wraps a real provider and injects the failures set in ``ChaosControl``.

Only wired when ``LLMGW_CHAOS_ENABLED`` is true. Injected failures look exactly like the real
ones the provider client produces (OpenAI-format errors, same status codes), so retries, breakers,
fallbacks, metrics and the ledger react to them as they would to a real outage.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable

from app.domain.chaos import ChaosControl, ChaosMode
from app.domain.chat import ChatCompletionRequest, ProviderReply, openai_error
from app.domain.ports import ChatProvider


class ChaosProvider:
    """``ChatProvider`` decorator that may fail on purpose."""

    def __init__(
        self,
        inner: ChatProvider,
        control: ChaosControl,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        """Wrap a provider.

        Args:
            inner: The real provider.
            control: Shared chaos settings.
            sleep: Async sleep, for injected latency.
            rand: Uniform random in [0, 1), for ``failure_rate``.
        """
        self._inner = inner
        self._control = control
        self._sleep = sleep
        self._rand = rand

    @property
    def name(self) -> str:
        """Name of the wrapped provider.

        Returns:
            The provider name.
        """
        return self._inner.name

    def _error(
        self, status: int, message: str, retry_after_s: float | None = None
    ) -> ProviderReply:
        """Build an injected error reply.

        Args:
            status: HTTP status.
            message: Error message (says it is injected).
            retry_after_s: ``Retry-After`` to carry, if any.

        Returns:
            The reply.
        """
        body = openai_error(message, "upstream_error", code=f"provider_{self.name}")
        return ProviderReply(
            provider=self.name, status_code=status, body=body, retry_after_s=retry_after_s
        )

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Call the real provider unless the chaos setting says to fail this call.

        Args:
            request: Client request.

        Returns:
            The real reply, or an injected failure.
        """
        setting = self._control.get(self.name)
        if not setting.applies_to(request.model) or self._rand() >= setting.failure_rate:
            return await self._inner.complete(request)
        delay_s = setting.latency_ms / 1000
        match setting.mode:
            case ChaosMode.DOWN:
                return self._error(503, f"chaos: provider '{self.name}' is down")
            case ChaosMode.RATE_LIMIT:
                return self._error(
                    429, f"chaos: provider '{self.name}' rate limited", setting.retry_after_s
                )
            case ChaosMode.TIMEOUT:
                await self._sleep(delay_s)
                return self._error(504, f"chaos: provider '{self.name}' timed out")
            case _:  # LATENCY
                await self._sleep(delay_s)
                return await self._inner.complete(request)
