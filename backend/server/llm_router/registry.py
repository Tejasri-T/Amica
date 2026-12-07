"""Thread-safe health registry, candidate selection, client cache, and diagnostics."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from .config import (
    SUPPORTED_PROVIDERS,
    KeyConfig,
    ModelCandidateConfig,
    RouterConfig,
    compute_key_hash,
    load_router_config,
)
from .errors import ClassifiedError, ErrorCategory

logger = logging.getLogger("amica.llm_router.registry")


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class KeyRuntimeState:
    config: KeyConfig
    status: Literal["healthy", "cooling_down", "disabled_invalid"] = "healthy"
    cooldown_until: float = 0.0
    last_reason: Optional[str] = None


@dataclass
class QuotaGroupRuntimeState:
    provider: str
    quota_group: str
    cooldown_until: float = 0.0
    last_reason: Optional[str] = None


@dataclass
class ModelRuntimeState:
    config: ModelCandidateConfig
    cooldown_until: float = 0.0
    last_reason: Optional[str] = None


@dataclass(frozen=True)
class AttemptTarget:
    pool: Literal["chat", "memory"]
    candidate: ModelCandidateConfig
    key: KeyConfig
    is_safety_valve: bool = False
    needs_rate_limit_jitter: bool = False


@dataclass
class RouterMetrics:
    success_count: int = 0
    failure_count: int = 0
    fallback_count: int = 0
    last_used: dict[str, dict[str, str]] = field(default_factory=dict)


class LLMRouterRegistry:
    """Thread-safe in-memory state for keys, quota groups, models, clients, and metrics."""

    def __init__(
        self,
        config: Optional[RouterConfig] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        client_factory: Optional[Callable[[ModelCandidateConfig, KeyConfig, float, Optional[float]], Any]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._client_factory = client_factory
        self._config: RouterConfig = config if config is not None else load_router_config()
        self._keys_by_provider: dict[str, list[KeyRuntimeState]] = {}
        self._quota_groups: dict[tuple[str, str], QuotaGroupRuntimeState] = {}
        self._models_by_pool: dict[str, list[ModelRuntimeState]] = {"chat": [], "memory": []}
        self._client_cache: dict[tuple[Any, ...], Any] = {}
        self._missing_sdks: set[str] = set()
        self._known_secrets: set[str] = set()
        self._rr_cursors: dict[str, int] = {"chat": 0, "memory": 0}
        self._metrics = RouterMetrics()

        self._initialize_state_from_config(self._config)

    def _initialize_state_from_config(
        self,
        cfg: RouterConfig,
        *,
        old_keys: Optional[dict[tuple[str, str, str], KeyRuntimeState]] = None,
        old_groups: Optional[dict[tuple[str, str], QuotaGroupRuntimeState]] = None,
        old_models: Optional[dict[tuple[str, str, str, str], ModelRuntimeState]] = None,
    ) -> None:
        new_keys_by_provider: dict[str, list[KeyRuntimeState]] = {}
        new_quota_groups: dict[tuple[str, str], QuotaGroupRuntimeState] = {}
        new_models_by_pool: dict[str, list[ModelRuntimeState]] = {"chat": [], "memory": []}

        for provider, keys in cfg.providers.items():
            provider_states: list[KeyRuntimeState] = []
            for key in keys:
                self._known_secrets.add(key.secret)
                identity = (key.provider, key.key_id, key.key_hash)
                prev_key = old_keys.get(identity) if old_keys else None
                if prev_key is not None:
                    provider_states.append(
                        KeyRuntimeState(
                            config=key,
                            status=prev_key.status,
                            cooldown_until=prev_key.cooldown_until,
                            last_reason=prev_key.last_reason,
                        )
                    )
                else:
                    provider_states.append(KeyRuntimeState(config=key))

                group_id = (key.provider, key.quota_group)
                if group_id not in new_quota_groups:
                    prev_group = old_groups.get(group_id) if old_groups else None
                    if prev_group is not None:
                        new_quota_groups[group_id] = QuotaGroupRuntimeState(
                            provider=key.provider,
                            quota_group=key.quota_group,
                            cooldown_until=prev_group.cooldown_until,
                            last_reason=prev_group.last_reason,
                        )
                    else:
                        new_quota_groups[group_id] = QuotaGroupRuntimeState(
                            provider=key.provider,
                            quota_group=key.quota_group,
                        )
            new_keys_by_provider[provider] = provider_states

        for pool_name in ("chat", "memory"):
            pool_states: list[ModelRuntimeState] = []
            for candidate in cfg.pools.get(pool_name, []):
                model_identity = (pool_name, candidate.id, candidate.provider, candidate.model)
                prev_model = old_models.get(model_identity) if old_models else None
                if prev_model is not None:
                    pool_states.append(
                        ModelRuntimeState(
                            config=candidate,
                            cooldown_until=prev_model.cooldown_until,
                            last_reason=prev_model.last_reason,
                        )
                    )
                else:
                    pool_states.append(ModelRuntimeState(config=candidate))
            new_models_by_pool[pool_name] = pool_states

        self._config = cfg
        self._keys_by_provider = new_keys_by_provider
        self._quota_groups = new_quota_groups
        self._models_by_pool = new_models_by_pool

    @property
    def config(self) -> RouterConfig:
        with self._lock:
            return self._config

    def is_roulette_enabled(self) -> bool:
        with self._lock:
            return bool(self._config.roulette_enabled)

    def sanitize_log_message(self, text: str) -> str:
        """Redact any loaded or previously seen API key secrets from log text."""
        if not text:
            return text
        with self._lock:
            secrets = sorted(
                (s for s in self._known_secrets if s),
                key=len,
                reverse=True,
            )
        sanitized = text
        for secret in secrets:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return sanitized

    def _expire_cooldowns_locked(self, now: float) -> None:
        for keys in self._keys_by_provider.values():
            for key_state in keys:
                if key_state.status == "cooling_down" and now >= key_state.cooldown_until:
                    key_state.status = "healthy"
                    key_state.cooldown_until = 0.0
                    key_state.last_reason = None

        for group_state in self._quota_groups.values():
            if group_state.cooldown_until > 0.0 and now >= group_state.cooldown_until:
                group_state.cooldown_until = 0.0
                group_state.last_reason = None

        for pool_states in self._models_by_pool.values():
            for model_state in pool_states:
                if model_state.cooldown_until > 0.0 and now >= model_state.cooldown_until:
                    model_state.cooldown_until = 0.0
                    model_state.last_reason = None

    def _keys_for_candidate_locked(
        self, candidate: ModelCandidateConfig
    ) -> list[KeyRuntimeState]:
        provider_keys = self._keys_by_provider.get(candidate.provider, [])
        if candidate.api_keys_env:
            matched = [
                ks
                for ks in provider_keys
                if ks.config.source_env == candidate.api_keys_env
            ]
            if matched:
                return matched
            # If JSON providers explicitly declared keys under this provider without source_env
            # matching api_keys_env, do not accidentally mix another env bucket's keys.
            if any(ks.config.source_env is not None for ks in provider_keys):
                return []
        return list(provider_keys)

    def acquire_invocation_order(self, pool_name: Literal["chat", "memory"]) -> int:
        """Advance the round-robin cursor once per invocation and return the start index."""
        with self._lock:
            idx = self._rr_cursors.get(pool_name, 0)
            if self._config.strategy == "round_robin":
                self._rr_cursors[pool_name] = idx + 1
            return idx

    def select_attempt(
        self,
        pool_name: Literal["chat", "memory"],
        *,
        requires_tools: bool = False,
        requires_structured_output: bool = False,
        excluded_pairs: Optional[set[tuple[str, str]]] = None,
        per_model_counts: Optional[dict[str, int]] = None,
        rr_start_index: Optional[int] = None,
        last_failed_provider: Optional[str] = None,
        last_error_category: Optional[ErrorCategory] = None,
    ) -> Optional[AttemptTarget]:
        """Select the next eligible (candidate, key) pair for the invocation."""
        excluded = excluded_pairs or set()
        counts = per_model_counts or {}

        with self._lock:
            now = self._clock()
            self._expire_cooldowns_locked(now)

            pool_models = self._models_by_pool.get(pool_name, [])
            compatible: list[tuple[ModelRuntimeState, list[KeyRuntimeState]]] = []

            for model_state in pool_models:
                cand = model_state.config
                if requires_tools and not cand.supports_tools:
                    continue
                if requires_structured_output and not cand.supports_structured_output:
                    continue
                if cand.provider in self._missing_sdks:
                    continue
                eligible_keys = self._keys_for_candidate_locked(cand)
                if not eligible_keys:
                    continue
                # Skip provider entirely if all eligible keys are disabled_invalid
                if all(ks.status == "disabled_invalid" for ks in eligible_keys):
                    continue
                compatible.append((model_state, eligible_keys))

            if not compatible:
                return None

            if self._config.strategy == "round_robin" and rr_start_index is not None:
                start = rr_start_index % len(compatible)
                ordered = compatible[start:] + compatible[:start]
            else:
                ordered = compatible

            # Pass 1: Healthy candidate + healthy key + healthy quota_group
            for model_state, eligible_keys in ordered:
                cand = model_state.config
                if model_state.cooldown_until > 0.0:
                    continue
                if counts.get(cand.id, 0) >= self._config.max_keys_per_model:
                    continue
                for key_state in eligible_keys:
                    if (cand.id, key_state.config.key_id) in excluded:
                        continue
                    if key_state.status != "healthy":
                        continue
                    group_state = self._quota_groups.get(
                        (cand.provider, key_state.config.quota_group)
                    )
                    if group_state is not None and group_state.cooldown_until > 0.0:
                        continue

                    needs_jitter = (
                        last_error_category == ErrorCategory.RATE_LIMIT
                        and last_failed_provider == cand.provider
                    )
                    return AttemptTarget(
                        pool=pool_name,
                        candidate=cand,
                        key=key_state.config,
                        is_safety_valve=False,
                        needs_rate_limit_jitter=needs_jitter,
                    )

            # Pass 2: All-exhausted safety valve (only on initial attempt when no pairs excluded)
            if not excluded:
                best: Optional[tuple[float, int, ModelCandidateConfig, KeyConfig]] = None
                for idx, (model_state, eligible_keys) in enumerate(ordered):
                    cand = model_state.config
                    for key_state in eligible_keys:
                        if key_state.status == "disabled_invalid":
                            continue
                        group_state = self._quota_groups.get(
                            (cand.provider, key_state.config.quota_group)
                        )
                        group_until = group_state.cooldown_until if group_state else 0.0
                        effective_until = max(
                            model_state.cooldown_until,
                            key_state.cooldown_until,
                            group_until,
                        )
                        if best is None or (effective_until, idx) < (best[0], best[1]):
                            best = (effective_until, idx, cand, key_state.config)

                if best is not None:
                    return AttemptTarget(
                        pool=pool_name,
                        candidate=best[2],
                        key=best[3],
                        is_safety_valve=True,
                        needs_rate_limit_jitter=True,
                    )

            return None

    def _evict_clients_for_key_locked(
        self, provider: str, key_id: str, key_hash: str
    ) -> None:
        to_delete = [
            cache_key
            for cache_key in self._client_cache
            if cache_key[0] == provider
            and cache_key[2] == key_id
            and cache_key[3] == key_hash
        ]
        for cache_key in to_delete:
            self._client_cache.pop(cache_key, None)

    def record_failure(
        self,
        target: AttemptTarget,
        classified: ClassifiedError,
    ) -> None:
        """Update key, quota-group, and model health based on normalized error category."""
        with self._lock:
            now = self._clock()
            key_state: Optional[KeyRuntimeState] = None
            for ks in self._keys_by_provider.get(target.key.provider, []):
                if (
                    ks.config.key_id == target.key.key_id
                    and ks.config.key_hash == target.key.key_hash
                ):
                    key_state = ks
                    break

            group_state = self._quota_groups.get(
                (target.key.provider, target.key.quota_group)
            )
            model_state: Optional[ModelRuntimeState] = None
            for ms in self._models_by_pool.get(target.pool, []):
                if ms.config.id == target.candidate.id:
                    model_state = ms
                    break

            cat = classified.category

            if cat == ErrorCategory.RATE_LIMIT:
                duration = (
                    classified.retry_after_seconds
                    if classified.retry_after_seconds is not None
                    else self._config.key_cooldown_seconds
                )
                if key_state is not None and key_state.status != "disabled_invalid":
                    key_state.status = "cooling_down"
                    key_state.cooldown_until = max(key_state.cooldown_until, now + duration)
                    key_state.last_reason = classified.reason
                if classified.shared_quota_scope and group_state is not None:
                    group_state.cooldown_until = max(
                        group_state.cooldown_until, now + duration
                    )
                    group_state.last_reason = classified.reason

            elif cat == ErrorCategory.QUOTA_EXHAUSTED:
                duration = (
                    classified.retry_after_seconds
                    if classified.retry_after_seconds is not None
                    else self._config.quota_cooldown_seconds
                )
                if key_state is not None and key_state.status != "disabled_invalid":
                    key_state.status = "cooling_down"
                    key_state.cooldown_until = max(key_state.cooldown_until, now + duration)
                    key_state.last_reason = classified.reason
                if group_state is not None:
                    group_state.cooldown_until = max(
                        group_state.cooldown_until, now + duration
                    )
                    group_state.last_reason = classified.reason

            elif cat == ErrorCategory.AUTHENTICATION:
                if key_state is not None:
                    key_state.status = "disabled_invalid"
                    key_state.cooldown_until = 0.0
                    key_state.last_reason = classified.reason
                self._evict_clients_for_key_locked(
                    target.key.provider, target.key.key_id, target.key.key_hash
                )

            elif cat == ErrorCategory.PERMISSION:
                if model_state is not None:
                    model_state.cooldown_until = max(
                        model_state.cooldown_until,
                        now + self._config.model_cooldown_seconds,
                    )
                    model_state.last_reason = classified.reason

            elif cat in (ErrorCategory.MODEL_OVERLOADED, ErrorCategory.TIMEOUT):
                if model_state is not None:
                    model_state.cooldown_until = max(
                        model_state.cooldown_until,
                        now + self._config.model_cooldown_seconds,
                    )
                    model_state.last_reason = classified.reason

            # INVALID_REQUEST and UNKNOWN do not cool down keys, quota groups, or models.

    def record_fallback(self) -> None:
        with self._lock:
            self._metrics.fallback_count += 1

    def record_invocation_failure(self) -> None:
        with self._lock:
            self._metrics.failure_count += 1

    def record_success(self, target: AttemptTarget, pool_name: str) -> None:
        with self._lock:
            self._metrics.success_count += 1
            self._metrics.last_used[pool_name] = {
                "model_id": target.candidate.id,
                "key_label": target.key.key_id,
                "at": _utc_iso_now(),
            }

    def mark_provider_missing_sdk(self, provider: str, exc: BaseException) -> None:
        with self._lock:
            if provider not in self._missing_sdks:
                self._missing_sdks.add(provider)
                logger.warning(
                    "Optional provider SDK for '%s' is not installed (%s); skipping its candidates.",
                    provider,
                    exc,
                )

    def get_or_create_client(
        self,
        target: AttemptTarget,
        *,
        default_temperature: Optional[float] = None,
    ) -> Any:
        """Return a cached concrete provider client or lazily construct one."""
        cand = target.candidate
        key = target.key
        effective_temp = (
            cand.temperature if cand.temperature is not None else default_temperature
        )
        timeout = cand.timeout_seconds or self._config.request_timeout_seconds
        cache_key = (
            cand.provider,
            cand.model,
            key.key_id,
            key.key_hash,
            effective_temp,
            cand.base_url,
            timeout,
        )

        with self._lock:
            cached = self._client_cache.get(cache_key)
            if cached is not None:
                return cached
            factory = self._client_factory

        # Construct outside lock
        if factory is not None:
            client = factory(cand, key, timeout, effective_temp)
        else:
            client = self._build_concrete_client(cand, key, timeout, effective_temp)

        with self._lock:
            existing = self._client_cache.get(cache_key)
            if existing is not None:
                return existing
            self._client_cache[cache_key] = client
            return client

    def _build_concrete_client(
        self,
        candidate: ModelCandidateConfig,
        key: KeyConfig,
        timeout: float,
        temperature: Optional[float],
    ) -> Any:
        provider = candidate.provider
        max_retries = (
            candidate.max_retries_per_model
            if candidate.max_retries_per_model is not None
            else 0
        )

        try:
            if provider == "google":
                from langchain_google_genai import ChatGoogleGenerativeAI

                kwargs: dict[str, Any] = {
                    "model": candidate.model,
                    "google_api_key": key.secret,
                    "timeout": timeout,
                    "max_retries": max_retries,
                }
                if temperature is not None:
                    kwargs["temperature"] = temperature
                return ChatGoogleGenerativeAI(**kwargs)

            if provider == "openai":
                from langchain_openai import ChatOpenAI

                kwargs = {
                    "model": candidate.model,
                    "api_key": key.secret,
                    "timeout": timeout,
                    "max_retries": max_retries,
                }
                if temperature is not None:
                    kwargs["temperature"] = temperature
                return ChatOpenAI(**kwargs)

            if provider == "openai_compatible":
                from langchain_openai import ChatOpenAI

                kwargs = {
                    "model": candidate.model,
                    "api_key": key.secret,
                    "timeout": timeout,
                    "max_retries": max_retries,
                }
                if candidate.base_url:
                    kwargs["base_url"] = candidate.base_url
                if temperature is not None:
                    kwargs["temperature"] = temperature
                return ChatOpenAI(**kwargs)

            if provider == "groq":
                from langchain_groq import ChatGroq

                kwargs = {
                    "model": candidate.model,
                    "api_key": key.secret,
                    "timeout": timeout,
                    "max_retries": max_retries,
                }
                if temperature is not None:
                    kwargs["temperature"] = temperature
                return ChatGroq(**kwargs)

            if provider == "anthropic":
                from langchain_anthropic import ChatAnthropic

                kwargs = {
                    "model": candidate.model,
                    "api_key": key.secret,
                    "timeout": timeout,
                    "max_retries": max_retries,
                }
                if temperature is not None:
                    kwargs["temperature"] = temperature
                return ChatAnthropic(**kwargs)

        except ImportError as exc:
            self.mark_provider_missing_sdk(provider, exc)
            raise

        raise ValueError(f"Unsupported provider '{provider}'")

    def reload_config(self, new_config: Optional[RouterConfig] = None) -> RouterConfig:
        """
        Validate new config outside lock, then atomically swap active registry state.
        Preserves runtime health only where stable identities match.
        Invalid configs abort before mutating state.
        """
        validated = new_config if new_config is not None else load_router_config()

        with self._lock:
            old_keys: dict[tuple[str, str, str], KeyRuntimeState] = {}
            for keys in self._keys_by_provider.values():
                for ks in keys:
                    old_keys[(ks.config.provider, ks.config.key_id, ks.config.key_hash)] = ks

            old_groups = dict(self._quota_groups)

            old_models: dict[tuple[str, str, str, str], ModelRuntimeState] = {}
            for pool_name, states in self._models_by_pool.items():
                for ms in states:
                    old_models[
                        (pool_name, ms.config.id, ms.config.provider, ms.config.model)
                    ] = ms

            # Evict stale cached clients not matching active key/model combos in validated config
            valid_key_triples = {
                (k.provider, k.key_id, k.key_hash)
                for keys in validated.providers.values()
                for k in keys
            }
            valid_model_triples = {
                (c.provider, c.model, c.base_url)
                for pool in validated.pools.values()
                for c in pool
            }
            stale_cache_keys = [
                ck
                for ck in self._client_cache
                if (ck[0], ck[2], ck[3]) not in valid_key_triples
                or (ck[0], ck[1], ck[5]) not in valid_model_triples
            ]
            for ck in stale_cache_keys:
                self._client_cache.pop(ck, None)

            self._missing_sdks.clear()
            self._initialize_state_from_config(
                validated,
                old_keys=old_keys,
                old_groups=old_groups,
                old_models=old_models,
            )
            return self._config

    def get_health_summary(self) -> dict[str, Any]:
        """Return lightweight readiness summary for GET /health without exposing secrets."""
        with self._lock:
            now = self._clock()
            self._expire_cooldowns_locked(now)

            healthy_chat_models = 0
            for model_state in self._models_by_pool.get("chat", []):
                cand = model_state.config
                if cand.provider in self._missing_sdks:
                    continue
                if model_state.cooldown_until > 0.0:
                    continue
                eligible_keys = self._keys_for_candidate_locked(cand)
                has_healthy_key = any(
                    ks.status == "healthy"
                    and (
                        self._quota_groups.get(
                            (cand.provider, ks.config.quota_group)
                        )
                        is None
                        or self._quota_groups[
                            (cand.provider, ks.config.quota_group)
                        ].cooldown_until
                        <= 0.0
                    )
                    for ks in eligible_keys
                )
                if has_healthy_key:
                    healthy_chat_models += 1

            return {
                "llm_ready": healthy_chat_models > 0,
                "healthy_chat_models": healthy_chat_models,
            }

    def get_status_snapshot(self) -> dict[str, Any]:
        """Return masked diagnostics snapshot matching Spec Section 8.1 (zero secrets/hashes)."""
        with self._lock:
            now = self._clock()
            self._expire_cooldowns_locked(now)

            pools_payload: dict[str, list[dict[str, Any]]] = {}
            for pool_name in ("chat", "memory"):
                entries: list[dict[str, Any]] = []
                for model_state in self._models_by_pool.get(pool_name, []):
                    cand = model_state.config
                    eligible_keys = self._keys_for_candidate_locked(cand)
                    healthy_keys = sum(
                        1
                        for ks in eligible_keys
                        if ks.status == "healthy"
                        and (
                            self._quota_groups.get(
                                (cand.provider, ks.config.quota_group)
                            )
                            is None
                            or self._quota_groups[
                                (cand.provider, ks.config.quota_group)
                            ].cooldown_until
                            <= 0.0
                        )
                    )
                    is_cooling = model_state.cooldown_until > 0.0
                    entries.append(
                        {
                            "id": cand.id,
                            "provider": cand.provider,
                            "model": cand.model,
                            "status": "cooling_down" if is_cooling else "healthy",
                            "cooldown_remaining_seconds": (
                                round(max(0.0, model_state.cooldown_until - now), 1)
                                if is_cooling
                                else 0
                            ),
                            "healthy_keys": healthy_keys,
                            "total_keys": len(eligible_keys),
                        }
                    )
                pools_payload[pool_name] = entries

            providers_payload: dict[str, list[dict[str, Any]]] = {}
            for provider_name, key_states in self._keys_by_provider.items():
                provider_entries: list[dict[str, Any]] = []
                for ks in key_states:
                    if ks.status == "disabled_invalid":
                        remaining: Optional[float] = None
                    elif ks.status == "cooling_down":
                        remaining = round(max(0.0, ks.cooldown_until - now), 1)
                    else:
                        remaining = 0
                    provider_entries.append(
                        {
                            "label": ks.config.key_id,
                            "quota_group": ks.config.quota_group,
                            "status": ks.status,
                            "cooldown_remaining_seconds": remaining,
                            "reason": ks.last_reason,
                        }
                    )
                providers_payload[provider_name] = provider_entries

            return {
                "roulette_enabled": self._config.roulette_enabled,
                "strategy": self._config.strategy,
                "counters": {
                    "success_count": self._metrics.success_count,
                    "failure_count": self._metrics.failure_count,
                    "fallback_count": self._metrics.fallback_count,
                },
                "pools": pools_payload,
                "providers": providers_payload,
                "last_used": {
                    pool: dict(info) for pool, info in self._metrics.last_used.items()
                },
            }

    def add_key(
        self,
        provider: str,
        secret: str,
        *,
        key_id: Optional[str] = None,
        quota_group: Optional[str] = None,
    ) -> dict[str, Any]:
        """Add an API key at runtime without persisting secrets to disk."""
        norm_provider = (provider or "").strip().lower()
        if norm_provider == "openrouter":
            norm_provider = "openai_compatible"
        if norm_provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider '{provider}'")

        clean_secret = (secret or "").strip()
        if not clean_secret:
            raise ValueError("API key secret must not be empty")

        secret_hash = compute_key_hash(clean_secret)

        with self._lock:
            existing_states = list(self._keys_by_provider.get(norm_provider, []))
            if any(ks.config.key_hash == secret_hash for ks in existing_states):
                raise ValueError(
                    f"Duplicate API key already configured for provider '{norm_provider}'"
                )

            existing_ids = {ks.config.key_id for ks in existing_states}
            if key_id and key_id.strip():
                resolved_id = key_id.strip()
                if resolved_id in existing_ids:
                    raise ValueError(
                        f"Duplicate key_id '{resolved_id}' for provider '{norm_provider}'"
                    )
            else:
                idx = len(existing_states) + 1
                while f"{norm_provider}#{idx}" in existing_ids:
                    idx += 1
                resolved_id = f"{norm_provider}#{idx}"

            kc = KeyConfig(
                key_id=resolved_id,
                provider=norm_provider,
                secret=clean_secret,
                key_hash=secret_hash,
                quota_group=(quota_group or "").strip(),
            )
            self._known_secrets.add(clean_secret)
            self._missing_sdks.discard(norm_provider)

            existing_states.append(KeyRuntimeState(config=kc))
            self._keys_by_provider[norm_provider] = existing_states

            group_id = (norm_provider, kc.quota_group)
            if group_id not in self._quota_groups:
                self._quota_groups[group_id] = QuotaGroupRuntimeState(
                    provider=norm_provider,
                    quota_group=kc.quota_group,
                )

            new_providers = dict(self._config.providers)
            new_providers[norm_provider] = [ks.config for ks in existing_states]
            self._config = self._config.model_copy(
                update={
                    "roulette_enabled": True,
                    "providers": new_providers,
                }
            )
            return {
                "label": kc.key_id,
                "provider": kc.provider,
                "quota_group": kc.quota_group,
                "status": "healthy",
            }

    def remove_key(self, provider: str, key_label: str) -> bool:
        """Remove a configured API key by opaque label and evict its cached clients."""
        norm_provider = (provider or "").strip().lower()
        if norm_provider == "openrouter":
            norm_provider = "openai_compatible"
        clean_label = (key_label or "").strip()
        if not clean_label:
            return False

        with self._lock:
            existing_states = self._keys_by_provider.get(norm_provider, [])
            removed: Optional[KeyRuntimeState] = None
            remaining_states: list[KeyRuntimeState] = []
            for ks in existing_states:
                if ks.config.key_id == clean_label and removed is None:
                    removed = ks
                else:
                    remaining_states.append(ks)

            if removed is None:
                return False

            self._evict_clients_for_key_locked(
                norm_provider, removed.config.key_id, removed.config.key_hash
            )
            if remaining_states:
                self._keys_by_provider[norm_provider] = remaining_states
            else:
                self._keys_by_provider.pop(norm_provider, None)

            new_providers = dict(self._config.providers)
            if remaining_states:
                new_providers[norm_provider] = [ks.config for ks in remaining_states]
            else:
                new_providers.pop(norm_provider, None)
            self._config = self._config.model_copy(update={"providers": new_providers})
            return True

    def reorder_models(
        self,
        pool_name: Literal["chat", "memory"],
        ordered_ids: list[str],
        strategy: Optional[Literal["priority", "round_robin"]] = None,
    ) -> list[dict[str, Any]]:
        """Reorder model candidates in a pool (and optionally update routing strategy)."""
        if pool_name not in ("chat", "memory"):
            raise ValueError(f"Unsupported pool '{pool_name}'")
        if strategy is not None and strategy not in ("priority", "round_robin"):
            raise ValueError(f"Invalid strategy '{strategy}'")

        with self._lock:
            current_states = self._models_by_pool.get(pool_name, [])
            by_id = {ms.config.id: ms for ms in current_states}

            if len(ordered_ids) != len(current_states) or len(set(ordered_ids)) != len(ordered_ids):
                raise ValueError(
                    "ordered_ids must include each candidate id in the pool exactly once"
                )
            reordered_states: list[ModelRuntimeState] = []
            for cid in ordered_ids:
                if cid not in by_id:
                    raise ValueError(f"Unknown candidate id '{cid}' in pool '{pool_name}'")
                reordered_states.append(by_id[cid])

            self._models_by_pool[pool_name] = reordered_states
            self._rr_cursors[pool_name] = 0

            new_pools = dict(self._config.pools)
            new_pools[pool_name] = [ms.config for ms in reordered_states]
            updates: dict[str, Any] = {"pools": new_pools, "roulette_enabled": True}
            if strategy is not None:
                updates["strategy"] = strategy
            self._config = self._config.model_copy(update=updates)

        return self.get_status_snapshot()["pools"][pool_name]

    def reset_cooldowns(
        self,
        *,
        provider: Optional[str] = None,
        key_label: Optional[str] = None,
        model_id: Optional[str] = None,
        include_disabled: bool = False,
    ) -> dict[str, int]:
        """Reset active cooldowns (and optionally disabled_invalid keys) matching filters."""
        norm_provider = (provider or "").strip().lower() or None
        if norm_provider == "openrouter":
            norm_provider = "openai_compatible"
        clean_label = (key_label or "").strip() or None
        clean_model_id = (model_id or "").strip() or None

        keys_reset = 0
        groups_reset = 0
        models_reset = 0

        with self._lock:
            if clean_model_id is None:
                for prov, key_states in self._keys_by_provider.items():
                    if norm_provider is not None and prov != norm_provider:
                        continue
                    for ks in key_states:
                        if clean_label is not None and ks.config.key_id != clean_label:
                            continue
                        if ks.status == "cooling_down" or (
                            include_disabled and ks.status == "disabled_invalid"
                        ):
                            ks.status = "healthy"
                            ks.cooldown_until = 0.0
                            ks.last_reason = None
                            keys_reset += 1

                if clean_label is None:
                    for (prov, _grp), gs in self._quota_groups.items():
                        if norm_provider is not None and prov != norm_provider:
                            continue
                        if gs.cooldown_until > 0.0 or gs.last_reason is not None:
                            gs.cooldown_until = 0.0
                            gs.last_reason = None
                            groups_reset += 1

            if clean_label is None:
                for pool_states in self._models_by_pool.values():
                    for ms in pool_states:
                        if norm_provider is not None and ms.config.provider != norm_provider:
                            continue
                        if clean_model_id is not None and ms.config.id != clean_model_id:
                            continue
                        if ms.cooldown_until > 0.0 or ms.last_reason is not None:
                            ms.cooldown_until = 0.0
                            ms.last_reason = None
                            models_reset += 1

        return {
            "keys_reset": keys_reset,
            "quota_groups_reset": groups_reset,
            "models_reset": models_reset,
        }

    def get_active_secrets(self, provider: str) -> list[str]:
        """Return active (non-disabled) secrets for a provider for internal service use."""
        norm = (provider or "").strip().lower()
        with self._lock:
            states = self._keys_by_provider.get(norm, [])
            return [
                ks.config.secret
                for ks in states
                if ks.status != "disabled_invalid" and ks.config.secret
            ]
