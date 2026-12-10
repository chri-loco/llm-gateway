"""FastAPI application entrypoint and composition root: builds and wires every component."""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import version

import httpx
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api import admin, chat
from app.api.errors import register_error_handlers
from app.config import Settings, get_settings
from app.domain.chaos import ChaosControl
from app.domain.pii import PiiVault
from app.domain.ports import (
    AccessEvents,
    ChatProvider,
    PiiMasker,
    RateLimiter,
    ResilienceEvents,
    ResponseCache,
    UsageSink,
)
from app.domain.resilience import CircuitBreaker, Target
from app.infra.chaos import ChaosProvider
from app.infra.db import create_engine
from app.infra.embeddings import FastEmbedEmbedder
from app.infra.key_repository import SqlKeyStore
from app.infra.llm_verifier import LlmHitVerifier
from app.infra.native import native_vault_factory
from app.infra.providers.openai_compatible import OpenAICompatibleProvider
from app.infra.redis_cache import RedisResponseCache
from app.infra.redis_ratelimit import RedisRateLimiter
from app.infra.spend import RedisSpendStore
from app.infra.telemetry import (
    OtelAccessMetrics,
    OtelResilienceMetrics,
    OtelUsageMetrics,
    Telemetry,
    create_telemetry,
)
from app.infra.usage_repository import SqlUsageRepository
from app.services.access import AccessService
from app.services.cascade import CascadeProvider
from app.services.chat import ChatService, SemanticCacheConfig
from app.services.router import ProviderRouter
from app.services.usage import BufferedUsageSink

APP_VERSION = version("llm-gateway")

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    """Current time in UTC, injected into the services as their clock.

    Returns:
        A timezone-aware datetime.
    """
    return datetime.now(UTC)


def _create_redis(cfg: Settings, stack: AsyncExitStack) -> Redis | None:
    """Create the Redis client shared by the cache, the rate limiter and the spend counters.

    Args:
        cfg: Application settings.
        stack: Exit stack that closes the client on shutdown.

    Returns:
        The client (connections open lazily), or None when no feature needs Redis.
    """
    if not cfg.needs_redis:
        return None
    redis = Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        password=cfg.redis_password.get_secret_value() or None,
    )
    stack.push_async_callback(redis.aclose)
    return redis


def _create_access(
    cfg: Settings,
    engine: AsyncEngine | None,
    redis: Redis | None,
    ledger: SqlUsageRepository | None,
    events: AccessEvents | None,
) -> tuple[AccessService | None, RedisSpendStore | None]:
    """Build the governance service when authentication is enabled.

    Args:
        cfg: Application settings.
        engine: Database engine (present whenever auth is enabled).
        redis: Shared Redis client.
        ledger: Usage ledger, to rebuild spend counters; None starts them at zero.
        events: Receives refusals, for metrics.

    Returns:
        The access service (None when auth is off) and the spend store, which must also receive
        usage records (None when budgets are off).
    """
    if not cfg.auth_enabled or engine is None:
        return None, None
    limiter: RateLimiter | None = None
    spend: RedisSpendStore | None = None
    if redis is not None and cfg.rate_limit_enabled:
        limiter = RedisRateLimiter(redis)
    if redis is not None and cfg.budget_enabled:
        spend = RedisSpendStore(redis, ledger.tenant_spend if ledger is not None else None)
    service = AccessService(
        SqlKeyStore(engine),
        clock=_utc_now,
        limiter=limiter,
        spend=spend,
        default_rpm=cfg.default_rpm_limit,
        cache_ttl_s=cfg.key_cache_ttl_s,
        events=events,
    )
    return service, spend


async def _create_cache(
    cfg: Settings, redis: Redis | None, provider: ChatProvider
) -> tuple[ResponseCache | None, SemanticCacheConfig | None]:
    """Build the response cache and the semantic lookup settings from the configuration.

    Startup never fails because of the cache: if Redis or the embedding model is unavailable,
    the error is logged and the gateway runs without that part (requests then go to the
    provider). Restart once Redis is back to recreate the vector index.

    Args:
        cfg: Application settings.
        redis: Shared Redis client.
        provider: Provider that runs the semantic-hit verifier.

    Returns:
        The cache (None when disabled) and the semantic settings (None when disabled or the
        index or model could not be prepared).
    """
    if not cfg.cache_enabled or redis is None:
        return None, None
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


def _pii_vault_factory(cfg: Settings) -> Callable[[], PiiMasker]:
    """Pick the PII engine: native (Rust) when enabled and installed, else the Python reference.

    Args:
        cfg: Settings.

    Returns:
        A factory of per-request vaults.
    """
    native = native_vault_factory() if cfg.native_pii_enabled and cfg.pii_masking_enabled else None
    if native is not None:
        logger.info("PII masking engine: native (llmgw-native)")
        return native
    return PiiVault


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
        engine = create_engine(cfg.database_url) if cfg.needs_database else None
        async with (
            AsyncExitStack() as stack,
            httpx.AsyncClient(timeout=cfg.provider_timeout_s) as client,
        ):
            redis = _create_redis(cfg, stack)
            ledger = SqlUsageRepository(engine) if engine and cfg.usage_ledger_enabled else None
            resilience_events: ResilienceEvents | None = None
            access_events: AccessEvents | None = None
            if telemetry is not None:
                telemetry.instrument_client(client)
                resilience_events = OtelResilienceMetrics(
                    telemetry.meter(), lambda: router.breaker_states()
                )
                access_events = OtelAccessMetrics(telemetry.meter())
            access, spend = _create_access(cfg, engine, redis, ledger, access_events)
            # Order matters: the ledger first, so a spend counter rebuilt from it is complete.
            sinks: list[UsageSink] = [s for s in (ledger, spend) if s is not None]
            if telemetry is not None:
                sinks.append(OtelUsageMetrics(telemetry.meter()))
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
                events=resilience_events,
            )
            # The verifier calls the primary provider directly: it must fail fast, not retry.
            cache, semantic = await _create_cache(cfg, redis, providers[cfg.provider_name])
            cascade = None
            if cfg.cascade_enabled:
                cascade = CascadeProvider(
                    router,
                    alias=cfg.cascade_alias,
                    small=Target.parse(cfg.cascade_small_target),
                    large=Target.parse(cfg.cascade_large_target),
                    max_small_chars=cfg.cascade_max_small_chars,
                )
            application.state.chat_service = ChatService(
                cascade or router,
                clock=_utc_now,
                cache=cache,
                semantic=semantic,
                pii_masking=cfg.pii_masking_enabled,
                pii_vault=_pii_vault_factory(cfg),
            )
            application.state.access_service = access
            application.state.router = router
            application.state.cascade = cascade
            application.state.chaos = chaos
            application.state.admin_token = cfg.admin_token
            application.state.response_cache = cache
            application.state.semantic_cache = semantic
            buffer = BufferedUsageSink(sinks, cfg.usage_flush_interval_s) if sinks else None
            application.state.usage_sinks = [buffer] if buffer is not None else []
            if buffer is not None:
                buffer.start()
            try:
                yield
            finally:
                if buffer is not None:
                    await buffer.aclose()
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
