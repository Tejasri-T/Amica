"""RoutedChatModel(BaseChatModel) with failover, deadlines, streaming safety, and structured output."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import random
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import BaseTool
from pydantic import ConfigDict, PrivateAttr

from .errors import ErrorCategory, classify_error
from .registry import AttemptTarget, LLMRouterRegistry

logger = logging.getLogger("amica.llm_router.model")

_ACTIVE_CHILD_CONFIG: contextvars.ContextVar[Optional[RunnableConfig]] = (
    contextvars.ContextVar("amica_llm_router_child_config", default=None)
)


def _extract_child_config(
    config: Optional[RunnableConfig],
    run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
) -> RunnableConfig:
    """Preserve tags/metadata/configurable while suppressing nested callback duplication."""
    child: RunnableConfig = {"callbacks": []}
    if config:
        if config.get("tags"):
            child["tags"] = list(config["tags"])
        if config.get("metadata"):
            child["metadata"] = dict(config["metadata"])
        if config.get("configurable"):
            child["configurable"] = dict(config["configurable"])
        if config.get("recursion_limit") is not None:
            child["recursion_limit"] = config["recursion_limit"]
        if config.get("max_concurrency") is not None:
            child["max_concurrency"] = config["max_concurrency"]
    if run_manager is not None:
        tags = getattr(run_manager, "tags", None)
        if tags and not child.get("tags"):
            child["tags"] = list(tags)
        metadata = getattr(run_manager, "metadata", None)
        if metadata and not child.get("metadata"):
            child["metadata"] = dict(metadata)
    return child


@contextlib.contextmanager
def _suppress_inherited_config_callbacks():
    """Clear callbacks in LangChain's contextvar config so concrete bindings do not re-emit events."""
    existing = var_child_runnable_config.get()
    if existing is None:
        yield
        return
    sanitized: RunnableConfig = {**existing, "callbacks": []}
    sanitized.pop("run_id", None)
    sanitized.pop("run_name", None)
    token = var_child_runnable_config.set(sanitized)
    try:
        yield
    finally:
        var_child_runnable_config.reset(token)


async def _invoke_concrete_model(
    model: Any,
    messages: list[BaseMessage],
    child_config: RunnableConfig,
    stop: Optional[list[str]],
    kwargs: dict[str, Any],
    timeout: Optional[float] = None,
) -> ChatResult:
    """Invoke a concrete model or RunnableBinding while suppressing duplicate callback emission."""
    with _suppress_inherited_config_callbacks():
        coro = model.ainvoke(messages, config=child_config, stop=stop, **kwargs)
        result = await (
            asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro
        )
    if isinstance(result, AIMessage):
        return ChatResult(generations=[ChatGeneration(message=result)])
    raise TypeError(f"Expected AIMessage from concrete model, got {type(result)!r}")


async def _stream_concrete_chunks(
    model: Any,
    messages: list[BaseMessage],
    child_config: RunnableConfig,
    stop: Optional[list[str]],
    kwargs: dict[str, Any],
) -> AsyncIterator[ChatGenerationChunk]:
    """Stream chunks from a concrete model or binding while suppressing duplicate callback emission."""
    stream_iter: Optional[AsyncIterator[Any]] = None
    try:
        with _suppress_inherited_config_callbacks():
            stream_iter = model.astream(
                messages, config=child_config, stop=stop, **kwargs
            )
        while True:
            with _suppress_inherited_config_callbacks():
                try:
                    raw_chunk = await anext(stream_iter)
                except StopAsyncIteration:
                    break
            yield (
                raw_chunk
                if isinstance(raw_chunk, ChatGenerationChunk)
                else ChatGenerationChunk(message=raw_chunk)
            )
    finally:
        if stream_iter is not None and hasattr(stream_iter, "aclose"):
            with contextlib.suppress(Exception), _suppress_inherited_config_callbacks():
                await stream_iter.aclose()


