"""Token-bucket rate limiting: the reference algorithm and the decision it produces.

Each key has a bucket of ``capacity`` tokens (its requests per minute) that refills continuously at
``capacity / 60`` tokens per second. A request takes one token or is refused, with the time until
one is available. Unlike a fixed one-minute window it allows no double burst at a window edge, and
it needs only two numbers per key. ``app/infra/redis_ratelimit.py`` runs the same arithmetic in a
Redis Lua script, so the check and the update are atomic across gateway instances.
"""

import math

from pydantic import BaseModel, ConfigDict, Field


class BucketState(BaseModel):
    """Stored state of one bucket.

    Attributes:
        tokens: Tokens left at ``updated_at``.
        updated_at: Seconds (epoch or monotonic, consistently) of the last update.
    """

    model_config = ConfigDict(frozen=True)

    tokens: float
    updated_at: float


class RateDecision(BaseModel):
    """Outcome of one rate-limit check.

    Attributes:
        allowed: Whether the request may proceed.
        limit: Requests per minute of the key.
        remaining: Whole tokens left after this request.
        retry_after_s: Seconds until a token is available (0 when allowed).
    """

    model_config = ConfigDict(frozen=True)

    allowed: bool
    limit: int = Field(ge=1)
    remaining: int = Field(ge=0)
    retry_after_s: float = Field(default=0.0, ge=0)

    def headers(self) -> dict[str, str]:
        """OpenAI-style rate-limit response headers.

        Returns:
            ``x-ratelimit-limit-requests``, ``x-ratelimit-remaining-requests`` and, when refused,
            ``Retry-After`` (whole seconds, rounded up).
        """
        headers = {
            "x-ratelimit-limit-requests": str(self.limit),
            "x-ratelimit-remaining-requests": str(self.remaining),
        }
        if not self.allowed:
            headers["Retry-After"] = str(max(1, math.ceil(self.retry_after_s)))
        return headers


def take_token(state: BucketState | None, now: float, rpm: int) -> tuple[RateDecision, BucketState]:
    """Try to take one token from a bucket.

    Args:
        state: Current state; None for a key never seen (starts full).
        now: Current time in seconds.
        rpm: Bucket capacity and refill per minute.

    Returns:
        The decision and the new state to store.
    """
    rate = rpm / 60.0
    if state is None:
        tokens = float(rpm)
    else:
        elapsed = max(0.0, now - state.updated_at)
        tokens = min(float(rpm), state.tokens + elapsed * rate)
    if tokens >= 1.0:
        tokens -= 1.0
        decision = RateDecision(allowed=True, limit=rpm, remaining=int(tokens))
    else:
        decision = RateDecision(
            allowed=False, limit=rpm, remaining=0, retry_after_s=(1.0 - tokens) / rate
        )
    return decision, BucketState(tokens=tokens, updated_at=now)
