"""Application settings loaded from environment variables."""

from functools import lru_cache
from urllib.parse import quote

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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
        postgres_host: Postgres host.
        postgres_port: Postgres port.
        postgres_user: Postgres user (``POSTGRES_USER``).
        postgres_password: Postgres password (``POSTGRES_PASSWORD``).
        postgres_db: Postgres database (``POSTGRES_DB``).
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

    otel_enabled: bool = False
    otel_endpoint: str = "http://127.0.0.1:4318"
    otel_service_name: str = "llm-gateway"

    @property
    def database_url(self) -> str:
        """SQLAlchemy URL of the usage ledger, built from the Postgres settings.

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
