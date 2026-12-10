"""FastAPI dependencies: hand the request handlers what ``app/main.py`` wired at startup."""

import hmac
from collections.abc import Sequence
from typing import Annotated

from fastapi import Header, HTTPException, Request
from pydantic import SecretStr

from app.domain.access import bearer_token
from app.domain.chaos import ChaosControl
from app.domain.ports import UsageSink
from app.services.access import AccessGrant, AccessService
from app.services.chat import ChatService
from app.services.router import ProviderRouter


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


def get_router(request: Request) -> ProviderRouter:
    """Return the provider router created in the app lifespan.

    Args:
        request: Current request.

    Returns:
        The shared ``ProviderRouter``.
    """
    router: ProviderRouter = request.app.state.router
    return router


def get_chaos_control(request: Request) -> ChaosControl | None:
    """Return the chaos settings, if chaos is enabled.

    Args:
        request: Current request.

    Returns:
        The shared ``ChaosControl``, or None when ``LLMGW_CHAOS_ENABLED`` is false.
    """
    chaos: ChaosControl | None = request.app.state.chaos
    return chaos


def require_admin(
    request: Request,
    x_llmgw_admin_token: Annotated[str | None, Header()] = None,
) -> None:
    """Allow the request only with the configured admin token.

    Args:
        request: Current request.
        x_llmgw_admin_token: Token sent by the caller.

    Raises:
        HTTPException: 404 when no admin token is configured (admin API disabled), 401 when the
            token is missing or wrong.
    """
    expected: SecretStr = request.app.state.admin_token
    secret = expected.get_secret_value()
    if not secret:
        raise HTTPException(status_code=404, detail="Not Found")
    sent = x_llmgw_admin_token or ""
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="invalid admin token")


def get_access_service(request: Request) -> AccessService | None:
    """Return the governance service, if authentication is enabled.

    Args:
        request: Current request.

    Returns:
        The shared ``AccessService``, or None when ``LLMGW_AUTH_ENABLED`` is false.
    """
    service: AccessService | None = request.app.state.access_service
    return service


async def authorize(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> AccessGrant | None:
    """Authenticate the caller's virtual key and apply its rate limit and budget.

    Refusals raise ``AccessDenied``, turned into an OpenAI error by ``app/api/errors.py``.

    Args:
        request: Current request.
        authorization: ``Bearer llmgw_...`` header.

    Returns:
        The grant, or None when authentication is disabled.
    """
    service = get_access_service(request)
    if service is None:
        return None
    return await service.authorize(bearer_token(authorization))
