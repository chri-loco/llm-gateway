"""Record the demo video: Grafana while ``scripts/demo_traffic.py`` drives the gateway.

Headless Chromium (Playwright) opens the ``llm-gateway`` dashboard in kiosk mode and records the
page while the demo phases run. Captions are drawn inside the page, so they are part of the
recording, and the view scrolls to the panels each phase is about. At the end the raw WebM is
sped up and encoded to H.264 MP4 (``docs/media/demo.mp4``), and a short GIF of the outage is cut
for the README (``docs/media/demo-outage.gif``). Both use the ffmpeg binary bundled with
``imageio-ffmpeg``, so nothing is installed system-wide.

Prerequisites: ``make infra`` (Grafana on :3000), ``scripts/mock_provider.py --delay-ms 300`` and
the gateway pointed at it with chaos and OpenTelemetry enabled. Playwright's browser must be
installed once: ``uv run playwright install chromium-headless-shell`` (set
``PLAYWRIGHT_BROWSERS_PATH`` to keep it off the system disk).

Run: ``uv run python scripts/record_demo.py [--target-s 90]``.
"""

import argparse
import asyncio
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from scripts.demo_traffic import PHASES, Phase, run_demo

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "docs" / "media"
DASHBOARD_UID = "llmgw-overview"
WIDTH, HEIGHT = 1920, 1080
INTRO_MS = 4000
TOUR_MS = 14000
INTRO = "llm-gateway: OpenAI-compatible LLM proxy. Live Grafana dashboard, mock provider"
TOUR = "Cost and cache savings per tenant, governance refusals, PII masked, cascade tiers"
READY_TEXT = "Circuit breakers"

CAPTION_JS = """(text) => {
  let el = document.getElementById('llmgw-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'llmgw-caption';
    Object.assign(el.style, {
      position: 'fixed', left: '0', right: '0', bottom: '0', zIndex: '99999',
      padding: '14px 24px', font: '600 26px sans-serif', color: '#fff',
      background: 'rgba(20, 20, 30, 0.88)', borderTop: '3px solid #ff9830',
    });
    document.body.appendChild(el);
  }
  el.textContent = text;
}"""

SCROLL_JS = """(title) => {
  const el = Array.from(document.querySelectorAll('button, h2, span, div'))
    .find((e) => e.children.length === 0 && e.textContent.trim() === title);
  if (!el) return false;
  el.style.scrollMarginTop = '70px';  // keep the row title below the time-picker bar
  el.scrollIntoView({block: 'start', behavior: 'smooth'});
  return true;
}"""


def dashboard_url(grafana: str, minutes: int = 5) -> str:
    """URL of the dashboard in kiosk mode, refreshing every 5 s.

    Args:
        grafana: Grafana base URL.
        minutes: Width of the time window.

    Returns:
        The URL.
    """
    return f"{grafana}/d/{DASHBOARD_UID}?kiosk&refresh=5s&from=now-{minutes}m&to=now&theme=dark"


def speed_for(phases: Sequence[Phase], target_s: float) -> float:
    """Speed-up that brings the recording to about ``target_s`` seconds.

    Args:
        phases: The demo phases.
        target_s: Wanted length of the final video.

    Returns:
        The factor, never below 1 (the video is never slowed down).
    """
    total_s = sum(p.duration_s for p in phases) + (INTRO_MS + TOUR_MS) / 1000
    return max(1.0, total_s / target_s)


def mp4_command(ffmpeg: str, src: Path, dst: Path, speed: float) -> list[str]:
    """Build the MP4 encoding command: speed up, scale to 1600 px wide, H.264, web-friendly.

    Args:
        ffmpeg: ffmpeg executable.
        src: Raw recording.
        dst: Output MP4.
        speed: Speed-up factor.

    Returns:
        The command line.
    """
    return [
        ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
        "-vf", f"setpts=PTS/{speed:.3f},fps=25,scale=1600:-2",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "30", "-preset", "slow",
        "-movflags", "+faststart", str(dst),
    ]  # fmt: skip


def gif_command(ffmpeg: str, src: Path, dst: Path, start_s: float, length_s: float) -> list[str]:
    """Build the GIF command: a short, small GIF cut from the MP4, with an optimised palette.

    Args:
        ffmpeg: ffmpeg executable.
        src: The MP4.
        dst: Output GIF.
        start_s: Start of the cut in the MP4, in seconds.
        length_s: Length of the cut.

    Returns:
        The command line.
    """
    graph = (
        "fps=6,scale=960:-2:flags=lanczos,split[a][b];"
        "[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=bayer"
    )
    return [
        ffmpeg, "-y", "-loglevel", "error", "-ss", f"{start_s:.1f}", "-t", f"{length_s:.1f}",
        "-i", str(src), "-filter_complex", graph, str(dst),
    ]  # fmt: skip


