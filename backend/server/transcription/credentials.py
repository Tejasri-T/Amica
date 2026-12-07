"""Thread-safe Groq API key aggregation, fingerprinting, and cooldown tracking."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable
from typing import Optional


def _split_csv_secrets(raw: Optional[str]) -> list[str]:
    """Split comma-separated secrets while preserving order and removing blanks."""
    if not raw:
        return []
    result: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            result.append(cleaned)
    return result


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _default_router_groq_secrets() -> list[str]:
    """Read active Groq secrets from LLMRouterRegistry without direct private access."""
    try:
        from llm_router import get_router_registry

        return get_router_registry().get_active_secrets("groq")
    except Exception:
        return []


class GroqCredentialResolver:
    """
    Thread-safe credential resolver for Groq Whisper API keys.

    Aggregates keys from GROQ_API_KEYS, GROQ_API_KEY, and LLMRouterRegistry.
    Resets per-key 401 invalidations and 429 cooldowns automatically whenever the
    resolved key set fingerprint changes.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        router_secrets_fn: Optional[Callable[[], list[str]]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._router_secrets_fn = router_secrets_fn or _default_router_groq_secrets
        self._config_fingerprint: str = ""
        self._invalid_key_hashes: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._rr_cursor: int = 0
        self._known_secrets: set[str] = set()

    def _resolve_deduped_keys(self) -> list[str]:
        candidates: list[str] = []
        candidates.extend(_split_csv_secrets(os.getenv("GROQ_API_KEYS")))
        candidates.extend(_split_csv_secrets(os.getenv("GROQ_API_KEY")))
        candidates.extend(self._router_secrets_fn() or [])

        seen_hashes: set[str] = set()
        deduped: list[str] = []
        for secret in candidates:
            cleaned = (secret or "").strip()
            if not cleaned:
                continue
            secret_hash = _hash_secret(cleaned)
            if secret_hash not in seen_hashes:
                seen_hashes.add(secret_hash)
                deduped.append(cleaned)
        return deduped

    def _sync_fingerprint_locked(self, keys: list[str]) -> None:
        for key in keys:
            self._known_secrets.add(key)
        fingerprint_input = "|".join(_hash_secret(k) for k in keys)
        fingerprint = hashlib.sha256(fingerprint_input.encode("utf-8")).hexdigest()
        if fingerprint != self._config_fingerprint:
            self._config_fingerprint = fingerprint
            self._invalid_key_hashes.clear()
            self._cooldown_until.clear()
            self._rr_cursor = 0

    def _expire_cooldowns_locked(self, now: float) -> None:
        expired = [h for h, until in self._cooldown_until.items() if now >= until]
        for h in expired:
            self._cooldown_until.pop(h, None)

    def acquire_candidate_keys(self) -> tuple[list[str], bool]:
        """
        Return (ordered_eligible_keys, had_configured_keys).

        Healthy keys are rotated round-robin and prioritized ahead of any keys
        currently in 429 cooldown. Keys invalidated by 401 for the current config
        fingerprint are excluded.
        """
        resolved = self._resolve_deduped_keys()
        with self._lock:
            self._sync_fingerprint_locked(resolved)
            if not resolved:
                return [], False

            now = self._clock()
            self._expire_cooldowns_locked(now)

            healthy: list[str] = []
            cooling: list[tuple[float, str]] = []

            for key in resolved:
                key_hash = _hash_secret(key)
                if key_hash in self._invalid_key_hashes:
                    continue
                until = self._cooldown_until.get(key_hash, 0.0)
                if until > now:
                    cooling.append((until, key))
                else:
                    healthy.append(key)

            if healthy:
                start = self._rr_cursor % len(healthy)
                self._rr_cursor += 1
                ordered_healthy = healthy[start:] + healthy[:start]
            else:
                ordered_healthy = []

            cooling.sort(key=lambda item: item[0])
            ordered_cooling = [key for _, key in cooling]
            return ordered_healthy + ordered_cooling, True

    def mark_invalid(self, secret: str) -> None:
        """Invalidate a key for the current configuration fingerprint (e.g., on HTTP 401)."""
        key_hash = _hash_secret(secret)
        with self._lock:
            self._known_secrets.add(secret)
            self._invalid_key_hashes.add(key_hash)
            self._cooldown_until.pop(key_hash, None)

    def mark_rate_limited(self, secret: str, cooldown_seconds: float) -> None:
        """Temporarily deprioritize a key after HTTP 429 without invalidating it."""
        key_hash = _hash_secret(secret)
        duration = max(0.1, float(cooldown_seconds))
        with self._lock:
            self._known_secrets.add(secret)
            now = self._clock()
            prev_until = self._cooldown_until.get(key_hash, 0.0)
            self._cooldown_until[key_hash] = max(prev_until, now + duration)

    def has_usable_keys(self) -> bool:
        """Return True if at least one resolved key is not invalidated."""
        resolved = self._resolve_deduped_keys()
        with self._lock:
            self._sync_fingerprint_locked(resolved)
            return any(_hash_secret(k) not in self._invalid_key_hashes for k in resolved)

    def sanitize_text(self, text: str) -> str:
        """Redact any known API key secrets from log or error messages."""
        if not text:
            return text
        with self._lock:
            secrets = sorted((s for s in self._known_secrets if s), key=len, reverse=True)
        sanitized = text
        for secret in secrets:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return sanitized
