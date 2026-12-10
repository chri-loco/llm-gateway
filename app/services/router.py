"""Provider router: retries, circuit breakers and fallback across targets, as one ``ChatProvider``.

For each request the router walks the target chain (the requested model on the primary provider,
then the configured fallbacks). On each target it retries retryable failures with backoff and
jitter, within a time budget, and stops early when the target's breaker opens. A success, or a
non-retryable error (the request itself is wrong), is returned at once. When every target fails,
the last failure is returned; when every breaker is open, a 503.
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence

from app.domain.chat import ChatCompletionRequest, ProviderReply, openai_error
from app.domain.ports import ChatProvider, ResilienceEvents
from app.domain.resilience import (
    BreakerState,
    CircuitBreaker,
    RetryPolicy,
    Target,
    backoff_delay,
    fallback_chain,
    is_retryable,
)

MAX_BREAKERS = 1024
"""Upper bound of the breaker registry: model names come from clients, so it must stay bounded."""


class _NoEvents:
    """Default ``ResilienceEvents`` that ignores everything."""

    def attempt(self, target: Target, status_code: int) -> None:
        """Ignore an attempt.

        Args:
            target: Target called.
            status_code: Reply status.
        """

    def fallback(self, source: Target, destination: Target) -> None:
        """Ignore a fallback.

        Args:
            source: Target given up.
            destination: Next target.
        """


class ProviderRouter:
    """``ChatProvider`` that spreads one request over several targets, resiliently."""

    def __init__(
        self,
        providers: Mapping[str, ChatProvider],
        primary: str,
        fallbacks: Mapping[str, Sequence[str]],
        policy: RetryPolicy,
        breaker_factory: Callable[[], CircuitBreaker] = CircuitBreaker,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
        events: ResilienceEvents | None = None,
    ) -> None:
        """Wire the router.

        Args:
            providers: Provider name → provider.
            primary: Provider that serves the requested model first.
            fallbacks: Requested model → ``provider:model`` alternatives, in order.
            policy: Retry policy, applied per target.
            breaker_factory: Creates the breaker of a target the first time it is used.
            clock: Monotonic seconds.
            sleep: Async sleep (injected in tests).
            rand: Uniform random in [0, 1), for jitter.
            events: Metrics receiver.

        Raises:
            ValueError: If the primary or a fallback names an unknown provider.
        """
        unknown = {primary} - set(providers)
        for specs in fallbacks.values():
            unknown |= {Target.parse(s).provider for s in specs} - set(providers)
        if unknown:
            msg = f"unknown provider(s) in routing config: {sorted(unknown)}"
            raise ValueError(msg)
        self._providers = providers
        self._primary = primary
        self._fallbacks = fallbacks
        self._policy = policy
        self._breaker_factory = breaker_factory
        self._breakers: dict[str, CircuitBreaker] = {}
        self._clock = clock
        self._sleep = sleep
        self._rand = rand
        self._events: ResilienceEvents = events or _NoEvents()

    @property
    def name(self) -> str:
        """Name of the primary provider (replies carry the provider that actually answered).

        Returns:
            The primary provider name.
        """
        return self._primary

    def breaker_states(self) -> dict[str, BreakerState]:
        """State of every breaker created so far.

        Returns:
            ``provider:model`` → state.
        """
        now = self._clock()
        return {key: breaker.state(now) for key, breaker in self._breakers.items()}

    def _breaker(self, target: Target) -> CircuitBreaker:
        """Get or create the breaker of a target.

        Args:
            target: The target.

        Returns:
            Its breaker.
        """
        breaker = self._breakers.get(target.key)
        if breaker is None:
            if len(self._breakers) >= MAX_BREAKERS:
                self._evict()
            breaker = self._breakers[target.key] = self._breaker_factory()
        return breaker

    def _evict(self) -> None:
        """Drop the oldest closed breaker (it holds no state worth keeping), else the oldest."""
        now = self._clock()
        victim = next(
            (k for k, b in self._breakers.items() if b.state(now) is BreakerState.CLOSED),
            next(iter(self._breakers)),
        )
        del self._breakers[victim]

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Serve the requested model on the primary provider, then its fallbacks.

        Args:
            request: Client request.

        Returns:
            The reply, with ``served_model``, ``attempts`` and ``fallback`` filled in.
        """
        return await self.complete_on(Target(provider=self._primary, model=request.model), request)

    async def complete_on(self, target: Target, request: ChatCompletionRequest) -> ProviderReply:
        """Serve the request on a given target first, then on the fallbacks of its model.

        Used by the cascade, whose tiers may live on any configured provider.

        Args:
            target: First target to try; ``request.model`` is replaced by its model.
            request: Client request.

        Returns:
            The reply, with ``served_model``, ``attempts`` and ``fallback`` filled in.

        Raises:
            ValueError: If the target names an unknown provider.
        """
        if target.provider not in self._providers:
            msg = f"unknown provider {target.provider!r}"
            raise ValueError(msg)
        started = self._clock()
        chain = fallback_chain(target.provider, target.model, self._fallbacks)
        attempts = 0
        last: ProviderReply | None = None
        last_target = chain[0]
        for index, target in enumerate(chain):
            if index > 0:
                self._events.fallback(chain[index - 1], target)
            breaker = self._breaker(target)
            if not breaker.allow(self._clock()):
                continue
            routed = request
            if target.model != request.model:
                routed = request.model_copy(update={"model": target.model})
            reply, calls = await self._try_target(target, breaker, routed, started)
            attempts += calls
            if reply.ok or not is_retryable(reply.status_code):
                return self._finish(reply, target, attempts, fallback=index > 0)
            last, last_target = reply, target
        if last is None:
            body = openai_error(
                "all providers are unavailable (circuit open); retry later",
                "upstream_error",
                "circuit_open",
            )
            last = ProviderReply(provider=self._primary, status_code=503, body=body)
        return self._finish(last, last_target, attempts, fallback=last_target != chain[0])

    async def _try_target(
        self,
        target: Target,
        breaker: CircuitBreaker,
        request: ChatCompletionRequest,
        started: float,
    ) -> tuple[ProviderReply, int]:
        """Call one target, retrying retryable failures while policy, budget and breaker allow.

        Args:
            target: The target.
            breaker: Its breaker (one call has already been allowed).
            request: Request with the target's model.
            started: Clock value when the client request began.

        Returns:
            The last reply and the number of calls made.
        """
        provider = self._providers[target.provider]
        calls = 0
        while True:
            reply = await provider.complete(request)
            calls += 1
            self._events.attempt(target, reply.status_code)
            if reply.ok or not is_retryable(reply.status_code):
                breaker.record_success()
                return reply, calls
            breaker.record_failure(self._clock())
            if calls >= self._policy.max_attempts:
                return reply, calls
            delay = backoff_delay(calls, self._policy, self._rand, reply.retry_after_s)
            elapsed = self._clock() - started
            if delay is None or elapsed + delay > self._policy.budget_s:
                return reply, calls
            if not breaker.allow(self._clock()):
                return reply, calls
            await self._sleep(delay)

    @staticmethod
    def _finish(
        reply: ProviderReply, target: Target, attempts: int, fallback: bool
    ) -> ProviderReply:
        """Stamp routing information on the reply.

        Args:
            reply: Reply to return.
            target: Target that produced it.
            attempts: Provider calls made in total.
            fallback: Whether the target is a fallback.

        Returns:
            A copy of the reply with routing fields set.
        """
        return reply.model_copy(
            update={"served_model": target.model, "attempts": attempts, "fallback": fallback}
        )
