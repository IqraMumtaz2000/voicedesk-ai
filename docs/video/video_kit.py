"""Toolkit for narrated walkthrough videos of a voice app.

How it works
1. Each scene has narration text (may be empty) and an async action.
2. Narration is synthesised to MP3 with a neural text-to-speech voice.
3. A real browser (Playwright + Chrome) performs the actions while it is
   recorded. A visible cursor, a step label and subtitles are drawn on top.
4. The microphone is replaced by a virtual one, so pre-recorded caller lines
   go through the app's real voice detection and speech-to-text.
5. Every sound that happens during the recording (narration, caller lines and
   the receptionist's replies, cut short when she is interrupted) is placed
   at its exact time and mixed with the video into an H.264 MP4 by ffmpeg.

Requirements: pip install playwright edge-tts imageio-ffmpeg
"""

import asyncio
import re
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import edge_tts
import imageio_ffmpeg
from playwright.async_api import Locator, Page, async_playwright

NARRATOR_VOICE = "en-US-AndrewNeural"
CALLER_VOICE = "en-US-JennyNeural"
VIEWPORT = {"width": 1440, "height": 900}
SCENE_PADDING_S = 0.8
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

Action = Callable[[Page], Awaitable[None]]

OVERLAY_JS = r"""
(() => {
  if (document.getElementById('demo-overlay-style')) return;
  const style = document.createElement('style');
  style.id = 'demo-overlay-style';
  style.textContent = `
    #demo-cursor { position: fixed; z-index: 2147483647; width: 22px; height: 22px; pointer-events: none;
      border-radius: 50%; background: rgba(13,148,136,.35); border: 2px solid #0f766e;
      transform: translate(-50%,-50%); transition: left .55s ease, top .55s ease, transform .15s; left: 50%; top: 50%; }
    #demo-cursor.click { transform: translate(-50%,-50%) scale(.6); background: rgba(13,148,136,.75); }
    #demo-step { position: fixed; z-index: 2147483646; bottom: 18px; left: 18px; pointer-events: none;
      background: #111827; color: #fff; font: 600 14px/1.2 system-ui, sans-serif; padding: 8px 14px;
      border-radius: 999px; box-shadow: 0 4px 14px rgba(0,0,0,.25); opacity: 0; transition: opacity .3s; }
    #demo-subtitle { position: fixed; z-index: 2147483646; left: 50%; bottom: 22px; transform: translateX(-50%);
      max-width: 78%; pointer-events: none; background: rgba(17,24,39,.88); color: #fff; text-align: center;
      font: 500 17px/1.45 system-ui, sans-serif; padding: 10px 18px; border-radius: 12px; opacity: 0; transition: opacity .3s; }
    #demo-subtitle b { color: #5eead4; }
    #demo-card { position: fixed; inset: 0; z-index: 2147483645; display: flex; flex-direction: column;
      align-items: center; justify-content: center; text-align: center; padding: 60px;
      background: radial-gradient(circle at 30% 20%, #0d9488, #042f2e 72%); color: #fff;
      font-family: system-ui, sans-serif; opacity: 0; pointer-events: none; transition: opacity .5s; }
    #demo-card h1 { font-size: 46px; margin: 0 0 14px; font-weight: 800; }
    #demo-card h2 { font-size: 22px; margin: 0 0 26px; font-weight: 500; color: #99f6e4; }
    #demo-card pre { text-align: left; background: rgba(0,0,0,.35); padding: 18px 22px; border-radius: 12px;
      font: 15px/1.6 ui-monospace, Consolas, monospace; color: #ccfbf1; white-space: pre-wrap; max-width: 980px; }
    #demo-card ul { text-align: left; font-size: 20px; line-height: 1.8; color: #ccfbf1; }
    .demo-highlight { outline: 3px solid #f59e0b !important; outline-offset: 4px; border-radius: 12px; }
  `;
  document.head.appendChild(style);
  for (const id of ['demo-cursor', 'demo-step', 'demo-subtitle', 'demo-card']) {
    const el = document.createElement('div'); el.id = id; document.body.appendChild(el);
  }
})();
"""

