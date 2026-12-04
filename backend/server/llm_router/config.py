"""Configuration parsing, precedence, and validation for the Amica LLM Router."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger("amica.llm_router.config")

SUPPORTED_PROVIDERS = frozenset(
    {"google", "groq", "openai", "openai_compatible", "anthropic"}
)

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

_PROVIDER_ENV_VARS: dict[str, tuple[str, str]] = {
    "google": ("GOOGLE_API_KEYS", "GOOGLE_API_KEY"),
    "groq": ("GROQ_API_KEYS", "GROQ_API_KEY"),
    "openai": ("OPENAI_API_KEYS", "OPENAI_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEYS", "ANTHROPIC_API_KEY"),
}

_OPENAI_COMPAT_ENV_VARS: tuple[tuple[str, str, Optional[str]], ...] = (
    ("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY", DEFAULT_OPENROUTER_BASE_URL),
    ("OPENAI_COMPATIBLE_API_KEYS", "OPENAI_COMPATIBLE_API_KEY", None),
)


def compute_key_hash(secret: str) -> str:
    """Return a non-reversible SHA-256 digest used solely for internal key identity."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _anchored_default_config_path() -> Path:
    """Return backend/llm_roulette.json anchored to the backend directory."""
    return Path(__file__).resolve().parents[2] / "llm_roulette.json"


def _get_legacy_gemini_model() -> str:
    """Read GEMINI_MODEL from environment or database default without circular imports."""
    env_val = (os.getenv("GEMINI_MODEL") or "").strip()
    if env_val:
        return env_val
    return "gemini-3.5-flash-lite"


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


