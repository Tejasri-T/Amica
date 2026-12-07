"""Groq Whisper transcription service with validation, rotation, and cancellation."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Optional

import httpx

from .config import (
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

logger = logging.getLogger("amica.transcription")

ALLOWED_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {"flac", "mp3", "mp4", "mpeg", "mpga", "m4a", "ogg", "wav", "webm"}
)

_MIME_TO_EXTENSION: dict[str, str] = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "mp4",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
}

_QUOTA_PHRASES = (
    "insufficient_quota",
    "exceeded your current quota",
    "quota exceeded",
    "quota_exceeded",
    "billing",
    "credit balance",
)


def normalize_content_type(raw_content_type: Optional[str]) -> str:
    """Strip codec/charset parameters (e.g. 'audio/webm;codecs=opus' -> 'audio/webm')."""
    if not raw_content_type:
        return "application/octet-stream"
    base = raw_content_type.split(";", 1)[0].strip().lower()
    return base or "application/octet-stream"


def _validate_audio_magic_bytes(data: bytes, ext: str) -> bool:
    """Verify common audio container signatures to reject obvious non-audio payloads."""
    if len(data) < 4:
        return False

    if ext == "webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    if ext == "ogg":
        return data.startswith(b"OggS")
    if ext == "flac":
        return data.startswith(b"fLaC")
    if ext == "wav":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext in ("mp4", "m4a"):
        return len(data) >= 8 and data[4:8] == b"ftyp"
    if ext in ("mp3", "mpga"):
        if data.startswith(b"ID3"):
            return True
        return len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
    if ext == "mpeg":
        if data.startswith(b"ID3") or data.startswith(b"\x00\x00\x01\xba") or data.startswith(b"\x00\x00\x01\xb3"):
            return True
        return len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
    return True


def _parse_retry_after(headers: httpx.Headers) -> Optional[float]:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        seconds = float(raw.strip())
        return max(0.0, seconds)
    except (TypeError, ValueError):
        return None


def _extract_safe_upstream_message(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return err["message"].strip()[:240]
            if isinstance(payload.get("message"), str):
                return payload["message"].strip()[:240]
    except Exception:
        pass
    return f"Upstream error (HTTP {resp.status_code})"


class TranscriptionService:
    """Async Groq Whisper transcription service with key rotation and cooldowns."""

    def __init__(
        self,
        config: Optional[TranscriptionConfig] = None,
        credential_resolver: Optional[GroqCredentialResolver] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._config = config if config is not None else load_transcription_config()
        self._credentials = credential_resolver or GroqCredentialResolver()
        self._transport = transport

    @property
    def config(self) -> TranscriptionConfig:
        return self._config

    def is_ready(self) -> bool:
        """Return True if at least one usable Groq API key is currently available."""
        return self._credentials.has_usable_keys()

    def get_status(self) -> dict[str, Any]:
        """Return masked transcription readiness metadata (zero secrets)."""
        return {
            "ready": self.is_ready(),
            "provider": self._config.provider,
            "model": self._config.model,
            "max_file_size_mb": self._config.max_file_size_mb,
        }

    def _validate_request(self, request: TranscriptionRequest) -> tuple[str, str, str]:
        """Validate audio bytes, extension/MIME type, size, and model override."""
        if not request.audio_bytes:
            raise TranscriptionError(
                "Audio file is empty.",
                category=TranscriptionErrorCategory.INVALID_REQUEST,
                status_code=400,
            )

        if len(request.audio_bytes) > self._config.max_file_size_bytes:
            raise TranscriptionError(
                f"Audio file exceeds maximum size of {self._config.max_file_size_mb} MB.",
                category=TranscriptionErrorCategory.PAYLOAD_TOO_LARGE,
                status_code=413,
            )

        clean_mime = normalize_content_type(request.content_type)
        raw_filename = (request.filename or "").strip() or "recording.webm"
        ext = Path(raw_filename).suffix.lstrip(".").lower()

        if ext:
            if ext not in ALLOWED_AUDIO_EXTENSIONS:
                raise TranscriptionError(
                    f"Unsupported audio format '.{ext}'.",
                    category=TranscriptionErrorCategory.INVALID_REQUEST,
                    status_code=400,
                )
        else:
            inferred = _MIME_TO_EXTENSION.get(clean_mime)
            if not inferred or inferred not in ALLOWED_AUDIO_EXTENSIONS:
                raise TranscriptionError(
                    f"Unsupported audio content type '{clean_mime}'.",
                    category=TranscriptionErrorCategory.INVALID_REQUEST,
                    status_code=400,
                )
            ext = inferred
            raw_filename = f"{raw_filename}.{ext}"

        if not _validate_audio_magic_bytes(request.audio_bytes, ext):
            raise TranscriptionError(
                f"Uploaded file does not match valid '{ext}' audio container headers.",
                category=TranscriptionErrorCategory.INVALID_REQUEST,
                status_code=400,
            )

        if clean_mime == "application/octet-stream":
            for mime_candidate, mapped_ext in _MIME_TO_EXTENSION.items():
                if mapped_ext == ext:
                    clean_mime = mime_candidate
                    break

        target_model = (request.model or self._config.model).strip()
        if target_model not in SUPPORTED_GROQ_STT_MODELS:
            raise TranscriptionError(
                f"Unsupported Groq Whisper model '{target_model}'.",
                category=TranscriptionErrorCategory.INVALID_REQUEST,
                status_code=400,
            )

        return raw_filename, clean_mime, target_model

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        """Validate and transcribe an audio payload via Groq Whisper."""
        filename, clean_mime, model_name = self._validate_request(request)

        keys, had_configured = self._credentials.acquire_candidate_keys()
        if not had_configured:
            raise TranscriptionError(
                "Groq transcription is not configured. Set GROQ_API_KEY or add a Groq key in Settings.",
                category=TranscriptionErrorCategory.CONFIGURATION,
                status_code=503,
            )
        if not keys:
            raise TranscriptionError(
                "Configured Groq API key(s) failed authentication.",
                category=TranscriptionErrorCategory.AUTHENTICATION,
                status_code=502,
            )

        max_attempts = min(len(keys), self._config.max_attempts_per_request)
        form_data: dict[str, str] = {
            "model": model_name,
            "response_format": "verbose_json",
        }
        effective_language = (request.language or self._config.language or "").strip()
        if effective_language:
            form_data["language"] = effective_language
        if request.prompt and request.prompt.strip():
            form_data["prompt"] = request.prompt.strip()

        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.read_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )

        last_error: Optional[TranscriptionError] = None
        client_kwargs: dict[str, Any] = {"timeout": timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            for key in keys[:max_attempts]:
                try:
                    resp = await client.post(
                        self._config.api_url,
                        headers={"Authorization": f"Bearer {key}"},
                        data=form_data,
                        files={"file": (filename, request.audio_bytes, clean_mime)},
                    )
                except httpx.TimeoutException as exc:
                    raise TranscriptionError(
                        self._credentials.sanitize_text(
                            "Groq transcription request timed out."
                        ),
                        category=TranscriptionErrorCategory.TIMEOUT,
                        status_code=504,
                        retryable=False,
                    ) from exc
                except httpx.RequestError as exc:
                    raise TranscriptionError(
                        self._credentials.sanitize_text(
                            "Unable to reach Groq transcription service."
                        ),
                        category=TranscriptionErrorCategory.PROVIDER_UNAVAILABLE,
                        status_code=502,
                        retryable=False,
                    ) from exc

                if resp.status_code == 200:
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        raise TranscriptionError(
                            "Groq returned an invalid JSON transcription response.",
                            category=TranscriptionErrorCategory.PROVIDER_UNAVAILABLE,
                            status_code=502,
                        ) from exc

                    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
                        raise TranscriptionError(
                            "Groq transcription response is missing transcript text.",
                            category=TranscriptionErrorCategory.PROVIDER_UNAVAILABLE,
                            status_code=502,
                        )

                    raw_lang = payload.get("language")
                    norm_lang = (
                        raw_lang.strip()
                        if isinstance(raw_lang, str) and raw_lang.strip()
                        else None
                    )
                    raw_duration = payload.get("duration")
                    norm_duration: Optional[float] = None
                    if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
                        norm_duration = float(raw_duration)

                    return TranscriptionResult(
                        text=payload["text"].strip(),
                        provider="groq",
                        model=model_name,
                        language=norm_lang,
                        duration_seconds=norm_duration,
                    )

                safe_msg = self._credentials.sanitize_text(_extract_safe_upstream_message(resp))
                safe_lower = safe_msg.lower()

                if resp.status_code == 401:
                    self._credentials.mark_invalid(key)
                    last_error = TranscriptionError(
                        "Groq authentication failed for configured API key.",
                        category=TranscriptionErrorCategory.AUTHENTICATION,
                        status_code=502,
                        retryable=True,
                    )
                    continue

                if resp.status_code == 402 or (
                    resp.status_code == 429 and any(p in safe_lower for p in _QUOTA_PHRASES)
                ):
                    raise TranscriptionError(
                        "Groq transcription account quota exhausted.",
                        category=TranscriptionErrorCategory.QUOTA_EXHAUSTED,
                        status_code=429,
                        retryable=False,
                    )

                if resp.status_code == 429:
                    retry_after = _parse_retry_after(resp.headers)
                    cooldown = (
                        retry_after
                        if retry_after is not None and retry_after > 0
                        else self._config.rate_limit_cooldown_seconds
                    )
                    self._credentials.mark_rate_limited(key, cooldown)
                    last_error = TranscriptionError(
                        "Groq transcription rate limit exceeded. Please retry shortly.",
                        category=TranscriptionErrorCategory.RATE_LIMIT,
                        status_code=429,
                        retryable=True,
                    )
                    continue

                if resp.status_code == 413:
                    raise TranscriptionError(
                        "Audio file exceeds Groq transcription size limit.",
                        category=TranscriptionErrorCategory.PAYLOAD_TOO_LARGE,
                        status_code=413,
                        retryable=False,
                    )

                if resp.status_code in (400, 404, 422):
                    raise TranscriptionError(
                        safe_msg,
                        category=TranscriptionErrorCategory.INVALID_REQUEST,
                        status_code=400,
                        retryable=False,
                    )

                if resp.status_code in (500, 502, 503, 504):
                    raise TranscriptionError(
                        "Groq transcription service is temporarily unavailable.",
                        category=TranscriptionErrorCategory.PROVIDER_UNAVAILABLE,
                        status_code=502 if resp.status_code != 504 else 504,
                        retryable=False,
                    )

                raise TranscriptionError(
                    safe_msg,
                    category=TranscriptionErrorCategory.UNKNOWN,
                    status_code=502,
                    retryable=False,
                )

        if last_error is not None:
            raise last_error

        raise TranscriptionError(
            "Transcription failed across available Groq keys.",
            category=TranscriptionErrorCategory.UNKNOWN,
            status_code=502,
        )


_service_lock = threading.Lock()
_transcription_service: Optional[TranscriptionService] = None


def get_transcription_service() -> TranscriptionService:
    """Return the lazily initialized singleton TranscriptionService."""
    global _transcription_service
    with _service_lock:
        if _transcription_service is None:
            _transcription_service = TranscriptionService()
        return _transcription_service


def reset_transcription_service() -> None:
    """Clear the cached singleton TranscriptionService (for deterministic testing)."""
    global _transcription_service
    with _service_lock:
        _transcription_service = None