# Virtual microphone + forwarding of the app's audio events to Python.
INIT_JS = r"""
(() => {
  const ctx = new AudioContext();
  const dest = ctx.createMediaStreamDestination();
  window.__callerDone = true;
  window.__playCaller = async (url) => {
    window.__callerDone = false;
    if (ctx.state !== 'running') await ctx.resume();
    const buf = await ctx.decodeAudioData(await (await fetch(url)).arrayBuffer());
    const src = ctx.createBufferSource(); src.buffer = buf; src.connect(dest);
    src.onended = () => { window.__callerDone = true; };
    src.start();
  };
  // Like a real microphone, every call gets its own track (the app stops tracks when a call ends).
  navigator.mediaDevices.getUserMedia = async () => new MediaStream(dest.stream.getAudioTracks().map((t) => t.clone()));
  window.addEventListener('voicedesk:audio', (e) => {
    window.__vdAudioLog && window.__vdAudioLog(e.detail);
    if (e.detail.type === 'start') {
      const t = document.getElementById('demo-subtitle');
      if (t) { t.innerHTML = '<b>Receptionist:</b> ' + e.detail.text.replace(/</g, '&lt;'); t.style.opacity = 1; }
    }
  });
})();
"""


@dataclass(frozen=True)
class Scene:
    step: str
    narration: str = ""
    action: Action | None = None


@dataclass
class SoundEvent:
    path: Path
    start: float
    duration: float | None = None  # None = play to the end


@dataclass
class Recording:
    base_url: str
    work_dir: Path
    t0: float = 0.0
    sounds: list[SoundEvent] = field(default_factory=list)
    agent_open: dict | None = None

    def now(self) -> float:
        return time.perf_counter() - self.t0

    def on_agent_audio(self, detail: dict) -> None:
        kind = detail.get("type")
        if kind == "start" and detail.get("src"):
            self.agent_open = {"src": detail["src"], "start": self.now()}
        elif kind in ("end", "stop") and self.agent_open:
            opened, self.agent_open = self.agent_open, None
            duration = None if kind == "end" else max(0.1, self.now() - opened["start"])
            self.sounds.append(SoundEvent(self._fetch(opened["src"]), opened["start"], duration))

    def _fetch(self, src: str) -> Path:
        path = self.work_dir / "agent" / src.rsplit("/", 1)[-1]
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(urllib.request.urlopen(self.base_url + src, timeout=30).read())
        return path


def audio_duration(path: Path) -> float:
    result = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True)
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", result.stderr)
    if not match:
        raise RuntimeError(f"Could not read duration of {path}")
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


SYNTH_ATTEMPTS = 4


async def synthesise(text: str, voice: str, path: Path, rate: str = "+0%") -> float:
    """Synthesise speech once (cached), retrying on network hiccups; never leaves a partial file."""
    if not path.exists():
        temp = path.with_suffix(".part")
        for attempt in range(1, SYNTH_ATTEMPTS + 1):
            try:
                await edge_tts.Communicate(text, voice, rate=rate).save(str(temp))
                temp.replace(path)
                break
            except Exception:
                temp.unlink(missing_ok=True)
                if attempt == SYNTH_ATTEMPTS:
                    raise
                await asyncio.sleep(2 * attempt)
    return audio_duration(path)


async def caller_clip(text: str, work_dir: Path, index: int) -> Path:
    """A caller line as a WAV file the virtual microphone can play."""
    mp3 = work_dir / "caller" / f"caller_{index:02d}.mp3"
    mp3.parent.mkdir(parents=True, exist_ok=True)
    wav = mp3.with_suffix(".wav")
    await synthesise(text, CALLER_VOICE, mp3)
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(mp3), "-ac", "1", "-ar", "24000", str(wav)],
                   check=True)
    return wav


# ------------------------------------------------------------------ page helpers


async def set_step(page: Page, step: str, subtitle: str) -> None:
    await page.evaluate(
        """([step, subtitle]) => {
            const s = document.getElementById('demo-step'); s.textContent = step; s.style.opacity = step ? 1 : 0;
            const t = document.getElementById('demo-subtitle'); t.textContent = subtitle; t.style.opacity = subtitle ? 1 : 0;
        }""",
        [step, subtitle],
    )


async def set_subtitle_html(page: Page, html: str) -> None:
    await page.evaluate(
        "(h) => { const t = document.getElementById('demo-subtitle'); t.innerHTML = h; t.style.opacity = h ? 1 : 0; }", html)


async def show_card(page: Page, html: str) -> None:
    await page.evaluate("(h) => { const c = document.getElementById('demo-card'); c.innerHTML = h; c.style.opacity = 1; }", html)


async def hide_card(page: Page) -> None:
    await page.evaluate("() => { document.getElementById('demo-card').style.opacity = 0; }")


