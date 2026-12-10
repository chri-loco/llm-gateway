from app import dev
from app.config import Settings


def test_main_runs_uvicorn_with_settings(monkeypatch):
    calls = []
    settings = Settings(_env_file=None, host="0.0.0.0", port=9001, reload=False)
    monkeypatch.setattr(dev, "get_settings", lambda: settings)
    monkeypatch.setattr(dev.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    dev.main()

    expected = {"factory": True, "host": "0.0.0.0", "port": 9001, "reload": False}
    assert calls == [(("app.main:create_app",), expected)]


def test_importing_main_has_no_side_effects():
    import app.main as main_module

    assert not hasattr(main_module, "app")
