import pytest

from app.domain.chat import ProviderReply, TokenUsage
from app.infra.llm_verifier import LlmHitVerifier, VerifierError, parse_yes_no


class FakeProvider:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    @property
    def name(self):
        return "fake"

    async def complete(self, request):
        self.requests.append(request)
        return self.reply


def _reply(content, status=200):
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    return ProviderReply(
        provider="fake",
        status_code=status,
        body=body,
        usage=TokenUsage(prompt_tokens=120, completion_tokens=30),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [("YES", True), (" yes.", True), ("**NO**", False), ("No", False), ("maybe", None), ("", None)],
)
def test_parse_yes_no(text, expected):
    assert parse_yes_no(text) is expected


async def test_verify_sends_both_questions_deterministically_and_returns_usage():
    provider = FakeProvider(_reply("YES"))

    verifier = LlmHitVerifier(provider, "small")

    result = await verifier.verify("user: 10 km to mi", "user: 10 mi to km")

    assert result.same_answer is True
    assert (result.model, result.usage.total_tokens) == ("small", 150)
    [request] = provider.requests
    assert request.model == "small"
    assert request.temperature == 0
    assert request.model_extra["reasoning_effort"] == "low"
    prompt = request.messages[0].content
    assert "A: user: 10 km to mi" in prompt
    assert "B: user: 10 mi to km" in prompt


async def test_no_verdict_is_returned():
    result = await LlmHitVerifier(FakeProvider(_reply("NO")), "small").verify("a", "b")

    assert result.same_answer is False


@pytest.mark.parametrize(
    "reply",
    [
        _reply("YES", status=429),
        _reply("I am not sure"),
        ProviderReply(provider="fake", status_code=200, body={"choices": []}),
        _reply(None),
    ],
)
async def test_failures_raise(reply):
    with pytest.raises(VerifierError):
        await LlmHitVerifier(FakeProvider(reply), "small").verify("a", "b")
