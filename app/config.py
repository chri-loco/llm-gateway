"""Application settings loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration of the gateway.

    Values are read from environment variables prefixed with ``LLMGW_`` and,
    if present, from a local ``.env`` file. See ``.env.example``.

    Attributes:
        host: Interface the HTTP server binds to.
        port: Port the HTTP server listens on.
        reload: Whether the dev server reloads on code changes.
    """

    model_config = SettingsConfigDict(env_prefix="LLMGW_", env_file=".env", extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = True


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, built once on first use.

    Returns:
        The cached ``Settings`` instance.
    """
    return Settings()
