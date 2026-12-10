"""Model cascade use case: rules, then the small tier, then the large tier if the gate says so.

``CascadeProvider`` is a ``ChatProvider`` placed between ``ChatService`` and the router, so the
cache sits in front of it (a cached ``auto`` answer costs nothing, whichever tier produced it) and
each tier still gets retries, breakers and fallbacks. Requests for any model other than the alias
pass straight through.
"""

from app.domain.cascade import gate, route, small_tier_request
from app.domain.chat import CascadeTrace, ChatCompletionRequest, ProviderReply
from app.domain.ports import TargetedProvider
from app.domain.resilience import Target


class CascadeProvider:
    """``ChatProvider`` that answers the alias model from the cheapest adequate tier."""

    def __init__(
        self,
        router: TargetedProvider,
        alias: str,
        small: Target,
        large: Target,
        max_small_chars: int,
    ) -> None:
        """Wire the cascade.

        Args:
            router: Serves each tier with retries and fallbacks.
            alias: Model name that triggers the cascade, e.g. ``auto``.
            small: Cheap tier.
            large: Strong tier.
            max_small_chars: Longer request texts skip the small tier.
        """
        self._router = router
        self._alias = alias
        self._small = small
        self._large = large
        self._max_small_chars = max_small_chars

    @property
    def name(self) -> str:
        """Name of the wrapped router's primary provider.

        Returns:
            The provider name.
        """
        return self._router.name

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Pass other models through; run the cascade for the alias.

        Args:
            request: Client request.

        Returns:
            The reply, with ``cascade`` describing the tier, the reason and any escalation.
        """
        if request.model != self._alias:
            return await self._router.complete(request)
        decision = route(request, self._max_small_chars)
        if decision.tier == "large":
            reply = await self._router.complete_on(self._large, request)
            return reply.model_copy(
                update={"cascade": CascadeTrace(tier="large", reason=decision.reason)}
            )
        small = await self._router.complete_on(
            self._small, small_tier_request(request, self._small.model)
        )
        verdict = gate(small)
        if verdict.accepted:
            return small.model_copy(update={"cascade": CascadeTrace(tier="small", reason="simple")})
        large = await self._router.complete_on(self._large, request)
        trace = CascadeTrace(
            tier="large",
            reason=verdict.reason,
            escalated=True,
            discarded_model=small.served_model or self._small.model,
            discarded_usage=small.usage,
        )
        return large.model_copy(
            update={"cascade": trace, "attempts": large.attempts + small.attempts}
        )
