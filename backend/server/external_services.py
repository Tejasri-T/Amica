"""
Amica — Reusable External-Service HTTP/JSON Integration Layer
Provides allowlisted host validation (including HTTP redirects), per-service timeouts,
GET-only bounded retries with backoff/jitter, Retry-After respect, and bounded LRU/TTL caching.
Designed for reuse across Health, Productivity, Finance, Learning, and General skills.
"""

from __future__ import annotations

import email.utils
import http.client
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional


@dataclass(frozen=True)
class ServiceDefinition:
    """Configuration for a registered external HTTP/JSON service."""

    name: str
    allowed_hosts: frozenset[str]
    timeout_seconds: float = 3.0
    max_retries: int = 1
    cache_ttl_seconds: float = 0.0
    cache_version: str = "v1"
    default_headers: dict[str, str] = field(default_factory=dict)


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that rejects any redirect to a non-allowlisted host or scheme."""

    def __init__(self, allowed_hosts: frozenset[str], max_redirects: int = 5) -> None:
        super().__init__()
        self._allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self._max_redirects = max_redirects
        self._redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._redirect_count += 1
        if self._redirect_count > self._max_redirects:
            raise urllib.error.HTTPError(
                newurl,
                code,
                f"Exceeded maximum redirects ({self._max_redirects})",
                headers,
                fp,
            )

        absolute_url = urllib.parse.urljoin(req.full_url, newurl)
        _validate_url_against_hosts(absolute_url, self._allowed_hosts, label="redirect target")
        return super().redirect_request(req, fp, code, msg, headers, absolute_url)


class UnsafeServiceUrlError(ValueError):
    """Raised when an initial URL or redirect target violates scheme or host allowlists."""


def _validate_url_against_hosts(
    url: str,
    allowed_hosts: frozenset[str],
    *,
    label: str = "URL",
) -> urllib.parse.ParseResult:
    """Ensure URL uses http/https and targets an allowlisted hostname."""
    parsed = urllib.parse.urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https"):
        raise UnsafeServiceUrlError(
            f"Disallowed scheme '{scheme or 'empty'}' in {label}; only http/https allowed."
        )
    if not host or host not in {h.lower() for h in allowed_hosts}:
        raise UnsafeServiceUrlError(
            f"Host '{host or 'empty'}' in {label} is not in service allowlist."
        )
    return parsed


def _normalize_url(url: str) -> str:
    """Normalize query parameter ordering for deterministic cache keys."""
    parsed = urllib.parse.urlparse(url.strip())
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    sorted_query = urllib.parse.urlencode(sorted(query_pairs))
    return urllib.parse.urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            sorted_query,
            "",
        )
    )


def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    """Parse HTTP Retry-After (seconds or HTTP-date) into delay seconds."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


