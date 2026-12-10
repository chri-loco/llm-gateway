"""FastAPI application entrypoint and composition root: builds and wires every component."""

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import version

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis

from app.api import admin, chat
from app.api.errors import register_error_handlers
from app.config import Settings, get_settings
from app.domain.chaos import ChaosControl
from app.domain.ports import ChatProvider, ResilienceEvents, ResponseCache, UsageSink
from app.domain.resilience import CircuitBreaker
from app.infra.chaos import ChaosProvider
from app.infra.db import create_engine
from app.infra.embeddings import FastEmbedEmbedder
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.providers.openai_compatible import OpenAICompatibleProvider
from app.infra.redis_cache import RedisResponseCache
from app.infra.telemetry import (
    OtelResilienceMetrics,
    OtelUsageMetrics,
    Telemetry,
    create_telemetry,
)
from app.infra.usage_repository import SqlUsageRepository
from app.services.chat import ChatService, SemanticCacheConfig
from app.services.router import ProviderRouter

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


def _create_providers(
    cfg: Settings, client: httpx.AsyncClient, chaos: ChaosControl | None
) -> dict[str, ChatProvider]:
    """Build the configured providers, wrapped by the chaos injector when it is enabled.

    Args:
        cfg: Application settings.
        client: Shared HTTP client.
        chaos: Chaos settings, or None when chaos is disabled.

    Returns:
        Provider name → provider.
    """
    keys = {
        cfg.provider_name: (cfg.provider_base_url, cfg.provider_api_key),
    }
    if cfg.secondary_provider_name:
        keys[cfg.secondary_provider_name] = (
            cfg.secondary_provider_base_url,
            cfg.secondary_provider_api_key,
        )
    providers: dict[str, ChatProvider] = {}
    for name, (base_url, secret) in keys.items():
        api_key = secret.get_secret_value() if secret else None
        provider: ChatProvider = OpenAICompatibleProvider(name, base_url, api_key, client)
        if chaos is not None:
            provider = ChaosProvider(provider, chaos)
        providers[name] = provider
    return providers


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
        engine = create_engine(cfg.database_url) if cfg.usage_ledger_enabled else None
        async with (
            AsyncExitStack() as stack,
            httpx.AsyncClient(timeout=cfg.provider_timeout_s) as client,
        ):
            sinks: list[UsageSink] = []
            if engine is not None:
                sinks.append(SqlUsageRepository(engine))
            events: ResilienceEvents | None = None
            if telemetry is not None:
                telemetry.instrument_client(client)
                sinks.append(OtelUsageMetrics(telemetry.meter()))
                events = OtelResilienceMetrics(telemetry.meter(), lambda: router.breaker_states())
            chaos = ChaosControl(cfg.provider_names) if cfg.chaos_enabled else None
            providers = _create_providers(cfg, client, chaos)
            router = ProviderRouter(
                providers,
                primary=cfg.provider_name,
                fallbacks=cfg.fallback_models,
                policy=cfg.retry_policy,
                breaker_factory=lambda: CircuitBreaker(
                    cfg.breaker_failure_threshold, cfg.breaker_cooldown_s, cfg.breaker_probes
                ),
                events=events,
            )
            # The verifier calls the primary provider directly: it must fail fast, not retry.
            cache, semantic = await _create_cache(cfg, stack, providers[cfg.provider_name])
            application.state.chat_service = ChatService(
                router, clock=_utc_now, cache=cache, semantic=semantic
            )
            application.state.router = router
            application.state.chaos = chaos
            application.state.admin_token = cfg.admin_token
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
    application.include_router(admin.router)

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
