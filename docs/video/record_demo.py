"""Record the narrated "how to use" video for VoiceDesk AI.

Prerequisite: the app is running on http://127.0.0.1:8002 with a fresh
storage folder (so the call log starts empty), for example:

    set STORAGE_DIR=D:\\tmp\\voicedesk-demo
    cd backend && .venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8002

Run:  python docs/video/record_demo.py
"""

import asyncio
import os
import sys
from pathlib import Path

from playwright.async_api import Page

sys.path.insert(0, str(Path(__file__).parent))
from video_kit import (  # noqa: E402
    Recording, Scene, caller_clip, click, hide_card, highlight, move_to, mux, play_caller, record,
    set_subtitle_html, show_card,
)

BASE = "http://127.0.0.1:8002"
PROJECT_DIR = Path(__file__).resolve().parents[2]
OUTPUT = PROJECT_DIR.parent / "Project 2 - VoiceDesk AI - How to Use.mp4"
WORK = Path(os.environ.get("VIDEO_WORK_DIR", Path(__file__).parent / "work"))

CALL_1 = [
    "Hi, I'd like to book a teeth cleaning next Tuesday afternoon, please.",
    "Sorry, actually, can we do Thursday instead?",
    "The first one works.",
    "My name is Sarah Johnson.",
    "It's 0 3 3 3, 7 7 7, 2 4 6 8.",
    "Yes, that's right.",
    "What are your opening hours?",
    "No, that's everything. Thank you, bye!",
]
CALL_2 = [
    "Hi, can I book a check-up tomorrow morning?",
    "Yes, please.",
    "0 3 2 1, 5 5 5, 8 8 9 9.",
    "No, that's all. Goodbye.",
]
TYPED = ["I need to cancel my appointment", "0333 777 2468", "yes"]

rec = Recording(BASE, WORK)
clips: dict[str, Path] = {}


# ------------------------------------------------------------------ helpers

async def phase_is(page: Page, *phases: str, timeout: int = 60000) -> None:
    await page.wait_for_function(
        "(ps) => ps.includes(document.getElementById('phase').dataset.phase)", arg=list(phases), timeout=timeout)


async def wait_reply_done(page: Page) -> None:
    await phase_is(page, "speaking")
    await phase_is(page, "listening", "ended", "idle", timeout=90000)
    await page.wait_for_timeout(700)


async def say(page: Page, text: str, wait_for_reply: bool = True) -> None:
    await play_caller(rec, page, clips[text], text)
    if wait_for_reply:
        await wait_reply_done(page)


async def type_turn(page: Page, text: str) -> None:
    await set_subtitle_html(page, f"<b>Caller (typed):</b> {text}")
    box = page.locator("#text-input")
    await click(page, box)
    await box.press_sequentially(text, delay=55)
    await page.wait_for_timeout(300)
    await box.press("Enter")
    await wait_reply_done(page)


async def to_top(page: Page) -> None:
    await page.evaluate("() => window.scrollTo({top: 0, behavior: 'smooth'})")
    await page.wait_for_timeout(600)


async def start_call(page: Page) -> None:
    await to_top(page)
    await click(page, page.locator("#call-button"))
    await phase_is(page, "speaking", timeout=30000)
    await phase_is(page, "listening", timeout=60000)
    await page.wait_for_timeout(500)


# ------------------------------------------------------------------ scene actions

async def intro(page: Page) -> None:
    await show_card(page, "<h1>VoiceDesk AI</h1><h2>AI Voice Receptionist — how to use it</h2>"
                          "<ul><li>Understands speech and answers with a natural voice</li>"
                          "<li>Checks a real calendar through an API and books appointments</li>"
                          "<li>Handles interruptions, corrections and calendar errors</li></ul>")


async def how_to_start(page: Page) -> None:
    await show_card(page, "<h1>Step 1 · Start the app</h1><pre>"
                          "Option A:  double-click  start_voicedesk.bat\n\n"
                          "Option B:  cd backend\n"
                          "           .venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8002\n\n"
                          "Then open  http://127.0.0.1:8002</pre>")


