import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api import admin
from app.domain.chaos import ChaosControl
from app.domain.resilience import BreakerState

TOKEN = {"X-LLMGW-Admin-Token": "t0ken"}


class FakeRouter:
    def breaker_states(self):
        return {"groq:big": BreakerState.OPEN}


def _client(chaos=True, token="t0ken"):
    app = FastAPI()
    app.include_router(admin.router)
    app.state.router = FakeRouter()
    app.state.chaos = ChaosControl(["groq"]) if chaos else None
    app.state.admin_token = SecretStr(token)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test"), app


async def test_providers_lists_breakers_and_chaos():
    client, _ = _client()

    async with client:
        resp = await client.get("/admin/providers", headers=TOKEN)

    assert resp.status_code == 200
    data = resp.json()
    assert data["breakers"] == {"groq:big": "open"}
    assert data["chaos"]["groq"]["mode"] == "off"


async def test_set_and_reset_chaos():
    client, app = _client()

    async with client:
        resp = await client.put("/admin/chaos/groq", json={"mode": "down"}, headers=TOKEN)
        assert resp.status_code == 200
        assert app.state.chaos.get("groq").mode == "down"
        reset = await client.delete("/admin/chaos", headers=TOKEN)

    assert reset.json() == {"status": "reset"}
    assert app.state.chaos.get("groq").mode == "off"


@pytest.mark.parametrize(
    ("chaos", "path", "body", "status"),
    [
        (True, "/admin/chaos/nope", {"mode": "down"}, 404),
        (True, "/admin/chaos/groq", {"mode": "explode"}, 422),
        (False, "/admin/chaos/groq", {"mode": "down"}, 409),
    ],
)
async def test_chaos_errors(chaos, path, body, status):
    client, _ = _client(chaos=chaos)

    async with client:
        resp = await client.put(path, json=body, headers=TOKEN)

    assert resp.status_code == status


async def test_chaos_disabled_shows_null_and_refuses_reset():
    client, _ = _client(chaos=False)

    async with client:
        providers = await client.get("/admin/providers", headers=TOKEN)
        reset = await client.delete("/admin/chaos", headers=TOKEN)

    assert providers.json()["chaos"] is None
    assert reset.status_code == 409


@pytest.mark.parametrize(("token", "headers", "status"), [("", TOKEN, 404), ("t0ken", {}, 401)])
async def test_admin_requires_token(token, headers, status):
    client, _ = _client(token=token)

    async with client:
        resp = await client.get("/admin/providers", headers=headers)

    assert resp.status_code == status
