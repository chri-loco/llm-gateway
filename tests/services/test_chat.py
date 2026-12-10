from datetime import UTC, datetime
from decimal import Decimal

from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage
from app.domain.pricing import ModelPrice
from app.domain.usage import RequestContext
from app.services.chat import ChatService

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CTX = RequestContext(request_id="req-1", tenant="team-a", feature="search", prompt_version="v3")
PRICES = {"m": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("2"))}


class FakeProvider:
    def __init__(self, reply: ProviderReply):
        self.reply = reply
        self.requests = []

    @property
    def name(self) -> str:
        return self.reply.provider

    async def complete(self, request):
        self.requests.append(request)
        return self.reply


def _timer(values):
    it = iter(values)
    return lambda: next(it)


def _request(model="m"):
    return ChatCompletionRequest(model=model, messages=[{"role": "user", "content": "hi"}])


async def test_success_returns_body_and_full_record():
    body = {"id": "x", "choices": []}
    reply = ProviderReply(
        provider="groq",
        status_code=200,
        body=body,
        usage=TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000),
    )
    provider = FakeProvider(reply)
    service = ChatService(provider, clock=lambda: NOW, timer=_timer([10.0, 10.25]), prices=PRICES)

    outcome = await service.complete(_request(), CTX)

    assert outcome.status_code == 200
    assert outcome.body == body
    r = outcome.record
    assert (r.request_id, r.tenant, r.feature, r.prompt_version) == (
        "req-1",
        "team-a",
        "search",
        "v3",
    )
    assert (r.provider, r.model, r.status_code) == ("groq", "m", 200)
    assert (r.prompt_tokens, r.completion_tokens) == (1_000_000, 1_000_000)
    assert r.cost_usd == Decimal("3")
    assert r.latency_ms == 250.0
    assert r.created_at == NOW
    assert r.cache_status == "bypass"
    assert len(provider.requests) == 1


async def test_provider_error_is_returned_and_still_recorded():
    reply = ProviderReply(provider="groq", status_code=429, body={"error": {"message": "slow"}})
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([1.0, 1.0]), prices=PRICES
    )

    outcome = await service.complete(_request(), CTX)

    assert outcome.status_code == 429
    assert outcome.body["error"]["message"] == "slow"
    assert outcome.record.status_code == 429
    assert outcome.record.cost_usd == Decimal(0)


async def test_unknown_model_records_no_cost():
    reply = ProviderReply(
        provider="groq", status_code=200, body={}, usage=TokenUsage(prompt_tokens=5)
    )
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([0.0, 0.1]), prices=PRICES
    )

    outcome = await service.complete(_request("unknown"), CTX)

    assert outcome.record.cost_usd is None


async def test_latency_never_negative_with_odd_timer():
    reply = ProviderReply(provider="groq", status_code=200, body={})
    service = ChatService(
        FakeProvider(reply), clock=lambda: NOW, timer=_timer([5.0, 4.0]), prices=PRICES
    )

    outcome = await service.complete(_request(), CTX)

    assert outcome.record.latency_ms == 0.0
