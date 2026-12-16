"""HTTP-level tests of the voice-agent API (calendar served in-process)."""

import io
import wave

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.agent.calendar_client import CalendarClient
from app.agent.tools import ToolExecutor
from app.api import calls as calls_module
from app.calendar_api.app import calendar_app
from app.main import app
from app.speech import stt


@pytest.fixture
def client(monkeypatch):
    calendar_http = TestClient(calendar_app)
    monkeypatch.setattr(calls_module, "CalendarClient",
                        lambda retries=None: CalendarClient(http=calendar_http, retries=retries))
    monkeypatch.setattr(calls_module, "ToolExecutor",
                        lambda: ToolExecutor(client=CalendarClient(http=calendar_http, retries=1)))
    return TestClient(app)  # lifespan not entered: no warm-up/network in tests


def say(client, call_id, text):
    response = client.post(f"/api/calls/{call_id}/turn", data={"text": text})
    assert response.status_code == 200, response.text
    return response.json()


def test_call_books_appointment_end_to_end(client):
    start = client.post("/api/calls").json()
    assert "Bright Smile Dental" in start["reply"]
    assert start["audio_url"].startswith("/api/audio/")
    call_id = start["call_id"]

    first = say(client, call_id, "I'd like a cleaning the day after tomorrow")
    assert first["tool_calls"] and first["tool_calls"][0]["http"][0]["status"] == 200
    say(client, call_id, "the first one")
    say(client, call_id, "Omar Siddiqui")
    say(client, call_id, "0333 222 1111")
    done = say(client, call_id, "yes")
    assert done["state"]["confirmation"].startswith("BS-")
    assert done["tool_calls"][-1]["tool"] == "book_appointment"
    schedule = client.get("/api/schedule?days=5").json()["appointments"]
    assert any(a["confirmation"] == done["state"]["confirmation"] for a in schedule)

    bye = say(client, call_id, "no thanks, goodbye")
    assert bye["ended"] is True
    log = client.get(f"/api/calls/{call_id}").json()
    assert log["outcome"] == "booked"
    assert [t["speaker"] for t in log["turns"]][:2] == ["agent", "caller"]
    assert client.post(f"/api/calls/{call_id}/turn", data={"text": "hello"}).status_code == 404


def test_interrupt_is_logged_and_hang_up_closes_call(client):
    call_id = client.post("/api/calls").json()["call_id"]
    assert client.post(f"/api/calls/{call_id}/interrupt").json() == {"ok": True}
    assert client.post(f"/api/calls/{call_id}/end").json()["outcome"] == "caller-hung-up"
    call = client.get(f"/api/calls/{call_id}").json()
    assert call["turns"][0]["interrupted"] is True
    stats = client.get("/api/calls").json()["stats"]
    assert stats["interruptions"] >= 1


def test_turn_requires_audio_or_text_and_rejects_bad_audio(client):
    call_id = client.post("/api/calls").json()["call_id"]
    assert client.post(f"/api/calls/{call_id}/turn").status_code == 422
    bad = client.post(f"/api/calls/{call_id}/turn", files={"audio": ("x.wav", b"not audio", "audio/wav")})
    assert bad.status_code == 422
    assert client.post(f"/api/calls/{call_id}/turn", data={"text": "x" * 600}).status_code == 422


def test_silent_audio_is_not_sent_to_the_model(client, monkeypatch):
    monkeypatch.setattr(stt, "get_model", lambda: pytest.fail("model must not run on silence"))
    call_id = client.post("/api/calls").json()["call_id"]
    reply = client.post(f"/api/calls/{call_id}/turn", files={"audio": ("s.wav", _wav(np.zeros(16000)), "audio/wav")})
    assert reply.status_code == 200
    assert reply.json()["transcript"] == ""
    assert "didn't catch that" in reply.json()["reply"]


def test_chaos_switch_validates_and_reports_outage(client):
    assert client.put("/api/chaos", json={"failure_rate": 2}).status_code == 422
    assert client.put("/api/chaos", json={"failure_rate": 1, "latency_ms": 0}).status_code == 200
    try:
        assert client.get("/api/status").json()["calendar"] == "unavailable"
        call_id = client.post("/api/calls").json()["call_id"]
        reply = say(client, call_id, "Can I book a check-up tomorrow?")
        assert "call you back" in reply["reply"]
        assert all(t["result"].get("error") for t in reply["tool_calls"])
    finally:
        CalendarClient(http=TestClient(calendar_app)).set_chaos(0, 0)
    assert client.get("/api/status").json()["calendar"] == "online"


def test_unknown_audio_id_is_404(client):
    assert client.get("/api/audio/abc123.mp3").status_code == 404
    assert client.get("/api/audio/..%2Fsecret.mp3").status_code == 404


def _wav(samples: np.ndarray, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((samples * 32767).astype(np.int16).tobytes())
    return buffer.getvalue()


def test_whisper_noise_hallucinations_are_dropped():
    assert stt.clean_transcript("N N N N N N N N N N N N") == ""
    assert stt.clean_transcript("...") == ""
    assert stt.clean_transcript("Yes, yes, yes, yes, please book it") == "Yes, please book it"
    assert stt.clean_transcript(" I want a cleaning ") == "I want a cleaning"
