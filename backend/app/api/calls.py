"""Voice call API: start a call, send caller turns (audio or text), handle barge-in."""

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.agent import llm_policy
from app.agent.calendar_client import CalendarClient, CalendarError
from app.agent.dialogue import CallState, RulePolicy, clinic_now, greeting
from app.agent.tools import ToolExecutor
from app.call_log import call_log
from app.config import settings
from app.speech import stt, tts

router = APIRouter()
SESSION_TTL_S = 30 * 60
MAX_TEXT_CHARS = 500


@dataclass
class Session:
    call_id: str
    state: CallState
    tools: ToolExecutor
    policy: object
    last_seen: float = field(default_factory=time.monotonic)


_sessions: dict[str, Session] = {}
_sessions_lock = threading.Lock()


def _expire_sessions() -> None:
    cutoff = time.monotonic() - SESSION_TTL_S
    for call_id in [cid for cid, s in _sessions.items() if s.last_seen < cutoff]:
        session = _sessions.pop(call_id)
        call_log.finish(call_id, "abandoned", session.state.summary())


def _get_session(call_id: str) -> Session:
    with _sessions_lock:
        session = _sessions.get(call_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Call not found or already ended.")
    session.last_seen = time.monotonic()
    return session


def _speak(text: str) -> dict:
    """Register the reply for streaming TTS; the browser starts playback while it is synthesised."""
    return {"audio_url": f"/api/audio/{tts.prepare(text)}.mp3"}


def _outcome(state: CallState) -> str:
    return "+".join(dict.fromkeys(state.outcomes)) or "abandoned"


def _close(session: Session) -> None:
    with _sessions_lock:
        _sessions.pop(session.call_id, None)
    call_log.finish(session.call_id, _outcome(session.state), session.state.summary())


def _start_call() -> dict:
    with _sessions_lock:
        _expire_sessions()
    tools = ToolExecutor()
    policy = llm_policy.LLMPolicy(tools) if llm_policy.is_available() else RulePolicy(tools)
    state = CallState(last_reply=greeting())
    call_id = str(uuid.uuid4())
    with _sessions_lock:
        _sessions[call_id] = Session(call_id, state, tools, policy)
    call_log.start(call_id, policy.name)
    speech = _speak(state.last_reply)
    call_log.add_turn(call_id, "agent", state.last_reply)
    return {"call_id": call_id, "engine": llm_policy.status(), "reply": state.last_reply, **speech,
            "state": state.summary()}


@router.post("/calls")
async def start_call():
    return await run_in_threadpool(_start_call)


@router.post("/calls/{call_id}/turn")
async def caller_turn(call_id: str, audio: UploadFile | None = File(default=None),
                      text: str | None = Form(default=None, max_length=MAX_TEXT_CHARS)):
    session = _get_session(call_id)
    if audio is None and text is None:
        raise HTTPException(status_code=422, detail="Send either audio or text.")
    audio_bytes = await audio.read(settings.max_audio_bytes + 1) if audio else b""
    if len(audio_bytes) > settings.max_audio_bytes:
        raise HTTPException(status_code=413, detail="Audio clip is too large.")
    # Speech recognition, the agent and TTS are blocking work: keep them off the event loop.
    return await run_in_threadpool(_process_turn, session, audio_bytes, text)


def _process_turn(session: Session, audio_bytes: bytes, text: str | None) -> dict:
    started = time.perf_counter()
    if audio_bytes:
        try:
            transcript = stt.transcribe(audio_bytes)
        except stt.AudioError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    else:
        transcript = (text or "").strip()
    stt_ms = int((time.perf_counter() - started) * 1000)
    call_log.add_turn(session.call_id, "caller", transcript or "(silence)")

    tool_start = len(session.tools.trace)
    agent_started = time.perf_counter()
    reply = session.policy.respond(session.state, transcript)
    agent_ms = int((time.perf_counter() - agent_started) * 1000)
    tool_calls = session.tools.trace[tool_start:]

    speech = _speak(reply)
    latency = {"stt_ms": stt_ms if audio_bytes else None, "agent_ms": agent_ms,
               "total_ms": int((time.perf_counter() - started) * 1000)}
    call_log.add_turn(session.call_id, "agent", reply, tools=tool_calls, latency=latency)
    if session.state.ended:
        _close(session)
    return {"transcript": transcript, "reply": reply, **speech, "tool_calls": tool_calls,
            "latency": latency, "ended": session.state.ended, "transferred": session.state.transferred,
            "state": session.state.summary()}


@router.post("/calls/{call_id}/interrupt")
def interrupt(call_id: str):
    """The caller started talking while the agent was speaking (barge-in)."""
    _get_session(call_id)
    call_log.mark_interrupted(call_id)
    return {"ok": True}


@router.post("/calls/{call_id}/end")
def end_call(call_id: str):
    session = _get_session(call_id)
    if not session.state.outcomes:
        session.state.outcomes.append("caller-hung-up")
    _close(session)
    return {"ended": True, "outcome": _outcome(session.state)}


@router.get("/calls")
def list_calls(limit: int = 20):
    return {"calls": call_log.list_calls(min(limit, 100)), "stats": call_log.stats()}


@router.get("/calls/{call_id}")
def get_call(call_id: str):
    call = call_log.get_call(call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="Call not found.")
    return call


@router.get("/audio/{audio_file}")
async def get_audio(audio_file: str):
    audio_id = audio_file.removesuffix(".mp3")
    path = tts.cached_path(audio_id)
    if path is not None:
        return FileResponse(path, media_type="audio/mpeg")
    text = tts.pending_text(audio_id)
    if text is None:
        raise HTTPException(status_code=404, detail="Audio not found.")
    try:
        stream = await tts.first_chunk_and_stream(audio_id, text)
    except tts.SpeechUnavailableError as error:
        raise HTTPException(status_code=503, detail="Speech synthesis unavailable.") from error
    return StreamingResponse(stream, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.get("/status")
def status():
    try:
        CalendarClient(retries=0).next_available("checkup")
        calendar = "online"
    except CalendarError:
        calendar = "unavailable"
    return {"clinic": settings.clinic_name, "agent": settings.agent_name, "engine": llm_policy.status(),
            "stt": f"Whisper ({settings.stt_model} {settings.stt_quantization}, on-device)", "tts": settings.tts_voice, "calendar": calendar}


@router.get("/schedule")
def schedule(days: int = 6):
    """Upcoming appointments for the dashboard, read through the Calendar API."""
    today = clinic_now().date()
    try:
        items = CalendarClient(retries=0).list_range(today, today + timedelta(days=min(max(days, 1), 14)))
    except CalendarError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"today": today.isoformat(), "appointments": items}


class Chaos(BaseModel):
    failure_rate: float = Field(ge=0, le=1)
    latency_ms: int = Field(default=0, ge=0, le=10000)


@router.put("/chaos")
def set_chaos(chaos: Chaos):
    """Simulate a calendar outage or slow responses (tests the agent's error handling)."""
    try:
        return CalendarClient(retries=0).set_chaos(chaos.failure_rate, chaos.latency_ms)
    except CalendarError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
