import pytest

from scripts import set_secret as mod


def test_upsert_appends_when_missing():
    assert mod.upsert_env_line("A=1\n", "B_KEY", "s3") == "A=1\nB_KEY=s3\n"


def test_upsert_replaces_existing_and_keeps_other_lines():
    content = "# c\nB_KEY=old\nC=2\n"
    assert mod.upsert_env_line(content, "B_KEY", "new") == "# c\nB_KEY=new\nC=2\n"


def test_upsert_on_empty_content():
    assert mod.upsert_env_line("", "K", "v") == "K=v\n"


@pytest.mark.parametrize(("key", "value"), [("lower", "v"), ("K", ""), ("K", "a\nb"), ("1K", "v")])
def test_upsert_rejects_bad_input(key, value):
    with pytest.raises(ValueError):
        mod.upsert_env_line("", key, value)


def test_set_secret_creates_file_and_returns_length(tmp_path):
    env = tmp_path / ".env"

    length = mod.set_secret(env, "K", lambda: "  abc123 \n")

    assert length == 6
    assert env.read_text(encoding="utf-8") == "K=abc123\n"


def test_set_secret_refuses_wrong_prefix_and_writes_nothing(tmp_path):
    env = tmp_path / ".env"

    with pytest.raises(ValueError, match="nothing written"):
        mod.set_secret(env, "K", lambda: "some random clipboard text", expect_prefix="gsk_")
    assert not env.exists()
    assert mod.set_secret(env, "K", lambda: "gsk_abc", expect_prefix="gsk_") == 7


def test_main_never_prints_the_value(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(mod, "read_clipboard", lambda: "supersecret")
    monkeypatch.setattr(mod, "set_secret", lambda _p, _k, reader, _pre: len(reader()))

    assert mod.main(["LLMGW_PROVIDER_API_KEY"]) == 0
    out = capsys.readouterr()
    assert "supersecret" not in out.out + out.err
    assert "11 characters" in out.out


def test_main_reports_invalid_input(monkeypatch, capsys):
    def boom(*_args):
        raise ValueError("value must be a non-empty single line")

    monkeypatch.setattr(mod, "set_secret", boom)

    assert mod.main(["K"]) == 1
    assert "error:" in capsys.readouterr().err


def test_main_stdin_reader(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("fromstdin"))
    monkeypatch.setattr(mod, "set_secret", lambda _p, _k, reader, _pre: len(reader()))

    assert mod.main(["K", "--stdin"]) == 0
    assert "9 characters" in capsys.readouterr().out


def test_read_clipboard_uses_platform_command(monkeypatch):
    calls = []

    class Result:
        stdout = "  clip \n"

    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **_kw: calls.append(cmd) or Result())
    for platform in ("win32", "darwin", "linux"):
        monkeypatch.setattr(mod.sys, "platform", platform)
        assert mod.read_clipboard() == "clip"
    assert [c[0] for c in calls] == ["powershell", "pbpaste", "xclip"]
