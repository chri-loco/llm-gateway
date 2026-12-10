"""Client for any provider exposing the OpenAI chat-completions API (Groq, OpenAI...)."""

import math
from collections.abc import Mapping
from typing import Any

import httpx

from app.domain.chat import ChatCompletionRequest, ProviderReply, TokenUsage, openai_error


def parse_retry_after(headers: Mapping[str, str]) -> float | None:
    """Read ``Retry-After`` given in seconds (the form LLM APIs use; HTTP dates are ignored).

    Args:
        headers: Response headers (case-insensitive mapping).

    Returns:
        Non-negative seconds, or None when absent or not a number.
    """
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if math.isnan(seconds) or seconds < 0:
        return None
    return seconds


class OpenAICompatibleProvider:
    """Forward chat completions to ``{base_url}/chat/completions``.

    HTTP and network failures are turned into OpenAI-format error replies, never exceptions,
    so the service can record every request uniformly.
    """

    def __init__(
        self, name: str, base_url: str, api_key: str | None, client: httpx.AsyncClient
    ) -> None:
        """Configure the provider.

        Args:
            name: Short name used in records and metrics, e.g. ``groq``.
            base_url: API root, e.g. ``https://api.groq.com/openai/v1``.
            api_key: Bearer token; None sends no ``Authorization`` header.
            client: Shared HTTP client (connection pooling, timeouts, tracing).
        """
        self._name = name
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client

    @property
    def name(self) -> str:
        """Provider name.

        Returns:
            The name given at construction.
        """
        return self._name

    def _error(self, status_code: int, message: str, error_type: str) -> ProviderReply:
        """Build an error reply attributed to this provider.

        Args:
            status_code: Status to return to the client.
            message: Explanation, never containing credentials.
            error_type: OpenAI error type.

        Returns:
            The error reply with zero usage.
        """
        body = openai_error(message, error_type, code=f"provider_{self._name}")
        return ProviderReply(provider=self._name, status_code=status_code, body=body)

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Send one non-streaming chat completion.

        Args:
            request: Validated client request; extra OpenAI fields are forwarded.

        Returns:
            The provider's status and JSON body, or a 504/502 error reply on timeout or
            network failure, or a 502 when a successful response is not a JSON object.
        """
        payload = request.model_dump(exclude_none=True)
        try:
            response = await self._client.post(self._url, json=payload, headers=self._headers)
        except httpx.TimeoutException:
            return self._error(504, f"provider '{self._name}' timed out", "timeout")
        except httpx.TransportError as exc:
            message = f"provider '{self._name}' unreachable: {type(exc).__name__}"
            return self._error(502, message, "upstream_error")

        try:
            body: Any = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            status = 502 if response.is_success else response.status_code
            message = (
                f"provider '{self._name}' returned a non-JSON body (HTTP {response.status_code})"
            )
            return self._error(status, message, "upstream_error")

        return ProviderReply(
            provider=self._name,
            status_code=response.status_code,
            body=body,
            usage=TokenUsage.from_response(body),
            retry_after_s=None if response.is_success else parse_retry_after(response.headers),
        )
