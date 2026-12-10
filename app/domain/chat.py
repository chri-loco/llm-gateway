"""OpenAI chat-completion shapes the gateway relies on.

Only the fields the gateway reads are typed; every other OpenAI field is kept as an extra and
forwarded untouched, so new provider features pass through without code changes.
"""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    """One message of a conversation (``system``, ``user``, ``assistant``, ``tool``...).

    Attributes:
        role: Author of the message.
        content: Text, multimodal parts, or None (e.g. assistant tool calls).
    """

    model_config = ConfigDict(extra="allow")

    role: str = Field(min_length=1)
    content: str | list[dict[str, Any]] | None = None


class ChatCompletionRequest(BaseModel):
    """Body of ``POST /v1/chat/completions``.

    Attributes:
        model: Provider model id, e.g. ``openai/gpt-oss-20b``.
        messages: Conversation, at least one message.
        temperature: Sampling temperature, forwarded as-is.
        max_tokens: Output token cap, forwarded as-is.
        stream: Server-sent events requested; not supported yet.
    """

    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = False


class TokenUsage(BaseModel):
    """Token counts reported by the provider.

    Attributes:
        prompt_tokens: Input tokens billed.
        completion_tokens: Output tokens billed.
    """

    model_config = ConfigDict(frozen=True)

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """Input plus output tokens.

        Returns:
            The total token count.
        """
        return self.prompt_tokens + self.completion_tokens

    @classmethod
    def from_response(cls, body: Mapping[str, Any]) -> "TokenUsage":
        """Read the ``usage`` object of an OpenAI response, tolerating missing or bad values.

        Args:
            body: Parsed provider response.

        Returns:
            The usage, with zeros for anything missing or not a non-negative integer.
        """
        usage = body.get("usage")
        if not isinstance(usage, Mapping):
            return cls()

        def _count(key: str) -> int:
            """Extract one non-negative integer counter.

            Args:
                key: Counter name inside ``usage``.

            Returns:
                The value, or 0 when absent or invalid.
            """
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
            return 0

        return cls(
            prompt_tokens=_count("prompt_tokens"),
            completion_tokens=_count("completion_tokens"),
        )


class CascadeTrace(BaseModel):
    """What the model cascade did for a request (``model: auto``).

    Attributes:
        tier: Tier whose answer is returned: ``small`` or ``large``.
        reason: Why: the routing rule (``simple``, ``code``, ``long_input``...) or, after an
            escalation, the gate verdict (``escalate``, ``truncated``, ``empty``...).
        escalated: True if the small tier answered first and its answer was rejected.
        discarded_model: Model of the rejected small-tier answer, when escalated.
        discarded_usage: Tokens of that rejected answer: paid for, never shown.
    """

    model_config = ConfigDict(frozen=True)

    tier: str
    reason: str
    escalated: bool = False
    discarded_model: str | None = None
    discarded_usage: TokenUsage = TokenUsage()


class ProviderReply(BaseModel):
    """What a provider returned, success or failure, already in OpenAI format.

    Attributes:
        provider: Name of the provider that answered.
        status_code: HTTP status to return to the client.
        body: OpenAI-format response or error object.
        usage: Tokens billed for this call (zero on errors).
        retry_after_s: The provider's ``Retry-After`` in seconds, if it sent one.
        served_model: Model that produced the reply, when routing changed or confirmed it.
        attempts: Provider calls made to produce this reply (retries and fallbacks included).
        fallback: True if the reply comes from a fallback target, not the requested one.
        cascade: What the model cascade did, when the request went through it.
    """

    model_config = ConfigDict(frozen=True)

    provider: str
    status_code: int
    body: dict[str, Any]
    usage: TokenUsage = TokenUsage()
    retry_after_s: float | None = None
    served_model: str | None = None
    attempts: int = Field(default=1, ge=0)
    fallback: bool = False
    cascade: CascadeTrace | None = None

    @property
    def ok(self) -> bool:
        """Whether the provider call succeeded.

        Returns:
            True for 2xx status codes.
        """
        return 200 <= self.status_code < 300


def openai_error(message: str, error_type: str, code: str | None = None) -> dict[str, Any]:
    """Build an error body in the OpenAI format, so SDK clients parse it natively.

    Args:
        message: Human-readable explanation.
        error_type: OpenAI error type, e.g. ``invalid_request_error``.
        code: Optional machine-readable code.

    Returns:
        ``{"error": {"message", "type", "code"}}``.
    """
    return {"error": {"message": message, "type": error_type, "code": code}}
