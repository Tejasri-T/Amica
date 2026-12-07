"""
Comprehensive unit & API tests for Amica's Groq Whisper transcription service.
All tests use httpx.MockTransport and TestClient with zero real network calls or credentials.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import main  # noqa: E402
from llm_router import (  # noqa: E402
    KeyConfig,
    LLMRouterRegistry,
    ModelCandidateConfig,
    RouterConfig,
    get_router_registry,
    reset_router_registry,
)
from transcription import (  # noqa: E402
    DEFAULT_GROQ_STT_MODEL,
    GroqCredentialResolver,
    TranscriptionConfig,
    TranscriptionError,
    TranscriptionErrorCategory,
    TranscriptionRequest,
    TranscriptionService,
    load_transcription_config,
    normalize_content_type,
    reset_transcription_service,
)

# Valid minimal audio container fixtures matching magic-byte checks
WEBM_SAMPLE = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
WAV_SAMPLE = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
OGG_SAMPLE = b"OggS" + b"\x00" * 48
MP3_SAMPLE = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 32


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _clean_env_and_singletons(monkeypatch):
    for var in (
        "GROQ_API_KEY",
        "GROQ_API_KEYS",
        "STT_MODEL",
        "STT_LANGUAGE",
        "STT_CONNECT_TIMEOUT_SECONDS",
        "STT_READ_TIMEOUT_SECONDS",
        "STT_MAX_FILE_SIZE_MB",
        "STT_MAX_ATTEMPTS_PER_REQUEST",
        "STT_RATE_LIMIT_COOLDOWN_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)
    reset_transcription_service()
    reset_router_registry()
    yield
    reset_transcription_service()
    reset_router_registry()


def test_config_defaults_and_strict_model_validation(monkeypatch):
    cfg = load_transcription_config()
    assert cfg.provider == "groq"
    assert cfg.model == DEFAULT_GROQ_STT_MODEL == "whisper-large-v3-turbo"
    assert cfg.max_file_size_mb == 25
    assert cfg.connect_timeout_seconds == 10.0
    assert cfg.read_timeout_seconds == 30.0
    assert cfg.max_attempts_per_request == 3

    monkeypatch.setenv("STT_MODEL", "whisper-large-v3")
    cfg_v3 = load_transcription_config()
    assert cfg_v3.model == "whisper-large-v3"

    monkeypatch.setenv("STT_MODEL", "gpt-4o-transcribe")
    with pytest.raises(ValueError, match="Unsupported STT_MODEL"):
        load_transcription_config()


def test_credential_aggregation_dedup_and_router_sharing(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_env_1, gsk_env_2, gsk_env_1")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_env_2")

    router_cfg = RouterConfig(
        roulette_enabled=True,
        providers={
            "groq": [
                KeyConfig(key_id="groq#1", provider="groq", secret="gsk_env_2"),
                KeyConfig(key_id="groq#2", provider="groq", secret="gsk_router_3"),
            ]
        },
        pools={
            "chat": [
                ModelCandidateConfig(
                    id="groq-llama",
                    provider="groq",
                    model="llama-3.3-70b-versatile",
                )
            ],
            "memory": [],
        },
    )
    registry = LLMRouterRegistry(config=router_cfg)
    assert registry.get_active_secrets("groq") == ["gsk_env_2", "gsk_router_3"]

    resolver = GroqCredentialResolver(
        router_secrets_fn=lambda: registry.get_active_secrets("groq")
    )
    keys, had_configured = resolver.acquire_candidate_keys()
    assert had_configured is True
    assert keys == ["gsk_env_1", "gsk_env_2", "gsk_router_3"]


def test_credential_fingerprint_resets_401_and_429_cooldown(monkeypatch):
    clock = FakeClock()
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_key_a,gsk_key_b")
    resolver = GroqCredentialResolver(clock=clock, router_secrets_fn=lambda: [])

    keys1, _ = resolver.acquire_candidate_keys()
    assert keys1 == ["gsk_key_a", "gsk_key_b"]

    # 401 invalidates key_a for the current fingerprint
    resolver.mark_invalid("gsk_key_a")
    keys2, had_cfg = resolver.acquire_candidate_keys()
    assert had_cfg is True
    assert keys2 == ["gsk_key_b"]

    # 401 on key_b leaves zero usable keys
    resolver.mark_invalid("gsk_key_b")
    keys3, had_cfg = resolver.acquire_candidate_keys()
    assert had_cfg is True
    assert keys3 == []
    assert resolver.has_usable_keys() is False

    # Changing the resolved key set resets fingerprint & clears stale 401 invalidations
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_key_a,gsk_key_b,gsk_key_c")
    assert resolver.has_usable_keys() is True
    keys4, _ = resolver.acquire_candidate_keys()
    assert keys4 == ["gsk_key_a", "gsk_key_b", "gsk_key_c"]

    # 429 deprioritizes key_a behind healthy keys without invalidating it
    resolver.mark_rate_limited("gsk_key_a", 60.0)
    keys5, _ = resolver.acquire_candidate_keys()
    assert "gsk_key_a" == keys5[-1]
    assert set(keys5[:2]) == {"gsk_key_b", "gsk_key_c"}

    # After cooldown expires, key_a is healthy again
    clock.advance(61.0)
    keys6, _ = resolver.acquire_candidate_keys()
    assert set(keys6) == {"gsk_key_a", "gsk_key_b", "gsk_key_c"}


def test_multipart_request_format_and_verbose_json_normalization(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_secret_123")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body_bytes = request.read()
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "body": body_bytes,
            }
        )
        return httpx.Response(
            200,
            json={
                "text": "  Schedule a dentist appointment tomorrow at 10 AM. ",
                "language": "",
                "duration": 3.45,
            },
        )

    service = TranscriptionService(
        config=TranscriptionConfig(),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(
        service.transcribe(
            TranscriptionRequest(
                audio_bytes=WEBM_SAMPLE,
                filename="voice.webm",
                content_type="audio/webm;codecs=opus",
                language="en",
                prompt="Amica assistant",
            )
        )
    )

    assert result.text == "Schedule a dentist appointment tomorrow at 10 AM."
    assert result.provider == "groq"
    assert result.model == "whisper-large-v3-turbo"
    assert result.language is None
    assert result.duration_seconds == 3.45

    assert len(captured) == 1
    req_info = captured[0]
    assert req_info["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert req_info["auth"] == "Bearer gsk_secret_123"
    assert b'name="model"\r\n\r\nwhisper-large-v3-turbo' in req_info["body"]
    assert b'name="response_format"\r\n\r\nverbose_json' in req_info["body"]
    assert b'name="language"\r\n\r\nen' in req_info["body"]
    assert b"Content-Type: audio/webm\r\n" in req_info["body"]
    assert b"codecs=opus" not in req_info["body"]
    assert normalize_content_type("audio/webm;codecs=opus") == "audio/webm"


def test_retry_matrix_rotates_on_401_and_429_and_caps_budget(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_1,gsk_2,gsk_3,gsk_4")
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        seen_tokens.append(token)
        if token == "gsk_1":
            return httpx.Response(401, json={"error": {"message": f"Invalid key {token}"}})
        if token == "gsk_2":
            return httpx.Response(
                429,
                headers={"Retry-After": "15"},
                json={"error": {"message": "Rate limit exceeded"}},
            )
        return httpx.Response(200, json={"text": "Success on third key"})

    service = TranscriptionService(
        config=TranscriptionConfig(max_attempts_per_request=3),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(handler),
    )

    result = asyncio.run(
        service.transcribe(
            TranscriptionRequest(audio_bytes=WAV_SAMPLE, filename="clip.wav", content_type="audio/wav")
        )
    )
    assert result.text == "Success on third key"
    assert seen_tokens == ["gsk_1", "gsk_2", "gsk_3"]

    # Budget cap test: all keys return 429, stops after max_attempts_per_request=2
    seen_budget: list[str] = []

    def all_429(request: httpx.Request) -> httpx.Response:
        seen_budget.append(request.headers.get("authorization", ""))
        return httpx.Response(429, json={"error": {"message": "Too many requests"}})

    service_capped = TranscriptionService(
        config=TranscriptionConfig(max_attempts_per_request=2),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(all_429),
    )
    with pytest.raises(TranscriptionError) as exc_info:
        asyncio.run(
            service_capped.transcribe(
                TranscriptionRequest(audio_bytes=OGG_SAMPLE, filename="clip.ogg", content_type="audio/ogg")
            )
        )
    assert exc_info.value.category == TranscriptionErrorCategory.RATE_LIMIT
    assert len(seen_budget) == 2


@pytest.mark.parametrize(
    ("status_code", "body", "expected_cat"),
    [
        (402, {"error": {"message": "Payment required"}}, TranscriptionErrorCategory.QUOTA_EXHAUSTED),
        (
            429,
            {"error": {"message": "You exceeded your current quota, please check billing"}},
            TranscriptionErrorCategory.QUOTA_EXHAUSTED,
        ),
        (400, {"error": {"message": "Invalid audio stream"}}, TranscriptionErrorCategory.INVALID_REQUEST),
        (413, {"error": {"message": "Payload too large"}}, TranscriptionErrorCategory.PAYLOAD_TOO_LARGE),
        (502, {"error": {"message": "Bad gateway"}}, TranscriptionErrorCategory.PROVIDER_UNAVAILABLE),
        (503, {"error": {"message": "Service unavailable"}}, TranscriptionErrorCategory.PROVIDER_UNAVAILABLE),
        (504, {"error": {"message": "Gateway timeout"}}, TranscriptionErrorCategory.PROVIDER_UNAVAILABLE),
    ],
)
def test_non_retryable_upstream_errors_do_not_rotate_keys(
    monkeypatch, status_code: int, body: dict[str, Any], expected_cat: TranscriptionErrorCategory
):
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_primary,gsk_secondary")
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json=body)

    service = TranscriptionService(
        config=TranscriptionConfig(max_attempts_per_request=3),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(TranscriptionError) as exc_info:
        asyncio.run(
            service.transcribe(
                TranscriptionRequest(audio_bytes=MP3_SAMPLE, filename="clip.mp3", content_type="audio/mpeg")
            )
        )

    assert calls == 1
    assert exc_info.value.category == expected_cat


def test_timeout_does_not_rotate_and_secrets_are_redacted(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_super_secret_one,gsk_super_secret_two")
    calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    service = TranscriptionService(
        config=TranscriptionConfig(),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(timeout_handler),
    )

    with pytest.raises(TranscriptionError) as exc_info:
        asyncio.run(
            service.transcribe(
                TranscriptionRequest(audio_bytes=WEBM_SAMPLE, filename="a.webm", content_type="audio/webm")
            )
        )
    assert calls == 1
    assert exc_info.value.category == TranscriptionErrorCategory.TIMEOUT

    # Secret redaction on 400 error echoing key
    def leak_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "Rejected token gsk_super_secret_one in payload"}},
        )

    service_leak = TranscriptionService(
        config=TranscriptionConfig(),
        credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
        transport=httpx.MockTransport(leak_handler),
    )
    with pytest.raises(TranscriptionError) as leak_exc:
        asyncio.run(
            service_leak.transcribe(
                TranscriptionRequest(audio_bytes=WEBM_SAMPLE, filename="a.webm", content_type="audio/webm")
            )
        )
    assert "gsk_super_secret_one" not in leak_exc.value.message
    assert "[REDACTED]" in leak_exc.value.message


def test_concurrent_transcribe_requests_are_thread_and_async_safe(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_c1,gsk_c2")

    async def _run() -> list[str]:
        def handler(request: httpx.Request) -> httpx.Response:
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            return httpx.Response(200, json={"text": f"ok:{token}"})

        service = TranscriptionService(
            config=TranscriptionConfig(),
            credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
            transport=httpx.MockTransport(handler),
        )
        tasks = [
            service.transcribe(
                TranscriptionRequest(audio_bytes=WEBM_SAMPLE, filename=f"{i}.webm", content_type="audio/webm")
            )
            for i in range(6)
        ]
        results = await asyncio.gather(*tasks)
        return [r.text for r in results]

    texts = asyncio.run(_run())
    assert len(texts) == 6
    assert any(t == "ok:gsk_c1" for t in texts)
    assert any(t == "ok:gsk_c2" for t in texts)


def test_fastapi_endpoints_and_health_unconfigured(monkeypatch):
    # Ensure TestClient works cleanly with mocked lifespan DB/graph init
    with (
        patch.object(main, "init_db"),
        patch.object(main, "_apply_persisted_llm_preferences"),
        patch.object(main, "initialize_graph", return_value=None),
        patch.object(main, "shutdown_graph", return_value=None),
    ):
        with TestClient(main.app) as client:
            # 1. Unconfigured health stays 200 and reports transcription_ready=False
            health_res = client.get("/health")
            assert health_res.status_code == 200
            assert health_res.json()["transcription_ready"] is False

            status_res = client.get("/transcription/status")
            assert status_res.status_code == 200
            assert status_res.json() == {
                "ready": False,
                "provider": "groq",
                "model": "whisper-large-v3-turbo",
                "max_file_size_mb": 25,
            }

            # 2. POST /transcribe unconfigured -> 503
            res_503 = client.post(
                "/transcribe",
                files={"file": ("voice.webm", WEBM_SAMPLE, "audio/webm")},
            )
            assert res_503.status_code == 503

            # 3. Empty file -> 400
            monkeypatch.setenv("GROQ_API_KEY", "gsk_endpoint_test")
            res_empty = client.post(
                "/transcribe",
                files={"file": ("voice.webm", b"", "audio/webm")},
            )
            assert res_empty.status_code == 400

            # 4. Unsupported extension -> 400
            res_ext = client.post(
                "/transcribe",
                files={"file": ("notes.txt", b"hello world", "text/plain")},
            )
            assert res_ext.status_code == 400

            # 5. Bad magic bytes disguised as .webm -> 400
            res_magic = client.post(
                "/transcribe",
                files={"file": ("fake.webm", b"<html>not audio</html>", "audio/webm")},
            )
            assert res_magic.status_code == 400

            # 6. Oversized upload -> 413 (test with 1 MB limit)
            reset_transcription_service()
            small_service = TranscriptionService(
                config=TranscriptionConfig(max_file_size_mb=1),
                credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
                transport=httpx.MockTransport(
                    lambda _req: httpx.Response(200, json={"text": "should not reach"})
                ),
            )
            with patch.object(main, "get_transcription_service", return_value=small_service):
                oversized = b"\x1a\x45\xdf\xa3" + (b"\x00" * (1024 * 1024 + 10))
                res_413 = client.post(
                    "/transcribe",
                    files={"file": ("big.webm", oversized, "audio/webm")},
                )
                assert res_413.status_code == 413

            # 7. Valid upload -> 200
            ok_service = TranscriptionService(
                config=TranscriptionConfig(),
                credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
                transport=httpx.MockTransport(
                    lambda _req: httpx.Response(
                        200,
                        json={"text": "Remind me to buy coffee", "language": "en", "duration": 2.1},
                    )
                ),
            )
            with patch.object(main, "get_transcription_service", return_value=ok_service):
                res_200 = client.post(
                    "/transcribe",
                    files={"file": ("voice.webm", WEBM_SAMPLE, "audio/webm;codecs=opus")},
                )
                assert res_200.status_code == 200
                assert res_200.json() == {
                    "text": "Remind me to buy coffee",
                    "provider": "groq",
                    "model": "whisper-large-v3-turbo",
                    "language": "en",
                    "duration_seconds": 2.1,
                }

            # 8. Upstream timeout -> 504
            timeout_service = TranscriptionService(
                config=TranscriptionConfig(),
                credential_resolver=GroqCredentialResolver(router_secrets_fn=lambda: []),
                transport=httpx.MockTransport(
                    lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=req))
                ),
            )
            with patch.object(main, "get_transcription_service", return_value=timeout_service):
                res_504 = client.post(
                    "/transcribe",
                    files={"file": ("voice.webm", WEBM_SAMPLE, "audio/webm")},
                )
                assert res_504.status_code == 504