class KeyConfig(BaseModel):
    """Normalized API key entry with secret excluded from repr and serialization."""

    key_id: str
    provider: str
    secret: str = Field(..., repr=False, exclude=True)
    key_hash: str = ""
    quota_group: str = ""
    source_env: Optional[str] = Field(default=None, exclude=True)

    @field_validator("key_id", "provider")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("key_id and provider must be non-empty")
        return cleaned

    @field_validator("secret")
    @classmethod
    def _non_empty_secret(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("API key secret must not be empty")
        return cleaned

    @model_validator(mode="after")
    def _populate_defaults(self) -> "KeyConfig":
        if self.provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider '{self.provider}'")
        if not self.key_hash:
            self.key_hash = compute_key_hash(self.secret)
        if not (self.quota_group or "").strip():
            self.quota_group = f"__isolated_{self.provider}_{self.key_id}"
        else:
            self.quota_group = self.quota_group.strip()
        return self


class ModelCandidateConfig(BaseModel):
    """Normalized model candidate configuration within a chat or memory pool."""

    id: str
    provider: str
    model: str
    base_url: Optional[str] = None
    api_keys_env: Optional[str] = None
    temperature: Optional[float] = None
    supports_tools: bool = True
    supports_structured_output: bool = True
    timeout_seconds: float = 25.0
    max_retries_per_model: Optional[int] = None

    @field_validator("id", "provider", "model")
    @classmethod
    def _require_non_empty(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("Candidate id, provider, and model must be non-empty")
        return cleaned

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Candidate timeout_seconds must be greater than 0")
        return float(value)

    @model_validator(mode="after")
    def _normalize_provider(self) -> "ModelCandidateConfig":
        if self.provider == "openrouter":
            self.provider = "openai_compatible"
            if not self.base_url:
                self.base_url = DEFAULT_OPENROUTER_BASE_URL
            if not self.api_keys_env:
                self.api_keys_env = "OPENROUTER_API_KEYS"
        if self.provider not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported candidate provider '{self.provider}'")
        return self


class RouterConfig(BaseModel):
    """Validated runtime configuration for the LLM Router."""

    roulette_enabled: bool = False
    strategy: Literal["priority", "round_robin"] = "priority"
    providers: dict[str, list[KeyConfig]] = Field(default_factory=dict)
    pools: dict[Literal["chat", "memory"], list[ModelCandidateConfig]] = Field(
        default_factory=lambda: {"chat": [], "memory": []}
    )
    request_timeout_seconds: float = 25.0
    total_timeout_seconds: float = 45.0
    key_cooldown_seconds: float = 60.0
    quota_cooldown_seconds: float = 3600.0
    model_cooldown_seconds: float = 45.0
    max_total_attempts: int = 6
    max_keys_per_model: int = 2

    @model_validator(mode="after")
    def _validate_router_config(self) -> "RouterConfig":
        for field_name in (
            "request_timeout_seconds",
            "total_timeout_seconds",
            "key_cooldown_seconds",
            "quota_cooldown_seconds",
            "model_cooldown_seconds",
        ):
            if getattr(self, field_name) <= 0:
                raise ValueError(f"{field_name} must be greater than 0")

        if self.max_total_attempts < 1:
            raise ValueError("max_total_attempts must be >= 1")
        if self.max_keys_per_model < 1:
            raise ValueError("max_keys_per_model must be >= 1")

        for pool_name in ("chat", "memory"):
            candidates = self.pools.get(pool_name, [])
            seen_ids: set[str] = set()
            for candidate in candidates:
                if candidate.id in seen_ids:
                    raise ValueError(
                        f"Duplicate candidate id '{candidate.id}' in '{pool_name}' pool"
                    )
                seen_ids.add(candidate.id)

        for provider_name, keys in self.providers.items():
            if provider_name not in SUPPORTED_PROVIDERS:
                raise ValueError(f"Unsupported provider '{provider_name}' in providers")
            seen_key_ids: set[str] = set()
            for key in keys:
                if key.provider != provider_name:
                    raise ValueError(
                        f"Key '{key.key_id}' provider '{key.provider}' does not match '{provider_name}'"
                    )
                if key.key_id in seen_key_ids:
                    raise ValueError(
                        f"Duplicate key_id '{key.key_id}' for provider '{provider_name}'"
                    )
                seen_key_ids.add(key.key_id)
        return self


def _split_csv_secrets(raw: Optional[str]) -> list[str]:
    """Split comma-separated secrets and deduplicate while preserving order."""
    if not raw:
        return []
    seen: set[str] = set()
    secrets: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            secrets.append(cleaned)
    return secrets


def _resolve_env_keys(
    provider: str,
    plural_env: str,
    singular_env: Optional[str] = None,
    *,
    extra_fallback_envs: tuple[str, ...] = (),
    label_prefix: Optional[str] = None,
    source_env: Optional[str] = None,
) -> list[KeyConfig]:
    """Read comma-separated plural env var, falling back to singular env var(s) if unset."""
    raw_plural = os.getenv(plural_env)
    used_env = plural_env
    secrets = _split_csv_secrets(raw_plural)
    if not secrets:
        for fallback_env in (singular_env, *extra_fallback_envs):
            if not fallback_env:
                continue
            raw_singular = os.getenv(fallback_env)
            secrets = _split_csv_secrets(raw_singular)
            if secrets:
                used_env = fallback_env
                break

    prefix = label_prefix or provider
    keys: list[KeyConfig] = []
    for idx, secret in enumerate(secrets, start=1):
        keys.append(
            KeyConfig(
                key_id=f"{prefix}#{idx}",
                provider=provider,
                secret=secret,
                source_env=source_env or used_env,
            )
        )
    return keys


def _dedupe_keys(keys: list[KeyConfig]) -> list[KeyConfig]:
    """Deduplicate KeyConfig objects by secret hash while preserving order."""
    seen_hashes: set[str] = set()
    result: list[KeyConfig] = []
    for key in keys:
        if key.key_hash not in seen_hashes:
            seen_hashes.add(key.key_hash)
            result.append(key)
    return result


def _parse_model_list_env(
    raw: str,
    *,
    default_timeout: float,
    temperature: Optional[float] = None,
    id_suffix: str = "",
) -> list[ModelCandidateConfig]:
    """Parse comma-separated `provider:model` entries into ModelCandidateConfig objects."""
    entries = [item.strip() for item in (raw or "").split(",") if item.strip()]
    candidates: list[ModelCandidateConfig] = []
    seen_ids: dict[str, int] = {}

    for item in entries:
        if ":" not in item:
            raise ValueError(
                f"Invalid model entry '{item}'; expected 'provider:model' format"
            )
        raw_provider, model_name = item.split(":", 1)
        provider = raw_provider.strip().lower()
        model_name = model_name.strip()
        if not provider or not model_name:
            raise ValueError(
                f"Invalid model entry '{item}'; both provider and model must be non-empty"
            )

        base_url: Optional[str] = None
        api_keys_env: Optional[str] = None
        label_provider = provider
        if provider == "openrouter":
            provider = "openai_compatible"
            base_url = (
                os.getenv("OPENROUTER_BASE_URL") or DEFAULT_OPENROUTER_BASE_URL
            ).strip()
            api_keys_env = "OPENROUTER_API_KEYS"
        elif provider == "openai_compatible":
            compat_url = (os.getenv("OPENAI_COMPATIBLE_BASE_URL") or "").strip()
            base_url = compat_url or None
            api_keys_env = "OPENAI_COMPATIBLE_API_KEYS"

        safe_model = model_name.replace("/", "-").replace(":", "-")
        base_id = f"{label_provider}-{safe_model}{id_suffix}"
        count = seen_ids.get(base_id, 0) + 1
        seen_ids[base_id] = count
        candidate_id = base_id if count == 1 else f"{base_id}#{count}"

        candidates.append(
            ModelCandidateConfig(
                id=candidate_id,
                provider=provider,
                model=model_name,
                base_url=base_url,
                api_keys_env=api_keys_env,
                temperature=temperature,
                timeout_seconds=default_timeout,
            )
        )
    return candidates


def _load_json_config_data(
    data: Any,
    *,
    default_timeout: float,
    total_timeout: float,
    key_cooldown: float,
    quota_cooldown: float,
    model_cooldown: float,
    max_total_attempts: int,
    max_keys_per_model: int,
) -> RouterConfig:
    """Parse structured JSON config dict into a validated RouterConfig."""
    if not isinstance(data, dict):
        raise ValueError("Roulette JSON configuration must be a JSON object")

    strategy_raw = data.get("strategy")
    if strategy_raw is None:
        strategy_raw = (os.getenv("LLM_STRATEGY") or "priority").strip().lower()
    if strategy_raw not in ("priority", "round_robin"):
        raise ValueError(f"Invalid strategy '{strategy_raw}'; must be 'priority' or 'round_robin'")

    req_timeout = float(data.get("request_timeout_seconds", default_timeout))
    tot_timeout = float(data.get("total_timeout_seconds", total_timeout))
    k_cooldown = float(data.get("key_cooldown_seconds", key_cooldown))
    q_cooldown = float(data.get("quota_cooldown_seconds", quota_cooldown))
    m_cooldown = float(data.get("model_cooldown_seconds", model_cooldown))
    max_attempts = int(data.get("max_total_attempts", max_total_attempts))
    max_per_model = int(data.get("max_keys_per_model", max_keys_per_model))

    providers: dict[str, list[KeyConfig]] = {}
    raw_providers = data.get("providers") or {}
    if not isinstance(raw_providers, dict):
        raise ValueError("'providers' must be an object mapping provider name to key specs")

    for raw_provider_name, provider_spec in raw_providers.items():
        provider_name = str(raw_provider_name).strip().lower()
        if provider_name == "openrouter":
            provider_name = "openai_compatible"
        if provider_name not in SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider '{raw_provider_name}' in JSON config")

        if isinstance(provider_spec, dict):
            key_entries = provider_spec.get("keys") or []
        elif isinstance(provider_spec, list):
            key_entries = provider_spec
        else:
            raise ValueError(f"Invalid provider config for '{raw_provider_name}'")

        if not isinstance(key_entries, list):
            raise ValueError(f"'keys' for provider '{raw_provider_name}' must be a list")

        parsed_keys: list[KeyConfig] = []
        for idx, entry in enumerate(key_entries, start=1):
            if not isinstance(entry, dict):
                raise ValueError(f"Key entry #{idx} for '{raw_provider_name}' must be an object")
            env_name = str(entry.get("env") or "").strip()
            if not env_name:
                raise ValueError(f"Key entry #{idx} for '{raw_provider_name}' is missing 'env'")
            raw_secret = (os.getenv(env_name) or "").strip()
            if not raw_secret:
                logger.warning(
                    "Skipping missing or empty environment variable '%s' for provider '%s'",
                    env_name,
                    provider_name,
                )
                continue
            key_id = str(entry.get("key_id") or entry.get("id") or f"{provider_name}#{idx}").strip()
            quota_group = str(entry.get("quota_group") or "").strip()
            for split_idx, single_secret in enumerate(_split_csv_secrets(raw_secret), start=1):
                effective_key_id = (
                    key_id if split_idx == 1 else f"{key_id}#{split_idx}"
                )
                parsed_keys.append(
                    KeyConfig(
                        key_id=effective_key_id,
                        provider=provider_name,
                        secret=single_secret,
                        quota_group=quota_group,
                        source_env=env_name,
                    )
                )
        if parsed_keys:
            existing = providers.get(provider_name, [])
            providers[provider_name] = _dedupe_keys(existing + parsed_keys)

    raw_pools = data.get("pools")
    if not isinstance(raw_pools, dict):
        raise ValueError("'pools' must be an object containing 'chat' and/or 'memory' lists")

    chat_entries = raw_pools.get("chat") or []
    if not isinstance(chat_entries, list):
        raise ValueError("'pools.chat' must be a list")

    def _parse_pool(entries: list[Any], pool_label: str) -> list[ModelCandidateConfig]:
        parsed: list[ModelCandidateConfig] = []
        for idx, item in enumerate(entries, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"Pool '{pool_label}' entry #{idx} must be an object")
            item_copy = dict(item)
            item_copy.setdefault("timeout_seconds", req_timeout)
            if "provider" in item_copy and isinstance(item_copy["provider"], str):
                item_copy["provider"] = item_copy["provider"].strip().lower()
            candidate = ModelCandidateConfig(**item_copy)
            parsed.append(candidate)
        return parsed

    chat_pool = _parse_pool(chat_entries, "chat")

    if "memory" in raw_pools and raw_pools["memory"] is not None:
        memory_entries = raw_pools["memory"]
        if not isinstance(memory_entries, list):
            raise ValueError("'pools.memory' must be a list")
        memory_pool = _parse_pool(memory_entries, "memory")
    else:
        memory_pool = [
            c.model_copy(update={"temperature": 0.0 if c.temperature is None else c.temperature})
            for c in chat_pool
        ]

    # Resolve any api_keys_env referenced by candidates (e.g., OPENROUTER_API_KEYS)
    for candidate in [*chat_pool, *memory_pool]:
        if candidate.api_keys_env:
            env_name = candidate.api_keys_env.strip()
            singular_fallback = env_name[:-1] if env_name.endswith("_KEYS") else None
            prefix = "openrouter" if "OPENROUTER" in env_name.upper() else candidate.provider
            env_keys = _resolve_env_keys(
                candidate.provider,
                env_name,
                singular_fallback,
                label_prefix=prefix,
                source_env=env_name,
            )
            if env_keys:
                existing = providers.get(candidate.provider, [])
                # Preserve existing keys while ensuring source_env keys are available
                seen_pairs = {(k.key_hash, k.source_env) for k in existing}
                merged = list(existing)
                for k in env_keys:
                    if (k.key_hash, k.source_env) not in seen_pairs:
                        # Ensure unique key_id within provider
                        existing_ids = {ek.key_id for ek in merged}
                        if k.key_id in existing_ids:
                            suffix = len(merged) + 1
                            k = k.model_copy(update={"key_id": f"{prefix}#{suffix}"})
                        merged.append(k)
                        seen_pairs.add((k.key_hash, k.source_env))
                providers[candidate.provider] = merged

    # Also resolve default env keys for providers referenced by candidates without explicit JSON keys
    referenced_providers = {c.provider for c in [*chat_pool, *memory_pool]}
    for prov in referenced_providers:
        if prov in _PROVIDER_ENV_VARS and prov not in providers:
            plural_env, singular_env = _PROVIDER_ENV_VARS[prov]
            extra = ("GEMINI_API_KEY",) if prov == "google" else ()
            env_keys = _resolve_env_keys(
                prov, plural_env, singular_env, extra_fallback_envs=extra
            )
            if env_keys:
                providers[prov] = env_keys

    return RouterConfig(
        roulette_enabled=True,
        strategy=strategy_raw,
        providers=providers,
        pools={"chat": chat_pool, "memory": memory_pool},
        request_timeout_seconds=req_timeout,
        total_timeout_seconds=tot_timeout,
        key_cooldown_seconds=k_cooldown,
        quota_cooldown_seconds=q_cooldown,
        model_cooldown_seconds=m_cooldown,
        max_total_attempts=max_attempts,
        max_keys_per_model=max_per_model,
    )


def _has_multi_env_config() -> bool:
    """Return True if any roulette-specific environment variable is configured."""
    roulette_vars = (
        "LLM_STRATEGY",
        "LLM_CHAT_MODELS",
        "LLM_MEMORY_MODELS",
        "GOOGLE_API_KEYS",
        "GROQ_API_KEYS",
        "GROQ_API_KEY",
        "OPENAI_API_KEYS",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEYS",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEYS",
        "ANTHROPIC_API_KEY",
        "OPENAI_COMPATIBLE_API_KEYS",
        "OPENAI_COMPATIBLE_API_KEY",
    )
    return any(bool((os.getenv(name) or "").strip()) for name in roulette_vars)


def load_router_config() -> RouterConfig:
    """
    Load and validate RouterConfig following frozen precedence:
      1. LLM_ROULETTE_CONFIG_PATH
      2. LLM_ROULETTE_CONFIG
      3. Anchored default backend/llm_roulette.json
      4. Multi-key / multi-model env vars
      5. Legacy fallback (roulette_enabled=False, GEMINI_MODEL + GOOGLE_API_KEY)
    """
    request_timeout = _parse_float_env("LLM_REQUEST_TIMEOUT_SECONDS", 25.0)
    total_timeout = _parse_float_env("LLM_TOTAL_TIMEOUT_SECONDS", 45.0)
    key_cooldown = _parse_float_env("LLM_KEY_COOLDOWN_SECONDS", 60.0)
    quota_cooldown = _parse_float_env("LLM_QUOTA_COOLDOWN_SECONDS", 3600.0)
    model_cooldown = _parse_float_env("LLM_MODEL_COOLDOWN_SECONDS", 45.0)
    max_total_attempts = _parse_int_env("LLM_MAX_TOTAL_ATTEMPTS", 6)
    max_keys_per_model = _parse_int_env("LLM_MAX_KEYS_PER_MODEL", 2)

    common_kwargs = {
        "default_timeout": request_timeout,
        "total_timeout": total_timeout,
        "key_cooldown": key_cooldown,
        "quota_cooldown": quota_cooldown,
        "model_cooldown": model_cooldown,
        "max_total_attempts": max_total_attempts,
        "max_keys_per_model": max_keys_per_model,
    }

    # 1. Explicit file path
    config_path_raw = (os.getenv("LLM_ROULETTE_CONFIG_PATH") or "").strip()
    if config_path_raw:
        config_path = Path(config_path_raw)
        if not config_path.is_file():
            raise ValueError(
                f"LLM_ROULETTE_CONFIG_PATH does not exist or is not a file: {config_path_raw}"
            )
        try:
            parsed_json = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(
                f"Invalid JSON in LLM_ROULETTE_CONFIG_PATH ({config_path_raw}): {exc}"
            ) from exc
        return _load_json_config_data(parsed_json, **common_kwargs)

    # 2. Inline JSON env var
    inline_json_raw = (os.getenv("LLM_ROULETTE_CONFIG") or "").strip()
    if inline_json_raw:
        try:
            parsed_json = json.loads(inline_json_raw)
        except Exception as exc:
            raise ValueError(f"Invalid JSON in LLM_ROULETTE_CONFIG: {exc}") from exc
        return _load_json_config_data(parsed_json, **common_kwargs)

    # 3. Anchored default backend/llm_roulette.json
    anchored_path = _anchored_default_config_path()
    if anchored_path.is_file():
        try:
            parsed_json = json.loads(anchored_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(
                f"Invalid JSON in default config '{anchored_path}': {exc}"
            ) from exc
        return _load_json_config_data(parsed_json, **common_kwargs)

    # 4. Multi-key / multi-model env vars
    if _has_multi_env_config():
        strategy_raw = (os.getenv("LLM_STRATEGY") or "priority").strip().lower()
        if strategy_raw not in ("priority", "round_robin"):
            raise ValueError(
                f"Invalid LLM_STRATEGY '{strategy_raw}'; must be 'priority' or 'round_robin'"
            )

        providers: dict[str, list[KeyConfig]] = {}
        for prov, (plural_env, singular_env) in _PROVIDER_ENV_VARS.items():
            extra = ("GEMINI_API_KEY",) if prov == "google" else ()
            keys = _resolve_env_keys(
                prov, plural_env, singular_env, extra_fallback_envs=extra
            )
            if keys:
                providers[prov] = keys

        compat_keys: list[KeyConfig] = []
        for plural_env, singular_env, _ in _OPENAI_COMPAT_ENV_VARS:
            prefix = "openrouter" if "OPENROUTER" in plural_env else "openai_compatible"
            compat_keys.extend(
                _resolve_env_keys(
                    "openai_compatible",
                    plural_env,
                    singular_env,
                    label_prefix=prefix,
                    source_env=plural_env,
                )
            )
        if compat_keys:
            providers["openai_compatible"] = _dedupe_keys(compat_keys)

        chat_models_raw = (os.getenv("LLM_CHAT_MODELS") or "").strip()
        if chat_models_raw:
            chat_pool = _parse_model_list_env(
                chat_models_raw,
                default_timeout=request_timeout,
            )
        else:
            legacy_model = _get_legacy_gemini_model()
            chat_pool = [
                ModelCandidateConfig(
                    id=f"google-{legacy_model}",
                    provider="google",
                    model=legacy_model,
                    timeout_seconds=request_timeout,
                )
            ]

        memory_models_raw = (os.getenv("LLM_MEMORY_MODELS") or "").strip()
        if memory_models_raw:
            memory_pool = _parse_model_list_env(
                memory_models_raw,
                default_timeout=request_timeout,
                temperature=0.0,
            )
        else:
            memory_pool = [
                c.model_copy(update={"temperature": 0.0}) for c in chat_pool
            ]

        return RouterConfig(
            roulette_enabled=True,
            strategy=strategy_raw,
            providers=providers,
            pools={"chat": chat_pool, "memory": memory_pool},
            request_timeout_seconds=request_timeout,
            total_timeout_seconds=total_timeout,
            key_cooldown_seconds=key_cooldown,
            quota_cooldown_seconds=quota_cooldown,
            model_cooldown_seconds=model_cooldown,
            max_total_attempts=max_total_attempts,
            max_keys_per_model=max_keys_per_model,
        )

    # 5. Legacy fallback (no roulette config present)
    legacy_model = _get_legacy_gemini_model()
    legacy_keys = _resolve_env_keys(
        "google",
        "GOOGLE_API_KEYS",
        "GOOGLE_API_KEY",
        extra_fallback_envs=("GEMINI_API_KEY",),
    )
    legacy_providers = {"google": legacy_keys} if legacy_keys else {}
    return RouterConfig(
        roulette_enabled=False,
        strategy="priority",
        providers=legacy_providers,
        pools={
            "chat": [
                ModelCandidateConfig(
                    id=f"google-{legacy_model}",
                    provider="google",
                    model=legacy_model,
                    timeout_seconds=request_timeout,
                )
            ],
            "memory": [
                ModelCandidateConfig(
                    id=f"google-{legacy_model}-mem",
                    provider="google",
                    model=legacy_model,
                    temperature=0.0,
                    timeout_seconds=request_timeout,
                )
            ],
        },
        request_timeout_seconds=request_timeout,
        total_timeout_seconds=total_timeout,
        key_cooldown_seconds=key_cooldown,
        quota_cooldown_seconds=quota_cooldown,
        model_cooldown_seconds=model_cooldown,
        max_total_attempts=max_total_attempts,
        max_keys_per_model=max_keys_per_model,
    )
