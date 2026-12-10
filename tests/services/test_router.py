import pytest

from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage
from app.domain.resilience import BreakerState, CircuitBreaker, RetryPolicy
from app.services.router import ProviderRouter

REQUEST = ChatCompletionRequest(model="big", messages=[{"role": "user", "content": "hi"}])


def ok(provider="groq"):
    return ProviderReply(
        provider=provider,
        status_code=200,
        body={"choices": [{"message": {"content": "x"}}]},
        usage=TokenUsage(prompt_tokens=1),
    )


def fail(status, provider="groq", retry_after=None):
    return ProviderReply(
        provider=provider, status_code=status, body={"error": {}}, retry_after_s=retry_after
    )


class ScriptedProvider:
    def __init__(self, name, replies):
        self._name = name
        self.replies = list(replies)
        self.models = []

    @property
    def name(self):
        return self._name

    async def complete(self, request):
        self.models.append(request.model)
        reply = self.replies.pop(0)
        return reply


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Events:
    def __init__(self):
        self.attempts = []
        self.fallbacks = []

    def attempt(self, target, status_code):
        self.attempts.append((target.key, status_code))

    def fallback(self, source, destination):
        self.fallbacks.append((source.key, destination.key))


def make_router(providers, fallbacks=None, policy=None, breaker=None, clock=None, events=None):
    clock = clock or Clock()
    return (
        ProviderRouter(
            {p.name: p for p in providers},
            primary="groq",
            fallbacks=fallbacks or {},
            policy=policy
            or RetryPolicy(max_attempts=3, base_delay_s=1, max_delay_s=4, budget_s=30),
            breaker_factory=breaker or (lambda: CircuitBreaker(failure_threshold=5)),
            clock=clock,
            sleep=clock.sleep,
            rand=lambda: 0.5,
            events=events,
        ),
        clock,
    )


async def test_success_first_try_is_stamped_with_routing_info():
    groq = ScriptedProvider("groq", [ok()])
    router, clock = make_router([groq])

    reply = await router.complete(REQUEST)

    assert (reply.status_code, reply.served_model, reply.attempts, reply.fallback) == (
        200,
        "big",
        1,
        False,
    )
    assert router.name == "groq"
    assert clock.sleeps == []


async def test_retryable_failures_are_retried_with_jittered_backoff():
    groq = ScriptedProvider("groq", [fail(503), fail(500), ok()])
    events = Events()
    router, clock = make_router([groq], events=events)

    reply = await router.complete(REQUEST)

    assert reply.ok and reply.attempts == 3
    assert clock.sleeps == [0.5, 1.0]  # rand 0.5 x caps 1, 2
    assert events.attempts == [("groq:big", 503), ("groq:big", 500), ("groq:big", 200)]


async def test_retry_after_is_honoured():
    groq = ScriptedProvider("groq", [fail(429, retry_after=3), ok()])
    router, clock = make_router([groq])

    await router.complete(REQUEST)

    assert clock.sleeps == [3]


@pytest.mark.parametrize("status", [400, 401, 404, 422])
async def test_client_errors_are_returned_without_retry_or_fallback(status):
    groq = ScriptedProvider("groq", [fail(status), ok()])
    router, _ = make_router([groq], fallbacks={"big": ["groq:small"]})

    reply = await router.complete(REQUEST)

    assert (reply.status_code, reply.attempts, reply.fallback) == (status, 1, False)
    assert groq.models == ["big"]


async def test_exhausted_retries_fall_back_to_next_target_with_its_model():
    groq = ScriptedProvider("groq", [fail(503), fail(503), fail(503), ok()])
    events = Events()
    router, _ = make_router([groq], fallbacks={"big": ["groq:small"]}, events=events)

    reply = await router.complete(REQUEST)

    assert reply.ok
    assert (reply.served_model, reply.attempts, reply.fallback) == ("small", 4, True)
    assert groq.models == ["big", "big", "big", "small"]
    assert events.fallbacks == [("groq:big", "groq:small")]


async def test_fallback_to_another_provider():
    groq = ScriptedProvider("groq", [fail(503)])
    other = ScriptedProvider("other", [ok("other")])
    policy = RetryPolicy(max_attempts=1)
    router, _ = make_router([groq, other], fallbacks={"big": ["other:big-free"]}, policy=policy)

    reply = await router.complete(REQUEST)

    assert (reply.provider, reply.served_model, reply.fallback) == ("other", "big-free", True)


async def test_too_long_retry_after_skips_waiting_and_falls_back():
    groq = ScriptedProvider("groq", [fail(429, retry_after=60), ok()])
    router, clock = make_router([groq], fallbacks={"big": ["groq:small"]})

    reply = await router.complete(REQUEST)

    assert reply.served_model == "small"
    assert clock.sleeps == []


async def test_budget_stops_retries():
    groq = ScriptedProvider("groq", [fail(503), fail(503)])
    policy = RetryPolicy(max_attempts=5, base_delay_s=1, max_delay_s=4, budget_s=0.1)
    router, clock = make_router([groq], policy=policy)

    reply = await router.complete(REQUEST)

    assert (reply.status_code, reply.attempts) == (503, 1)
    assert clock.sleeps == []