async def tour_header(page: Page) -> None:
    await hide_card(page)
    await page.wait_for_timeout(600)
    await highlight(page, page.locator("#status-chips"), 4.5)


async def tour_panels(page: Page) -> None:
    await highlight(page, page.locator(".phone"), 2.2)
    await highlight(page, page.locator(".transcript-card"), 2.2)
    await highlight(page, page.locator(".side"), 2.6)


async def tour_calendar(page: Page) -> None:
    await highlight(page, page.locator(".schedule-card"), 3.0)
    await highlight(page, page.locator(".log-card"), 2.0)
    await to_top(page)


async def point_at_call_button(page: Page) -> None:
    await move_to(page, page.locator("#call-button"))


async def call_1_part_1(page: Page) -> None:
    await start_call(page)
    await say(page, CALL_1[0], wait_for_reply=False)
    await phase_is(page, "speaking")
    await page.wait_for_timeout(2600)  # the caller cuts in while Ava is listing times
    await say(page, CALL_1[1])


async def explain_tools(page: Page) -> None:
    await set_subtitle_html(page, "")
    await highlight(page, page.locator("#tools .tool").last, 2.5)
    await highlight(page, page.locator(".bubble.interrupted").first, 3.0)
    await highlight(page, page.locator("#tools .tool").first, 2.5)


async def call_1_part_2(page: Page) -> None:
    for line in CALL_1[2:6]:
        await say(page, line)


async def explain_booking(page: Page) -> None:
    await set_subtitle_html(page, "")
    await highlight(page, page.locator("#tools .tool").first, 3.0)
    await highlight(page, page.locator("#call-state"), 2.5)
    await highlight(page, page.locator(".slot.new").first, 3.5)
    await to_top(page)


async def call_1_part_3(page: Page) -> None:
    for line in CALL_1[6:]:
        await say(page, line)
    await phase_is(page, "ended")


async def explain_log(page: Page) -> None:
    await set_subtitle_html(page, "")
    await highlight(page, page.locator("#latency"), 3.0)
    await highlight(page, page.locator(".log-card"), 4.0)
    await to_top(page)


async def outage_on(page: Page) -> None:
    await click(page, page.locator("#chaos-toggle"))
    await to_top(page)
    await page.wait_for_timeout(800)


async def call_2_part_1(page: Page) -> None:
    await start_call(page)
    await say(page, CALL_2[0])


async def explain_outage(page: Page) -> None:
    await set_subtitle_html(page, "")
    await highlight(page, page.locator("#tools .tool").first, 4.5)


async def call_2_part_2(page: Page) -> None:
    for line in CALL_2[1:]:
        await say(page, line)
    await phase_is(page, "ended")


async def outage_off(page: Page) -> None:
    await set_subtitle_html(page, "")
    await click(page, page.locator("#chaos-toggle"))
    await page.wait_for_timeout(1200)
    await to_top(page)


async def typed_call(page: Page) -> None:
    await start_call(page)
    for line in TYPED:
        await type_turn(page, line)
    await set_subtitle_html(page, "")
    await click(page, page.locator("#call-button"))  # hang up
    await page.wait_for_timeout(1200)


async def explain_cancel(page: Page) -> None:
    await highlight(page, page.locator("#tools .tool").first, 3.0)
    await highlight(page, page.locator(".schedule-card"), 3.0)
    await highlight(page, page.locator(".log-card"), 2.5)


async def outro(page: Page) -> None:
    await show_card(page, "<h1>How it works</h1><ul>"
                          "<li>Speech-to-text: Whisper running on this computer (ONNX Runtime)</li>"
                          "<li>Brain: tool-calling agent — rule engine, or an LLM when an API key is set</li>"
                          "<li>Tools call the Clinic Calendar API over HTTP with timeouts and retries</li>"
                          "<li>Text-to-speech: neural voice, streamed — browser voice as backup</li>"
                          "<li>Barge-in: voice detection in the browser stops playback instantly</li>"
                          "</ul>")


