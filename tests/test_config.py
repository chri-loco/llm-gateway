import os

import pytest

from app.config import Settings, get_settings


@pytest.fixture
def clean_env(monkeypatch):
    for var in list(os.environ):
        if var.startswith(("LLMGW_", "POSTGRES_")):
            monkeypatch.delenv(var)
    return monkeypatch


def test_defaults_without_env(clean_env):
    settings = Settings(_env_file=None)

    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.reload is True
    assert settings.provider_name == "groq"
    assert settings.provider_base_url == "https://api.groq.com/openai/v1"
    assert settings.provider_api_key is None
    assert settings.usage_ledger_enabled is True
    assert settings.otel_enabled is False


def test_env_vars_override_defaults(clean_env):
    clean_env.setenv("LLMGW_PORT", "9000")
    clean_env.setenv("LLMGW_RELOAD", "false")
    clean_env.setenv("LLMGW_OTEL_ENABLED", "true")

    settings = Settings(_env_file=None)

    assert settings.port == 9000
    assert settings.reload is False
    assert settings.otel_enabled is True


def test_api_key_is_secret_and_never_shown_in_repr(clean_env):
    clean_env.setenv("LLMGW_PROVIDER_API_KEY", "gsk_supersecret")

    settings = Settings(_env_file=None)

    assert settings.provider_api_key is not None
    assert settings.provider_api_key.get_secret_value() == "gsk_supersecret"
    assert "gsk_supersecret" not in repr(settings)


def test_database_url_reuses_compose_postgres_vars_and_encodes_them(clean_env):
    clean_env.setenv("POSTGRES_USER", "u")
    clean_env.setenv("POSTGRES_PASSWORD", "p@ss/word")
    clean_env.setenv("POSTGRES_DB", "d")
    clean_env.setenv("LLMGW_POSTGRES_PORT", "5433")

    url = Settings(_env_file=None).database_url

    assert url == "postgresql+asyncpg://u:p%40ss%2Fword@127.0.0.1:5433/d"


def test_cache_defaults_and_redis_password_alias(clean_env):
    clean_env.setenv("REDIS_PASSWORD", "r3d1s")

    settings = Settings(_env_file=None)

    assert settings.cache_enabled is True
    assert settings.semantic_cache_enabled is True
    assert settings.semantic_min_similarity == 0.86
    assert settings.embedding_dimensions == 384
    assert settings.redis_password.get_secret_value() == "r3d1s"
    assert "r3d1s" not in repr(settings)


@pytest.mark.parametrize("value", ["0", "1.5"])
def test_similarity_threshold_bounds(clean_env, value):
    clean_env.setenv("LLMGW_SEMANTIC_MIN_SIMILARITY", value)

    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_timeout_must_be_positive(clean_env):
    clean_env.setenv("LLMGW_PROVIDER_TIMEOUT_S", "0")

    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_get_settings_is_cached():
    get_settings.cache_clear()
    assert get_settings() is get_settings()
