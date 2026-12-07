"""Amica Voice-to-Text Transcription Package (Groq Whisper)."""

from .config import (
    DEFAULT_GROQ_STT_MODEL,
    SUPPORTED_GROQ_STT_MODELS,
    TranscriptionConfig,
    load_transcription_config,
)
from .credentials import GroqCredentialResolver
from .models import (
    TranscriptionError,
    TranscriptionErrorCategory,
    TranscriptionRequest,
    TranscriptionResult,
)
from .service import (
    ALLOWED_AUDIO_EXTENSIONS,
    TranscriptionService,
    get_transcription_service,
    normalize_content_type,
    reset_transcription_service,
)

__all__ = [
    "ALLOWED_AUDIO_EXTENSIONS",
    "DEFAULT_GROQ_STT_MODEL",
    "GroqCredentialResolver",
    "SUPPORTED_GROQ_STT_MODELS",
    "TranscriptionConfig",
    "TranscriptionError",
    "TranscriptionErrorCategory",
    "TranscriptionRequest",
    "TranscriptionResult",
    "TranscriptionService",
    "get_transcription_service",
    "load_transcription_config",
    "normalize_content_type",
    "reset_transcription_service",
]
