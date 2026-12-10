"""Ports: interfaces the services need, implemented in ``app/infra``."""

from typing import Protocol, runtime_checkable

from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.domain.usage import UsageRecord


@runtime_checkable
class ChatProvider(Protocol):
    """An LLM provider that serves OpenAI-format chat completions."""

    @property
    def name(self) -> str:
        """Short provider name used in records and metrics, e.g. ``groq``."""
        ...

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        """Send one non-streaming chat completion.

        Implementations never raise for HTTP or network failures: they return a reply with
        the status code and an OpenAI-format error body.

        Args:
            request: The validated client request.
        """
        ...


@runtime_checkable
class UsageSink(Protocol):
    """A destination for usage records: database ledger, metrics..."""

    async def record(self, record: UsageRecord) -> None:
        """Persist or export one usage record.

        Args:
            record: The record to store.
        """
        ...
