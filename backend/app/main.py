"""VoiceDesk AI: voice receptionist server.

One process serves three things:
  /              the browser phone UI (static files)
  /api           the voice-agent API (calls, turns, call log)
  /calendar-api  the Clinic Calendar API the agent calls over HTTP
"""

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.agent import llm_policy
from app.api.calls import router as calls_router
from app.calendar_api.app import calendar_app, seed
from app.agent.dialogue import common_phrases
from app.speech import stt, tts

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _warm_up() -> None:
    """Verify the LLM key and load the speech model so the first turn is fast."""
    try:
        llm_policy.verify()
        stt.get_model()
        tts.warm_cache(common_phrases())
    except Exception:  # warm-up is an optimisation; requests still work without it
        logging.getLogger(__name__).exception("Warm-up failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    seed()
    threading.Thread(target=_warm_up, daemon=True).start()
    yield


app = FastAPI(title="VoiceDesk AI", version="1.0.0", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "healthy"}


app.include_router(calls_router, prefix="/api", tags=["Voice agent"])
app.mount("/calendar-api", calendar_app)
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
