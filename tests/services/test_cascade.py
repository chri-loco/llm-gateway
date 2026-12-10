from app.domain.cascade import SMALL_TIER_INSTRUCTION
from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage
from app.domain.resilience import Target
from app.services.cascade import CascadeProvider

SMALL = Target(provider="groq", model="small")
LARGE = Target(provider="groq", model="large")


def _reply(content, model, attempts=1, tokens=10):
    body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    return ProviderReply(
        provider="groq",
        status_code=200,
        body=body,
        usage=TokenUsage(prompt_tokens=tokens, completion_tokens=tokens),
        served_model=model,
        attempts=attempts,
    )


class FakeRouter:
    def __init__(self, small_answer="Rome."):
        self.small_answer = small_answer
        self.calls = []

    @property
    def name(self):
        return "groq"

    async def complete(self, request):
        self.calls.append(("direct", request.model, request))
        return _reply("direct", request.model)

    async def complete_on(self, target, request):
        self.calls.append((target.model, request.model, request))
        if target == SMALL:
            return _reply(self.small_answer, "small", attempts=2, tokens=5)
        return _reply("Large answer.", "large")


def _cascade(router):
    return CascadeProvider(router, alias="auto", small=SMALL, large=LARGE, max_small_chars=1000)


def _request(content="Capital of Italy?", model="auto"):
    return ChatCompletionRequest(model=model, messages=[{"role": "user", "content": content}])


async def test_other_models_pass_through():
    router = FakeRouter()

    reply = await _cascade(router).complete(_request(model="openai/gpt-oss-120b"))

    assert reply.cascade is None
    assert [c[0] for c in router.calls] == ["direct"]
    assert _cascade(router).name == "groq"


async def test_simple_request_answered_by_small_tier():
    router = FakeRouter()

    reply = await _cascade(router).complete(_request())

    assert reply.body["choices"][0]["message"]["content"] == "Rome."
    assert (reply.cascade.tier, reply.cascade.reason, reply.cascade.escalated) == (
        "small",
        "simple",
        False,
    )
    [(target, _, sent)] = router.calls
    assert target == "small"
    assert sent.messages[0].content == SMALL_TIER_INSTRUCTION


async def test_rejected_small_answer_escalates_with_its_cost_kept():
    router = FakeRouter(small_answer="ESCALATE")

    reply = await _cascade(router).complete(_request())

    assert reply.body["choices"][0]["message"]["content"] == "Large answer."
    trace = reply.cascade
    assert (trace.tier, trace.reason, trace.escalated) == ("large", "escalate", True)
    assert trace.discarded_model == "small"
    assert trace.discarded_usage.total_tokens == 10
    assert reply.attempts == 3  # 2 small + 1 large
    large_call = router.calls[1]
    assert large_call[0] == "large"
    assert all(m.content != SMALL_TIER_INSTRUCTION for m in large_call[2].messages)


async def test_hard_request_goes_straight_to_large_tier():
    router = FakeRouter()

    reply = await _cascade(router).complete(_request("Prove Fermat's little theorem."))

    assert (reply.cascade.tier, reply.cascade.reason) == ("large", "proof")
    assert [c[0] for c in router.calls] == ["large"]
