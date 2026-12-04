"""Normalized provider-neutral error classification without mandatory SDK imports."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class ErrorCategory(str, Enum):
    RATE_LIMIT = "RATE_LIMIT"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    AUTHENTICATION = "AUTHENTICATION"
    PERMISSION = "PERMISSION"
    MODEL_OVERLOADED = "MODEL_OVERLOADED"
    TIMEOUT = "TIMEOUT"
    INVALID_REQUEST = "INVALID_REQUEST"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ClassifiedError:
    category: ErrorCategory
    status_code: Optional[int]
    retry_after_seconds: Optional[float]
    shared_quota_scope: bool
    reason: str


def _coerce_status_code(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 100 <= value <= 599 else None
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit():
            num = int(cleaned)
            return num if 100 <= num <= 599 else None
    return None


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    """Return exc and one level of __cause__ / __context__ without cycles."""
    chain: list[BaseException] = [exc]
    for attr in ("__cause__", "__context__"):
        inner = getattr(exc, attr, None)
        if isinstance(inner, BaseException) and inner not in chain:
            chain.append(inner)
    return chain


def _extract_status_code(exc: BaseException) -> Optional[int]:
    """Inspect standard status attributes across LangChain/httpx/provider SDKs."""
    for err in _iter_exception_chain(exc):
        for attr in ("status_code", "code", "http_status"):
            code = _coerce_status_code(getattr(err, attr, None))
            if code is not None:
                return code
        response = getattr(err, "response", None)
        if response is not None:
            code = _coerce_status_code(getattr(response, "status_code", None))
            if code is not None:
                return code
    return None


def _extract_retry_after(exc: BaseException) -> Optional[float]:
    """Parse numeric Retry-After header seconds (clamped >= 0.0) if present."""
    for err in _iter_exception_chain(exc):
        response = getattr(err, "response", None)
        if response is None:
            continue
        headers = getattr(response, "headers", None)
        if headers is None:
            continue
        raw_val = None
        if hasattr(headers, "get"):
            raw_val = headers.get("retry-after")
            if raw_val is None:
                raw_val = headers.get("Retry-After")
            if raw_val is None and isinstance(headers, dict):
                for k, v in headers.items():
                    if isinstance(k, str) and k.lower() == "retry-after":
                        raw_val = v
                        break
        if raw_val is not None:
            try:
                seconds = float(str(raw_val).strip())
                return max(0.0, seconds)
            except (TypeError, ValueError):
                continue
    return None


def _extract_message(exc: BaseException) -> str:
    """Collect normalized error message text across outer and immediate inner cause."""
    parts: list[str] = []
    for err in _iter_exception_chain(exc):
        text = str(err).strip()
        if text and text not in parts:
            parts.append(text)
        status_str = getattr(err, "status", None)
        if isinstance(status_str, str) and status_str.strip():
            parts.append(status_str.strip())
    return " | ".join(parts)


def _is_timeout_error(exc: BaseException, message_lower: str, status_code: Optional[int]) -> bool:
    for err in _iter_exception_chain(exc):
        if isinstance(err, (asyncio.TimeoutError, TimeoutError)):
            return True
        cls_name = type(err).__name__.lower()
        if "timeout" in cls_name or "deadlineexceeded" in cls_name:
            return True
    if status_code in (408, 504):
        return True
    if status_code is None and ("timed out" in message_lower or "request timeout" in message_lower):
        return True
    return False


_AUTH_PHRASES = (
    "api_key_invalid",
    "api key not valid",
    "invalid_api_key",
    "invalid api key",
    "incorrect api key",
    "authentication_error",
    "invalid x-api-key",
    "unauthenticated",
)

_KEY_REVOKED_PHRASES = (
    "api_key_invalid",
    "api key not valid",
    "invalid_api_key",
    "invalid api key",
    "key has expired",
    "api key expired",
    "revoked",
)

_QUOTA_EXHAUSTED_PHRASES = (
    "exceeded your current quota",
    "insufficient_quota",
    "quota exceeded",
    "quota_exceeded",
    "billing",
    "credit balance",
    "plan and billing",
    "quota metric",
    "free_tier_requests",
    "generate_content_free_tier_requests",
)

_SHARED_QUOTA_EVIDENCE = (
    "project",
    "organization",
    "org_",
    "workspace",
    "shared quota",
    "per_project",
)

_OVERLOAD_PHRASES = (
    "overloaded",
    "service unavailable",
    "temporarily unavailable",
    "bad gateway",
    "high demand",
    "try again later",
    "connection error",
    "server disconnected",
)

_INVALID_REQUEST_PHRASES = (
    "invalid_request",
    "invalid argument",
    "content_policy",
    "content policy",
    "safety",
    "invalid tool",
    "context_length_exceeded",
    "maximum context length",
)


def classify_error(provider: str, exc: BaseException) -> ClassifiedError:
    """Classify a provider exception into a normalized ErrorCategory without importing SDKs."""
    provider_norm = (provider or "").strip().lower()
    status_code = _extract_status_code(exc)
    retry_after = _extract_retry_after(exc)
    message = _extract_message(exc)
    message_lower = message.lower()
    cls_names = {type(err).__name__.lower() for err in _iter_exception_chain(exc)}

    # 1. Timeout check first (Wait: 504 Gateway Timeout is ambiguous, treat asyncio/TimeoutError/ReadTimeout/ConnectTimeout/408 as TIMEOUT)
    if _is_timeout_error(exc, message_lower, status_code) and status_code != 504:
        return ClassifiedError(
            category=ErrorCategory.TIMEOUT,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=False,
            reason=ErrorCategory.TIMEOUT.value,
        )

    # 2. Authentication (401)
    if (
        status_code == 401
        or any("authentication" in n or "unauthenticated" in n for n in cls_names)
        or any(phrase in message_lower for phrase in _AUTH_PHRASES)
    ):
        return ClassifiedError(
            category=ErrorCategory.AUTHENTICATION,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=False,
            reason=ErrorCategory.AUTHENTICATION.value,
        )

    # 3. Permission (403)
    if status_code == 403 or any("permissiondenied" in n for n in cls_names):
        if any(phrase in message_lower for phrase in _KEY_REVOKED_PHRASES):
            return ClassifiedError(
                category=ErrorCategory.AUTHENTICATION,
                status_code=status_code,
                retry_after_seconds=retry_after,
                shared_quota_scope=False,
                reason=ErrorCategory.AUTHENTICATION.value,
            )
        return ClassifiedError(
            category=ErrorCategory.PERMISSION,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=False,
            reason=ErrorCategory.PERMISSION.value,
        )

    # 4. Rate limit vs Quota exhaustion (429)
    if (
        status_code == 429
        or any("ratelimit" in n or "resourceexhausted" in n for n in cls_names)
        or "resource_exhausted" in message_lower
        or "rate limit" in message_lower
        or "too many requests" in message_lower
    ):
        is_quota_exhausted = any(p in message_lower for p in _QUOTA_EXHAUSTED_PHRASES)
        has_shared_text = any(p in message_lower for p in _SHARED_QUOTA_EVIDENCE)
        if is_quota_exhausted:
            shared = provider_norm == "google" or has_shared_text
            return ClassifiedError(
                category=ErrorCategory.QUOTA_EXHAUSTED,
                status_code=status_code,
                retry_after_seconds=retry_after,
                shared_quota_scope=shared,
                reason=ErrorCategory.QUOTA_EXHAUSTED.value,
            )
        return ClassifiedError(
            category=ErrorCategory.RATE_LIMIT,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=has_shared_text,
            reason=ErrorCategory.RATE_LIMIT.value,
        )

    # 5. Model overloaded / transient 5xx / connection errors
    if (
        status_code in (500, 502, 503, 504, 529)
        or any(
            kw in n
            for n in cls_names
            for kw in (
                "serviceunavailable",
                "apiconnectionerror",
                "internalservererror",
                "overloaded",
                "connecterror",
                "remoteprotocolerror",
            )
        )
        or any(phrase in message_lower for phrase in _OVERLOAD_PHRASES)
    ):
        return ClassifiedError(
            category=ErrorCategory.MODEL_OVERLOADED,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=False,
            reason=ErrorCategory.MODEL_OVERLOADED.value,
        )

    # 6. Invalid request (400, 404, 422)
    if (
        status_code in (400, 404, 422)
        or any(
            kw in n
            for n in cls_names
            for kw in (
                "badrequesterror",
                "invalidargument",
                "notfounderror",
                "unprocessableentity",
            )
        )
        or any(phrase in message_lower for phrase in _INVALID_REQUEST_PHRASES)
    ):
        return ClassifiedError(
            category=ErrorCategory.INVALID_REQUEST,
            status_code=status_code,
            retry_after_seconds=retry_after,
            shared_quota_scope=False,
            reason=ErrorCategory.INVALID_REQUEST.value,
        )

    # 7. Unknown
    return ClassifiedError(
        category=ErrorCategory.UNKNOWN,
        status_code=status_code,
        retry_after_seconds=retry_after,
        shared_quota_scope=False,
        reason=ErrorCategory.UNKNOWN.value,
    )
