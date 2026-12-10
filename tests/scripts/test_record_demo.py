import contextlib
import sys
import types
from pathlib import Path

import pytest

from scripts import record_demo as rec
from scripts.demo_traffic import Phase


def test_dashboard_url_is_kiosk_with_live_refresh():
    url = rec.dashboard_url("http://grafana", 7)

    assert url.startswith("http://grafana/d/llmgw-overview?")
    assert "kiosk" in url and "refresh=5s" in url and "from=now-7m" in url


def test_speed_targets_the_wanted_length_and_never_slows_down():
    phases = [Phase("a", "A", 80), Phase("b", "B", 82)]  # + 18 s intro and tour = 180 s

    assert rec.speed_for(phases, 90) == pytest.approx(2.0)
    assert rec.speed_for(phases, 600) == 1.0


def test_mp4_command_speeds_up_and_encodes_h264(tmp_path):
    cmd = rec.mp4_command("ff", tmp_path / "in.webm", tmp_path / "out.mp4", 2.0)

    assert cmd[0] == "ff"
    assert "setpts=PTS/2.000,fps=25,scale=1600:-2" in cmd
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert "-an" in cmd and cmd[-1] == str(tmp_path / "out.mp4")


def test_gif_command_cuts_a_window_with_a_palette(tmp_path):
    cmd = rec.gif_command("ff", tmp_path / "v.mp4", tmp_path / "g.gif", 31.25, 18.0)

    assert cmd[cmd.index("-ss") + 1] == "31.2"
    assert cmd[cmd.index("-t") + 1] == "18.0"
    assert "palettegen" in cmd[cmd.index("-filter_complex") + 1]


def test_encode_runs_mp4_then_gif_from_the_outage(tmp_path):
    calls = []

    paths = rec.encode(
        "ff", tmp_path / "raw.webm", tmp_path / "media", 2.0, lambda c, **k: calls.append((c, k))
    )

    assert paths == (tmp_path / "media" / "demo.mp4", tmp_path / "media" / "demo-outage.gif")
    assert (tmp_path / "media").is_dir()
    assert [c[1] for c in calls] == [{"check": True}, {"check": True}]
    gif = calls[1][0]
    start = (rec.INTRO_MS / 1000 + rec.PHASES[0].duration_s + 20) / 2.0
    assert gif[gif.index("-ss") + 1] == f"{start:.1f}"
    assert gif[gif.index("-i") + 1] == str(tmp_path / "media" / "demo.mp4")


class FakeLocator:
    def __init__(self, log, text):
        self.log, self.text, self.first = log, text, self

    async def wait_for(self, timeout):
        self.log.append(("wait_for", self.text, timeout))


class FakeVideo:
    async def path(self):
        return "C:/tmp/raw.webm"


class FakePage:
    def __init__(self, log):
        self.log, self.video = log, FakeVideo()

    async def goto(self, url, wait_until):
        self.log.append(("goto", url, wait_until))

    def get_by_text(self, text):
        return FakeLocator(self.log, text)

    async def evaluate(self, js, arg):
        kind = "caption" if js == rec.CAPTION_JS else "scroll"
        self.log.append((kind, arg))

    async def wait_for_timeout(self, ms):
        self.log.append(("wait", ms))


class FakeContext:
    def __init__(self, log):
        self.log = log

    async def new_page(self):
        return FakePage(self.log)

    async def close(self):
        self.log.append(("context_closed",))


class FakeBrowser:
    def __init__(self, log):
        self.log = log

    async def new_context(self, **kwargs):
        self.log.append(("context", kwargs))
        return FakeContext(self.log)

    async def close(self):
        self.log.append(("browser_closed",))


class FakePlaywright:
    def __init__(self, log):
        self.chromium = self
        self.log = log

    async def launch(self):
        return FakeBrowser(self.log)


async def test_record_captions_each_phase_and_closes_to_save_the_video(tmp_path):
    log = []

    async def drive(on_phase):
        for phase in rec.PHASES:
            await on_phase(phase)

    raw = await rec.record(FakePlaywright(log), "http://dash", tmp_path, drive)

    assert raw == Path("C:/tmp/raw.webm")
    assert log[0] == (
        "context",
        {
            "viewport": {"width": 1920, "height": 1080},
            "record_video_dir": str(tmp_path),
            "record_video_size": {"width": 1920, "height": 1080},
        },
    )
    assert log[1] == ("goto", "http://dash", "networkidle")
    assert log[2] == ("wait_for", rec.READY_TEXT, 60_000)
    captions = [e[1] for e in log if e[0] == "caption"]
    assert captions == [rec.INTRO, *(p.caption for p in rec.PHASES), rec.TOUR]
    scrolls = [e[1] for e in log if e[0] == "scroll"]
    assert scrolls == ["Overview"] * len(rec.PHASES) + ["Cost and cache"]
    assert log[-2:] == [("context_closed",), ("browser_closed",)]


def test_main_records_and_encodes(monkeypatch, tmp_path, capsys):
    @contextlib.asynccontextmanager
    async def fake_async_playwright():
        yield "playwright"

    playwright_api = types.ModuleType("playwright.async_api")
    playwright_api.async_playwright = fake_async_playwright
    monkeypatch.setitem(sys.modules, "playwright.async_api", playwright_api)
    monkeypatch.setitem(
        sys.modules, "imageio_ffmpeg", types.SimpleNamespace(get_ffmpeg_exe=lambda: "ff")
    )
    settings_cls = rec.Settings
    monkeypatch.setattr(rec, "Settings", lambda: settings_cls(_env_file=None, admin_token="adm"))
    seen = {}

    async def fake_run_demo(client, gateway, token, on_phase):
        seen["demo"] = (gateway, token)
        await on_phase(rec.PHASES[0])

    async def fake_record(playwright, url, video_dir, drive):
        seen["record"] = (playwright, url)

        async def on_phase(phase):
            seen["phase"] = phase.name

        await drive(on_phase)
        return video_dir / "raw.webm"

    def fake_encode(ffmpeg, raw, out_dir, speed):
        seen["encode"] = (ffmpeg, raw.name, speed)
        out_dir.mkdir(parents=True, exist_ok=True)
        files = (out_dir / "demo.mp4", out_dir / "demo-outage.gif")
        for f in files:
            f.write_bytes(b"x" * 2048)
        return files

    monkeypatch.setattr(rec, "run_demo", fake_run_demo)
    monkeypatch.setattr(rec, "record", fake_record)
    monkeypatch.setattr(rec, "encode", fake_encode)

    rec.main(
        [
            "--gateway",
            "http://g",
            "--grafana",
            "http://gf",
            "--target-s",
            "1000",
            "--out",
            str(tmp_path),
        ]
    )

    assert seen["demo"] == ("http://g", "adm")
    assert seen["record"] == ("playwright", rec.dashboard_url("http://gf"))
    assert seen["phase"] == "normal"
    assert seen["encode"] == ("ff", "raw.webm", 1.0)
    assert "demo.mp4 (2 KiB)" in capsys.readouterr().out
