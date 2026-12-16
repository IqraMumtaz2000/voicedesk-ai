"""Settings loaded from environment variables (.env)."""

import os
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env")


def _env(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value or default


def _timezone() -> tzinfo:
    """CLINIC_TIMEZONE (IANA name, needs the tzdata package on Windows) or the computer's local zone."""
    name = os.getenv("CLINIC_TIMEZONE", "").strip()
    return ZoneInfo(name) if name else datetime.now().astimezone().tzinfo


@dataclass(frozen=True)
class Settings:
    clinic_name: str
    agent_name: str
    timezone: tzinfo
    storage_dir: Path
    calendar_api_url: str
    calendar_api_key: str
    calendar_timeout_s: float
    calendar_retries: int
    openai_api_key: str
    openai_base_url: str
    llm_model: str
    stt_model: str
    stt_quantization: str
    stt_language: str
    tts_voice: str
    max_audio_bytes: int


def load_settings() -> Settings:
    storage_dir = Path(_env("STORAGE_DIR", str(BACKEND_DIR / "storage")))
    return Settings(
        clinic_name=_env("CLINIC_NAME", "Bright Smile Dental"),
        agent_name=_env("AGENT_NAME", "Ava"),
        timezone=_timezone(),
        storage_dir=storage_dir,
        calendar_api_url=_env("CALENDAR_API_URL", "http://127.0.0.1:8002/calendar-api"),
        calendar_api_key=_env("CALENDAR_API_KEY", "local-dev-calendar-key"),
        calendar_timeout_s=float(_env("CALENDAR_TIMEOUT_S", "4")),
        calendar_retries=int(_env("CALENDAR_RETRIES", "2")),
        openai_api_key=_env("OPENAI_API_KEY", ""),
        openai_base_url=_env("OPENAI_BASE_URL", ""),
        llm_model=_env("LLM_MODEL", "gpt-4o-mini"),
        stt_model=_env("STT_MODEL", "whisper-base"),
        stt_quantization=_env("STT_QUANTIZATION", "int8"),
        stt_language=_env("STT_LANGUAGE", "en"),
        tts_voice=_env("TTS_VOICE", "en-US-AvaNeural"),
        max_audio_bytes=int(_env("MAX_AUDIO_MB", "5")) * 1024 * 1024,
    )


settings = load_settings()
settings.storage_dir.mkdir(parents=True, exist_ok=True)
