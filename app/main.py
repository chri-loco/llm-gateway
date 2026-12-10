"""FastAPI application entrypoint and composition root: builds and wires every component."""

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import version

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis

from app.api import chat
from app.api.errors import register_error_handlers
from app.config import Settings, get_settings
from app.domain.ports import ChatProvider, ResponseCache, UsageSink
from app.infra.db import create_engine
from app.infra.embeddings import FastEmbedEmbedder
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.providers.openai_compatible import OpenAICompatibleProvider
from app.infra.redis_cache import RedisResponseCache
from app.infra.telemetry import OtelUsageMetrics, Telemetry, create_telemetry
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService, SemanticCacheConfig

APP_VERSION = version("llm-gateway")

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    """Current time in UTC, injected into the services as their clock.

    Returns:
        A timezone-aware datetime.
    """
    return datetime.now(UTC)


async def _create_cache(
    cfg: Settings, stack: AsyncExitStack, provider: ChatProvider
) -> tuple[ResponseCache | None, SemanticCacheConfig | None]:
    """Build the response cache and the semantic lookup settings from the configuration.

    Startup never fails because of the cache: if Redis or the embedding model is unavailable,
    the error is logged and the gateway runs without that part (requests then go to the
    provider). Restart once Redis is back to recreate the vector index.

    Args:
        cfg: Application settings.
        stack: Exit stack that closes the Redis client on shutdown.
        provider: Provider that runs the semantic-hit verifier.

    Returns:
        The cache (None when disabled) and the semantic settings (None when disabled or the
        index or model could not be prepared).
    """
    if not cfg.cache_enabled:
        return None, None
    redis = Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password.get_secret_value() or None,
    )
    stack.push_async_callback(redis.aclose)
    cache = RedisResponseCache(redis, cfg.embedding_dimensions, cfg.cache_ttl_s)
    if not cfg.semantic_cache_enabled:
        return cache, None
    embedder = FastEmbedEmbedder(
        cfg.embedding_model, cfg.embedding_dimensions, cfg.embedding_cache_dir
    )
    try:
        await cache.ensure_index()
        await embedder.warm_up()
    except Exception:
        logger.exception("semantic cache unavailable; running with the exact cache only")
        return cache, None
    semantic = SemanticCacheConfig(
        embedder=embedder,
        verifier=LlmHitVerifier(provider, cfg.semantic_verifier_model),
        min_similarity=cfg.semantic_min_similarity,
        max_chars=cfg.semantic_max_chars,
    )
    return cache, semantic


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application and register its routes.

    Args:
        settings: Configuration; defaults to the process settings from the environment.

    Returns:
        The configured FastAPI application. Provider client, database engine, cache and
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
        async with (
            AsyncExitStack() as stack,
            httpx.AsyncClient(timeout=cfg.provider_timeout_s) as client,
        ):
            sinks: list[UsageSink] = []
            if engine is not None:
                sinks.append(SqlUsageRepository(engine))
            if telemetry is not None:
                telemetry.instrument_client(client)
                sinks.append(OtelUsageMetrics(telemetry.meter()))
            provider = OpenAICompatibleProvider(
                cfg.provider_name, cfg.provider_base_url, api_key, client
            )
            cache, semantic = await _create_cache(cfg, stack, provider)
            application.state.chat_service = ChatService(
                provider, clock=_utc_now, cache=cache, semantic=semantic
            )
            application.state.response_cache = cache
            application.state.semantic_cache = semantic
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
