from app.config import Settings, get_settings


def test_defaults_without_env(monkeypatch):
    for var in ("LLMGW_HOST", "LLMGW_PORT", "LLMGW_RELOAD"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(_env_file=None)

    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.reload is True


def test_env_vars_override_defaults(monkeypatch):
    monkeypatch.setenv("LLMGW_PORT", "9000")
    monkeypatch.setenv("LLMGW_RELOAD", "false")

    settings = Settings(_env_file=None)

    assert settings.port == 9000
    assert settings.reload is False


def test_get_settings_is_cached():
    get_settings.cache_clear()
    assert get_settings() is get_settings()
