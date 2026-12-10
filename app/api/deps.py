"""FastAPI dependencies: hand the request handlers what ``app/main.py`` wired at startup."""

from collections.abc import Sequence

from fastapi import Request

from app.domain.ports import UsageSink
from app.services.chat import ChatService


def get_chat_service(request: Request) -> ChatService:
    """Return the chat service created in the app lifespan.

    Args:
        request: Current request (gives access to ``app.state``).

    Returns:
        The shared ``ChatService``.
    """
    service: ChatService = request.app.state.chat_service
    return service


def get_usage_sinks(request: Request) -> Sequence[UsageSink]:
    """Return the usage sinks created in the app lifespan.

    Args:
        request: Current request.

    Returns:
        The sinks (ledger, metrics); possibly empty.
    """
    sinks: Sequence[UsageSink] = request.app.state.usage_sinks
    return sinks
