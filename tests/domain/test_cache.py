import pytest
from pydantic import ValidationError

from app.domain.cache import (
    CacheHit,
    cache_scope,
    exact_key,
    is_cacheable,
    is_storable,
    semantic_text,
)
from app.domain.chat import ChatCompletionRequest


def _req(**overrides):
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]} | overrides
    return ChatCompletionRequest.model_validate(body)


def test_scope_is_deterministic_and_ignores_field_order():
    a = _req(temperature=0.2, top_p=0.9)
    b = ChatCompletionRequest.model_validate(
        {
            "top_p": 0.9,
            "temperature": 0.2,
            "messages": [{"role": "user", "content": "hi"}],
            "model": "m",
        }
    )

    assert cache_scope(a, "t", "v1") == cache_scope(b, "t", "v1")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ((_req(), "tenant-a", None), (_req(), "tenant-b", None)),
        ((_req(), "t", "v1"), (_req(), "t", "v2")),
        ((_req(model="m1"), "t", None), (_req(model="m2"), "t", None)),
        ((_req(temperature=0), "t", None), (_req(temperature=1), "t", None)),
        (
            (_req(tools=[{"type": "function", "function": {"name": "x"}}]), "t", None),
            (_req(), "t", None),
        ),
        ((_req(response_format={"type": "json_object"}), "t", None), (_req(), "t", None)),
    ],
)
def test_scope_separates_tenants_versions_models_and_parameters(a, b):
    assert cache_scope(*a) != cache_scope(*b)


def test_scope_ignores_messages_and_non_semantic_fields():
    a = _req(user="alice", metadata={"x": 1})
    b = _req(messages=[{"role": "user", "content": "something else"}])

    assert cache_scope(a, "t", None) == cache_scope(b, "t", None)


def test_exact_key_depends_on_messages_and_scope():
    scope = cache_scope(_req(), "t", None)
    other_scope = cache_scope(_req(), "u", None)

    same = exact_key(scope, _req())
    assert same == exact_key(scope, _req())
    assert same != exact_key(scope, _req(messages=[{"role": "user", "content": "hello"}]))
    assert same != exact_key(other_scope, _req())


def test_semantic_text_renders_roles_and_non_text_content():
    req = _req(
        messages=[
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": None},
        ]
    )

    lines = semantic_text(req).splitlines()
    assert lines[0] == "system: be brief"
    assert lines[1] == 'user: [{"text": "hi", "type": "text"}]'
    assert lines[2] == "assistant: null"


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [({}, True), ({"n": 1}, True), ({"n": 2}, False), ({"stream": True}, False)],
)
def test_is_cacheable(overrides, expected):
    assert is_cacheable(_req(**overrides)) is expected


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"choices": [{"finish_reason": "stop"}]}, True),
        (200, {"choices": [{"finish_reason": "tool_calls"}]}, True),
        (200, {"choices": [{"finish_reason": "length"}]}, False),
        (200, {"choices": []}, False),
        (200, {}, False),
        (200, {"choices": ["bad"]}, False),
        (429, {"choices": [{"finish_reason": "stop"}]}, False),
    ],
)
def test_is_storable(status, body, expected):
    assert is_storable(status, body) is expected


def test_cache_hit_validates_similarity():
    assert CacheHit(kind="exact", body={}, similarity=1.0).kind == "exact"
    with pytest.raises(ValidationError):
        CacheHit(kind="semantic", body={}, similarity=1.5)


def test_verification_defaults_to_zero_usage_and_entry_is_frozen():
    from app.domain.cache import SemanticEntry, Verification

    v = Verification(same_answer=False, model="m")
    assert v.usage.total_tokens == 0
    entry = SemanticEntry(vector=[1.0], text="user: hi")
    with pytest.raises(ValidationError):
        entry.text = "x"
