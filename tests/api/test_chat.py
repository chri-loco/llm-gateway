from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import chat
from app.api.deps import get_chat_service, get_usage_sinks
from app.api.errors import register_error_handlers
from app.domain.chat import ProviderReply, TokenUsage
from app.domain.pricing import ModelPrice
from app.services.chat import ChatService

BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
PRICES = {"m": ModelPrice(input_per_million=Decimal("1"), output_per_million=Decimal("1"))}


class FakeProvider:
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    @property
    def name(self):
        return "fake"

    async def complete(self, request):
        self.calls += 1
        return self.reply


class Sink:
    def __init__(self):
        self.records = []

    async def record(self, record):
        self.records.append(record)


@pytest.fixture
def make_client():
    def _make(reply):
        provider = FakeProvider(reply)
        sink = Sink()
        app = FastAPI()
        register_error_handlers(app)
        app.include_router(chat.router)
        service = ChatService(
            provider, clock=lambda: datetime(2026, 12, 10, tzinfo=UTC), prices=PRICES
        )
        app.dependency_overrides[get_chat_service] = lambda: service
        app.dependency_overrides[get_usage_sinks] = lambda: [sink]
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client, provider, sink

    return _make


async def test_success_returns_provider_body_and_records_usage(make_client):
    reply = ProviderReply(
        provider="fake",
        status_code=200,
        body={"id": "c1", "choices": [{"message": {"content": "hello"}}]},
        usage=TokenUsage(prompt_tokens=3, completion_tokens=2),
    )
    client, provider, sink = make_client(reply)

    async with client:
        resp = await client.post(
            "/v1/chat/completions",
            json=BODY,
            headers={
                "X-LLMGW-Tenant": "team-a",
                "X-LLMGW-Feature": "search",
                "X-LLMGW-Prompt-Version": "v3",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "hello"
    request_id = resp.headers["x-request-id"]
    assert len(request_id) == 32
    [record] = sink.records
    assert record.request_id == request_id
    assert (record.tenant, record.feature, record.prompt_version) == ("team-a", "search", "v3")
    assert (record.prompt_tokens, record.completion_tokens) == (3, 2)


async def test_unknown_model_price_is_recorded_as_none(make_client):
    reply = ProviderReply(
        provider="fake", status_code=200, body={}, usage=TokenUsage(prompt_tokens=1)
    )
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY | {"model": "unpriced"})

    assert resp.status_code == 200
    assert sink.records[0].cost_usd is None


async def test_attribution_headers_have_defaults(make_client):
    client, _, sink = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        await client.post("/v1/chat/completions", json=BODY)

    assert (sink.records[0].tenant, sink.records[0].feature) == ("anonymous", "unknown")


async def test_provider_error_status_and_body_are_passed_through_and_recorded(make_client):
    reply = ProviderReply(provider="fake", status_code=429, body={"error": {"message": "slow"}})
    client, _, sink = make_client(reply)

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY)

    assert resp.status_code == 429
    assert resp.json() == {"error": {"message": "slow"}}
    assert sink.records[0].status_code == 429


async def test_stream_true_is_rejected_without_calling_provider(make_client):
    client, provider, sink = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        resp = await client.post("/v1/chat/completions", json=BODY | {"stream": True})

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "stream_unsupported"
    assert provider.calls == 0
    assert sink.records == []


async def test_invalid_body_returns_openai_style_400(make_client):
    client, provider, _ = make_client(ProviderReply(provider="fake", status_code=200, body={}))

    async with client:
        resp = await client.post("/v1/chat/completions", json={"model": "m", "messages": []})

    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]
    assert provider.calls == 0
