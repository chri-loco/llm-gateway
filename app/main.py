"""FastAPI application entrypoint and composition root: builds and wires every component."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import version

import httpx
from fastapi import FastAPI

from app.api import chat
from app.api.errors import register_error_handlers
from app.config import Settings, get_settings
from app.domain.ports import UsageSink
from app.infra.db import create_engine
from app.infra.providers.openai_compatible import OpenAICompatibleProvider
from app.infra.telemetry import OtelUsageMetrics, Telemetry, create_telemetry
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService

APP_VERSION = version("llm-gateway")


def _utc_now() -> datetime:
    """Current time in UTC, injected into the services as their clock.

    Returns:
        A timezone-aware datetime.
    """
    return datetime.now(UTC)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application and register its routes.

    Args:
        settings: Configuration; defaults to the process settings from the environment.

    Returns:
        The configured FastAPI application. Provider client, database engine and
        telemetry are created when the app starts and closed when it stops.
    """
    cfg = settings or get_settings()
    telemetry: Telemetry | None = None
    if cfg.otel_enabled:
        telemetry = create_telemetry(cfg.otel_service_name, cfg.otel_endpoint)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Create shared resources on startup and release them on shutdown.

        Args:
            application: The app being started.

        Yields:
            Control to the server while the app is running.
        """
        api_key = cfg.provider_api_key.get_secret_value() if cfg.provider_api_key else None
        engine = create_engine(cfg.database_url) if cfg.usage_ledger_enabled else None
        async with httpx.AsyncClient(timeout=cfg.provider_timeout_s) as client:
            sinks: list[UsageSink] = []
            if engine is not None:
                sinks.append(SqlUsageRepository(engine))
            if telemetry is not None:
                telemetry.instrument_client(client)
                sinks.append(OtelUsageMetrics(telemetry.meter()))
            provider = OpenAICompatibleProvider(
                cfg.provider_name, cfg.provider_base_url, api_key, client
            )
            application.state.chat_service = ChatService(provider, clock=_utc_now)
            application.state.usage_sinks = sinks
            try:
                yield
            finally:
                if engine is not None:
                    await engine.dispose()
                if telemetry is not None:
                    telemetry.shutdown()

    application = FastAPI(title="llm-gateway", version=APP_VERSION, lifespan=lifespan)
    register_error_handlers(application)
    application.include_router(chat.router)

    @application.get("/health", tags=["ops"])
    async def health() -> dict[str, str]:
        """Liveness probe.

        Returns:
            The service status and version.
        """
        return {"status": "ok", "version": APP_VERSION}

    if telemetry is not None:
        telemetry.instrument_app(application)
    return application
