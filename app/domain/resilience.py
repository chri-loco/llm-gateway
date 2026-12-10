"""Resilience policy: which failures to retry, how long to wait, when to stop calling a target.

Pure logic only: time and randomness are passed in, so every decision is deterministic in tests.

- **Retry** only failures that may succeed on a second try: 408, 429, 5xx (including the 502/504
  the provider client produces for network errors and timeouts). A 4xx validation error is the
  client's fault and is returned at once: retrying it only burns tokens and latency.
- **Backoff**: exponential with *full jitter* (a random delay between 0 and the exponential cap),
  which spreads retries from many clients instead of synchronising them. A provider's
  ``Retry-After`` takes precedence when it fits the cap.
- **Circuit breaker** per target (provider + model, since quotas are per model): after
  ``failure_threshold`` consecutive retryable failures it opens and the target is skipped for
  ``cooldown_s``; then it lets ``probes`` trial requests through (half-open). A success closes it,
  a failure opens it again.
"""

from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

RETRYABLE_STATUS = frozenset({408, 425, 429})


def is_retryable(status_code: int) -> bool:
    """Whether a failed call may succeed if tried again.

    Args:
        status_code: Status of the provider reply.

    Returns:
        True for 408, 425, 429 and every 5xx.
    """
    return status_code in RETRYABLE_STATUS or 500 <= status_code < 600


class RetryPolicy(BaseModel):
    """How hard to try one target before falling back.

    Attributes:
        max_attempts: Calls per target, the first one included.
        base_delay_s: Backoff cap of the first retry; doubles on every retry.
        max_delay_s: Upper bound of any single wait, ``Retry-After`` included.
        budget_s: No retry starts once this much time has passed since the request began.
    """

    model_config = ConfigDict(frozen=True)

    max_attempts: int = Field(default=3, ge=1)
    base_delay_s: float = Field(default=0.5, ge=0)
    max_delay_s: float = Field(default=8.0, ge=0)
    budget_s: float = Field(default=20.0, ge=0)


def backoff_delay(
    retry: int,
    policy: RetryPolicy,
    rand: Callable[[], float],
    retry_after_s: float | None = None,
) -> float | None:
    """Seconds to wait before a retry, or None if the provider asks for longer than allowed.

    Args:
        retry: 1 for the first retry, 2 for the second...
        policy: Retry policy.
        rand: Uniform random number in [0, 1).
        retry_after_s: The provider's ``Retry-After``, if it sent one.

    Returns:
        ``Retry-After`` when given and within ``max_delay_s``; None when it exceeds it (better
        to fall back than to wait); otherwise a full-jitter delay in
        ``[0, min(max_delay_s, base_delay_s * 2 ** (retry - 1)))``.
    """
    if retry_after_s is not None:
        if retry_after_s > policy.max_delay_s:
            return None
        return max(0.0, retry_after_s)
    cap = min(policy.max_delay_s, policy.base_delay_s * 2.0 ** (retry - 1))
    return cap * rand()


class BreakerState(StrEnum):
    """Circuit breaker states."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Consecutive-failure circuit breaker; the caller passes the current time to every method."""

    def __init__(
        self, failure_threshold: int = 5, cooldown_s: float = 30.0, probes: int = 2
    ) -> None:
        """Configure the breaker.

        Args:
            failure_threshold: Consecutive retryable failures that open the circuit.
            cooldown_s: How long the circuit stays open before probing.
            probes: Trial requests allowed at once while half-open.

        Raises:
            ValueError: If a setting is out of range.
        """
        if failure_threshold < 1 or cooldown_s < 0 or probes < 1:
            raise ValueError("failure_threshold >= 1, cooldown_s >= 0 and probes >= 1 required")
        self._threshold = failure_threshold
        self._cooldown_s = cooldown_s
        self._probes = probes
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._in_flight = 0

    def state(self, now: float) -> BreakerState:
        """Current state; an open circuit whose cooldown is over reports half-open.

        Args:
            now: Monotonic seconds.

        Returns:
            The state.
        """
        if self._state is BreakerState.OPEN and now - self._opened_at >= self._cooldown_s:
            self._state = BreakerState.HALF_OPEN
            self._in_flight = 0
        return self._state

    def allow(self, now: float) -> bool:
        """Ask to send one request; a granted half-open probe must be reported back.

        Args:
            now: Monotonic seconds.

        Returns:
            True if the request may go to the target.
        """
        state = self.state(now)
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.HALF_OPEN and self._in_flight < self._probes:
            self._in_flight += 1
            return True
        return False

    def record_success(self) -> None:
        """Report a call that reached a healthy target (2xx, or a non-retryable 4xx)."""
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._in_flight = 0

    def record_failure(self, now: float) -> None:
        """Report a retryable failure.

        Args:
            now: Monotonic seconds.
        """
        if self._state is BreakerState.HALF_OPEN:
            self._open(now)
            return
        self._failures += 1
        if self._failures >= self._threshold:
            self._open(now)

    def _open(self, now: float) -> None:
        """Open the circuit.

        Args:
            now: Monotonic seconds.
        """
        self._state = BreakerState.OPEN
        self._opened_at = now
        self._failures = 0
        self._in_flight = 0


class Target(BaseModel):
    """One place a request can be sent: a provider and the model to ask it for.

    Attributes:
        provider: Provider name.
        model: Model id sent to that provider.
    """

    model_config = ConfigDict(frozen=True)

    provider: str = Field(min_length=1, pattern=r"^[^:]+$")
    model: str = Field(min_length=1)

    @property
    def key(self) -> str:
        """Identifier used for the breaker, metrics and the ``X-LLMGW-Served-By`` header.

        Returns:
            ``provider:model``.
        """
        return f"{self.provider}:{self.model}"

    @classmethod
    def parse(cls, spec: str) -> "Target":
        """Parse ``provider:model``; only the first colon splits (model ids may contain colons).

        Args:
            spec: e.g. ``groq:openai/gpt-oss-20b`` or ``openrouter:openai/gpt-oss-120b:free``.

        Returns:
            The target.

        Raises:
            ValueError: If there is no colon or a part is empty.
        """
        provider, sep, model = spec.partition(":")
        if not sep or not provider or not model:
            msg = f"fallback target must be 'provider:model', got {spec!r}"
            raise ValueError(msg)
        return cls(provider=provider, model=model)


def fallback_chain(
    primary_provider: str, model: str, fallbacks: Mapping[str, Sequence[str]]
) -> list[Target]:
    """Targets to try, in order, for a request.

    Args:
        primary_provider: Provider that serves requests by default.
        model: Model requested by the client.
        fallbacks: Requested model → ``provider:model`` alternatives, in order.

    Returns:
        The primary target followed by the configured fallbacks, without duplicates.
    """
    chain = [Target(provider=primary_provider, model=model)]
    for spec in fallbacks.get(model, ()):
        target = Target.parse(spec)
        if target not in chain:
            chain.append(target)
    return chain
