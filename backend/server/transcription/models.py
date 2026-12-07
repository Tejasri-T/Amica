"""Provider-neutral request, result, and error types for Amica transcription."""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class TranscriptionErrorCategory(str, Enum):
    """Normalized failure categories for speech-to-text operations."""

    AUTHENTICATION = "AUTHENTICATION"
    RATE_LIMIT = "RATE_LIMIT"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    INVALID_REQUEST = "INVALID_REQUEST"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    TIMEOUT = "TIMEOUT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    CONFIGURATION = "CONFIGURATION"
    UNKNOWN = "UNKNOWN"


class TranscriptionError(Exception):
    """Structured exception raised by the transcription service."""

    def __init__(
        self,
        message: str,
        *,
        category: TranscriptionErrorCategory,
        status_code: Optional[int] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.category = category
        self.status_code = status_code
        self.retryable = retryable

    def __str__(self) -> str:
        return self.message


class TranscriptionRequest(BaseModel):
    """Normalized audio transcription payload."""

    audio_bytes: bytes = Field(..., repr=False)
    filename: str = "recording.webm"
    content_type: str = "audio/webm"
    language: Optional[str] = None
    prompt: Optional[str] = None
    model: Optional[str] = None


class TranscriptionResult(BaseModel):
    """Normalized transcription response returned by the service."""

    text: str
    provider: str = "groq"
    model: str
    language: Optional[str] = None
    duration_seconds: Optional[float] = None
