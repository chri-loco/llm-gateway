from httpx import ASGITransport, AsyncClient

from scripts import mock_provider


async def test_mock_answers_like_openai():
    app = mock_provider.create_mock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://m") as client:
        resp = await client.post("/v1/chat/completions", json={"model": "x", "messages": []})

    body = resp.json()
    assert resp.status_code == 200
    assert body["model"] == "x"
    assert body["choices"][0]["message"]["content"] == mock_provider.ANSWER
    assert body["usage"]["total_tokens"] == 25


async def test_delay_is_applied(monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(mock_provider.asyncio, "sleep", fake_sleep)
    app = mock_provider.create_mock(delay_ms=50)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://m") as client:
        await client.post("/v1/chat/completions", json={})

    assert slept == [0.05]


def test_main_serves_with_arguments(monkeypatch):
    seen = {}
    monkeypatch.setattr(mock_provider.uvicorn, "run", lambda app, **kw: seen.update(kw))

    mock_provider.main(["--port", "9200", "--delay-ms", "5"])

    assert seen["port"] == 9200 and seen["host"] == "127.0.0.1"
    assert seen["access_log"] is False
