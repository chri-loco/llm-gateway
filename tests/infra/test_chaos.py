import pytest

from app.domain.chaos import ChaosControl, ChaosMode, ChaosSetting
from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.infra.chaos import ChaosProvider

REQUEST = ChatCompletionRequest(model="m", messages=[{"role": "user", "content": "hi"}])


class Inner:
    def __init__(self):
        self.calls = 0

    @property
    def name(self):
        return "groq"

    async def complete(self, request):
        self.calls += 1
        return ProviderReply(provider="groq", status_code=200, body={"ok": True})


def _chaos(setting, rand=0.0):
    control = ChaosControl(["groq"])
    control.set("groq", setting)
    inner, sleeps = Inner(), []

    async def sleep(s):
        sleeps.append(s)

    return ChaosProvider(inner, control, sleep=sleep, rand=lambda: rand), inner, sleeps


async def test_off_passes_through():
    provider, inner, _ = _chaos(ChaosSetting())

    reply = await provider.complete(REQUEST)

    assert (reply.status_code, inner.calls, provider.name) == (200, 1, "groq")


@pytest.mark.parametrize(
    ("mode", "status", "retry_after", "sleeps"),
    [
        (ChaosMode.DOWN, 503, None, []),
        (ChaosMode.RATE_LIMIT, 429, 2.0, []),
        (ChaosMode.TIMEOUT, 504, None, [0.25]),
    ],
)
async def test_failure_modes_never_reach_the_provider(mode, status, retry_after, sleeps):
    setting = ChaosSetting(mode=mode, latency_ms=250, retry_after_s=2)
    provider, inner, slept = _chaos(setting)

    reply = await provider.complete(REQUEST)

    assert (reply.status_code, reply.retry_after_s, reply.provider) == (status, retry_after, "groq")
    assert reply.body["error"]["message"].startswith("chaos:")
    assert inner.calls == 0
    assert slept == sleeps


async def test_latency_mode_delays_then_passes_through():
    provider, inner, slept = _chaos(ChaosSetting(mode=ChaosMode.LATENCY, latency_ms=1500))

    reply = await provider.complete(REQUEST)

    assert reply.status_code == 200
    assert (inner.calls, slept) == (1, [1.5])


async def test_failure_rate_spares_some_calls():
    provider, inner, _ = _chaos(ChaosSetting(mode=ChaosMode.DOWN, failure_rate=0.3), rand=0.5)

    assert (await provider.complete(REQUEST)).status_code == 200
    assert inner.calls == 1


async def test_model_filter_spares_other_models():
    provider, inner, _ = _chaos(ChaosSetting(mode=ChaosMode.DOWN, models=["other-model"]))

    assert (await provider.complete(REQUEST)).status_code == 200
    assert inner.calls == 1