async def test_all_targets_failing_returns_last_failure():
    groq = ScriptedProvider("groq", [fail(503), fail(502)])
    router, _ = make_router(
        [groq], fallbacks={"big": ["groq:small"]}, policy=RetryPolicy(max_attempts=1)
    )

    reply = await router.complete(REQUEST)

    assert (reply.status_code, reply.served_model, reply.attempts, reply.fallback) == (
        502,
        "small",
        2,
        True,
    )


async def test_open_breaker_skips_target_and_reports_states():
    groq = ScriptedProvider("groq", [fail(503), fail(503), ok(), ok()])
    router, clock = make_router(
        [groq],
        fallbacks={"big": ["groq:small"]},
        policy=RetryPolicy(max_attempts=3, base_delay_s=0, max_delay_s=0),
        breaker=lambda: CircuitBreaker(failure_threshold=2, cooldown_s=30),
    )

    first = await router.complete(REQUEST)  # 2 failures open groq:big, then small serves
    second = await router.complete(REQUEST)  # groq:big skipped without a call

    assert first.served_model == second.served_model == "small"
    assert first.attempts == 3
    assert second.attempts == 1
    assert groq.models == ["big", "big", "small", "small"]
    assert router.breaker_states() == {
        "groq:big": BreakerState.OPEN,
        "groq:small": BreakerState.CLOSED,
    }
    clock.now = 31
    assert router.breaker_states()["groq:big"] is BreakerState.HALF_OPEN


async def test_every_breaker_open_returns_503_without_calls():
    groq = ScriptedProvider("groq", [fail(503)])
    router, _ = make_router(
        [groq],
        policy=RetryPolicy(max_attempts=1),
        breaker=lambda: CircuitBreaker(failure_threshold=1, cooldown_s=30),
    )
    await router.complete(REQUEST)

    reply = await router.complete(REQUEST)

    assert reply.status_code == 503
    assert reply.body["error"]["code"] == "circuit_open"
    assert reply.attempts == 0


def test_unknown_providers_in_config_are_rejected():
    groq = ScriptedProvider("groq", [])
    with pytest.raises(ValueError, match="nope"):
        make_router([groq], fallbacks={"big": ["nope:x"]})
    with pytest.raises(ValueError, match="other"):
        ProviderRouter({"groq": groq}, primary="other", fallbacks={}, policy=RetryPolicy())


async def test_default_events_accept_calls():
    groq = ScriptedProvider("groq", [fail(503), ok()])
    router = ProviderRouter(
        {"groq": groq},
        primary="groq",
        fallbacks={"big": ["groq:small"]},
        policy=RetryPolicy(max_attempts=1),
        sleep=Clock().sleep,
    )

    assert (await router.complete(REQUEST)).ok


async def test_breaker_registry_is_bounded_and_keeps_open_breakers(monkeypatch):
    from app.services import router as router_module

    monkeypatch.setattr(router_module, "MAX_BREAKERS", 2)
    groq = ScriptedProvider("groq", [fail(503), ok(), ok(), ok()])
    router, _ = make_router(
        [groq],
        policy=RetryPolicy(max_attempts=1),
        breaker=lambda: CircuitBreaker(failure_threshold=1, cooldown_s=30),
    )

    await router.complete(REQUEST)  # groq:big opens
    for model in ("m1", "m2", "m3"):
        await router.complete(REQUEST.model_copy(update={"model": model}))

    states = router.breaker_states()
    assert len(states) == 2
    assert states["groq:big"] is BreakerState.OPEN
    assert "groq:m3" in states


async def test_eviction_falls_back_to_oldest_when_all_are_open(monkeypatch):
    from app.services import router as router_module

    monkeypatch.setattr(router_module, "MAX_BREAKERS", 1)
    groq = ScriptedProvider("groq", [fail(503), fail(503)])
    router, _ = make_router(
        [groq],
        policy=RetryPolicy(max_attempts=1),
        breaker=lambda: CircuitBreaker(failure_threshold=1, cooldown_s=30),
    )

    await router.complete(REQUEST)
    await router.complete(REQUEST.model_copy(update={"model": "other"}))

    assert list(router.breaker_states()) == ["groq:other"]


async def test_complete_on_starts_at_the_given_target_and_validates_provider():
    import pytest

    from app.domain.resilience import RetryPolicy, Target
    from app.services.router import ProviderRouter

    class Echo:
        def __init__(self, name):
            self._name = name
            self.models = []

        @property
        def name(self):
            return self._name

        async def complete(self, request):
            self.models.append(request.model)
            return ProviderReply(provider=self._name, status_code=200, body={})

    groq, other = Echo("groq"), Echo("other")
    router = ProviderRouter(
        {"groq": groq, "other": other}, primary="groq", fallbacks={}, policy=RetryPolicy()
    )
    request = ChatCompletionRequest(model="auto", messages=[{"role": "user", "content": "hi"}])

    reply = await router.complete_on(Target(provider="other", model="m:tag"), request)

    assert (reply.provider, reply.served_model) == ("other", "m:tag")
    assert other.models == ["m:tag"] and groq.models == []
    with pytest.raises(ValueError):
        await router.complete_on(Target(provider="nope", model="m"), request)
