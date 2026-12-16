"""Text-to-speech with a neural voice (edge-tts), streamed and cached.

prepare() registers the reply text and returns an audio id immediately, so the
turn response is not held up by synthesis. The browser then requests
/api/audio/<id>.mp3 and starts playing as soon as the first audio chunks
arrive (streaming). Finished audio is cached on disk. If synthesis fails, the
browser falls back to its built-in speechSynthesis voice, so the call never
goes silent.
"""

import hashlib
import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from pathlib import Path

import edge_tts

from app.config import settings

logger = logging.getLogger(__name__)
TTS_DIR = settings.storage_dir / "tts"
TTS_DIR.mkdir(parents=True, exist_ok=True)
MAX_PENDING = 500

_pending: OrderedDict[str, str] = OrderedDict()
_lock = threading.Lock()


class SpeechUnavailableError(RuntimeError):
    """The TTS service could not produce audio."""


def prepare(text: str) -> str:
    audio_id = hashlib.sha1(f"{settings.tts_voice}|{text}".encode()).hexdigest()[:20]
    with _lock:
        _pending[audio_id] = text
        _pending.move_to_end(audio_id)
        while len(_pending) > MAX_PENDING:
            _pending.popitem(last=False)
    return audio_id


def cached_path(audio_id: str) -> Path | None:
    if not audio_id.isalnum():
        return None
    path = TTS_DIR / f"{audio_id}.mp3"
    return path if path.exists() else None


def pending_text(audio_id: str) -> str | None:
    with _lock:
        return _pending.get(audio_id)


async def first_chunk_and_stream(audio_id: str, text: str) -> AsyncIterator[bytes]:
    """Start synthesis and fail early (before any response is sent) if the service is unreachable."""
    stream = _synthesize(audio_id, text)
    try:
        first = await anext(stream)
    except StopAsyncIteration as error:
        raise SpeechUnavailableError("No audio produced") from error
    except Exception as error:  # network/service failure -> caller falls back to browser voice
        logger.warning("TTS failed, browser voice will be used: %s", error)
        raise SpeechUnavailableError(str(error)) from error

    async def chain() -> AsyncIterator[bytes]:
        yield first
        async for chunk in stream:
            yield chunk
    return chain()


async def _synthesize(audio_id: str, text: str) -> AsyncIterator[bytes]:
    final = TTS_DIR / f"{audio_id}.mp3"
    temp = TTS_DIR / f"{audio_id}.{uuid.uuid4().hex[:8]}.part"
    complete = False
    try:
        with temp.open("wb") as handle:
            async for message in edge_tts.Communicate(text, settings.tts_voice).stream():
                if message["type"] == "audio":
                    handle.write(message["data"])
                    yield message["data"]
        complete = True
    finally:
        if complete and temp.stat().st_size > 0:
            temp.replace(final)
        else:
            temp.unlink(missing_ok=True)


def warm_cache(texts: list[str]) -> None:
    """Synthesise fixed phrases ahead of time so they play instantly (best effort)."""
    import asyncio

    async def run() -> None:
        for text in texts:
            audio_id = prepare(text)
            if cached_path(audio_id) is None:
                async for _chunk in _synthesize(audio_id, text):
                    pass

    try:
        asyncio.run(run())
    except Exception as error:  # offline: the phrases will be synthesised on demand instead
        logger.warning("Could not pre-cache phrases: %s", error)
