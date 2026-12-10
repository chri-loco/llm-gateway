"""Application settings loaded from environment variables."""

from functools import lru_cache
from urllib.parse import quote

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.resilience import RetryPolicy, Target


class Settings(BaseSettings):
    """Runtime configuration of the gateway.

    Values are read from environment variables prefixed with ``LLMGW_`` and, if present, from a
    local ``.env`` file. Postgres credentials reuse the ``POSTGRES_*`` variables of
    docker compose, so there is one source of truth. See ``docs/configuration.md``.

    Attributes:
        host: Interface the HTTP server binds to.
        port: Port the HTTP server listens on.
        reload: Whether the dev server reloads on code changes.
        provider_name: Short name of the upstream provider, used in records and metrics.
        provider_base_url: OpenAI-compatible API root of the provider.
        provider_api_key: Provider API key; never logged.
        provider_timeout_s: Timeout of one provider call, in seconds.
        usage_ledger_enabled: Write one row per request to Postgres.
        usage_flush_interval_s: Seconds between batched writes of usage records (ledger, spend
            counters, metrics); also the most a crash can lose.
        postgres_host: Postgres host.
        postgres_port: Postgres port.
        postgres_user: Postgres user (``POSTGRES_USER``).
        postgres_password: Postgres password (``POSTGRES_PASSWORD``).
        postgres_db: Postgres database (``POSTGRES_DB``).
        cache_enabled: Serve and store answers in the exact cache.
        semantic_cache_enabled: Also look up and store answers by embedding similarity.
        semantic_min_similarity: Cosine similarity needed to become a semantic candidate.
        semantic_verifier_model: Model that confirms each candidate before it is served.
        semantic_max_chars: Longer request texts skip the semantic cache (the embedding model
            truncates long inputs).
        cache_ttl_s: Lifetime of cached answers, in seconds.
        embedding_model: fastembed model id.
        embedding_dimensions: Vector length of ``embedding_model``.
        embedding_cache_dir: Where the embedding model weights are stored.
        redis_host: Redis host.
        redis_port: Redis port.
        redis_password: Redis password (``REDIS_PASSWORD``).
        secondary_provider_name: Optional second OpenAI-compatible provider (empty = none).
        secondary_provider_base_url: Its API root.
        secondary_provider_api_key: Its bearer token.
        fallback_models: Requested model → ``provider:model`` fallbacks, tried in order.
        retry_max_attempts: Calls per target before falling back.
        retry_base_delay_s: Backoff cap of the first retry (doubles each retry, full jitter).
        retry_max_delay_s: Longest single wait; a longer ``Retry-After`` means fall back now.
        retry_budget_s: No retry starts after this many seconds since the request began.
        breaker_failure_threshold: Consecutive retryable failures that open a target's circuit.
        breaker_cooldown_s: Seconds a circuit stays open before probing.
        breaker_probes: Trial requests let through while half-open.
        chaos_enabled: Wrap providers with the chaos injector (admin API can then break them).
        admin_token: Token for ``/admin`` endpoints (``X-LLMGW-Admin-Token``); empty disables them.
        auth_enabled: Require a virtual key (``Authorization: Bearer llmgw_...``) on ``/v1``;
            the tenant then comes from the key, not from ``X-LLMGW-Tenant``.
        key_cache_ttl_s: Seconds a key lookup (and a revocation or budget change made on another
            instance) may be served from the in-process cache.
        rate_limit_enabled: Enforce each key's requests-per-minute limit (needs auth and Redis).
        default_rpm_limit: Requests per minute of keys created without their own limit.
        budget_enabled: Refuse requests of tenants over their monthly budget (needs auth and
            Redis; the ledger rebuilds the counters).
        pii_masking_enabled: Mask emails, IBANs, cards, phones and IPs before calling providers.
        native_pii_enabled: Use the Rust PII engine when ``llmgw-native`` is installed.
        cascade_enabled: Serve the alias model through the model cascade.
        cascade_alias: Model name clients send to use the cascade.
        cascade_small_target: ``provider:model`` of the cheap tier.
        cascade_large_target: ``provider:model`` of the strong tier.
        cascade_max_small_chars: Longer request texts go straight to the large tier.
        otel_enabled: Export traces and metrics over OTLP.
        otel_endpoint: OTLP/HTTP collector root.
        otel_service_name: ``service.name`` resource attribute.
    """

    model_config = SettingsConfigDict(
        env_prefix="LLMGW_", env_file=".env", extra="ignore", populate_by_name=True
    )

    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = True

    provider_name: str = "groq"
    provider_base_url: str = "https://api.groq.com/openai/v1"
    provider_api_key: SecretStr | None = None
    provider_timeout_s: float = Field(default=30.0, gt=0)

    usage_ledger_enabled: bool = True
    usage_flush_interval_s: float = Field(default=0.5, gt=0, le=60)
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_user: str = Field(
        default="llmgw", validation_alias=AliasChoices("POSTGRES_USER", "postgres_user")
    )
    postgres_password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("POSTGRES_PASSWORD", "postgres_password"),
    )
    postgres_db: str = Field(
        default="llmgw", validation_alias=AliasChoices("POSTGRES_DB", "postgres_db")
    )

    cache_enabled: bool = True
    semantic_cache_enabled: bool = True
    semantic_min_similarity: float = Field(default=0.86, gt=0, le=1)
    semantic_verifier_model: str = "openai/gpt-oss-20b"
    semantic_max_chars: int = Field(default=2000, gt=0)
    cache_ttl_s: int = Field(default=86_400, gt=0)
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dimensions: int = Field(default=384, gt=0)
    embedding_cache_dir: str = ".cache/fastembed"
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("REDIS_PASSWORD", "redis_password"),
    )

    secondary_provider_name: str = Field(default="", pattern=r"^[^:]*$")
    secondary_provider_base_url: str = ""
    secondary_provider_api_key: SecretStr | None = None
    fallback_models: dict[str, list[str]] = Field(
        default_factory=lambda: {"openai/gpt-oss-120b": ["groq:openai/gpt-oss-20b"]}
    )
    retry_max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay_s: float = Field(default=0.5, ge=0)
    retry_max_delay_s: float = Field(default=8.0, ge=0)
    retry_budget_s: float = Field(default=20.0, ge=0)
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_cooldown_s: float = Field(default=30.0, ge=0)
    breaker_probes: int = Field(default=2, ge=1)
    chaos_enabled: bool = False
    admin_token: SecretStr = SecretStr("")

    auth_enabled: bool = True
    key_cache_ttl_s: float = Field(default=30.0, ge=0)
    rate_limit_enabled: bool = True
    default_rpm_limit: int = Field(default=60, ge=1)
    budget_enabled: bool = True
    pii_masking_enabled: bool = False
    native_pii_enabled: bool = True

    cascade_enabled: bool = True
    cascade_alias: str = Field(default="auto", min_length=1)
    cascade_small_target: str = "groq:openai/gpt-oss-20b"
    cascade_large_target: str = "groq:openai/gpt-oss-120b"
    cascade_max_small_chars: int = Field(default=4000, gt=0)

    otel_enabled: bool = False
    otel_endpoint: str = "http://127.0.0.1:4318"
    otel_service_name: str = "llm-gateway"

    @model_validator(mode="after")
    def _check_routing(self) -> "Settings":
        """Reject fallbacks or cascade tiers that are malformed or name an unknown provider.

        Returns:
            The settings, unchanged.

        Raises:
            ValueError: On a malformed target, an unknown provider, or a secondary provider
                without a base URL.
        """
        if self.secondary_provider_name and not self.secondary_provider_base_url:
            raise ValueError("LLMGW_SECONDARY_PROVIDER_BASE_URL is required with a name")
        known = set(self.provider_names)
        specs = [spec for targets in self.fallback_models.values() for spec in targets]
        if self.cascade_enabled:
            specs += [self.cascade_small_target, self.cascade_large_target]
        for spec in specs:
            provider = Target.parse(spec).provider
            if provider not in known:
                msg = f"target {spec!r} names unknown provider {provider!r}; known: {known}"
                raise ValueError(msg)
        return self

    @property
    def provider_names(self) -> list[str]:
        """Configured providers: the primary, then the secondary if set.

        Returns:
            Provider names.
        """
        names = [self.provider_name]
        if self.secondary_provider_name:
            names.append(self.secondary_provider_name)
        return names

    @property
    def needs_database(self) -> bool:
        """Whether Postgres is used: for the usage ledger or for virtual keys.

        Returns:
            True if the ledger or authentication is enabled.
        """
        return self.usage_ledger_enabled or self.auth_enabled

    @property
    def needs_redis(self) -> bool:
        """Whether Redis is used: cache, rate limits or budget counters.

        Returns:
            True if any Redis-backed feature is enabled.
        """
        governance = self.auth_enabled and (self.rate_limit_enabled or self.budget_enabled)
        return self.cache_enabled or governance

    @property
    def retry_policy(self) -> RetryPolicy:
        """Retry settings as a domain policy.

        Returns:
            The policy.
        """
        return RetryPolicy(
            max_attempts=self.retry_max_attempts,
            base_delay_s=self.retry_base_delay_s,
            max_delay_s=self.retry_max_delay_s,
            budget_s=self.retry_budget_s,
        )

    @property
    def database_url(self) -> str:
        """SQLAlchemy URL of the database, built from the Postgres settings.

        Returns:
            An ``postgresql+asyncpg://`` URL with user and password URL-encoded.
        """
        user = quote(self.postgres_user, safe="")
        password = quote(self.postgres_password.get_secret_value(), safe="")
        return (
            f"postgresql+asyncpg://{user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, built once on first use.

    Returns:
        The cached ``Settings`` instance.
    """
    return Settings()
