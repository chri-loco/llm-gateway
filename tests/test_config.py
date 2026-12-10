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
    assert settings.usage_flush_interval_s == 0.5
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


@pytest.mark.parametrize("value", ["0", "61"])
def test_usage_flush_interval_bounds(clean_env, value):
    clean_env.setenv("LLMGW_USAGE_FLUSH_INTERVAL_S", value)

    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_get_settings_is_cached():
    get_settings.cache_clear()
    assert get_settings() is get_settings()


def test_routing_defaults(clean_env):
    settings = Settings(_env_file=None)

    assert settings.provider_names == ["groq"]
    assert settings.fallback_models == {"openai/gpt-oss-120b": ["groq:openai/gpt-oss-20b"]}
    assert settings.retry_policy.max_attempts == 3
    assert settings.retry_policy.budget_s == 20.0
    assert settings.chaos_enabled is False
    assert settings.admin_token.get_secret_value() == ""


def test_fallbacks_from_json_with_secondary_provider(clean_env):
    clean_env.setenv("LLMGW_SECONDARY_PROVIDER_NAME", "openrouter")
    clean_env.setenv("LLMGW_SECONDARY_PROVIDER_BASE_URL", "https://openrouter.ai/api/v1")
    clean_env.setenv("LLMGW_SECONDARY_PROVIDER_API_KEY", "sk-or-secret")
    clean_env.setenv("LLMGW_FALLBACK_MODELS", '{"m": ["openrouter:m:free", "groq:small"]}')

    settings = Settings(_env_file=None)

    assert settings.provider_names == ["groq", "openrouter"]
    assert settings.fallback_models["m"] == ["openrouter:m:free", "groq:small"]
    assert "sk-or-secret" not in repr(settings)


@pytest.mark.parametrize(
    "env",
    [
        {"LLMGW_FALLBACK_MODELS": '{"m": ["nope:x"]}'},
        {"LLMGW_FALLBACK_MODELS": '{"m": ["no-colon"]}'},
        {"LLMGW_SECONDARY_PROVIDER_NAME": "other"},
        {"LLMGW_SECONDARY_PROVIDER_NAME": "a:b", "LLMGW_SECONDARY_PROVIDER_BASE_URL": "x"},
        {"LLMGW_RETRY_MAX_ATTEMPTS": "0"},
        {"LLMGW_CASCADE_SMALL_TARGET": "ollama:qwen2.5:0.5b"},
        {"LLMGW_CASCADE_LARGE_TARGET": "no-colon"},
    ],
)
def test_invalid_routing_config_is_rejected(clean_env, env):
    for key, value in env.items():
        clean_env.setenv(key, value)

    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_governance_defaults_and_derived_needs(clean_env):
    s = Settings(_env_file=None)

    assert (s.auth_enabled, s.rate_limit_enabled, s.budget_enabled) == (True, True, True)
    assert (s.default_rpm_limit, s.key_cache_ttl_s, s.pii_masking_enabled) == (60, 30.0, False)
    assert s.native_pii_enabled is True
    assert s.needs_database and s.needs_redis

    off = Settings(
        _env_file=None,
        auth_enabled=False,
        usage_ledger_enabled=False,
        cache_enabled=False,
    )
    assert not off.needs_database and not off.needs_redis

    auth_only = Settings(
        _env_file=None,
        cache_enabled=False,
        usage_ledger_enabled=False,
        rate_limit_enabled=False,
        budget_enabled=False,
    )
    assert auth_only.needs_database and not auth_only.needs_redis


def test_cascade_defaults_and_ollama_small_tier(clean_env):
    s = Settings(_env_file=None)
    assert (s.cascade_enabled, s.cascade_alias, s.cascade_max_small_chars) == (True, "auto", 4000)
    assert (s.cascade_small_target, s.cascade_large_target) == (
        "groq:openai/gpt-oss-20b",
        "groq:openai/gpt-oss-120b",
    )

    clean_env.setenv("LLMGW_SECONDARY_PROVIDER_NAME", "ollama")
    clean_env.setenv("LLMGW_SECONDARY_PROVIDER_BASE_URL", "http://127.0.0.1:11434/v1")
    clean_env.setenv("LLMGW_CASCADE_SMALL_TARGET", "ollama:qwen2.5:0.5b")
    assert Settings(_env_file=None).cascade_small_target == "ollama:qwen2.5:0.5b"

    clean_env.delenv("LLMGW_SECONDARY_PROVIDER_NAME")
    clean_env.setenv("LLMGW_CASCADE_ENABLED", "false")  # unknown provider tolerated when off
    assert Settings(_env_file=None).cascade_enabled is False