async def record(
    playwright: Any,
    url: str,
    video_dir: Path,
    drive: Callable[[Callable[[Phase], Awaitable[None]]], Awaitable[Any]],
) -> Path:
    """Record the dashboard while ``drive`` runs the demo phases.

    Args:
        playwright: A started ``async_playwright()`` instance.
        url: Dashboard URL.
        video_dir: Where Playwright writes the raw WebM.
        drive: Runs the demo, calling the given callback at the start of each phase.

    Returns:
        Path of the raw recording.
    """
    browser = await playwright.chromium.launch()
    context = await browser.new_context(
        viewport={"width": WIDTH, "height": HEIGHT},
        record_video_dir=str(video_dir),
        record_video_size={"width": WIDTH, "height": HEIGHT},
    )
    page = await context.new_page()
    await page.goto(url, wait_until="networkidle")
    await page.get_by_text(READY_TEXT).first.wait_for(timeout=60_000)  # the SPA has rendered
    await page.evaluate(CAPTION_JS, INTRO)
    await page.wait_for_timeout(INTRO_MS)

    async def on_phase(phase: Phase) -> None:
        """Show the phase's caption with the overview, traffic and resilience panels.

        Args:
            phase: The phase starting now.
        """
        await page.evaluate(CAPTION_JS, phase.caption)
        await page.evaluate(SCROLL_JS, "Overview")

    await drive(on_phase)
    await page.evaluate(SCROLL_JS, "Cost and cache")
    await page.evaluate(CAPTION_JS, TOUR)
    await page.wait_for_timeout(TOUR_MS)
    raw = Path(await page.video.path())
    await context.close()
    await browser.close()
    return raw


def encode(
    ffmpeg: str,
    raw: Path,
    out_dir: Path,
    speed: float,
    runner: Callable[..., Any] = subprocess.run,
) -> tuple[Path, Path]:
    """Encode the MP4 and cut the outage GIF.

    The GIF starts 20 s (real time) into the outage phase, when the breaker and the fallbacks are
    visible on the dashboard, and lasts 40 s of real time.

    Args:
        ffmpeg: ffmpeg executable.
        raw: Raw recording.
        out_dir: Output directory.
        speed: Speed-up factor of the MP4.
        runner: ``subprocess.run`` (injected in tests).

    Returns:
        Paths of the MP4 and the GIF.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4, gif = out_dir / "demo.mp4", out_dir / "demo-outage.gif"
    runner(mp4_command(ffmpeg, raw, mp4, speed), check=True)
    outage_start_s = INTRO_MS / 1000 + PHASES[0].duration_s + 20
    runner(gif_command(ffmpeg, mp4, gif, outage_start_s / speed, 40 / speed), check=True)
    return mp4, gif


async def _main_async(args: argparse.Namespace) -> None:
    """Run the demo under the recorder and encode the result.

    Args:
        args: Parsed command line.
    """
    import imageio_ffmpeg  # type: ignore[import-untyped]
    from playwright.async_api import async_playwright

    token = Settings().admin_token.get_secret_value()
    speed = speed_for(PHASES, args.target_s)
    with tempfile.TemporaryDirectory() as tmp:
        async with httpx.AsyncClient(timeout=60) as client, async_playwright() as playwright:

            async def drive(on_phase: Callable[[Phase], Awaitable[None]]) -> Any:
                """Run the demo traffic.

                Args:
                    on_phase: Recorder callback.

                Returns:
                    Client-side stats per phase.
                """
                return await run_demo(client, args.gateway, token, on_phase=on_phase)

            raw = await record(playwright, dashboard_url(args.grafana), Path(tmp), drive)
        mp4, gif = encode(imageio_ffmpeg.get_ffmpeg_exe(), raw, args.out, speed)
    for path in (mp4, gif):
        print(f"wrote {path} ({path.stat().st_size // 1024} KiB)")


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.
    """
    parser = argparse.ArgumentParser(description="Record the Grafana demo video.")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--grafana", default="http://127.0.0.1:3000")
    parser.add_argument("--target-s", type=float, default=90)
    parser.add_argument("--out", type=Path, default=MEDIA)
    asyncio.run(_main_async(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
