import pytest

from app.domain.cascade import (
    ESCALATE_TOKEN,
    SMALL_TIER_INSTRUCTION,
    gate,
    request_text,
    route,
    small_tier_request,
)
from app.domain.chat import ChatCompletionRequest, ProviderReply


def _request(content="What is the capital of Italy?", **extra):
    return ChatCompletionRequest(
        model="auto", messages=[{"role": "user", "content": content}], **extra
    )


@pytest.mark.parametrize(
    ("content", "tier", "reason"),
    [
        ("What is the capital of Italy?", "small", "simple"),
        ("Translate 'good morning' to French.", "small", "simple"),
        ("Fix this:\n```python\nprint(1\n```", "large", "code"),
        ("def add(a, b): return a - b  -- what's wrong?", "large", "code"),
        ("Prove that the square root of 2 is irrational.", "large", "proof"),
        ("Explain step by step how TCP handshakes work.", "large", "multi_step"),
        ("What are the trade-offs between Redis and Memcached?", "large", "multi_step"),
        ("Design a URL shortener.", "large", "multi_step"),
        ("x" * 101, "large", "long_input"),
    ],
)
def test_route_rules(content, tier, reason):
    decision = route(_request(content), max_small_chars=100)

    assert (decision.tier, decision.reason) == (tier, reason)


def test_tools_go_to_large_tier():
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]

    assert route(_request(tools=tools), 1000).reason == "tools"
    assert route(_request(functions=[{"name": "f"}]), 1000).reason == "tools"


def test_request_text_reads_strings_and_text_parts():
    request = ChatCompletionRequest(
        model="auto",
        messages=[
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url"}]},
            {"role": "assistant", "content": None},
        ],
    )

    assert request_text(request) == "be brief\nhi"


def test_small_tier_request_adds_instruction_and_model():
    original = _request()

    small = small_tier_request(original, "small-model")

    assert small.model == "small-model"
    assert small.messages[0].role == "system"
    assert small.messages[0].content == SMALL_TIER_INSTRUCTION
    assert small.messages[1:] == original.messages
    assert original.model == "auto" and len(original.messages) == 1


def _reply(content="Rome.", finish="stop", status=200):
    body = {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]
    }
    return ProviderReply(provider="groq", status_code=status, body=body)


@pytest.mark.parametrize(
    ("reply", "accepted", "reason"),
    [
        (_reply(), True, "ok"),
        (_reply("I'm sure: Rome."), True, "ok"),
        (_reply(status=503), False, "error"),
        (_reply(None), False, "empty"),
        (_reply("   "), False, "empty"),
        (_reply(ESCALATE_TOKEN), False, "escalate"),
        (_reply(" escalate."), False, "escalate"),
        (_reply("Rome is", finish="length"), False, "truncated"),
        (_reply("I'm sorry, I can't help with that."), False, "refusal"),
        (_reply("I don't know."), False, "refusal"),
        (ProviderReply(provider="g", status_code=200, body={"choices": []}), False, "empty"),
        (ProviderReply(provider="g", status_code=200, body={"choices": ["x"]}), False, "empty"),
        (
            ProviderReply(provider="g", status_code=200, body={"choices": [{"message": "x"}]}),
            False,
            "empty",
        ),
    ],
)
def test_gate(reply, accepted, reason):
    verdict = gate(reply)

    assert (verdict.accepted, verdict.reason) == (accepted, reason)