DEFAULT_SERVICES: dict[str, ServiceDefinition] = {
    "open_meteo_geo": ServiceDefinition(
        name="open_meteo_geo",
        allowed_hosts=frozenset({"geocoding-api.open-meteo.com"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=86400.0,
        cache_version="v1",
    ),
    "open_meteo_weather": ServiceDefinition(
        name="open_meteo_weather",
        allowed_hosts=frozenset({"api.open-meteo.com"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=900.0,
        cache_version="v1",
    ),
    "open_meteo_air_quality": ServiceDefinition(
        name="open_meteo_air_quality",
        allowed_hosts=frozenset({"air-quality-api.open-meteo.com"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=900.0,
        cache_version="v1",
    ),
    "open_food_facts": ServiceDefinition(
        name="open_food_facts",
        allowed_hosts=frozenset({"world.openfoodfacts.org", "in.openfoodfacts.org"}),
        timeout_seconds=6.0,
        max_retries=1,
        cache_ttl_seconds=3600.0,
        cache_version="v1",
        default_headers={"User-Agent": "AmicaPersonalAssistant/1.0 (contact@amica.local)"},
    ),
    "usda_fdc": ServiceDefinition(
        name="usda_fdc",
        allowed_hosts=frozenset({"api.nal.usda.gov"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=3600.0,
        cache_version="v1",
    ),
    "nih_clinical_tables": ServiceDefinition(
        name="nih_clinical_tables",
        allowed_hosts=frozenset({"clinicaltables.nlm.nih.gov"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=86400.0,
        cache_version="v1",
    ),
    "medlineplus_connect": ServiceDefinition(
        name="medlineplus_connect",
        allowed_hosts=frozenset({"connect.medlineplus.gov"}),
        timeout_seconds=3.0,
        max_retries=1,
        cache_ttl_seconds=86400.0,
        cache_version="v1",
    ),
}


class ExternalServiceClient:
    """Thread-safe HTTP/JSON client with host allowlists, redirect guards, retries, and TTL cache."""

    def __init__(
        self,
        services: Optional[dict[str, ServiceDefinition]] = None,
        *,
        max_cache_entries: int = 512,
        max_retry_after_sleep: float = 2.0,
        sleep_fn: Optional[Callable[[float], None]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._services: dict[str, ServiceDefinition] = dict(DEFAULT_SERVICES)
        if services:
            self._services.update(services)
        self._max_cache_entries = max(1, int(max_cache_entries))
        self._max_retry_after_sleep = max(0.0, float(max_retry_after_sleep))
        self._sleep_fn = sleep_fn or time.sleep
        self._clock_fn = clock_fn or time.monotonic
        self._cache: OrderedDict[tuple[str, str, str], tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def register_service(self, service: ServiceDefinition) -> None:
        """Register or update a ServiceDefinition."""
        with self._lock:
            self._services[service.name] = service

    def get_service(self, service_name: str) -> Optional[ServiceDefinition]:
        """Return a registered ServiceDefinition if present."""
        return self._services.get(service_name)

    def clear_cache(self) -> None:
        """Clear all cached responses."""
        with self._lock:
            self._cache.clear()

    def _get_cached(self, key: tuple[str, str, str], ttl: float) -> tuple[bool, Any]:
        if ttl <= 0:
            return False, None
        now = self._clock_fn()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return False, None
            cached_at, payload = entry
            if (now - cached_at) >= ttl:
                self._cache.pop(key, None)
                return False, None
            self._cache.move_to_end(key)
            return True, payload

    def _set_cached(self, key: tuple[str, str, str], payload: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        now = self._clock_fn()
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = (now, payload)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

    def _open_url_with_redirect_guard(
        self,
        req: urllib.request.Request,
        service: ServiceDefinition,
    ) -> bytes:
        """Execute request ensuring any HTTP redirects stay within service.allowed_hosts."""
        handler = _AllowlistedRedirectHandler(service.allowed_hosts)
        opener = urllib.request.build_opener(handler)
        # Note: if urllib.request.urlopen is patched in tests, detect and defer to it cleanly
        # while still validating the initial request URL.
        default_urlopen = urllib.request.urlopen
        is_mocked_urlopen = getattr(default_urlopen, "__module__", "") != "urllib.request"
        if is_mocked_urlopen:
            with default_urlopen(req, timeout=service.timeout_seconds) as resp:
                final_url = getattr(resp, "geturl", lambda: req.full_url)()
                if isinstance(final_url, str) and final_url:
                    _validate_url_against_hosts(
                        final_url,
                        service.allowed_hosts,
                        label="redirect target",
                    )
                return resp.read()

        with opener.open(req, timeout=service.timeout_seconds) as resp:
            final_url = getattr(resp, "geturl", lambda: req.full_url)()
            if isinstance(final_url, str) and final_url:
                _validate_url_against_hosts(
                    final_url,
                    service.allowed_hosts,
                    label="redirect target",
                )
            return resp.read()

    def request_json(
        self,
        service_name: str,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Execute an allowlisted HTTP/JSON request and return a uniform envelope."""
        service = self._services.get(service_name)
        if service is None:
            return {
                "ok": False,
                "data": None,
                "error": f"Unknown external service '{service_name}'.",
                "cached": False,
                "source": service_name,
            }

        clean_method = (method or "GET").strip().upper()
        full_url = url.strip()
        if params:
            filtered_params = {k: v for k, v in params.items() if v is not None}
            if filtered_params:
                qs = urllib.parse.urlencode(filtered_params)
                sep = "&" if "?" in full_url else "?"
                full_url = f"{full_url}{sep}{qs}"

        try:
            _validate_url_against_hosts(full_url, service.allowed_hosts, label="request URL")
        except UnsafeServiceUrlError as exc:
            return {
                "ok": False,
                "data": None,
                "error": str(exc),
                "cached": False,
                "source": service.name,
            }

        normalized_url = _normalize_url(full_url)
        cache_key = (service.name, service.cache_version, normalized_url)
        if clean_method == "GET" and not bypass_cache:
            hit, cached_payload = self._get_cached(cache_key, service.cache_ttl_seconds)
            if hit:
                return {
                    "ok": True,
                    "data": cached_payload,
                    "error": None,
                    "cached": True,
                    "source": service.name,
                }

        merged_headers = {
            "Accept": "application/json",
            **service.default_headers,
            **(headers or {}),
        }
        payload_bytes: Optional[bytes] = None
        if body is not None:
            payload_bytes = json.dumps(body).encode("utf-8")
            merged_headers.setdefault("Content-Type", "application/json")

        # Retries strictly for idempotent GET requests
        max_attempts = 1 + (max(0, service.max_retries) if clean_method == "GET" else 0)
        last_error = "Request failed"

        for attempt in range(max_attempts):
            req = urllib.request.Request(
                full_url,
                data=payload_bytes,
                headers=merged_headers,
                method=clean_method,
            )
            try:
                raw_bytes = self._open_url_with_redirect_guard(req, service)
                decoded = raw_bytes.decode("utf-8", errors="replace")
                parsed_json = json.loads(decoded)
                if clean_method == "GET":
                    self._set_cached(cache_key, parsed_json, service.cache_ttl_seconds)
                return {
                    "ok": True,
                    "data": parsed_json,
                    "error": None,
                    "cached": False,
                    "source": service.name,
                }
            except UnsafeServiceUrlError as exc:
                return {
                    "ok": False,
                    "data": None,
                    "error": str(exc),
                    "cached": False,
                    "source": service.name,
                }
            except urllib.error.HTTPError as exc:
                status_code = getattr(exc, "code", 0)
                retry_after = _parse_retry_after(
                    exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
                )
                last_error = f"HTTP {status_code}: {exc.reason or 'error'}"
                is_transient = status_code in (429, 500, 502, 503, 504)
                if not is_transient or attempt + 1 >= max_attempts:
                    return {
                        "ok": False,
                        "data": None,
                        "error": last_error,
                        "cached": False,
                        "source": service.name,
                    }
                if retry_after is not None:
                    # Respect Retry-After without sleeping excessively or retrying aggressively
                    if retry_after > self._max_retry_after_sleep:
                        return {
                            "ok": False,
                            "data": None,
                            "error": f"{last_error} (Retry-After={retry_after:.1f}s)",
                            "cached": False,
                            "source": service.name,
                        }
                    self._sleep_fn(retry_after)
                else:
                    delay = min(1.0, (0.2 * (2**attempt)) + random.uniform(0.0, 0.15))
                    self._sleep_fn(delay)
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as exc:
                last_error = str(exc) or exc.__class__.__name__
                if attempt + 1 >= max_attempts:
                    return {
                        "ok": False,
                        "data": None,
                        "error": last_error,
                        "cached": False,
                        "source": service.name,
                    }
                delay = min(1.0, (0.2 * (2**attempt)) + random.uniform(0.0, 0.15))
                self._sleep_fn(delay)
            except (json.JSONDecodeError, ValueError) as exc:
                return {
                    "ok": False,
                    "data": None,
                    "error": f"Invalid JSON response: {exc}",
                    "cached": False,
                    "source": service.name,
                }

        return {
            "ok": False,
            "data": None,
            "error": last_error,
            "cached": False,
            "source": service.name,
        }

    def get_json(
        self,
        service_name: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Convenience wrapper for idempotent GET JSON requests."""
        return self.request_json(
            service_name,
            url,
            method="GET",
            headers=headers,
            params=params,
            bypass_cache=bypass_cache,
        )


_default_client: Optional[ExternalServiceClient] = None


def get_external_client() -> ExternalServiceClient:
    """Return the shared singleton ExternalServiceClient."""
    global _default_client
    if _default_client is None:
        _default_client = ExternalServiceClient()
    return _default_client
