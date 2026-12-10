import json

import httpx
import pytest

from app.domain.chat import ChatCompletionRequest
from app.infra.providers.openai_compatible import OpenAICompatibleProvider, parse_retry_after

REQUEST = ChatCompletionRequest.model_validate(
    {"model": "m", "messages": [{"role": "user", "content": "hi"}], "top_p": 0.1}
)


def _provider(handler, api_key="secret-key"):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatibleProvider("groq", "https://api.example.com/v1/", api_key, client)


async def test_success_forwards_payload_and_parses_usage():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["json"] = json.loads(request.content)
        body = {"id": "c1", "usage": {"prompt_tokens": 7, "completion_tokens": 2}}
        return httpx.Response(200, json=body)

    reply = await _provider(handler).complete(REQUEST)

    assert seen["url"] == "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer secret-key"
    assert seen["json"]["top_p"] == 0.1
    assert "temperature" not in seen["json"]  # None fields are not sent
    assert reply.ok
    assert reply.provider == "groq"
    assert (reply.usage.prompt_tokens, reply.usage.completion_tokens) == (7, 2)


def test_name_is_exposed():
    assert _provider(lambda r: httpx.Response(200, json={})).name == "groq"


async def test_no_api_key_sends_no_authorization_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={})

    await _provider(handler, api_key=None).complete(REQUEST)

    assert seen["auth"] is None


async def test_provider_http_error_is_passed_through():
    def handler(request):
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    reply = await _provider(handler).complete(REQUEST)

    assert reply.status_code == 429
    assert reply.body == {"error": {"message": "rate limited"}}
    assert reply.usage.total_tokens == 0


@pytest.mark.parametrize(
    ("exc", "status", "error_type"),
    [
        (httpx.ReadTimeout("slow"), 504, "timeout"),
        (httpx.ConnectError("refused"), 502, "upstream_error"),
    ],
)
async def test_network_failures_become_error_replies(exc, status, error_type):
    def handler(request):
        raise exc

    reply = await _provider(handler).complete(REQUEST)

    assert reply.status_code == status
    assert reply.body["error"]["type"] == error_type
    assert reply.body["error"]["code"] == "provider_groq"
    assert "secret-key" not in json.dumps(reply.body)


@pytest.mark.parametrize(("status", "expected"), [(200, 502), (503, 503)])
async def test_non_json_body_becomes_error(status, expected):
    def handler(request):
        return httpx.Response(status, text="<html>oops</html>")

    reply = await _provider(handler).complete(REQUEST)

    assert reply.status_code == expected
    assert "non-JSON" in reply.body["error"]["message"]


async def test_json_that_is_not_an_object_becomes_error():
    def handler(request):
        return httpx.Response(200, json=["not", "an", "object"])

    reply = await _provider(handler).complete(REQUEST)

    assert reply.status_code == 502


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"Retry-After": "2.5"}, 2.5),
        ({"retry-after": "0"}, 0.0),
        ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
        ({"Retry-After": "-3"}, None),
        ({"Retry-After": "nan"}, None),
    ],
)
def test_parse_retry_after(headers, expected):
    assert parse_retry_after(httpx.Headers(headers)) == expected


async def test_rate_limit_reply_carries_retry_after():
    def handler(request):
        return httpx.Response(
            429, json={"error": {"message": "slow down"}}, headers={"retry-after": "7"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reply = await OpenAICompatibleProvider("groq", "http://p", "k", client).complete(REQUEST)

    assert (reply.status_code, reply.retry_after_s) == (429, 7.0)


def test_httpcore_backend_detection_is_cached_by_the_import_system():
    # httpcore imports sniffio on every pool operation. Without it installed (recent anyio no
    # longer pulls it in), each failed import rescans sys.path on disk: in the M6 profile that
    # was 56% of the gateway's CPU on uncached requests. Keep it a direct dependency.
    import importlib.util

    assert importlib.util.find_spec("sniffio") is not None
