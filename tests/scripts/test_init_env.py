from scripts import init_env as init_env_module
from scripts.init_env import init_env, missing_lines, render_env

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

    assert init_env(tmp_path) == -1
    first = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=" in first
    assert "POSTGRES_PASSWORD=\n" not in first

    assert init_env(tmp_path) == 0
    assert (tmp_path / ".env").read_text(encoding="utf-8") == first


def test_init_env_appends_new_variables_without_changing_existing_ones(tmp_path):
    (tmp_path / ".env.example").write_text(EXAMPLE + "NEW_FLAG=true\n# NOTE=x\n", encoding="utf-8")
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=mine\nLLMGW_PORT=9000", encoding="utf-8")

    added = init_env(tmp_path)

    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert added == 3  # REDIS_PASSWORD, POSTGRES_USER, NEW_FLAG
    assert "POSTGRES_PASSWORD=mine\n" in content
    assert "LLMGW_PORT=9000\n" in content
    assert content.count("LLMGW_PORT=") == 1
    assert "NEW_FLAG=true" in content
    assert "REDIS_PASSWORD=\n" not in content  # secret filled with a random value
    assert "NOTE" not in content


def test_missing_lines_ignores_comments_in_current(tmp_path):
    assert missing_lines("A=1\nB=2\n", "# A=old\nB=3\n") == ["A=1"]


def test_main_reports_without_printing_secrets(monkeypatch, capsys):
    for result, expected in ((-1, "created"), (2, "added 2 new"), (0, "untouched")):
        monkeypatch.setattr(init_env_module, "init_env", lambda _root, r=result: r)

        assert init_env_module.main() == 0
        out = capsys.readouterr().out
        assert expected in out
        assert "PASSWORD" not in out


def test_admin_token_is_generated_like_the_passwords():
    out = render_env("LLMGW_ADMIN_TOKEN=\nLLMGW_CHAOS_ENABLED=true\n", make_secret=lambda: "tok")

    assert "LLMGW_ADMIN_TOKEN=tok" in out
    assert "LLMGW_CHAOS_ENABLED=true" in out
