"""Cache keys and policy: what can be cached and which requests may share an answer.

Two requests may share a cached answer only if they have the same **scope**: same tenant, model,
prompt version and every generation parameter (temperature, tools, response format...). The exact
key adds the messages; the semantic cache compares message embeddings within one scope. So a tenant
never receives another tenant's answer, and a request never receives an answer generated with
different parameters.

Embedding similarity alone is not a safe reason to reuse an answer ("10 km to miles" and "10 miles
to km" are 0.99 similar), so a semantic candidate is only served after a ``HitVerifier`` confirms
that both questions have the same correct answer.
"""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.chat import ChatCompletionRequest, TokenUsage

CacheKind = Literal["exact", "semantic"]

# Request fields that never change the answer, so they are left out of the scope.
_NON_SEMANTIC_FIELDS = frozenset({"messages", "stream", "stream_options", "user", "metadata"})


def _digest(payload: Any) -> str:
    """Hash a JSON-serialisable payload deterministically.

    Args:
        payload: Data to hash; dict keys are sorted so field order never matters.

    Returns:
        Hex SHA-256 digest.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cache_scope(request: ChatCompletionRequest, tenant: str, prompt_version: str | None) -> str:
    """Identify the set of requests allowed to share answers.

    Args:
        request: Client request.
        tenant: Tenant the answer belongs to.
        prompt_version: Prompt template version, if any.

    Returns:
        Hex digest of tenant, prompt version, model and every generation parameter.
    """
    params = request.model_dump(exclude_none=True, exclude=set(_NON_SEMANTIC_FIELDS))
    return _digest({"tenant": tenant, "prompt_version": prompt_version, "params": params})


def exact_key(scope: str, request: ChatCompletionRequest) -> str:
    """Key of the exact cache: scope plus the full conversation.

    Args:
        scope: Result of ``cache_scope``.
        request: Client request.

    Returns:
        Hex digest identifying this exact request.
    """
    messages = [m.model_dump(exclude_none=True) for m in request.messages]
    return _digest({"scope": scope, "messages": messages})


def semantic_text(request: ChatCompletionRequest) -> str:
    """Text embedded for the semantic cache: every message as ``role: content``.

    Non-text content (images, tool calls) is serialised as JSON, so it still influences similarity.

    Args:
        request: Client request.

    Returns:
        The conversation as one string, one message per line.
    """
    lines = []
    for message in request.messages:
        content = message.content
        text = content if isinstance(content, str) else json.dumps(content, sort_keys=True)
        lines.append(f"{message.role}: {text}")
    return "\n".join(lines)


def is_cacheable(request: ChatCompletionRequest) -> bool:
    """Whether the request can be answered from, or stored in, the cache.

    Streaming is not supported, and ``n > 1`` asks for several different samples, which a cached
    single answer cannot honour.

    Args:
        request: Client request.

    Returns:
        True when caching is allowed.
    """
    n = (request.model_extra or {}).get("n")
    return not request.stream and (n is None or n == 1)


def is_storable(status_code: int, body: dict[str, Any]) -> bool:
    """Whether a provider answer is worth caching.

    Only successful, complete answers are stored: errors would be replayed, and truncated answers
    (``finish_reason == "length"``) depend on ``max_tokens`` more than on the question.

    Args:
        status_code: Provider HTTP status.
        body: Provider response body.

    Returns:
        True when the answer can be stored.
    """
    if not 200 <= status_code < 300:
        return False
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    return all(isinstance(c, dict) and c.get("finish_reason") != "length" for c in choices)


class CacheHit(BaseModel):
    """An answer found in the cache.

    Attributes:
        kind: ``exact`` or ``semantic``.
        body: The stored provider response.
        similarity: Cosine similarity for semantic hits, 1.0 for exact hits.
        cached_text: ``semantic_text`` of the request that produced the answer (semantic hits).
    """

    model_config = ConfigDict(frozen=True)

    kind: CacheKind
    body: dict[str, Any]
    similarity: float = Field(ge=-1.0, le=1.0)
    cached_text: str | None = None


class SemanticEntry(BaseModel):
    """What the semantic index stores next to an answer.

    Attributes:
        vector: Unit-length embedding of the request.
        text: ``semantic_text`` of the request, needed to verify later candidates.
    """

    model_config = ConfigDict(frozen=True)

    vector: list[float]
    text: str


class Verification(BaseModel):
    """Verdict on a semantic candidate.

    Attributes:
        same_answer: True if the cached answer is also correct for the new request.
        model: Model that produced the verdict.
        usage: Tokens spent on the verdict (billed like any other call).
    """

    model_config = ConfigDict(frozen=True)

    same_answer: bool
    model: str
    usage: TokenUsage = TokenUsage()
