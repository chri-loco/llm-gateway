"""Model cascade: send each request to the cheapest model likely to answer it well.

A client asks for the alias model (``auto``). Three stages decide who answers:

1. **Rules** (``route``): requests that a small model is known to handle badly go straight to the
   large tier: tool calls, long inputs, code, proofs and multi-step reasoning prompts.
2. **Small tier**: everything else goes to the small model, told to answer ``ESCALATE`` when it is
   not confident (``small_tier_request``).
3. **Gate** (``gate``): the small answer is accepted only if it is a complete, non-empty answer and
   not an escalation or a refusal; otherwise the large tier answers the original request.

All of it is pure: the calls are made by ``app/services/cascade.py``.
"""

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.domain.chat import ChatCompletionRequest, ChatMessage, ProviderReply

Tier = Literal["small", "large"]

ESCALATE_TOKEN = "ESCALATE"

SMALL_TIER_INSTRUCTION = (
    "Answer the user's request directly. If you are not confident that you can answer it "
    f"correctly and completely, reply with exactly {ESCALATE_TOKEN} and nothing else."
)

HARD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("code", re.compile(r"```|\bdef \w+\(|\bfunction \w+\(|\bclass \w+[:({]")),
    ("proof", re.compile(r"\b(prove|proof|derive|theorem|lemma)\b", re.IGNORECASE)),
    (
        "multi_step",
        re.compile(
            r"\b(step[- ]by[- ]step|trade-?offs?|compare and contrast|design an? |"
            r"architecture for|root cause|optimi[sz]e)",
            re.IGNORECASE,
        ),
    ),
)
"""Rule name → pattern; a match in the request text sends it to the large tier."""

_REFUSALS = re.compile(
    r"^\s*(i'?m sorry|sorry|i (?:can(?:no|')t|am unable to|don'?t know)|i'?m not able to)",
    re.IGNORECASE,
)


class CascadeDecision(BaseModel):
    """Which tier the rules pick.

    Attributes:
        tier: ``small`` or ``large``.
        reason: Deciding rule: ``simple``, ``tools``, ``long_input`` or a ``HARD_PATTERNS`` name.
    """

    model_config = ConfigDict(frozen=True)

    tier: Tier
    reason: str


class GateVerdict(BaseModel):
    """Whether a small-tier answer can be returned.

    Attributes:
        accepted: True to return it, False to ask the large tier.
        reason: ``ok``, ``error``, ``empty``, ``truncated``, ``escalate`` or ``refusal``.
    """

    model_config = ConfigDict(frozen=True)

    accepted: bool
    reason: str


def request_text(request: ChatCompletionRequest) -> str:
    """Text of every message, joined: what the rules look at.

    Args:
        request: Client request.

    Returns:
        String contents and ``text`` parts, one per line.
    """
    parts: list[str] = []
    for message in request.messages:
        content = message.content
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
    return "\n".join(parts)


def route(request: ChatCompletionRequest, max_small_chars: int) -> CascadeDecision:
    """Apply the rules.

    Args:
        request: Client request.
        max_small_chars: Longer request texts go to the large tier.

    Returns:
        The tier and the rule that chose it.
    """
    extras: dict[str, Any] = request.model_extra or {}
    if extras.get("tools") or extras.get("functions"):
        return CascadeDecision(tier="large", reason="tools")
    text = request_text(request)
    if len(text) > max_small_chars:
        return CascadeDecision(tier="large", reason="long_input")
    for reason, pattern in HARD_PATTERNS:
        if pattern.search(text):
            return CascadeDecision(tier="large", reason=reason)
    return CascadeDecision(tier="small", reason="simple")


def small_tier_request(request: ChatCompletionRequest, model: str) -> ChatCompletionRequest:
    """The request as the small tier sees it: its model, plus the escalation instruction.

    Args:
        request: Client request.
        model: Small-tier model.

    Returns:
        A copy with ``model`` set and a system message prepended.
    """
    instruction = ChatMessage(role="system", content=SMALL_TIER_INSTRUCTION)
    return request.model_copy(update={"model": model, "messages": [instruction, *request.messages]})


def _first_choice(body: dict[str, Any]) -> tuple[Any, Any]:
    """Content and finish reason of the first choice.

    Args:
        body: Provider response.

    Returns:
        ``(content, finish_reason)``; Nones when missing.
    """
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, None
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content, choices[0].get("finish_reason")


def gate(reply: ProviderReply) -> GateVerdict:
    """Decide whether the small tier's answer is good enough to return.

    Args:
        reply: Small-tier reply (after the router's retries and fallbacks).

    Returns:
        The verdict. Errors, empty or truncated answers, escalations and refusals are rejected.
    """
    if not reply.ok:
        return GateVerdict(accepted=False, reason="error")
    content, finish_reason = _first_choice(reply.body)
    if not isinstance(content, str) or not content.strip():
        return GateVerdict(accepted=False, reason="empty")
    if content.strip().upper().startswith(ESCALATE_TOKEN):
        return GateVerdict(accepted=False, reason="escalate")
    if finish_reason == "length":
        return GateVerdict(accepted=False, reason="truncated")
    if _REFUSALS.match(content):
        return GateVerdict(accepted=False, reason="refusal")
    return GateVerdict(accepted=True, reason="ok")
