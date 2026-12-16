# VoiceDesk AI — AI Voice Receptionist

**Demo video:** [Project 2 - VoiceDesk AI - How to Use.mp4](Project%202%20-%20VoiceDesk%20AI%20-%20How%20to%20Use.mp4)

A phone receptionist for a dental clinic that you talk to in the browser.
It **listens** (speech-to-text), **understands** the request, **checks a real
calendar through an HTTP API**, **books or cancels** appointments, **confirms**
with a confirmation number and **speaks** the answer (text-to-speech). It
handles **interruptions** (talk over it and it stops) and **errors** (slot
taken, calendar down, misheard speech).

Everything runs on `http://127.0.0.1:8002`.

## Quick start (Windows)

Double-click **`start_voicedesk.bat`**. The first run creates a virtual
environment and installs dependencies. After that, it opens the app in your browser.

Manual start:

```bash
cd backend
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8002
```

Open http://127.0.0.1:8002, press **Start call**, allow the microphone and
speak. The first start downloads the Whisper speech model once.

> No microphone? Type the caller's words into the box under the call button.

## Things to try

| Say | What happens |
|---|---|
| "I'd like to book a cleaning next Tuesday afternoon" | `check_availability` → three offered times |
| "Actually, make it Thursday" | Mid-call correction: the request is updated and re-checked |
| "The first one" / "2:30" | Picks a slot, then asks for name and phone |
| "Yes" after the read-back | `book_appointment` → confirmation number, calendar updates |
| *Start speaking while Ava talks* | **Barge-in**: her audio stops and the turn is marked *interrupted* |
| "I need to cancel my appointment" | `find_appointments` by phone → confirm → `cancel_appointment` |
| "What are your opening hours?" / "Do you take insurance?" | `clinic_info` |
| "Can I talk to a person?" | `transfer_to_human` |
| Tick **Simulate calendar outage**, then book | Retries with back-off, then an apology and a callback offer |

## Architecture

```
Browser (static/)                          FastAPI server :8002
───────────────────                        ───────────────────────────────────────────
Mic → AudioWorklet → VAD ── WAV ──────▶  /api/calls/{id}/turn
  (barge-in detection)                       │  1. Speech-to-text  (Whisper, ONNX, on-device)
                                             │  2. Agent policy    (rule engine │ LLM tool calling)
                                             │       └─ tools ──HTTP──▶ /calendar-api/v1/...
                                             │          (retries, timeouts, 409 conflicts)
Audio ◀── streamed MP3 ───────────────── /api/audio/{id}.mp3   3. Text-to-speech (neural voice)
Transcript, tool trace, latency,             Call log (SQLite): turns, tools, interruptions
calendar view, call log
```

| Part | Where |
|---|---|
| Calendar API (separate FastAPI app, API key, availability, bookings, iCal feed, outage simulator) | `backend/app/calendar_api/` |
| Calendar HTTP client (timeouts, retries with back-off, typed errors) | `backend/app/agent/calendar_client.py` |
| Tools (schemas and executor shared by both brains) | `backend/app/agent/tools.py` |
| Language understanding (dates, times, phone numbers, names, intents) | `backend/app/agent/nlu.py` |
| Rule-based dialogue policy (slot filling, corrections, recovery) | `backend/app/agent/dialogue.py` |
| LLM tool-calling policy (used automatically when `OPENAI_API_KEY` is valid) | `backend/app/agent/llm_policy.py` |
| Speech-to-text / text-to-speech | `backend/app/speech/` |
| Voice call API and call log | `backend/app/api/calls.py`, `backend/app/call_log.py` |
| Browser phone UI (VAD, barge-in, WAV encoding) | `backend/app/static/` |

### Error handling

- **Calendar down or slow:** each request has a 4 s timeout and 2 retries with exponential
  back-off. After that the receptionist apologises and offers a callback from the front desk.
- **Slot taken between offer and booking:** the calendar returns HTTP 409. The receptionist
  apologises, checks again and offers new times.
- **Misheard or unclear speech:** she re-asks the specific question. After three misses she
  transfers to a person. Silence is never sent to the speech model.
- **Text-to-speech unavailable:** the browser's built-in voice takes over.
- **LLM key missing or rejected:** the rule engine takes over. The key is checked at startup.

### Calendar API

`/calendar-api/docs` has the interactive docs. All calls need the header
`X-API-Key: local-dev-calendar-key`.

```
GET    /calendar-api/v1/services
GET    /calendar-api/v1/availability?date=2026-12-18&service=cleaning&part_of_day=afternoon
GET    /calendar-api/v1/availability/next?service=checkup
POST   /calendar-api/v1/appointments          (409 if the slot is taken)
GET    /calendar-api/v1/appointments?phone=...
DELETE /calendar-api/v1/appointments/{id}
PUT    /calendar-api/v1/admin/chaos           {"failure_rate": 1, "latency_ms": 0}
GET    /calendar-api/v1/feed.ics?key=...      (subscribe from Google/Outlook Calendar)
```

## Configuration

Copy `backend/.env.example` to `backend/.env`. Every setting is optional:
clinic name, time zone, calendar URL and key, LLM key, model and endpoint,
speech model and voice.

## Tests

```bash
cd backend
.venv\Scripts\python.exe -m pytest -q
```

There are 32 tests. They cover the language parser, whole conversations against the
real Calendar API (booking, corrections, slot conflicts, outage with retries, cancelling,
transfer) and the HTTP API (validation, interruptions, silence handling, outage switch).

## Video

