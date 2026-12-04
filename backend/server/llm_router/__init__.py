"""Amica LLM Router — Multi-key and multi-model fallback proxy."""

from __future__ import annotations

import threading
from typing import Optional

from .config import (
    KeyConfig,
    ModelCandidateConfig,
    RouterConfig,
    load_router_config,
)
from .errors import ClassifiedError, ErrorCategory, classify_error
from .model import RoutedChatModel
from .registry import LLMRouterRegistry

_registry_lock = threading.Lock()
_router_registry: Optional[LLMRouterRegistry] = None


def get_router_registry() -> LLMRouterRegistry:
    """Return the lazily initialized singleton LLMRouterRegistry."""
    global _router_registry
    with _registry_lock:
        if _router_registry is None:
            _router_registry = LLMRouterRegistry()
        return _router_registry


def reset_router_registry() -> None:
    """Clear the cached singleton registry (for deterministic testing)."""
    global _router_registry
    with _registry_lock:
        _router_registry = None


def get_routed_chat_llm(
    registry: Optional[LLMRouterRegistry] = None,
) -> RoutedChatModel:
    """Return a RoutedChatModel bound to the 'chat' candidate pool."""
    return RoutedChatModel(pool_name="chat", registry=registry)


def get_routed_memory_llm(
    registry: Optional[LLMRouterRegistry] = None,
) -> RoutedChatModel:
    """Return a RoutedChatModel bound to the 'memory' candidate pool (temperature=0)."""
    return RoutedChatModel(
        pool_name="memory",
        default_temperature=0.0,
        registry=registry,
    )


__all__ = [
    "ClassifiedError",
    "ErrorCategory",
    "KeyConfig",
    "LLMRouterRegistry",
    "ModelCandidateConfig",
    "RoutedChatModel",
    "RouterConfig",
    "classify_error",
    "get_routed_chat_llm",
    "get_routed_memory_llm",
    "get_router_registry",
    "reset_router_registry",
]
