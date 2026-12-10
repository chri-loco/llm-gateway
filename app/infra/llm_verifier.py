"""``HitVerifier`` backed by a small LLM: asks whether two requests have the same correct answer."""

from app.domain.cache import Verification
from app.domain.chat import ChatCompletionRequest, ChatMessage
from app.domain.ports import ChatProvider

VERIFY_PROMPT = (
    "Two users asked these questions:\nA: {cached}\nB: {text}\n"
    "Would one correct answer to A also be a correct and complete answer to B? "
    "Differences in numbers, units, direction, negation, entities or scope mean NO. "
    "Reply with exactly one word: YES or NO."
)


class VerifierError(RuntimeError):
    """The verifier could not give a verdict (provider error or unexpected reply)."""


def parse_yes_no(text: str) -> bool | None:
    """Read a one-word YES/NO reply.

    Args:
        text: Model reply.

    Returns:
        True for YES, False for NO, None for anything else.
    """
    word = text.strip().strip(".!*\"'`").upper()
    if word.startswith("YES"):
        return True
    if word.startswith("NO"):
        return False
    return None


class LlmHitVerifier:
    """Verify semantic candidates with one cheap, deterministic chat completion."""

    def __init__(self, provider: ChatProvider, model: str, max_tokens: int = 512) -> None:
        """Bind the verifier to a provider and model.

        Args:
            provider: Provider that runs the check.
            model: Small, fast model (e.g. ``openai/gpt-oss-20b``).
            max_tokens: Output cap; reasoning models spend part of it before answering.
        """
        self._provider = provider
        self._model = model
        self._max_tokens = max_tokens

    async def verify(self, cached_text: str, text: str) -> Verification:
        """Ask the model whether the cached answer also fits the new request.

        Args:
            cached_text: ``semantic_text`` of the cached request.
            text: ``semantic_text`` of the new request.

        Returns:
            The verdict and the tokens it cost.

        Raises:
            VerifierError: If the provider fails or the reply is not YES or NO.
        """
        prompt = VERIFY_PROMPT.format(cached=cached_text, text=text)
        request = ChatCompletionRequest(
            model=self._model,
            messages=[ChatMessage(role="user", content=prompt)],
            temperature=0,
            max_tokens=self._max_tokens,
            reasoning_effort="low",
        )
        reply = await self._provider.complete(request)
        if not reply.ok:
            msg = f"verifier call failed with HTTP {reply.status_code}"
            raise VerifierError(msg)
        try:
            content = reply.body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = None
        verdict = parse_yes_no(content) if isinstance(content, str) else None
        if verdict is None:
            raise VerifierError("verifier reply is neither YES nor NO")
        return Verification(same_answer=verdict, model=self._model, usage=reply.usage)