SCENES = [
    Scene("VoiceDesk AI", "VoiceDesk AI is an AI voice receptionist for a dental clinic. Callers talk to it "
          "naturally. It understands speech, checks a real calendar through an API, books the appointment and "
          "confirms it, while handling interruptions and errors. Here is how to use it.", intro),
    Scene("Step 1 · Start the app", "To start, double-click start voicedesk dot bat in the project folder, or run "
          "uvicorn from the backend folder. Then open localhost, port 8002, in your browser.", how_to_start),
    Scene("Step 2 · The dashboard", "The header shows the live status. The clinic calendar API is online, "
          "speech recognition runs on this computer with Whisper, and replies use a neural voice.", tour_header),
    Scene("Step 2 · The dashboard", "On the left is the phone. In the middle is the live transcript. On the right, "
          "you see every calendar API call the receptionist makes, and the details collected so far.", tour_panels),
    Scene("Step 2 · The dashboard", "Below is the clinic calendar, read through the same API, and a log of every "
          "call.", tour_calendar),
    Scene("Step 3 · Place a call", "Press Start call and allow the microphone. Then just speak. Ava, the "
          "receptionist, answers. Let's book a cleaning.", point_at_call_button),
    Scene("Step 3 · Live call", "", call_1_part_1),
    Scene("Step 4 · Tools and interruptions", "Ava turned the request into a check availability call to the "
          "calendar API, and offered real free times. The caller interrupted her. She stopped speaking "
          "immediately, the reply is marked as interrupted, and the new day was checked instead.", explain_tools),
    Scene("Step 4 · Live call", "", call_1_part_2),
    Scene("Step 5 · Booking confirmed", "Ava read the details back, and only after a clear yes did she call book "
          "appointment. The calendar API returned a confirmation number, and the new appointment is highlighted "
          "in the clinic calendar.", explain_booking),
    Scene("Step 5 · Live call", "", call_1_part_3),
    Scene("Step 6 · Response times and call log", "She also answered a question about opening hours, and ended the "
          "call politely. The timings under the phone show how fast each reply was produced, and every call is "
          "logged with its outcome, turns and interruptions.", explain_log),
    Scene("Step 7 · Error handling", "Now let's test error handling. Tick Simulate calendar outage. From now on, "
          "the calendar API fails every request.", outage_on),
    Scene("Step 7 · Live call (calendar down)", "", call_2_part_1),
    Scene("Step 7 · Error handling", "The agent retried the request with back-off, as the red 503 responses show. "
          "Instead of failing or inventing times, Ava apologises and offers a call back from the front desk.",
          explain_outage),
    Scene("Step 7 · Live call (calendar down)", "", call_2_part_2),
    Scene("Step 7 · Error handling", "Untick the switch, and the calendar is back online.", outage_off),
    Scene("Step 8 · Typing instead of speaking", "No microphone? You can type the caller's words in the box under "
          "the call button. Let's cancel the appointment we just booked.", None),
    Scene("Step 8 · Cancel by text", "", typed_call),
    Scene("Step 8 · Appointment cancelled", "Ava found the appointment by phone number, confirmed, and cancelled "
          "it through the API. The calendar and the call log are updated.", explain_cancel),
    Scene("How it works", "Under the hood: speech recognition runs locally, a tool-calling agent decides what to "
          "do, and every action goes through the calendar API with timeouts and retries. Add an OpenAI compatible "
          "API key, and a language model drives the same tools. That's VoiceDesk AI.", outro),
]


async def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    for index, text in enumerate(CALL_1 + CALL_2):
        clips[text] = await caller_clip(text, WORK, index)
    video = await record(rec, SCENES)
    print(f"Recorded {video}; mixing {len(rec.sounds)} sounds")
    mux(video, rec.sounds, OUTPUT)
    print(f"Video written to {OUTPUT}")


if __name__ == "__main__":
    asyncio.run(main())