async def move_to(page: Page, locator: Locator) -> None:
    await locator.scroll_into_view_if_needed()
    box = await locator.bounding_box()
    if box is None:
        return
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    await page.evaluate(
        "([x, y]) => { const c = document.getElementById('demo-cursor'); c.style.left = x + 'px'; c.style.top = y + 'px'; }",
        [x, y],
    )
    await page.wait_for_timeout(650)


async def click(page: Page, locator: Locator) -> None:
    await move_to(page, locator)
    await page.evaluate("() => document.getElementById('demo-cursor').classList.add('click')")
    await locator.click()
    await page.wait_for_timeout(180)
    await page.evaluate("() => document.getElementById('demo-cursor').classList.remove('click')")


async def highlight(page: Page, locator: Locator, seconds: float = 1.8) -> None:
    await move_to(page, locator)
    handle = await locator.element_handle()
    if handle is None:
        return
    await handle.evaluate("el => el.classList.add('demo-highlight')")
    await page.wait_for_timeout(int(seconds * 1000))
    await handle.evaluate("el => el.classList.remove('demo-highlight')")


# ------------------------------------------------------------------- recording


async def record(rec: Recording, scenes: list[Scene], setup: Action | None = None) -> Path:
    """Run every scene in a recorded browser and log every sound with its time."""
    narration = []
    for index, scene in enumerate(scenes):
        if scene.narration:
            path = rec.work_dir / "narration" / f"narration_{index:02d}.mp3"
            path.parent.mkdir(parents=True, exist_ok=True)
            narration.append((path, await synthesise(scene.narration, NARRATOR_VOICE, path, rate="+4%")))
        else:
            narration.append((None, 0.0))

    raw_dir = rec.work_dir / "raw"
    shutil.rmtree(raw_dir, ignore_errors=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", args=["--autoplay-policy=no-user-gesture-required"])
        context = await browser.new_context(viewport=VIEWPORT, record_video_dir=str(raw_dir),
                                            record_video_size=VIEWPORT, device_scale_factor=1)
        await context.route("**/__caller/**", lambda route: route.fulfill(
            path=str(rec.work_dir / "caller" / route.request.url.rsplit("/", 1)[-1]), content_type="audio/wav"))
        await context.add_init_script(INIT_JS)
        page = await context.new_page()
        await page.expose_function("__vdAudioLog", rec.on_agent_audio)
        rec.t0 = time.perf_counter()
        await page.goto(rec.base_url)
        await page.wait_for_load_state("networkidle")
        await page.evaluate(OVERLAY_JS)
        if setup:
            await setup(page)

        for scene, (clip, duration) in zip(scenes, narration, strict=True):
            scene_start = rec.now()
            if clip:
                rec.sounds.append(SoundEvent(clip, scene_start))
            await set_step(page, scene.step, scene.narration)
            if scene.action:
                await scene.action(page)
            remaining = duration + (SCENE_PADDING_S if clip else 0) - (rec.now() - scene_start)
            if remaining > 0:
                await page.wait_for_timeout(int(remaining * 1000))

        video_path = Path(await page.video.path())
        await context.close()
        await browser.close()
    return video_path


async def play_caller(rec: Recording, page: Page, wav: Path, text: str) -> None:
    """The caller speaks: the clip goes into the virtual microphone and onto the soundtrack."""
    await set_subtitle_html(page, f"<b>Caller:</b> {text}")
    rec.sounds.append(SoundEvent(wav, rec.now()))
    await page.evaluate("u => window.__playCaller(u)", f"{rec.base_url}/__caller/{wav.name}")
    await page.wait_for_function("window.__callerDone", timeout=60000)


def mux(video: Path, sounds: list[SoundEvent], output: Path) -> None:
    """Place every sound at its start time (trimmed if interrupted) and encode an MP4."""
    inputs = ["-i", str(video)]
    filters = []
    for index, sound in enumerate(sounds, start=1):
        inputs += ["-i", str(sound.path)]
        delay = int(sound.start * 1000)
        trim = ""
        if sound.duration:
            fade_at = max(0.0, sound.duration - 0.08)
            trim = f"atrim=0:{sound.duration:.3f},afade=t=out:st={fade_at:.3f}:d=0.08,"
        filters.append(f"[{index}:a]aresample=48000,{trim}adelay={delay}|{delay}[a{index}]")
    mix_inputs = "".join(f"[a{i}]" for i in range(1, len(sounds) + 1))
    filters.append(f"{mix_inputs}amix=inputs={len(sounds)}:normalize=0,apad[aout]")
    command = [
        FFMPEG, "-y", *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "0:v", "-map", "[aout]", "-shortest",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
        str(output),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-2000:])
