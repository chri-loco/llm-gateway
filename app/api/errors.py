"""Turn FastAPI validation errors into OpenAI-format 400 responses on ``/v1`` routes."""

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from app.domain.chat import openai_error


def _describe(exc: RequestValidationError) -> str:
    """Summarise validation errors as ``field: problem`` pairs.

    Args:
        exc: The validation error raised by FastAPI.

    Returns:
        A short, human-readable message.
    """
    parts = []
    for error in exc.errors():
        location = ".".join(str(p) for p in error.get("loc", ()) if p != "body")
        parts.append(f"{location or 'body'}: {error.get('msg', 'invalid')}")
    return "; ".join(parts) or "invalid request"


async def openai_validation_handler(request: Request, exc: Exception) -> Response:
    """Answer validation errors like OpenAI does on ``/v1``, keep FastAPI's format elsewhere.

    Any other exception type is re-raised unchanged.

    Args:
        request: The failing request.
        exc: The ``RequestValidationError``.

    Returns:
        HTTP 400 with an OpenAI error body on ``/v1`` paths, FastAPI's default 422 otherwise.
    """
    if not isinstance(exc, RequestValidationError):
        raise exc
    if request.url.path.startswith("/v1/"):
        body = openai_error(_describe(exc), "invalid_request_error", "invalid_request")
        return JSONResponse(body, status_code=400)
    return await request_validation_exception_handler(request, exc)


def register_error_handlers(app: FastAPI) -> None:
    """Install the gateway's exception handlers.

    Args:
        app: The FastAPI application.
    """
    app.add_exception_handler(RequestValidationError, openai_validation_handler)
