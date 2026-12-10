import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from app.api.errors import (
    access_denied_handler,
    openai_validation_handler,
    register_error_handlers,
)
from app.domain.access import AccessDenied


class Body(BaseModel):
    n: int


def _app():
    app = FastAPI()
    register_error_handlers(app)

    @app.post("/v1/thing")
    async def v1_thing(body: Body):
        return body

    @app.get("/v1/denied")
    async def denied():
        raise AccessDenied(
            429, "requests", "rate_limit_exceeded", "slow down", {"Retry-After": "3"}
        )

    @app.post("/other")
    async def other(body: Body):
        return body

    return app


async def test_v1_validation_error_is_openai_style_400():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        resp = await client.post("/v1/thing", json={"n": "x"})

    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["message"].startswith("n:")


async def test_non_v1_validation_error_keeps_fastapi_422():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        resp = await client.post("/other", json={})

    assert resp.status_code == 422
    assert "detail" in resp.json()


async def test_handler_reraises_other_exceptions():
    with pytest.raises(KeyError):
        await openai_validation_handler(None, KeyError("x"))


async def test_access_denied_is_openai_error_with_headers():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        resp = await client.get("/v1/denied")

    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "3"
    assert resp.json()["error"] == {
        "message": "slow down",
        "type": "requests",
        "code": "rate_limit_exceeded",
    }


async def test_access_handler_reraises_other_exceptions():
    with pytest.raises(KeyError):
        await access_denied_handler(None, KeyError("x"))