def _extract_chunk_text(content: Any) -> str:
    """Extract text from string or provider-specific list-of-blocks message content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif isinstance(part, str) and part:
                parts.append(part)
        return "".join(parts)
    return ""


def _chunk_has_meaningful_output(chunk: ChatGenerationChunk) -> bool:
    """Return True only if chunk contains non-empty text or tool-call data."""
    msg = chunk.message
    if _extract_chunk_text(getattr(msg, "content", None)):
        return True
    if getattr(msg, "tool_call_chunks", None):
        return True
    if getattr(msg, "tool_calls", None):
        return True
    return False


@dataclass
class _FailoverSession:
    """Tracks attempt budget, deadline, and error handling for a single routed invocation."""

    registry: LLMRouterRegistry
    pool_name: Literal["chat", "memory"]
    default_temperature: Optional[float]
    requires_tools: bool
    requires_structured_output: bool
    deadline: float = field(init=False)
    rr_start: int = field(init=False)
    max_attempts: int = field(init=False)
    excluded_pairs: set[tuple[str, str]] = field(default_factory=set)
    per_model_counts: dict[str, int] = field(default_factory=dict)
    last_error: Optional[BaseException] = None
    last_failed_provider: Optional[str] = None
    last_error_category: Optional[ErrorCategory] = None
    had_failure: bool = False
    attempts_used: int = 0

    def __post_init__(self) -> None:
        cfg = self.registry.config
        self.deadline = self.registry._clock() + cfg.total_timeout_seconds
        self.rr_start = self.registry.acquire_invocation_order(self.pool_name)
        self.max_attempts = cfg.max_total_attempts

    def _raise_deadline_exceeded(self) -> None:
        self.registry.record_invocation_failure()
        if isinstance(self.last_error, TimeoutError):
            raise self.last_error
        raise TimeoutError("LLM total invocation deadline exceeded") from self.last_error

    async def next_target(self) -> Optional[tuple[AttemptTarget, Any, float]]:
        """Select next eligible (target, concrete_client, attempt_timeout) or None if budget exhausted."""
        clock = self.registry._clock
        while self.attempts_used < self.max_attempts:
            remaining = self.deadline - clock()
            if remaining <= 0:
                self._raise_deadline_exceeded()

            target = self.registry.select_attempt(
                self.pool_name,
                requires_tools=self.requires_tools,
                requires_structured_output=self.requires_structured_output,
                excluded_pairs=self.excluded_pairs,
                per_model_counts=self.per_model_counts,
                rr_start_index=self.rr_start,
                last_failed_provider=self.last_failed_provider,
                last_error_category=self.last_error_category,
            )
            if target is None:
                self.registry.record_invocation_failure()
                if self.last_error is not None:
                    raise self.last_error
                raise RuntimeError(
                    f"No eligible LLM candidates available in pool '{self.pool_name}'"
                )

            self.excluded_pairs.add((target.candidate.id, target.key.key_id))
            self.per_model_counts[target.candidate.id] = (
                self.per_model_counts.get(target.candidate.id, 0) + 1
            )

            try:
                concrete = self.registry.get_or_create_client(
                    target,
                    default_temperature=self.default_temperature,
                )
            except ImportError:
                # Optional SDK missing; registry marked provider unavailable.
                continue

            if self.had_failure:
                self.registry.record_fallback()

            if target.is_safety_valve or target.needs_rate_limit_jitter:
                jitter = random.uniform(0.05, 0.25)
                if remaining > jitter:
                    await asyncio.sleep(jitter)
                remaining = self.deadline - clock()
                if remaining <= 0:
                    self._raise_deadline_exceeded()

            self.attempts_used += 1
            attempt_timeout = min(target.candidate.timeout_seconds, remaining)
            return target, concrete, attempt_timeout

        return None

    def record_failure_and_should_stop(
        self,
        target: AttemptTarget,
        exc: BaseException,
        *,
        context_label: str,
    ) -> bool:
        """Log sanitized failure, update registry health, and return True if fail-fast applies."""
        sanitized_msg = self.registry.sanitize_log_message(str(exc))
        classified = classify_error(target.candidate.provider, exc)
        logger.warning(
            "%s (pool=%s, candidate=%s, provider=%s, key=%s, category=%s): %s",
            context_label,
            self.pool_name,
            target.candidate.id,
            target.candidate.provider,
            target.key.key_id,
            classified.category.value,
            sanitized_msg,
        )
        self.registry.record_failure(target, classified)
        self.last_error = exc
        self.last_failed_provider = target.candidate.provider
        self.last_error_category = classified.category
        self.had_failure = True

        should_stop = (
            classified.category in (ErrorCategory.INVALID_REQUEST, ErrorCategory.UNKNOWN)
            or target.is_safety_valve
        )
        if should_stop:
            self.registry.record_invocation_failure()
        return should_stop

    def raise_exhausted(self) -> None:
        self.registry.record_invocation_failure()
        if self.last_error is not None:
            raise self.last_error
        raise RuntimeError(
            f"Exhausted max_total_attempts ({self.max_attempts}) in pool '{self.pool_name}'"
        )


class _RoutedStructuredOutputRunnable(Runnable[Any, Any]):
    """Runnable wrapper applying capability-aware failover to with_structured_output()."""

    def __init__(
        self,
        router: "RoutedChatModel",
        schema: Any,
        kwargs: dict[str, Any],
    ) -> None:
        self._router = router
        self._schema = schema
        self._kwargs = dict(kwargs)

    def invoke(
        self,
        input: Any,
        config: Optional[RunnableConfig] = None,
        **kwargs: Any,
    ) -> Any:
        raise NotImplementedError("RoutedChatModel is async-only; use ainvoke()")

    async def ainvoke(
        self,
        input: Any,
        config: Optional[RunnableConfig] = None,
        **kwargs: Any,
    ) -> Any:
        merged_kwargs = {**self._kwargs, **kwargs}
        if self._router._concrete_factory is not None:
            concrete = self._router._concrete_factory()
            structured = concrete.with_structured_output(self._schema, **merged_kwargs)
            return await structured.ainvoke(input, config=config)

        async def _execute(_target: AttemptTarget, concrete: Any, attempt_timeout: float) -> Any:
            structured = concrete.with_structured_output(self._schema, **merged_kwargs)
            return await asyncio.wait_for(
                structured.ainvoke(input, config=config),
                timeout=attempt_timeout,
            )

        return await self._router._run_with_failover(
            _execute,
            requires_tools=self._router._requires_tools,
            requires_structured_output=True,
        )


class RoutedChatModel(BaseChatModel):
    """Delegating BaseChatModel proxy providing key rotation, model fallback, and deadlines."""

    pool_name: Literal["chat", "memory"] = "chat"
    default_temperature: Optional[float] = None

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _registry: Optional[LLMRouterRegistry] = PrivateAttr(default=None)
    _concrete_factory: Optional[Callable[[], BaseChatModel]] = PrivateAttr(default=None)
    _bound_tools: list[Any] = PrivateAttr(default_factory=list)
    _bound_kwargs: dict[str, Any] = PrivateAttr(default_factory=dict)
    _requires_tools: bool = PrivateAttr(default=False)

    def __init__(
        self,
        *,
        registry: Optional[LLMRouterRegistry] = None,
        concrete_factory: Optional[Callable[[], BaseChatModel]] = None,
        bound_tools: Optional[Sequence[Any]] = None,
        bound_kwargs: Optional[dict[str, Any]] = None,
        requires_tools: bool = False,
        **data: Any,
    ) -> None:
        super().__init__(**data)
        self._registry = registry
        self._concrete_factory = concrete_factory
        self._bound_tools = list(bound_tools) if bound_tools else []
        self._bound_kwargs = dict(bound_kwargs) if bound_kwargs else {}
        self._requires_tools = requires_tools

    @property
    def _llm_type(self) -> str:
        return f"amica_routed_{self.pool_name}"

    def _get_registry(self) -> LLMRouterRegistry:
        if self._registry is not None:
            return self._registry
        from . import get_router_registry

        return get_router_registry()

    def _prepare_concrete_model(self, concrete: Any) -> Any:
        if self._bound_tools or self._bound_kwargs:
            return concrete.bind_tools(self._bound_tools, **self._bound_kwargs)
        return concrete

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: Optional[str] = None,
        **kwargs: Any,
    ) -> "RoutedChatModel":
        merged_kwargs = dict(self._bound_kwargs)
        merged_kwargs.update(kwargs)
        if tool_choice is not None:
            merged_kwargs["tool_choice"] = tool_choice
        tool_list = list(tools)
        return RoutedChatModel(
            pool_name=self.pool_name,
            default_temperature=self.default_temperature,
            registry=self._registry,
            concrete_factory=self._concrete_factory,
            bound_tools=tool_list,
            bound_kwargs=merged_kwargs,
            requires_tools=bool(tool_list) or self._requires_tools,
        )

    def with_structured_output(
        self,
        schema: dict[str, Any] | type,
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        return _RoutedStructuredOutputRunnable(
            router=self,
            schema=schema,
            kwargs=kwargs,
        )

    async def ainvoke(
        self,
        input: LanguageModelInput,
        config: Optional[RunnableConfig] = None,
        *,
        stop: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> AIMessage:
        token = _ACTIVE_CHILD_CONFIG.set(_extract_child_config(config))
        try:
            return await super().ainvoke(input, config=config, stop=stop, **kwargs)
        finally:
            _ACTIVE_CHILD_CONFIG.reset(token)

    async def astream(
        self,
        input: LanguageModelInput,
        config: Optional[RunnableConfig] = None,
        *,
        stop: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> AsyncIterator[AIMessageChunk]:
        token = _ACTIVE_CHILD_CONFIG.set(_extract_child_config(config))
        try:
            async for chunk in super().astream(input, config=config, stop=stop, **kwargs):
                yield chunk
        finally:
            _ACTIVE_CHILD_CONFIG.reset(token)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise NotImplementedError(
            "RoutedChatModel is async-only; use ainvoke() or astream()"
        )

    async def _run_with_failover(
        self,
        executor: Callable[[AttemptTarget, Any, float], Any],
        *,
        requires_tools: bool,
        requires_structured_output: bool,
    ) -> Any:
        registry = self._get_registry()
        session = _FailoverSession(
            registry=registry,
            pool_name=self.pool_name,
            default_temperature=self.default_temperature,
            requires_tools=requires_tools,
            requires_structured_output=requires_structured_output,
        )

        while (selected := await session.next_target()) is not None:
            target, concrete, attempt_timeout = selected
            try:
                result = await executor(target, concrete, attempt_timeout)
                registry.record_success(target, self.pool_name)
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if session.record_failure_and_should_stop(
                    target, exc, context_label="LLM attempt failed"
                ):
                    raise

        session.raise_exhausted()

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        child_config = _extract_child_config(_ACTIVE_CHILD_CONFIG.get(), run_manager)

        if self._concrete_factory is not None:
            model = self._prepare_concrete_model(self._concrete_factory())
            return await _invoke_concrete_model(model, messages, child_config, stop, kwargs)

        async def _execute(_target: AttemptTarget, concrete: Any, attempt_timeout: float) -> ChatResult:
            model = self._prepare_concrete_model(concrete)
            return await _invoke_concrete_model(
                model,
                messages,
                child_config,
                stop,
                kwargs,
                timeout=attempt_timeout,
            )

        return await self._run_with_failover(
            _execute,
            requires_tools=self._requires_tools,
            requires_structured_output=False,
        )

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        child_config = _extract_child_config(_ACTIVE_CHILD_CONFIG.get(), run_manager)

        if self._concrete_factory is not None:
            model = self._prepare_concrete_model(self._concrete_factory())
            async for gen_chunk in _stream_concrete_chunks(
                model, messages, child_config, stop, kwargs
            ):
                yield gen_chunk
            return

        registry = self._get_registry()
        session = _FailoverSession(
            registry=registry,
            pool_name=self.pool_name,
            default_temperature=self.default_temperature,
            requires_tools=self._requires_tools,
            requires_structured_output=False,
        )

        while (selected := await session.next_target()) is not None:
            target, concrete, attempt_timeout = selected
            model = self._prepare_concrete_model(concrete)
            emitted_output = False
            try:
                async with asyncio.timeout(attempt_timeout):
                    async for gen_chunk in _stream_concrete_chunks(
                        model, messages, child_config, stop, kwargs
                    ):
                        if _chunk_has_meaningful_output(gen_chunk):
                            emitted_output = True
                        yield gen_chunk

                registry.record_success(target, self.pool_name)
                return
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception as exc:
                if emitted_output:
                    logger.warning(
                        "LLM stream failed after emitting output (pool=%s, candidate=%s, key=%s): %s",
                        self.pool_name,
                        target.candidate.id,
                        target.key.key_id,
                        registry.sanitize_log_message(str(exc)),
                    )
                    registry.record_invocation_failure()
                    raise

                if session.record_failure_and_should_stop(
                    target, exc, context_label="LLM stream pre-output failure"
                ):
                    raise

        session.raise_exhausted()
