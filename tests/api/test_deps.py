from types import SimpleNamespace

from app.api.deps import get_chat_service, get_usage_sinks


def _request(**state):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state)))


def test_dependencies_read_what_the_lifespan_stored():
    service, sinks = object(), [object()]
    request = _request(chat_service=service, usage_sinks=sinks)

    assert get_chat_service(request) is service
    assert get_usage_sinks(request) is sinks
