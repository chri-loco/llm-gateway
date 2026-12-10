from scripts import init_env as init_env_module
from scripts.init_env import init_env, render_env

EXAMPLE = """# comment
POSTGRES_PASSWORD=
REDIS_PASSWORD=
POSTGRES_USER=llmgw
LLMGW_PORT=8000
"""


def test_render_fills_only_empty_secrets():
    out = render_env(EXAMPLE, make_secret=lambda: "s3cret")

    assert "POSTGRES_PASSWORD=s3cret" in out
    assert "REDIS_PASSWORD=s3cret" in out
    assert "POSTGRES_USER=llmgw" in out
    assert "# comment" in out


def test_render_keeps_secret_already_set():
    out = render_env("POSTGRES_PASSWORD=mine\n", make_secret=lambda: "new")

    assert out == "POSTGRES_PASSWORD=mine\n"


def test_render_default_secrets_are_random_and_long():
    a = render_env("REDIS_PASSWORD=\n")
    b = render_env("REDIS_PASSWORD=\n")

    assert a != b
    assert len(a.strip().split("=", 1)[1]) >= 24


def test_init_env_creates_file_once(tmp_path):
    (tmp_path / ".env.example").write_text(EXAMPLE, encoding="utf-8")

    assert init_env(tmp_path) is True
    first = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=" in first
    assert "POSTGRES_PASSWORD=\n" not in first

    assert init_env(tmp_path) is False
    assert (tmp_path / ".env").read_text(encoding="utf-8") == first


def test_main_reports_without_printing_secrets(monkeypatch, capsys):
    for created, expected in ((True, "created"), (False, "untouched")):
        monkeypatch.setattr(init_env_module, "init_env", lambda _root, c=created: c)

        assert init_env_module.main() == 0
        out = capsys.readouterr().out
        assert expected in out
        assert "PASSWORD" not in out
