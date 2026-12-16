"""Speech-to-text with Whisper running locally on ONNX Runtime (onnx-asr).

Audio arrives as 16-bit PCM WAV from the browser. Near-silent clips are
rejected before recognition because Whisper tends to invent words
("Thank you.") on silence.
"""

import io
import re
import threading
import wave

import numpy as np
import onnx_asr

from app.config import settings

TARGET_RATE = 16000
MIN_SECONDS = 0.3
MAX_SECONDS = 30
SILENCE_RMS = 0.004
REPEATED_TOKEN = re.compile(r"\b(\w+)(?:[\s,.-]+\1\b){3,}", re.IGNORECASE)

_model = None
_lock = threading.Lock()


class AudioError(ValueError):
    """The uploaded audio cannot be transcribed."""


def get_model():
    global _model
    with _lock:
        if _model is None:
            _model = onnx_asr.load_model(settings.stt_model, quantization=settings.stt_quantization or None)
    return _model


def decode_wav(data: bytes) -> np.ndarray:
    try:
        with wave.open(io.BytesIO(data)) as wav:
            channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
            frames = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError) as error:
        raise AudioError("Audio must be a PCM WAV file.") from error
    if width != 2:
        raise AudioError("Audio must be 16-bit PCM.")
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != TARGET_RATE:
        target_length = int(len(samples) / rate * TARGET_RATE)
        samples = np.interp(np.linspace(0, len(samples), target_length, endpoint=False),
                            np.arange(len(samples)), samples).astype(np.float32)
    return samples


def transcribe(data: bytes) -> str:
    samples = decode_wav(data)
    seconds = len(samples) / TARGET_RATE
    if seconds > MAX_SECONDS:
        raise AudioError(f"Audio is longer than {MAX_SECONDS} seconds.")
    if seconds < MIN_SECONDS or float(np.sqrt(np.mean(samples ** 2))) < SILENCE_RMS:
        return ""
    options = {"language": settings.stt_language} if settings.stt_language else {}
    text = get_model().recognize(samples, sample_rate=TARGET_RATE, **options)
    return clean_transcript(text if isinstance(text, str) else "")


def clean_transcript(text: str) -> str:
    """Drop typical Whisper hallucinations on noise, e.g. "N N N N N ..." or one word looped."""
    text = text.strip()
    if not text:
        return ""
    if REPEATED_TOKEN.search(text):
        collapsed = REPEATED_TOKEN.sub(r"\1", text).strip()
        if len(collapsed) < len(text) / 3:  # mostly a loop: treat as not understood
            return ""
        text = collapsed
    if not re.search(r"[A-Za-z0-9]", text):
        return ""
    return text
