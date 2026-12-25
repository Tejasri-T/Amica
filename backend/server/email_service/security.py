"""
Amica — Email Security, Token Encryption & Ephemeral Hygiene
- Fernet token encryption at rest (from EMAIL_TOKEN_ENCRYPTION_KEY env var).
- Ephemeral TTL in-memory cache for fetched original bodies and transient screening
  snippets (never written to DB, ordinary logs, or default traces).
- Single-use CSRF OAuth state store with TTL expiry.
- Untrusted-content wrapping neutralizing embedded tags.
- Safe error sanitization preventing token/body leakage into logs or DB.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("amica.email.security")

# ---------------------------------------------------------------------------
# Token Encryption (Fernet)
# ---------------------------------------------------------------------------
_fernet_instance: Optional[Fernet] = None
_fernet_lock = threading.Lock()
_ephemeral_key_warned = False


def _derive_fernet_key(raw_key: str) -> bytes:
    """Accept a valid 32-byte urlsafe-base64 Fernet key or derive one via SHA-256."""
    candidate = raw_key.strip().encode("utf-8")
    try:
        # Validate directly if already a Fernet key
        Fernet(candidate)
        return candidate
    except Exception:
        digest = hashlib.sha256(candidate).digest()
        return base64.urlsafe_b64encode(digest)


def _get_fernet() -> Fernet:
    """Return process Fernet cipher for encrypting OAuth tokens at rest."""
    global _fernet_instance, _ephemeral_key_warned
    with _fernet_lock:
        if _fernet_instance is not None:
            return _fernet_instance
        env_key = os.getenv("EMAIL_TOKEN_ENCRYPTION_KEY", "").strip()
        if env_key:
            _fernet_instance = Fernet(_derive_fernet_key(env_key))
        else:
            if not _ephemeral_key_warned:
                logger.warning(
                    "EMAIL_TOKEN_ENCRYPTION_KEY is not set; using an ephemeral process-only key. "
                    "Set EMAIL_TOKEN_ENCRYPTION_KEY in .env to persist encrypted OAuth tokens across restarts."
                )
                _ephemeral_key_warned = True
            _fernet_instance = Fernet(Fernet.generate_key())
        return _fernet_instance


def reset_encryption_cipher() -> None:
    """Reset cached Fernet cipher (useful in tests when swapping env vars)."""
    global _fernet_instance, _ephemeral_key_warned
    with _fernet_lock:
        _fernet_instance = None
        _ephemeral_key_warned = False


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a sensitive string (e.g., OAuth token JSON) for DB storage."""
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a Fernet-encrypted secret string; raises ValueError if unreadable."""
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError("Stored email credentials could not be decrypted; reconnect the account.") from exc


# ---------------------------------------------------------------------------
# Ephemeral TTL Cache (Bodies & Transient Snippets Only — Never Persisted)
# ---------------------------------------------------------------------------
DEFAULT_EPHEMERAL_TTL_SECONDS = float(os.getenv("EMAIL_EPHEMERAL_CACHE_TTL_SECONDS", "600"))
DEFAULT_EPHEMERAL_MAX_ENTRIES = int(os.getenv("EMAIL_EPHEMERAL_CACHE_MAX_ENTRIES", "200"))


class EphemeralEmailCache:
    """
    Thread-safe, in-memory LRU+TTL cache strictly for short-lived email bodies
    and transient screening snippets. Entries automatically expire and can be
    purged per account (on disconnect) or globally.
    """

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_EPHEMERAL_TTL_SECONDS,
        max_entries: int = DEFAULT_EPHEMERAL_MAX_ENTRIES,
        clock_fn=None,
    ) -> None:
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock_fn or time.monotonic
        self._entries: OrderedDict[tuple[str, str, str], tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _purge_expired_locked(self, now: float) -> int:
        expired = [k for k, (exp_at, _) in self._entries.items() if now >= exp_at]
        for k in expired:
            self._entries.pop(k, None)
        return len(expired)

    def get(self, account_id: str, namespace: str, item_id: str) -> Optional[Any]:
        key = (str(account_id), str(namespace), str(item_id))
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            entry = self._entries.get(key)
            if entry is None:
                return None
            exp_at, value = entry
            if now >= exp_at:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return value

    def set(
        self,
        account_id: str,
        namespace: str,
        item_id: str,
        value: Any,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        key = (str(account_id), str(namespace), str(item_id))
        ttl = self._ttl_seconds if ttl_seconds is None else max(0.0, float(ttl_seconds))
        if ttl <= 0:
            return
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = (now + ttl, value)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def delete(self, account_id: str, namespace: str, item_id: str) -> None:
        key = (str(account_id), str(namespace), str(item_id))
        with self._lock:
            self._entries.pop(key, None)

    def clear_account(self, account_id: str) -> int:
        target = str(account_id)
        with self._lock:
            keys = [k for k in self._entries if k[0] == target]
            for k in keys:
                self._entries.pop(k, None)
            return len(keys)

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            return self._purge_expired_locked(now)

    def clear_all(self) -> None:
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            return len(self._entries)


_ephemeral_cache = EphemeralEmailCache()


def get_ephemeral_cache() -> EphemeralEmailCache:
    """Return the shared singleton ephemeral email cache."""
    return _ephemeral_cache


# ---------------------------------------------------------------------------
# OAuth State CSRF Protection (Single-Use with TTL)
# ---------------------------------------------------------------------------
class OAuthStateStore:
    """Single-use, TTL-expiring CSRF state tokens for OAuth flows."""

    def __init__(self, ttl_seconds: float = 600.0) -> None:
        self._ttl_seconds = float(ttl_seconds)
        self._states: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def issue(self, payload: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(32)
        exp = time.monotonic() + self._ttl_seconds
        with self._lock:
            self._purge_locked()
            self._states[token] = (exp, dict(payload))
        return token

    def consume(self, token: str) -> Optional[dict[str, Any]]:
        if not token:
            return None
        with self._lock:
            self._purge_locked()
            entry = self._states.pop(token, None)
            if entry is None:
                return None
            exp, payload = entry
            if time.monotonic() >= exp:
                return None
            return payload

    def _purge_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._states.items() if now >= exp]
        for k in expired:
            self._states.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._states.clear()


_oauth_state_store = OAuthStateStore()


def get_oauth_state_store() -> OAuthStateStore:
    """Return shared single-use OAuth CSRF state store."""
    return _oauth_state_store


# ---------------------------------------------------------------------------
# Untrusted Content Isolation & Header/Log Hygiene
# ---------------------------------------------------------------------------
_UNTRUSTED_EMAIL_TAG_RE = re.compile(r"<\s*/?\s*untrusted_email_data\s*>", re.IGNORECASE)
_UNTRUSTED_USER_TAG_RE = re.compile(r"<\s*/?\s*untrusted_user_data\s*>", re.IGNORECASE)
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]+", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(
    r"((?:access_token|refresh_token|client_secret|code)=)[^&\s]+",
    re.IGNORECASE,
)
_HEADER_CRLF_RE = re.compile(r"[\r\n\x00]+")


def wrap_untrusted_email(text: str, *, max_chars: int = 12000) -> str:
    """
    Wrap external email text in <untrusted_email_data> tags, neutralizing nested
    boundary tags and bounding length so prompt injection attempts stay strictly data.
    """
    raw = str(text or "")
    if len(raw) > max_chars:
        raw = raw[:max_chars] + "\n...[truncated]"
    sanitized = _UNTRUSTED_EMAIL_TAG_RE.sub("[untrusted_email_data]", raw)
    sanitized = _UNTRUSTED_USER_TAG_RE.sub("[untrusted_user_data]", sanitized)
    return f"<untrusted_email_data>\n{sanitized}\n</untrusted_email_data>"


def sanitize_header_value(value: str, max_len: int = 512) -> str:
    """Strip CR/LF/NUL characters to prevent RFC 2822 header injection."""
    cleaned = _HEADER_CRLF_RE.sub(" ", str(value or "")).strip()
    return cleaned[:max_len]


def sanitize_log_error(message: str, max_len: int = 300) -> str:
    """Redact tokens/secrets and truncate error messages before logging or persisting."""
    text = str(message or "").strip()
    text = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", text)
    text = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", text)
    text = text.replace("\n", " ").replace("\r", " ")
    return text[:max_len]
