"""Configuration parsing and validation for Amica's Groq Whisper transcription service."""

from __future__ import annotations

import os
from typing import Optional

from pydantic import BaseModel, Field, field_validator

SUPPORTED_GROQ_STT_MODELS: frozenset[str] = frozenset(
    {
        "whisper-large-v3-turbo",
        "whisper-large-v3",
    }
)

DEFAULT_GROQ_STT_MODEL = "whisper-large-v3-turbo"
DEFAULT_GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def _parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid number") from exc
    if val <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return val


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid integer") from exc
    if val < 1:
        raise ValueError(f"{name} must be >= 1")
    return val


class TranscriptionConfig(BaseModel):
    """Validated runtime configuration for Groq Whisper transcription."""

    provider: str = "groq"
    model: str = DEFAULT_GROQ_STT_MODEL
    api_url: str = DEFAULT_GROQ_TRANSCRIPTION_URL
    language: Optional[str] = None
    connect_timeout_seconds: float = Field(default=10.0, gt=0.0)
    read_timeout_seconds: float = Field(default=30.0, gt=0.0)
    max_file_size_mb: int = Field(default=25, ge=1)
    max_attempts_per_request: int = Field(default=3, ge=1)
    rate_limit_cooldown_seconds: float = Field(default=60.0, gt=0.0)

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in SUPPORTED_GROQ_STT_MODELS:
            supported = ", ".join(sorted(SUPPORTED_GROQ_STT_MODELS))
            raise ValueError(
                f"Unsupported STT_MODEL '{cleaned}'. Supported Groq Whisper models: {supported}"
            )
        return cleaned

    @field_validator("language")
    @classmethod
    def _normalize_language(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("api_url")
    @classmethod
    def _validate_api_url(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned.startswith(("https://", "http://")):
            raise ValueError("STT API URL must start with http:// or https://")
        return cleaned

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024


def load_transcription_config() -> TranscriptionConfig:
    """Load and validate TranscriptionConfig from environment variables."""
    model = (os.getenv("STT_MODEL") or DEFAULT_GROQ_STT_MODEL).strip()
    language = os.getenv("STT_LANGUAGE")
    api_url = (os.getenv("STT_GROQ_API_URL") or DEFAULT_GROQ_TRANSCRIPTION_URL).strip()
    return TranscriptionConfig(
        provider="groq",
        model=model,
        api_url=api_url,
        language=language,
        connect_timeout_seconds=_parse_float_env("STT_CONNECT_TIMEOUT_SECONDS", 10.0),
        read_timeout_seconds=_parse_float_env("STT_READ_TIMEOUT_SECONDS", 30.0),
        max_file_size_mb=_parse_int_env("STT_MAX_FILE_SIZE_MB", 25),
        max_attempts_per_request=_parse_int_env("STT_MAX_ATTEMPTS_PER_REQUEST", 3),
        rate_limit_cooldown_seconds=_parse_float_env("STT_RATE_LIMIT_COOLDOWN_SECONDS", 60.0),
    )
