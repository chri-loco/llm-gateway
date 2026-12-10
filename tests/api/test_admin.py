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


def _client(chaos=True, token="t0ken", access=None):
    app = FastAPI()
    app.include_router(admin.router)
    app.state.access_service = access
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


# --- keys and budgets -----------------------------------------------------------------------


def _access(spend=None):
    from datetime import UTC, datetime

    from app.services.access import AccessService
    from tests.services.test_access import FakeKeys

    return AccessService(FakeKeys(), clock=lambda: datetime(2026, 12, 10, tzinfo=UTC), spend=spend)


async def test_key_lifecycle():
    access = _access()
    client, _ = _client(access=access)

    async with client:
        created = await client.post(
            "/admin/keys",
            json={"tenant": "team-a", "name": "search", "rpm_limit": 5},
            headers=TOKEN,
        )
        key = created.json()
        listed = await client.get("/admin/keys", params={"tenant": "team-a"}, headers=TOKEN)
        revoked = await client.delete(f"/admin/keys/{key['id']}", headers=TOKEN)
        missing = await client.delete("/admin/keys/999", headers=TOKEN)

    assert created.status_code == 201
    assert key["key"].startswith("llmgw_")
    assert key["prefix"] == key["key"][:12]
    assert (key["tenant"], key["rpm_limit"], key["revoked_at"]) == ("team-a", 5, None)
    assert [k["id"] for k in listed.json()] == [key["id"]]
    assert "key" not in listed.json()[0] and "key_hash" not in listed.json()[0]
    assert revoked.json()["revoked_at"] is not None
    assert missing.status_code == 404


async def test_budget_and_tenant_view():
    from decimal import Decimal

    from tests.services.test_access import FakeSpend

    client, _ = _client(access=_access(spend=FakeSpend("1.25")))

    async with client:
        put = await client.put(
            "/admin/tenants/team-a/budget", json={"monthly_budget_usd": "10"}, headers=TOKEN
        )
        got = await client.get("/admin/tenants/team-a", headers=TOKEN)
        unknown = await client.get("/admin/tenants/nobody", headers=TOKEN)
        negative = await client.put(
            "/admin/tenants/team-a/budget", json={"monthly_budget_usd": -1}, headers=TOKEN
        )
        cleared = await client.put(
            "/admin/tenants/team-a/budget", json={"monthly_budget_usd": None}, headers=TOKEN
        )

    assert put.status_code == 200
    view = got.json()
    assert Decimal(view["monthly_budget_usd"]) == Decimal("10")
    assert (view["name"], view["period"], Decimal(view["spent_usd"])) == (
        "team-a",
        "2026-12",
        Decimal("1.25"),
    )
    assert unknown.status_code == 404
    assert negative.status_code == 422
    assert cleared.json()["monthly_budget_usd"] is None


async def test_set_budget_404_when_tenant_vanishes():
    from fastapi import HTTPException

    from app.api.admin import BudgetRequest, set_budget

    class Vanishing:
        async def set_budget(self, tenant, budget):
            return None

        async def tenant_status(self, tenant):
            return None

    with pytest.raises(HTTPException) as err:
        await set_budget("t", BudgetRequest(monthly_budget_usd=None), Vanishing())
    assert err.value.status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/admin/keys", {"tenant": "t", "name": "n"}),
        ("get", "/admin/keys", None),
        ("delete", "/admin/keys/1", None),
        ("put", "/admin/tenants/t/budget", {"monthly_budget_usd": 1}),
        ("get", "/admin/tenants/t", None),
    ],
)
async def test_key_endpoints_409_when_auth_disabled(method, path, body):
    client, _ = _client(access=None)

    async with client:
        kwargs = {"headers": TOKEN} | ({"json": body} if body is not None else {})
        resp = await client.request(method.upper(), path, **kwargs)

    assert resp.status_code == 409
