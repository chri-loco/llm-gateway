from types import SimpleNamespace

from app.api.deps import get_chat_service, get_usage_sinks


def _request(**state):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state)))


def test_dependencies_read_what_the_lifespan_stored():
    service, sinks = object(), [object()]
    request = _request(chat_service=service, usage_sinks=sinks)

    assert get_chat_service(request) is service
    assert get_usage_sinks(request) is sinks


def test_router_and_chaos_dependencies():
    from app.api.deps import get_chaos_control, get_router

    router, chaos = object(), object()
    request = _request(router=router, chaos=chaos)

    assert get_router(request) is router
    assert get_chaos_control(request) is chaos


def test_require_admin():
    import pytest
    from fastapi import HTTPException
    from pydantic import SecretStr

    from app.api.deps import require_admin

    with pytest.raises(HTTPException) as disabled:
        require_admin(_request(admin_token=SecretStr("")), "anything")
    assert disabled.value.status_code == 404

    enabled = _request(admin_token=SecretStr("s3cret"))
    for sent in (None, "", "wrong"):
        with pytest.raises(HTTPException) as denied:
            require_admin(enabled, sent)
        assert denied.value.status_code == 401
    assert require_admin(enabled, "s3cret") is None


async def test_authorize_dependency():
    from app.api.deps import authorize, get_access_service

    assert get_access_service(_request(access_service=None)) is None
    assert await authorize(_request(access_service=None), "Bearer x") is None

    class Service:
        async def authorize(self, raw_key):
            return ("grant", raw_key)

    request = _request(access_service=Service())
    assert await authorize(request, "Bearer llmgw_abc") == ("grant", "llmgw_abc")
    assert await authorize(request, None) == ("grant", None)
