from app import dev
from app.config import Settings


def test_main_runs_uvicorn_with_settings(monkeypatch):
    calls = []
    settings = Settings(_env_file=None, host="0.0.0.0", port=9001, reload=False)
    monkeypatch.setattr(dev, "get_settings", lambda: settings)
    monkeypatch.setattr(dev.uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))

    dev.main()

    assert calls == [(("app.main:app",), {"host": "0.0.0.0", "port": 9001, "reload": False})]
