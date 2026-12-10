import pytest
from pydantic import ValidationError

from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage, openai_error


def test_request_keeps_unknown_openai_fields_for_forwarding():
    req = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [{"role": "user", "content": "hi", "name": "bob"}],
            "top_p": 0.5,
            "tools": [{"type": "function"}],
        }
    )

    dumped = req.model_dump(exclude_none=True)
    assert dumped["top_p"] == 0.5
    assert dumped["tools"] == [{"type": "function"}]
    assert dumped["messages"][0]["name"] == "bob"
    assert req.stream is False


@pytest.mark.parametrize(
    "body",
    [
        {"model": "", "messages": [{"role": "user", "content": "x"}]},
        {"model": "m", "messages": []},
        {"model": "m"},
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
    ],
)
def test_request_rejects_invalid_bodies(body):
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate(body)


def test_usage_from_response_reads_counts_and_total():
    usage = TokenUsage.from_response({"usage": {"prompt_tokens": 12, "completion_tokens": 3}})

    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (12, 3, 15)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"usage": None},
        {"usage": "bad"},
        {"usage": {"prompt_tokens": -1, "completion_tokens": "3"}},
        {"usage": {"prompt_tokens": True}},
    ],
)
def test_usage_from_response_tolerates_missing_or_bad_values(body):
    assert TokenUsage.from_response(body) == TokenUsage()


@pytest.mark.parametrize(("status", "ok"), [(200, True), (299, True), (429, False), (502, False)])
def test_provider_reply_ok(status, ok):
    assert ProviderReply(provider="p", status_code=status, body={}).ok is ok


def test_openai_error_shape():
    assert openai_error("boom", "server_error", "x") == {
        "error": {"message": "boom", "type": "server_error", "code": "x"}
    }
