"""
Milestone 0 Compatibility Spike & Comprehensive LLM Router Tests.
All tests use mocked provider models/clients with zero real network calls or credentials.
"""

from __future__ import annotations

import asyncio
import json
import logging
import operator
import os
import sys
import tempfile
import threading
import unittest
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, TypedDict
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    BaseCallbackHandler,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.load import dumpd
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import tool
from langchain_core.tracers.context import collect_runs
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from langmem import create_memory_manager
from pydantic import BaseModel, ConfigDict, PrivateAttr

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import memory_tools  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from llm_router import (  # noqa: E402
    ErrorCategory,
    KeyConfig,
    LLMRouterRegistry,
    ModelCandidateConfig,
    RoutedChatModel,
    RouterConfig,
    classify_error,
    get_routed_chat_llm,
    get_routed_memory_llm,
    get_router_registry,
    reset_router_registry,
)
from llm_router import config as router_config_mod  # noqa: E402


class _MockUserFact(BaseModel):
    category: Literal["preference", "fact"]
    key: str
    content: str
    confidence: Literal["high", "medium", "low"]


class _FakeProviderChatModel(BaseChatModel):
    """Concrete BaseChatModel fake verifying real LangChain/LangGraph/LangMem contracts."""

    model_name: str = "fake-model"
    model_config = ConfigDict(arbitrary_types_allowed=True)

    _response_message: Optional[AIMessage] = PrivateAttr(default=None)
    _stream_chunks: list[AIMessageChunk] = PrivateAttr(default_factory=list)
    _bound_calls: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    _structured_calls: list[dict[str, Any]] = PrivateAttr(default_factory=list)
    _seen_configs: list[Any] = PrivateAttr(default_factory=list)
    _ainvoke_fn: Any = PrivateAttr(default=None)
    _astream_fn: Any = PrivateAttr(default=None)

    def __init__(
        self,
        *,
        response_message: Optional[AIMessage] = None,
        stream_chunks: Optional[list[AIMessageChunk]] = None,
        bound_calls: Optional[list[dict[str, Any]]] = None,
        structured_calls: Optional[list[dict[str, Any]]] = None,
        seen_configs: Optional[list[Any]] = None,
        ainvoke_fn: Any = None,
        astream_fn: Any = None,
        **data: Any,
    ) -> None:
        super().__init__(**data)
        self._response_message = response_message
        self._stream_chunks = list(stream_chunks or [])
        self._bound_calls = bound_calls if bound_calls is not None else []
        self._structured_calls = structured_calls if structured_calls is not None else []
        self._seen_configs = seen_configs if seen_configs is not None else []
        self._ainvoke_fn = ainvoke_fn
        self._astream_fn = astream_fn

    @property
    def _llm_type(self) -> str:
        return "fake_provider"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = self._response_message or AIMessage(content="ok")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self._ainvoke_fn is not None:
            msg = await self._ainvoke_fn(messages, stop=stop, **kwargs)
            return ChatResult(generations=[ChatGeneration(message=msg)])
        msg = self._response_message or AIMessage(content="ok")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        if self._astream_fn is not None:
            async for item in self._astream_fn(messages, stop=stop, **kwargs):
                yield (
                    item
                    if isinstance(item, ChatGenerationChunk)
                    else ChatGenerationChunk(message=item)
                )
            return
        if self._stream_chunks:
            for chunk in self._stream_chunks:
                yield ChatGenerationChunk(message=chunk)
            return
        msg = self._response_message or AIMessage(content="ok")
        yield ChatGenerationChunk(message=AIMessageChunk(content=msg.content))

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        self._bound_calls.append(
            {
                "tools": list(tools),
                "tool_choice": tool_choice,
                "kwargs": dict(kwargs),
            }
        )
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        self._structured_calls.append({"schema": schema, "kwargs": dict(kwargs)})
        mock_runnable = MagicMock()

        async def _ainvoke(input_data: Any, config: Any = None, **kw: Any) -> Any:
            self._seen_configs.append(config)
            if self._ainvoke_fn is not None:
                return await self._ainvoke_fn(input_data, config=config, **kw)
            if isinstance(schema, type) and issubclass(schema, BaseModel):
                return schema(
                    category="preference",
                    key="favorite_drink",
                    content="User likes green tea",
                    confidence="high",
                )
            return {"ok": True}

        mock_runnable.ainvoke = _ainvoke
        return mock_runnable


class _BindingProviderChatModel(_FakeProviderChatModel):
    """Test provider chat model whose bind_tools returns a real RunnableBinding."""

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        self._bound_calls.append(
            {
                "tools": list(tools),
                "tool_choice": tool_choice,
                "kwargs": dict(kwargs),
            }
        )
        return self.bind(tools=list(tools), **kwargs)


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _FakeHTTPResponse:
    def __init__(self, status_code: int, headers: Optional[dict[str, str]] = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


class _FakeProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        code: Optional[int] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.response = (
            _FakeHTTPResponse(status_code=status_code or 500, headers=headers)
            if (status_code is not None or headers is not None)
            else None
        )


class _SpikeState(TypedDict):
    messages: Annotated[list[BaseMessage], operator.add]


@tool
def _spike_ping(target: str) -> str:
    """Ping a target."""
    return f"pong:{target}"


_ROUTER_ENV_KEYS = (
    "LLM_ROULETTE_CONFIG_PATH",
    "LLM_ROULETTE_CONFIG",
    "LLM_STRATEGY",
    "LLM_CHAT_MODELS",
    "LLM_MEMORY_MODELS",
    "GOOGLE_API_KEYS",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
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
    "LLM_REQUEST_TIMEOUT_SECONDS",
    "LLM_TOTAL_TIMEOUT_SECONDS",
    "LLM_KEY_COOLDOWN_SECONDS",
    "LLM_QUOTA_COOLDOWN_SECONDS",
    "LLM_MODEL_COOLDOWN_SECONDS",
    "LLM_MAX_TOTAL_ATTEMPTS",
    "LLM_MAX_KEYS_PER_MODEL",
    "GEMINI_MODEL",
)


class _CleanEnvMixin:
    def _save_and_clear_router_env(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ROUTER_ENV_KEYS}
        for k in _ROUTER_ENV_KEYS:
            os.environ.pop(k, None)
        reset_router_registry()
        agent._base_llm = None
        memory_tools._memory_llm = None

    def _restore_router_env(self) -> None:
        for k, v in getattr(self, "_saved_env", {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_router_registry()
        agent._base_llm = None
        memory_tools._memory_llm = None


# ---------------------------------------------------------------------------
# Milestone 0 — Compatibility Spike
# ---------------------------------------------------------------------------
class TestCompatibilitySpike(unittest.IsolatedAsyncioTestCase):
    async def test_1_base_chat_model_pydantic_copy_and_sync_generate_guard(self) -> None:
        fake = _FakeProviderChatModel()
        routed = RoutedChatModel(pool_name="chat", concrete_factory=lambda: fake)

        serialized = dumpd(routed)
        self.assertIsInstance(serialized, dict)

        copied = routed.model_copy(update={"pool_name": "memory"})
        self.assertEqual(copied.pool_name, "memory")

        with self.assertRaises(NotImplementedError):
            routed._generate([HumanMessage(content="hi")])

    async def test_2_bind_tools_forwards_tools_and_preserves_tool_calls(self) -> None:
        expected_tool_calls = [
            {"name": "_spike_ping", "args": {"target": "db"}, "id": "call_1", "type": "tool_call"}
        ]
        bound_calls: list[dict[str, Any]] = []
        fake = _FakeProviderChatModel(
            response_message=AIMessage(content="", tool_calls=expected_tool_calls),
            bound_calls=bound_calls,
        )
        routed = RoutedChatModel(pool_name="chat", concrete_factory=lambda: fake)
        bound = routed.bind_tools([_spike_ping], tool_choice="any")

        self.assertIsInstance(bound, RoutedChatModel)
        self.assertTrue(bound._requires_tools)
        self.assertFalse(routed._requires_tools)

        result = await bound.ainvoke([HumanMessage(content="ping db")])
        self.assertIsInstance(result, AIMessage)
        self.assertEqual(result.tool_calls, expected_tool_calls)
        self.assertEqual(len(bound_calls), 1)
        self.assertEqual(bound_calls[0]["tool_choice"], "any")
        self.assertEqual(len(bound_calls[0]["tools"]), 1)

    async def test_3_langgraph_astream_events_v2_no_duplicate_or_dropped_chunks(self) -> None:
        chunks = [
            AIMessageChunk(content="Hello "),
            AIMessageChunk(content="world"),
            AIMessageChunk(content="!"),
        ]
        fake = _FakeProviderChatModel(stream_chunks=chunks)
        routed = RoutedChatModel(pool_name="chat", concrete_factory=lambda: fake)

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        streamed_texts: list[str] = []
        end_messages: list[Any] = []
        async for event in graph.astream_events(
            {"messages": [HumanMessage(content="hi")]},
            version="v2",
        ):
            kind = event.get("event")
            if kind == "on_chat_model_stream":
                chunk = event.get("data", {}).get("chunk")
                if chunk is not None and chunk.content:
                    streamed_texts.append(chunk.content)
            elif kind == "on_chat_model_end":
                end_messages.append(event.get("data", {}).get("output"))

        self.assertEqual(streamed_texts, ["Hello ", "world", "!"])
        self.assertEqual(len(end_messages), 1)
        self.assertEqual(end_messages[0].content, "Hello world!")

    async def test_3b_langgraph_astream_events_v2_with_bind_tools_runnable_binding_no_duplicates(
        self,
    ) -> None:
        chunks = [
            AIMessageChunk(content="That makes "),
            AIMessageChunk(content="my heart "),
            AIMessageChunk(content="happy!"),
        ]
        cfg = RouterConfig(
            roulette_enabled=True,
            providers={
                "google": [KeyConfig(key_id="google#1", provider="google", secret="g-1")]
            },
            pools={
                "chat": [
                    ModelCandidateConfig(
                        id="gemini-flash",
                        provider="google",
                        model="gemini-2.5-flash",
                        timeout_seconds=5.0,
                    )
                ],
                "memory": [],
            },
        )
        fake = _BindingProviderChatModel(stream_chunks=chunks)
        registry = LLMRouterRegistry(
            cfg,
            client_factory=lambda cand, key, t, temp: fake,
        )
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        streamed_texts: list[str] = []
        end_messages: list[Any] = []
        async for event in graph.astream_events(
            {"messages": [HumanMessage(content="hi")]},
            version="v2",
        ):
            kind = event.get("event")
            if kind == "on_chat_model_stream":
                chunk = event.get("data", {}).get("chunk")
                if chunk is not None and chunk.content:
                    streamed_texts.append(chunk.content)
            elif kind == "on_chat_model_end":
                end_messages.append(event.get("data", {}).get("output"))

        self.assertEqual(streamed_texts, ["That makes ", "my heart ", "happy!"])
        self.assertEqual(len(end_messages), 1)
        self.assertEqual(end_messages[0].content, "That makes my heart happy!")

    async def test_4_langmem_and_with_structured_output_delegation(self) -> None:
        structured_calls: list[dict[str, Any]] = []
        seen_configs: list[Any] = []
        tool_calls = [
            {
                "name": "_MockUserFact",
                "args": {
                    "category": "preference",
                    "key": "favorite_tea",
                    "content": "User loves oolong tea",
                    "confidence": "high",
                },
                "id": "call_fact_1",
                "type": "tool_call",
            }
        ]
        fake = _FakeProviderChatModel(
            response_message=AIMessage(content="", tool_calls=tool_calls),
            structured_calls=structured_calls,
            seen_configs=seen_configs,
        )
        routed = RoutedChatModel(pool_name="memory", concrete_factory=lambda: fake)

        structured_runnable = routed.with_structured_output(_MockUserFact, method="function_calling")
        parsed = await structured_runnable.ainvoke(
            [HumanMessage(content="I like green tea")],
            config={"tags": ["spike-tag"], "metadata": {"trace": "abc"}},
        )
        self.assertIsInstance(parsed, _MockUserFact)
        self.assertEqual(len(structured_calls), 1)
        self.assertEqual(structured_calls[0]["kwargs"].get("method"), "function_calling")
        self.assertEqual(seen_configs[0]["tags"], ["spike-tag"])

        manager = create_memory_manager(
            routed,
            schemas=[_MockUserFact],
            enable_inserts=True,
            enable_updates=True,
            enable_deletes=False,
        )
        extracted = await manager.ainvoke(
            {"messages": [{"role": "user", "content": "I love oolong tea"}]}
        )
        self.assertEqual(len(extracted), 1)
        self.assertIsInstance(extracted[0].content, _MockUserFact)
        self.assertEqual(extracted[0].content.key, "favorite_tea")


# ---------------------------------------------------------------------------
# Milestone 1 — Configuration, Secret Protection & Reload
# ---------------------------------------------------------------------------
class TestConfigAndReload(_CleanEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._save_and_clear_router_env()

    def tearDown(self) -> None:
        self._restore_router_env()

    def test_legacy_fallback_when_no_roulette_config(self) -> None:
        os.environ["GEMINI_MODEL"] = "gemini-legacy-test"
        os.environ["GOOGLE_API_KEY"] = "secret_legacy_123"
        cfg = router_config_mod.load_router_config()
        self.assertFalse(cfg.roulette_enabled)
        self.assertEqual(cfg.pools["chat"][0].model, "gemini-legacy-test")
        self.assertEqual(len(cfg.providers["google"]), 1)

    def test_env_multi_key_dedupe_and_model_parsing(self) -> None:
        os.environ["LLM_STRATEGY"] = "round_robin"
        os.environ["GOOGLE_API_KEYS"] = "secret_g1, secret_g2, secret_g1"
        os.environ["OPENAI_API_KEY"] = "secret_o1"
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash:latest,openai:gpt-4o-mini"

        cfg = router_config_mod.load_router_config()
        self.assertTrue(cfg.roulette_enabled)
        self.assertEqual(cfg.strategy, "round_robin")
        self.assertEqual([k.secret for k in cfg.providers["google"]], ["secret_g1", "secret_g2"])
        self.assertEqual([k.secret for k in cfg.providers["openai"]], ["secret_o1"])
        self.assertEqual(cfg.pools["chat"][0].provider, "google")
        self.assertEqual(cfg.pools["chat"][0].model, "gemini-2.5-flash:latest")
        # Memory pool defaults to chat pool with temperature=0
        self.assertEqual(len(cfg.pools["memory"]), 2)
        self.assertEqual(cfg.pools["memory"][0].temperature, 0.0)

    def test_precedence_path_over_inline_over_anchored_over_env(self) -> None:
        os.environ["LLM_CHAT_MODELS"] = "openai:gpt-env"
        os.environ["OPENAI_API_KEYS"] = "secret_env"
        os.environ["LLM_ROULETTE_CONFIG"] = json.dumps(
            {
                "strategy": "priority",
                "providers": {"google": {"keys": [{"env": "K_INLINE"}]}},
                "pools": {"chat": [{"id": "inline-m", "provider": "google", "model": "m-inline"}]},
            }
        )
        os.environ["K_INLINE"] = "secret_inline_xyz"

        with tempfile.TemporaryDirectory() as tmpdir:
            anchored = Path(tmpdir) / "anchored.json"
            anchored.write_text(
                json.dumps(
                    {
                        "strategy": "priority",
                        "providers": {"google": {"keys": [{"env": "K_INLINE"}]}},
                        "pools": {"chat": [{"id": "anch-m", "provider": "google", "model": "m-anchored"}]},
                    }
                ),
                encoding="utf-8",
            )
            explicit = Path(tmpdir) / "explicit.json"
            explicit.write_text(
                json.dumps(
                    {
                        "strategy": "round_robin",
                        "providers": {
                            "google": {
                                "keys": [
                                    {"env": "K_EXP_1", "quota_group": "gcp_a"},
                                    {"env": "K_EXP_2", "quota_group": "gcp_a"},
                                    {"env": "K_MISSING"},
                                ]
                            }
                        },
                        "pools": {"chat": [{"id": "exp-m", "provider": "google", "model": "m-explicit"}]},
                    }
                ),
                encoding="utf-8",
            )
            os.environ["K_EXP_1"] = "secret_exp_1"
            os.environ["K_EXP_2"] = "secret_exp_2"

            with patch.object(router_config_mod, "_anchored_default_config_path", return_value=anchored):
                # 1. Explicit path wins over inline and anchored
                os.environ["LLM_ROULETTE_CONFIG_PATH"] = str(explicit)
                cfg1 = router_config_mod.load_router_config()
                self.assertEqual(cfg1.pools["chat"][0].model, "m-explicit")
                self.assertEqual(cfg1.providers["google"][0].quota_group, "gcp_a")
                # Missing K_MISSING was skipped cleanly
                self.assertEqual(len(cfg1.providers["google"]), 2)

                # 2. Inline wins over anchored & env
                os.environ.pop("LLM_ROULETTE_CONFIG_PATH", None)
                cfg2 = router_config_mod.load_router_config()
                self.assertEqual(cfg2.pools["chat"][0].model, "m-inline")

                # 3. Anchored wins over env
                os.environ.pop("LLM_ROULETTE_CONFIG", None)
                cfg3 = router_config_mod.load_router_config()
                self.assertEqual(cfg3.pools["chat"][0].model, "m-anchored")

    def test_secret_excluded_from_repr_str_and_serialization(self) -> None:
        secret_val = "AIzaSuperSecretValue987654321"
        kc = KeyConfig(key_id="google#1", provider="google", secret=secret_val)
        cfg = RouterConfig(
            roulette_enabled=True,
            providers={"google": [kc]},
            pools={"chat": [ModelCandidateConfig(id="g1", provider="google", model="gemini-2.5-flash")]},
        )

        self.assertNotIn(secret_val, repr(kc))
        self.assertNotIn(secret_val, str(kc))
        self.assertNotIn(secret_val, json.dumps(kc.model_dump()))
        self.assertNotIn(secret_val, kc.model_dump_json())
        self.assertNotIn(secret_val, repr(cfg))
        self.assertNotIn(secret_val, cfg.model_dump_json())

    def test_validation_rejects_invalid_config(self) -> None:
        os.environ["LLM_STRATEGY"] = "invalid_algo"
        with self.assertRaises(ValueError):
            router_config_mod.load_router_config()

        os.environ.pop("LLM_STRATEGY", None)
        os.environ["LLM_CHAT_MODELS"] = "missingcolon"
        with self.assertRaises(ValueError):
            router_config_mod.load_router_config()

        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash"
        os.environ["LLM_TOTAL_TIMEOUT_SECONDS"] = "-5"
        with self.assertRaises(ValueError):
            router_config_mod.load_router_config()

    def test_reload_config_identity_preservation_and_invalid_abort(self) -> None:
        clock = _FakeClock(100.0)
        k1 = KeyConfig(key_id="google#1", provider="google", secret="sec_1", quota_group="proj_a")
        k2 = KeyConfig(key_id="google#2", provider="google", secret="sec_2", quota_group="proj_b")
        m1 = ModelCandidateConfig(id="m1", provider="google", model="gemini-2.5-flash")
        m2 = ModelCandidateConfig(id="m2", provider="google", model="gemini-2.5-flash-lite")

        cfg1 = RouterConfig(
            roulette_enabled=True,
            providers={"google": [k1, k2]},
            pools={"chat": [m1, m2], "memory": []},
        )
        registry = LLMRouterRegistry(cfg1, clock=clock, client_factory=lambda *a: object())

        # Populate client cache & mutate health states:
        # 1) t1 = (m1, google#1) fails 401 -> google#1 disabled_invalid, t1 evicted
        t1 = registry.select_attempt("chat")
        assert t1 is not None
        registry.get_or_create_client(t1)
        registry.record_failure(
            t1,
            classify_error("google", _FakeProviderError("API_KEY_INVALID", status_code=401)),
        )
        # 2) t2 = (m1, google#2) fails 503 -> m1 cooled down
        t2 = registry.select_attempt("chat")
        assert t2 is not None
        self.assertEqual(t2.candidate.id, "m1")
        registry.get_or_create_client(t2)
        registry.record_failure(
            t2,
            classify_error("google", _FakeProviderError("overloaded", status_code=503)),
        )
        # 3) t3 = (m2, google#2) fails 503 -> m2 cooled down too
        t3 = registry.select_attempt("chat")
        assert t3 is not None
        self.assertEqual(t3.candidate.id, "m2")
        registry.get_or_create_client(t3)
        registry.record_failure(
            t3,
            classify_error("google", _FakeProviderError("overloaded", status_code=503)),
        )
        self.assertEqual(len(registry._client_cache), 2)  # t1 evicted on 401, t2 & t3 cached

        # Invalid reload via env must abort without changing active state
        os.environ["LLM_STRATEGY"] = "bogus"
        with self.assertRaises(ValueError):
            registry.reload_config()
        self.assertEqual(registry._keys_by_provider["google"][0].status, "disabled_invalid")

        # Reload: k1 secret changed -> resets to healthy; k2 unchanged -> remains healthy;
        # m1 model changed -> cooldown resets; m2 unchanged -> cooldown preserved!
        k1_rotated = KeyConfig(key_id="google#1", provider="google", secret="sec_1_NEW", quota_group="proj_a")
        m1_changed = ModelCandidateConfig(id="m1", provider="google", model="gemini-2.5-pro")
        cfg2 = RouterConfig(
            roulette_enabled=True,
            providers={"google": [k1_rotated, k2]},
            pools={"chat": [m1_changed, m2], "memory": []},
        )
        registry.reload_config(cfg2)
        self.assertEqual(registry._keys_by_provider["google"][0].status, "healthy")
        self.assertGreater(registry._models_by_pool["chat"][1].cooldown_until, 100.0)
        # m1 model changed, so its cooldown was NOT preserved
        self.assertEqual(registry._models_by_pool["chat"][0].cooldown_until, 0.0)


# ---------------------------------------------------------------------------
# Milestone 1 — Error Classification
# ---------------------------------------------------------------------------
class TestErrorClassification(unittest.TestCase):
    def test_error_categories(self) -> None:
        # 429 RPM rate limit with Retry-After
        c1 = classify_error(
            "openai",
            _FakeProviderError("Rate limit exceeded", status_code=429, headers={"Retry-After": "12"}),
        )
        self.assertEqual(c1.category, ErrorCategory.RATE_LIMIT)
        self.assertEqual(c1.retry_after_seconds, 12.0)
        self.assertFalse(c1.shared_quota_scope)

        # 429 shared org scope
        c1_org = classify_error(
            "openai",
            _FakeProviderError("Rate limit reached for organization org_abc", status_code=429),
        )
        self.assertEqual(c1_org.category, ErrorCategory.RATE_LIMIT)
        self.assertTrue(c1_org.shared_quota_scope)

        # 429 quota exhaustion
        c2 = classify_error(
            "google",
            _FakeProviderError("You exceeded your current quota, please check billing", code=429),
        )
        self.assertEqual(c2.category, ErrorCategory.QUOTA_EXHAUSTED)
        self.assertTrue(c2.shared_quota_scope)

        # 401 auth
        c3 = classify_error("google", _FakeProviderError("API_KEY_INVALID", code=401))
        self.assertEqual(c3.category, ErrorCategory.AUTHENTICATION)

        # 403 permission vs 403 invalid key
        c4 = classify_error("anthropic", _FakeProviderError("Region not supported", status_code=403))
        self.assertEqual(c4.category, ErrorCategory.PERMISSION)
        c4_revoked = classify_error(
            "google", _FakeProviderError("API key expired or revoked", status_code=403)
        )
        self.assertEqual(c4_revoked.category, ErrorCategory.AUTHENTICATION)

        # 503 / 529 overloaded
        c5 = classify_error("anthropic", _FakeProviderError("Overloaded", status_code=529))
        self.assertEqual(c5.category, ErrorCategory.MODEL_OVERLOADED)

        # Timeout
        c6 = classify_error("groq", asyncio.TimeoutError())
        self.assertEqual(c6.category, ErrorCategory.TIMEOUT)

        # 400 invalid request
        c7 = classify_error("openai", _FakeProviderError("Bad tool schema", status_code=400))
        self.assertEqual(c7.category, ErrorCategory.INVALID_REQUEST)

        # Unknown
        c8 = classify_error("google", ValueError("unexpected local serialization failure"))
        self.assertEqual(c8.category, ErrorCategory.UNKNOWN)

        # Nested __cause__ extraction
        inner = _FakeProviderError("upstream overloaded", status_code=503)
        outer = RuntimeError("wrapper")
        outer.__cause__ = inner
        c_nested = classify_error("openai", outer)
        self.assertEqual(c_nested.category, ErrorCategory.MODEL_OVERLOADED)


# ---------------------------------------------------------------------------
# Milestone 1 — Key Rotation, Quota Groups, Fallback, Safety Valve, Deadlines
# ---------------------------------------------------------------------------
class TestKeyAndModelRouting(unittest.IsolatedAsyncioTestCase):
    def _build_registry_and_models(
        self,
        *,
        strategy: Literal["priority", "round_robin"] = "priority",
        clock: Optional[_FakeClock] = None,
        total_timeout: float = 45.0,
        max_total_attempts: int = 6,
        max_keys_per_model: int = 2,
    ) -> tuple[LLMRouterRegistry, dict[tuple[str, str], _FakeProviderChatModel], _FakeClock]:
        clk = clock or _FakeClock(1000.0)
        models_map: dict[tuple[str, str], _FakeProviderChatModel] = {}

        def _factory(cand: ModelCandidateConfig, key: KeyConfig, timeout: float, temp: Optional[float]):
            return models_map[(cand.id, key.key_id)]

        cfg = RouterConfig(
            roulette_enabled=True,
            strategy=strategy,
            total_timeout_seconds=total_timeout,
            key_cooldown_seconds=60.0,
            quota_cooldown_seconds=3600.0,
            model_cooldown_seconds=45.0,
            max_total_attempts=max_total_attempts,
            max_keys_per_model=max_keys_per_model,
            providers={
                "google": [
                    KeyConfig(key_id="google#1", provider="google", secret="g_sec_1", quota_group="proj_a"),
                    KeyConfig(key_id="google#2", provider="google", secret="g_sec_2", quota_group="proj_a"),
                    KeyConfig(key_id="google#3", provider="google", secret="g_sec_3", quota_group="proj_b"),
                ],
                "openai": [
                    KeyConfig(key_id="openai#1", provider="openai", secret="o_sec_1"),
                ],
            },
            pools={
                "chat": [
                    ModelCandidateConfig(
                        id="gemini-flash",
                        provider="google",
                        model="gemini-2.5-flash",
                        supports_tools=True,
                        supports_structured_output=True,
                    ),
                    ModelCandidateConfig(
                        id="gpt-mini",
                        provider="openai",
                        model="gpt-4o-mini",
                        supports_tools=False,
                        supports_structured_output=True,
                    ),
                ],
                "memory": [
                    ModelCandidateConfig(
                        id="gemini-mem",
                        provider="google",
                        model="gemini-2.5-flash-lite",
                        temperature=0.0,
                        supports_tools=True,
                        supports_structured_output=False,
                    ),
                    ModelCandidateConfig(
                        id="gpt-mem",
                        provider="openai",
                        model="gpt-4o-mini",
                        temperature=0.0,
                        supports_tools=True,
                        supports_structured_output=True,
                    ),
                ],
            },
        )
        registry = LLMRouterRegistry(cfg, clock=clk, client_factory=_factory)
        return registry, models_map, clk

    async def test_429_rotates_key_without_cooling_sibling_quota_group(self) -> None:
        registry, models, clk = self._build_registry_and_models()

        async def _fail_429(*args, **kwargs):
            raise _FakeProviderError("Rate limit exceeded", status_code=429)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_429)
        models[("gemini-flash", "google#2")] = _FakeProviderChatModel(
            response_message=AIMessage(content="ok from google#2")
        )
        models[("gemini-flash", "google#3")] = _FakeProviderChatModel(
            response_message=AIMessage(content="ok from google#3")
        )

        routed = get_routed_chat_llm(registry=registry)
        with patch("llm_router.model.asyncio.sleep", return_value=None):
            res = await routed.ainvoke([HumanMessage(content="hi")])

        self.assertEqual(res.content, "ok from google#2")
        snap = registry.get_status_snapshot()
        g_states = {p["label"]: p for p in snap["providers"]["google"]}
        self.assertEqual(g_states["google#1"]["status"], "cooling_down")
        # Sibling key in SAME quota_group remains healthy on plain 429
        self.assertEqual(g_states["google#2"]["status"], "healthy")
        self.assertEqual(snap["counters"]["fallback_count"], 1)

        # Advance clock past key_cooldown_seconds -> google#1 recovers automatically
        clk.advance(61.0)
        snap_after = registry.get_status_snapshot()
        g_after = {p["label"]: p for p in snap_after["providers"]["google"]}
        self.assertEqual(g_after["google#1"]["status"], "healthy")

    async def test_quota_exhausted_cools_entire_quota_group_and_switches_to_other_group(self) -> None:
        registry, models, _ = self._build_registry_and_models()

        async def _fail_quota(*args, **kwargs):
            raise _FakeProviderError("You exceeded your current quota", status_code=429)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_quota)
        models[("gemini-flash", "google#2")] = _FakeProviderChatModel(
            response_message=AIMessage(content="should not be picked; same proj_a")
        )
        models[("gemini-flash", "google#3")] = _FakeProviderChatModel(
            response_message=AIMessage(content="ok from proj_b")
        )

        routed = get_routed_chat_llm(registry=registry)
        res = await routed.ainvoke([HumanMessage(content="hi")])
        self.assertEqual(res.content, "ok from proj_b")

        # Subsequent call goes straight to google#3 (skipping google#1 and google#2 in cooled proj_a)
        target = registry.select_attempt("chat")
        assert target is not None
        self.assertEqual(target.key.key_id, "google#3")

    async def test_401_disables_key_and_evicts_client_all_disabled_skipped_by_safety_valve(self) -> None:
        registry, models, _ = self._build_registry_and_models()

        async def _fail_401(*args, **kwargs):
            raise _FakeProviderError("API_KEY_INVALID", status_code=401)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_401)
        models[("gemini-flash", "google#2")] = _FakeProviderChatModel(ainvoke_fn=_fail_401)
        models[("gemini-flash", "google#3")] = _FakeProviderChatModel(ainvoke_fn=_fail_401)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="ok from openai")
        )

        routed = get_routed_chat_llm(registry=registry)
        res = await routed.ainvoke([HumanMessage(content="hi")])
        self.assertEqual(res.content, "ok from openai")

        # Google#1 and Google#2 tried (max_keys_per_model=2) -> both disabled_invalid
        # Mark Google#3 disabled_invalid too and verify safety valve skips google entirely
        t3 = registry.select_attempt("chat")
        assert t3 is not None
        self.assertEqual(t3.key.key_id, "google#3")
        registry.record_failure(t3, classify_error("google", _FakeProviderError("API_KEY_INVALID", status_code=401)))

        # Cool down openai#1 temporarily so safety valve triggers -> must pick openai#1, NEVER google
        t_o = registry.select_attempt("chat")
        assert t_o is not None
        registry.record_failure(t_o, classify_error("openai", _FakeProviderError("rate", status_code=429)))

        sv_target = registry.select_attempt("chat")
        assert sv_target is not None
        self.assertTrue(sv_target.is_safety_valve)
        self.assertEqual(sv_target.candidate.provider, "openai")

        # If openai#1 also becomes disabled_invalid, safety valve returns None
        registry.record_failure(sv_target, classify_error("openai", _FakeProviderError("invalid", status_code=401)))
        self.assertIsNone(registry.select_attempt("chat"))

    async def test_403_permission_cools_model_not_key_and_503_triggers_model_fallback(self) -> None:
        registry, models, _ = self._build_registry_and_models()

        async def _fail_403(*args, **kwargs):
            raise _FakeProviderError("Region restricted for this model", status_code=403)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_403)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="ok after 403")
        )

        routed = get_routed_chat_llm(registry=registry)
        res = await routed.ainvoke([HumanMessage(content="hi")])
        self.assertEqual(res.content, "ok after 403")

        snap = registry.get_status_snapshot()
        g_states = {p["label"]: p for p in snap["providers"]["google"]}
        # Key must NOT be disabled_invalid on 403 permission error
        self.assertEqual(g_states["google#1"]["status"], "healthy")
        chat_models = {m["id"]: m for m in snap["pools"]["chat"]}
        self.assertEqual(chat_models["gemini-flash"]["status"], "cooling_down")

    async def test_capability_filtering_tools_and_structured_output(self) -> None:
        registry, models, _ = self._build_registry_and_models()

        async def _fail_503(*args, **kwargs):
            raise _FakeProviderError("Service unavailable", status_code=503)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_503)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="should be skipped because supports_tools=False")
        )

        routed_with_tools = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])
        with self.assertRaises(_FakeProviderError):
            await routed_with_tools.ainvoke([HumanMessage(content="use tool")])

        # Structured output skips gemini-mem (supports_structured_output=False) and goes straight to gpt-mem
        models[("gemini-mem", "google#1")] = _FakeProviderChatModel()
        models[("gpt-mem", "openai#1")] = _FakeProviderChatModel()
        routed_mem = get_routed_memory_llm(registry=registry)
        structured = routed_mem.with_structured_output(_MockUserFact)
        parsed = await structured.ainvoke(
            [HumanMessage(content="I like green tea")],
            config={"tags": ["mem-tag"]},
        )
        self.assertIsInstance(parsed, _MockUserFact)
        self.assertEqual(len(models[("gemini-mem", "google#1")]._structured_calls), 0)
        self.assertEqual(len(models[("gpt-mem", "openai#1")]._structured_calls), 1)
        self.assertEqual(models[("gpt-mem", "openai#1")]._seen_configs[0]["tags"], ["mem-tag"])

    async def test_round_robin_advances_once_per_invocation_and_falls_back(self) -> None:
        registry, models, _ = self._build_registry_and_models(strategy="round_robin")
        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="from gemini")
        )
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="from gpt")
        )

        routed = get_routed_chat_llm(registry=registry)
        r1 = await routed.ainvoke([HumanMessage(content="1")])
        r2 = await routed.ainvoke([HumanMessage(content="2")])
        r3 = await routed.ainvoke([HumanMessage(content="3")])
        self.assertEqual([r1.content, r2.content, r3.content], ["from gemini", "from gpt", "from gemini"])

        # Now if next round-robin pick (gpt-mini) fails with 503, it falls back to gemini-flash
        async def _fail_503(*args, **kwargs):
            raise _FakeProviderError("busy", status_code=503)

        models[("gpt-mini", "openai#1")]._ainvoke_fn = _fail_503
        r4 = await routed.ainvoke([HumanMessage(content="4")])
        self.assertEqual(r4.content, "from gemini")

    async def test_fail_fast_invalid_request_and_unknown_and_total_deadline(self) -> None:
        registry, models, clk = self._build_registry_and_models(total_timeout=10.0)
        calls = {"gpt": 0}

        async def _fail_400(*args, **kwargs):
            raise _FakeProviderError("Invalid tool schema", status_code=400)

        async def _count_gpt(*args, **kwargs):
            calls["gpt"] += 1
            return AIMessage(content="gpt")

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_fail_400)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(ainvoke_fn=_count_gpt)

        routed = get_routed_chat_llm(registry=registry)
        with self.assertRaises(_FakeProviderError):
            await routed.ainvoke([HumanMessage(content="hi")])
        # Must NOT fall back to gpt-mini on INVALID_REQUEST
        self.assertEqual(calls["gpt"], 0)

        # Also verify UNKNOWN fails fast
        async def _fail_unknown(*args, **kwargs):
            raise RuntimeError("unexpected local bug")

        models[("gemini-flash", "google#1")]._ainvoke_fn = _fail_unknown
        with self.assertRaises(RuntimeError):
            await routed.ainvoke([HumanMessage(content="hi")])
        self.assertEqual(calls["gpt"], 0)

        # Total deadline exceeded during retries across fallback models
        async def _slow_503(*args, **kwargs):
            clk.advance(6.0)
            raise _FakeProviderError("busy", status_code=503)

        models[("gemini-flash", "google#1")]._ainvoke_fn = _slow_503
        models[("gpt-mini", "openai#1")]._ainvoke_fn = _slow_503
        with self.assertRaises(TimeoutError):
            await routed.ainvoke([HumanMessage(content="hi")])

    def test_missing_optional_sdk_skipped_cleanly(self) -> None:
        cfg = RouterConfig(
            roulette_enabled=True,
            providers={
                "groq": [KeyConfig(key_id="groq#1", provider="groq", secret="gsk_1")],
                "google": [KeyConfig(key_id="google#1", provider="google", secret="AIza_1")],
            },
            pools={
                "chat": [
                    ModelCandidateConfig(id="groq-llama", provider="groq", model="llama-3.3-70b-versatile"),
                    ModelCandidateConfig(id="gemini-flash", provider="google", model="gemini-2.5-flash"),
                ],
                "memory": [],
            },
        )
        registry = LLMRouterRegistry(cfg)
        # Note: langchain_groq is not installed in backend/myenv; attempting groq triggers ImportError
        t1 = registry.select_attempt("chat")
        assert t1 is not None
        self.assertEqual(t1.candidate.provider, "groq")
        with self.assertRaises(ImportError):
            registry.get_or_create_client(t1)

        # Subsequent selection skips groq cleanly and selects google
        t2 = registry.select_attempt("chat")
        assert t2 is not None
        self.assertEqual(t2.candidate.provider, "google")


# ---------------------------------------------------------------------------
# Milestone 1 — Streaming, Cancellation & Concurrency
# ---------------------------------------------------------------------------
class TestStreamingAndConcurrency(unittest.IsolatedAsyncioTestCase):
    def _make_registry(
        self,
        *,
        total_timeout: float = 45.0,
        cand_timeout: float = 25.0,
    ) -> tuple[LLMRouterRegistry, dict[tuple[str, str], _FakeProviderChatModel]]:
        models_map: dict[tuple[str, str], _FakeProviderChatModel] = {}
        cfg = RouterConfig(
            roulette_enabled=True,
            total_timeout_seconds=total_timeout,
            providers={
                "google": [KeyConfig(key_id="google#1", provider="google", secret="sec_g1")],
                "openai": [KeyConfig(key_id="openai#1", provider="openai", secret="sec_o1")],
            },
            pools={
                "chat": [
                    ModelCandidateConfig(
                        id="gemini-flash",
                        provider="google",
                        model="gemini-2.5-flash",
                        timeout_seconds=cand_timeout,
                    ),
                    ModelCandidateConfig(
                        id="gpt-mini",
                        provider="openai",
                        model="gpt-4o-mini",
                        timeout_seconds=cand_timeout,
                    ),
                ],
                "memory": [],
            },
        )
        registry = LLMRouterRegistry(
            cfg,
            client_factory=lambda cand, key, t, temp: models_map[(cand.id, key.key_id)],
        )
        return registry, models_map

    async def test_stream_pre_output_failure_falls_back_ignoring_empty_chunks(self) -> None:
        registry, models = self._make_registry()

        async def _pre_output_fail(*args, **kwargs):
            yield AIMessageChunk(content="")
            yield AIMessageChunk(content=[], response_metadata={"keepalive": True})
            raise _FakeProviderError("Service unavailable", status_code=503)

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(astream_fn=_pre_output_fail)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            stream_chunks=[AIMessageChunk(content="Hello "), AIMessageChunk(content="from GPT")]
        )

        routed = get_routed_chat_llm(registry=registry)
        collected: list[str] = []
        async for chunk in routed.astream([HumanMessage(content="hi")]):
            if chunk.content:
                collected.append(str(chunk.content))

        self.assertEqual("".join(collected), "Hello from GPT")
        self.assertEqual(registry.get_status_snapshot()["counters"]["fallback_count"], 1)

    async def test_stream_post_output_failure_propagates_without_splicing(self) -> None:
        registry, models = self._make_registry()
        fallback_called = {"flag": False}

        async def _mid_stream_fail(*args, **kwargs):
            yield AIMessageChunk(content="Partial ")
            raise _FakeProviderError("Connection dropped", status_code=503)

        async def _gpt_stream(*args, **kwargs):
            fallback_called["flag"] = True
            yield AIMessageChunk(content="Spliced")

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(astream_fn=_mid_stream_fail)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(astream_fn=_gpt_stream)

        routed = get_routed_chat_llm(registry=registry)
        collected: list[str] = []
        with self.assertRaises(_FakeProviderError):
            async for chunk in routed.astream([HumanMessage(content="hi")]):
                if chunk.content:
                    collected.append(str(chunk.content))

        self.assertEqual(collected, ["Partial "])
        self.assertFalse(fallback_called["flag"])
        self.assertEqual(registry.get_status_snapshot()["counters"]["failure_count"], 1)

    async def test_stream_mid_chunk_timeout_enforced(self) -> None:
        registry, models = self._make_registry(cand_timeout=0.25)

        async def _stalled_setup(*args, **kwargs):
            await asyncio.sleep(1.0)
            yield AIMessageChunk(content="too late")

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(astream_fn=_stalled_setup)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            stream_chunks=[AIMessageChunk(content="fast fallback")]
        )

        routed = get_routed_chat_llm(registry=registry)
        collected: list[str] = []
        async for chunk in routed.astream([HumanMessage(content="hi")]):
            if chunk.content:
                collected.append(str(chunk.content))

        self.assertEqual("".join(collected), "fast fallback")

    async def test_cancellation_propagates_with_zero_health_or_counter_mutations(self) -> None:
        registry, models = self._make_registry()

        async def _hang(*args, **kwargs):
            await asyncio.sleep(10)
            return AIMessage(content="never")

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_hang)
        models[("gpt-mini", "openai#1")] = _FakeProviderChatModel(
            response_message=AIMessage(content="should never run")
        )

        routed = get_routed_chat_llm(registry=registry)
        task = asyncio.create_task(routed.ainvoke([HumanMessage(content="hi")]))
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        snap = registry.get_status_snapshot()
        self.assertEqual(snap["counters"], {"success_count": 0, "failure_count": 0, "fallback_count": 0})
        self.assertEqual(snap["providers"]["google"][0]["status"], "healthy")
        self.assertEqual(snap["pools"]["chat"][0]["status"], "healthy")

    async def test_concurrent_async_invocations_and_thread_safe_registry(self) -> None:
        registry, models = self._make_registry()

        async def _ok(messages, **kwargs):
            await asyncio.sleep(0.01)
            return AIMessage(content="ok")

        models[("gemini-flash", "google#1")] = _FakeProviderChatModel(ainvoke_fn=_ok)
        routed = get_routed_chat_llm(registry=registry)

        results = await asyncio.gather(
            *[routed.ainvoke([HumanMessage(content=f"msg {i}")]) for i in range(12)]
        )
        self.assertEqual(len(results), 12)
        self.assertEqual(registry.get_status_snapshot()["counters"]["success_count"], 12)

        # Cross-thread concurrent snapshot / select calls
        errors: list[BaseException] = []

        def _worker():
            try:
                for _ in range(25):
                    registry.select_attempt("chat")
                    registry.get_status_snapshot()
                    registry.get_health_summary()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    async def test_concurrent_astream_and_graph_events_isolated_no_duplicates(self) -> None:
        registry, models = self._make_registry()

        async def _stream_by_prompt(messages, **kwargs):
            prompt_text = str(messages[-1].content)
            for part in (f"[{prompt_text}:1]", f"[{prompt_text}:2]"):
                await asyncio.sleep(0.005)
                yield AIMessageChunk(content=part)

        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(
            astream_fn=_stream_by_prompt
        )
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        sentinel_cfg = {"tags": ["outer-sentinel"], "callbacks": []}
        outer_token = var_child_runnable_config.set(sentinel_cfg)
        try:
            async def _run_graph(idx: int) -> tuple[list[str], Any]:
                tokens: list[str] = []
                async for ev in graph.astream_events(
                    {"messages": [HumanMessage(content=f"req-{idx}")]},
                    version="v2",
                ):
                    if ev.get("event") == "on_chat_model_stream":
                        chunk = ev.get("data", {}).get("chunk")
                        if chunk is not None and chunk.content:
                            tokens.append(str(chunk.content))
                return tokens, var_child_runnable_config.get()

            async def _run_direct(idx: int) -> tuple[list[str], Any]:
                tokens: list[str] = []
                async for chunk in routed.astream([HumanMessage(content=f"dir-{idx}")]):
                    if chunk.content:
                        tokens.append(str(chunk.content))
                return tokens, var_child_runnable_config.get()

            graph_results = await asyncio.gather(*[_run_graph(i) for i in range(6)])
            direct_results = await asyncio.gather(*[_run_direct(i) for i in range(6)])

            for idx, (tokens, restored_cfg) in enumerate(graph_results):
                self.assertEqual(tokens, [f"[req-{idx}:1]", f"[req-{idx}:2]"])
                self.assertIs(restored_cfg, sentinel_cfg)

            for idx, (tokens, restored_cfg) in enumerate(direct_results):
                self.assertEqual(tokens, [f"[dir-{idx}:1]", f"[dir-{idx}:2]"])
                self.assertIs(restored_cfg, sentinel_cfg)

            self.assertIs(var_child_runnable_config.get(), sentinel_cfg)
        finally:
            var_child_runnable_config.reset(outer_token)

    async def test_stream_cancellation_restores_context_and_preserves_health(self) -> None:
        registry, models = self._make_registry()
        started = asyncio.Event()
        closed = asyncio.Event()

        async def _slow_stream(*args, **kwargs):
            try:
                yield AIMessageChunk(content="first ")
                started.set()
                await asyncio.sleep(10)
                yield AIMessageChunk(content="never")
            finally:
                closed.set()

        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(astream_fn=_slow_stream)
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        sentinel_cfg = {"tags": ["cancel-sentinel"], "callbacks": []}
        outer_token = var_child_runnable_config.set(sentinel_cfg)
        try:
            collected: list[str] = []

            async def _consume() -> None:
                async for chunk in routed.astream([HumanMessage(content="hi")]):
                    if chunk.content:
                        collected.append(str(chunk.content))

            task = asyncio.create_task(_consume())
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            await asyncio.wait_for(closed.wait(), timeout=1.0)
            self.assertEqual(collected, ["first "])
            self.assertIs(var_child_runnable_config.get(), sentinel_cfg)

            snap = registry.get_status_snapshot()
            self.assertEqual(
                snap["counters"],
                {"success_count": 0, "failure_count": 0, "fallback_count": 0},
            )
            self.assertEqual(snap["providers"]["google"][0]["status"], "healthy")
            self.assertEqual(snap["pools"]["chat"][0]["status"], "healthy")
        finally:
            var_child_runnable_config.reset(outer_token)

    async def test_stream_exception_restores_var_child_runnable_config(self) -> None:
        registry, models = self._make_registry()

        async def _mid_error(*args, **kwargs):
            yield AIMessageChunk(content="chunk-1 ")
            raise _FakeProviderError("Stream broke mid-flight", status_code=503)

        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(astream_fn=_mid_error)
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        sentinel_cfg = {"tags": ["exception-sentinel"], "callbacks": []}
        outer_token = var_child_runnable_config.set(sentinel_cfg)
        try:
            streamed: list[str] = []
            with self.assertRaises(_FakeProviderError):
                async for ev in graph.astream_events(
                    {"messages": [HumanMessage(content="hi")]},
                    version="v2",
                ):
                    if ev.get("event") == "on_chat_model_stream":
                        chunk = ev.get("data", {}).get("chunk")
                        if chunk is not None and chunk.content:
                            streamed.append(str(chunk.content))

            self.assertEqual(streamed, ["chunk-1 "])
            self.assertIs(var_child_runnable_config.get(), sentinel_cfg)
        finally:
            var_child_runnable_config.reset(outer_token)

    async def test_tool_call_streaming_with_bind_tools_and_langgraph_loop(self) -> None:
        registry, models = self._make_registry()
        turn = {"count": 0}

        async def _tool_then_answer(messages, **kwargs):
            turn["count"] += 1
            if turn["count"] == 1:
                yield AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "_spike_ping",
                            "args": '{"target": "db"}',
                            "id": "call_ping_1",
                            "index": 0,
                        }
                    ],
                )
            else:
                yield AIMessageChunk(content="Checked ")
                yield AIMessageChunk(content="pong:db!")

        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(
            astream_fn=_tool_then_answer
        )
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _agent_node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        def _route(state: _SpikeState) -> str:
            last = state["messages"][-1]
            if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
                return "tools"
            return END

        builder = StateGraph(_SpikeState)
        builder.add_node("agent", _agent_node)
        builder.add_node("tools", ToolNode([_spike_ping]))
        builder.set_entry_point("agent")
        builder.add_conditional_edges("agent", _route, {"tools": "tools", END: END})
        builder.add_edge("tools", "agent")
        graph = builder.compile()

        streamed_text: list[str] = []
        end_outputs: list[Any] = []
        async for ev in graph.astream_events(
            {"messages": [HumanMessage(content="ping db")]},
            version="v2",
        ):
            kind = ev.get("event")
            if kind == "on_chat_model_stream":
                chunk = ev.get("data", {}).get("chunk")
                if chunk is None:
                    continue
                if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                    continue
                if chunk.content:
                    streamed_text.append(str(chunk.content))
            elif kind == "on_chat_model_end":
                end_outputs.append(ev.get("data", {}).get("output"))

        self.assertEqual(turn["count"], 2)
        self.assertEqual(streamed_text, ["Checked ", "pong:db!"])
        self.assertEqual(len(end_outputs), 2)
        self.assertEqual(end_outputs[0].tool_calls[0]["name"], "_spike_ping")
        self.assertEqual(end_outputs[1].content, "Checked pong:db!")

    async def test_stream_failover_with_bind_tools_runnable_binding_no_duplicates(self) -> None:
        registry, models = self._make_registry()

        async def _fail_before_output(*args, **kwargs):
            yield AIMessageChunk(content="")
            raise _FakeProviderError("Upstream overloaded", status_code=503)

        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(
            astream_fn=_fail_before_output
        )
        models[("gpt-mini", "openai#1")] = _BindingProviderChatModel(
            stream_chunks=[
                AIMessageChunk(content="Fallback "),
                AIMessageChunk(content="stream "),
                AIMessageChunk(content="ok"),
            ]
        )
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        streamed_text: list[str] = []
        async for ev in graph.astream_events(
            {"messages": [HumanMessage(content="hi")]},
            version="v2",
        ):
            if ev.get("event") == "on_chat_model_stream":
                chunk = ev.get("data", {}).get("chunk")
                if chunk is not None and chunk.content:
                    streamed_text.append(str(chunk.content))

        self.assertEqual(streamed_text, ["Fallback ", "stream ", "ok"])
        self.assertEqual(registry.get_status_snapshot()["counters"]["fallback_count"], 1)

    async def test_tracing_and_custom_callbacks_receive_canonical_events_once(self) -> None:
        class _RecordingHandler(BaseCallbackHandler):
            def __init__(self) -> None:
                self.starts: list[str] = []
                self.tokens: list[str] = []
                self.ends: list[str] = []

            def on_chat_model_start(self, serialized, messages, **kwargs) -> None:
                self.starts.append(str((serialized or {}).get("name") or ""))

            def on_llm_new_token(self, token, **kwargs) -> None:
                self.tokens.append(str(token))

            def on_llm_end(self, response, **kwargs) -> None:
                self.ends.append(response.generations[0][0].text)

        registry, models = self._make_registry()
        models[("gemini-flash", "google#1")] = _BindingProviderChatModel(
            stream_chunks=[AIMessageChunk(content="Trace "), AIMessageChunk(content="ok")]
        )
        routed = get_routed_chat_llm(registry=registry).bind_tools([_spike_ping])

        async def _node(state: _SpikeState) -> dict[str, Any]:
            res = await routed.ainvoke(state["messages"])
            return {"messages": [res]}

        builder = StateGraph(_SpikeState)
        builder.add_node("chat", _node)
        builder.set_entry_point("chat")
        builder.add_edge("chat", END)
        graph = builder.compile()

        handler = _RecordingHandler()
        with collect_runs() as cb:
            events = [
                ev
                async for ev in graph.astream_events(
                    {"messages": [HumanMessage(content="hi")]},
                    config={"callbacks": [handler], "tags": ["trace-check"]},
                    version="v2",
                )
            ]

        stream_events = [
            str(ev["data"]["chunk"].content)
            for ev in events
            if ev.get("event") == "on_chat_model_stream"
            and ev.get("data", {}).get("chunk") is not None
            and ev["data"]["chunk"].content
        ]
        self.assertEqual(stream_events, ["Trace ", "ok"])
        self.assertEqual(handler.starts, ["RoutedChatModel"])
        self.assertEqual(handler.tokens, ["Trace ", "ok", ""])
        self.assertEqual(handler.ends, ["Trace ok"])
        run_names = {r.name for r in cb.traced_runs}
        self.assertIn("RoutedChatModel", run_names)


# ---------------------------------------------------------------------------
# Milestone 2 & 3 — Amica Integration, Diagnostics & Security
# ---------------------------------------------------------------------------
class TestAmicaIntegrationAndSecurity(_CleanEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._save_and_clear_router_env()

    def tearDown(self) -> None:
        main.app.dependency_overrides.clear()
        try:
            main.clear_llm_router_preferences()
        except Exception:
            pass
        self._restore_router_env()

    def test_legacy_mode_preserves_chat_google_generative_ai(self) -> None:
        os.environ["GOOGLE_API_KEY"] = "AIzaLegacyTestKey"
        base_llm = agent.get_base_llm()
        mem_llm = memory_tools.get_memory_llm()
        self.assertIsInstance(base_llm, ChatGoogleGenerativeAI)
        self.assertIsInstance(mem_llm, ChatGoogleGenerativeAI)
        self.assertEqual(mem_llm.temperature, 0.0)

    def test_roulette_mode_returns_routed_chat_model(self) -> None:
        os.environ["GOOGLE_API_KEYS"] = "AIzaKeyOne,AIzaKeyTwo"
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash"
        base_llm = agent.get_base_llm()
        task_llm = agent.get_task_llm()
        mem_llm = memory_tools.get_memory_llm()

        self.assertIsInstance(base_llm, RoutedChatModel)
        self.assertIsInstance(task_llm, RoutedChatModel)
        self.assertTrue(task_llm._requires_tools)
        self.assertIsInstance(mem_llm, RoutedChatModel)
        self.assertEqual(mem_llm.pool_name, "memory")
        self.assertEqual(mem_llm.default_temperature, 0.0)

    def test_extract_text_content_cross_provider_shapes(self) -> None:
        self.assertEqual(agent.extract_text_content("plain"), "plain")
        self.assertEqual(
            agent.extract_text_content(
                [
                    {"type": "text", "text": "Hello "},
                    {"type": "tool_use", "id": "t1", "name": "x"},
                    {"type": "output_text", "text": "world"},
                    "!",
                ]
            ),
            "Hello world!",
        )

    def test_health_when_unconfigured_and_configured(self) -> None:
        with TestClient(main.app) as client:
            resp = client.get("/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["status"], "healthy")
            self.assertFalse(body["llm_ready"])
            self.assertEqual(body["healthy_chat_models"], 0)

        reset_router_registry()
        os.environ["GOOGLE_API_KEYS"] = "AIzaHealthyKey1"
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash"
        with TestClient(main.app) as client:
            resp = client.get("/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["llm_ready"])
            self.assertEqual(body["healthy_chat_models"], 1)

    def test_llm_status_auth_and_zero_secret_leakage(self) -> None:
        secret_1 = "AIzaUltraSecretAlpha123456"
        secret_2 = "sk-SecretBeta99998888"
        os.environ["GOOGLE_API_KEYS"] = secret_1
        os.environ["OPENAI_API_KEYS"] = secret_2
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash,openai:gpt-4o-mini"

        # Verify dependency is wired
        auth_called = {"user": None}

        def _fake_auth():
            auth_called["user"] = "alice"
            return "alice"

        main.app.dependency_overrides[main.get_current_user_id] = _fake_auth
        with TestClient(main.app) as client:
            resp = client.get("/llm/status")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(auth_called["user"], "alice")
            raw_text = resp.text
            self.assertNotIn(secret_1, raw_text)
            self.assertNotIn(secret_2, raw_text)
            self.assertNotIn(secret_1[-4:], raw_text)
            self.assertNotIn(secret_2[-4:], raw_text)
            self.assertNotIn("key_hash", raw_text)
            data = resp.json()
            self.assertEqual(data["strategy"], "priority")
            self.assertEqual(data["providers"]["google"][0]["label"], "google#1")

    def test_log_sanitization_redacts_secrets_in_amica_logs(self) -> None:
        secret = "AIzaSensitiveLeakCandidate777"
        cfg = RouterConfig(
            roulette_enabled=True,
            providers={"google": [KeyConfig(key_id="google#1", provider="google", secret=secret)]},
            pools={"chat": [ModelCandidateConfig(id="g1", provider="google", model="gemini-2.5-flash")]},
        )

        async def _boom(*args, **kwargs):
            raise RuntimeError(f"Upstream rejected key {secret} with error 400")

        registry = LLMRouterRegistry(
            cfg,
            client_factory=lambda *a: _FakeProviderChatModel(ainvoke_fn=_boom),
        )
        routed = get_routed_chat_llm(registry=registry)

        with self.assertLogs("amica.llm_router", level=logging.WARNING) as cm:
            with self.assertRaises(RuntimeError):
                asyncio.run(routed.ainvoke([HumanMessage(content="hi")]))

        joined_logs = "\n".join(cm.output)
        self.assertNotIn(secret, joined_logs)
        self.assertIn("[REDACTED]", joined_logs)

    def test_briefing_timeout_cancels_routed_llm_cleanly(self) -> None:
        os.environ["GOOGLE_API_KEYS"] = "AIzaBriefingKey1"
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash"

        async def _slow_briefing(*args, **kwargs):
            await asyncio.sleep(5.0)
            return AIMessage(content='{"summary": "hi", "suggestions": []}')

        reg = get_router_registry()
        reg._client_factory = lambda *a: _FakeProviderChatModel(ainvoke_fn=_slow_briefing)
        routed = agent.get_base_llm()
        self.assertIsInstance(routed, RoutedChatModel)

        async def _run():
            with patch.object(main, "BRIEFING_LLM_TIMEOUT_SECONDS", 0.05):
                with self.assertRaises(TimeoutError):
                    await main._generate_llm_briefing(
                        {"local_date": "2026-12-04", "timezone": "Asia/Kolkata"},
                        "",
                    )

        asyncio.run(_run())
        snap = reg.get_status_snapshot()
        self.assertEqual(snap["counters"]["failure_count"], 0)
        self.assertEqual(snap["providers"]["google"][0]["status"], "healthy")


# ---------------------------------------------------------------------------
# Phase 2 — Runtime HTTP Mutation Endpoints & Dynamic Transition
# ---------------------------------------------------------------------------
class TestPhase2RuntimeManagement(_CleanEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._save_and_clear_router_env()

    def tearDown(self) -> None:
        main.app.dependency_overrides.clear()
        try:
            main.clear_llm_router_preferences()
        except Exception:
            pass
        self._restore_router_env()

    def test_add_and_delete_runtime_keys_and_legacy_transition(self) -> None:
        os.environ["GOOGLE_API_KEY"] = "AIzaInitialLegacyKey"
        # Legacy mode active initially
        self.assertIsInstance(agent.get_base_llm(), ChatGoogleGenerativeAI)
        self.assertIsInstance(memory_tools.get_memory_llm(), ChatGoogleGenerativeAI)

        auth_calls: list[str] = []
        main.app.dependency_overrides[main.get_current_user_id] = lambda: (
            auth_calls.append("ok") or "alice"
        )

        new_secret = "AIzaRuntimeAddedSecret888"
        with TestClient(main.app) as client:
            add_resp = client.post(
                "/llm/keys",
                json={
                    "provider": "google",
                    "secret": new_secret,
                    "quota_group": "runtime_grp",
                },
            )
            self.assertEqual(add_resp.status_code, 201)
            self.assertNotIn(new_secret, add_resp.text)
            self.assertNotIn(new_secret[-4:], add_resp.text)
            self.assertNotIn("key_hash", add_resp.text)
            added = add_resp.json()["key"]
            self.assertEqual(added["provider"], "google")
            self.assertEqual(added["quota_group"], "runtime_grp")
            self.assertTrue(add_resp.json()["status"]["roulette_enabled"])

            # agent & memory_tools now transition seamlessly to RoutedChatModel
            self.assertIsInstance(agent.get_base_llm(), RoutedChatModel)
            self.assertIsInstance(memory_tools.get_memory_llm(), RoutedChatModel)

            # Duplicate secret rejected without echoing secret
            dup_resp = client.post(
                "/llm/keys",
                json={"provider": "google", "secret": new_secret},
            )
            self.assertEqual(dup_resp.status_code, 400)
            self.assertNotIn(new_secret, dup_resp.text)

            # Delete runtime key by percent-encoded label (e.g., google#2 -> google%232)
            label_encoded = added["label"].replace("#", "%23")
            del_resp = client.delete(f"/llm/keys/google/{label_encoded}")
            self.assertEqual(del_resp.status_code, 200)
            self.assertTrue(del_resp.json()["deleted"])

            # Deleting missing key returns 404
            missing_resp = client.delete(f"/llm/keys/google/{label_encoded}")
            self.assertEqual(missing_resp.status_code, 404)

        self.assertGreaterEqual(len(auth_calls), 4)

    def test_reorder_models_reset_cooldowns_and_reload_endpoints(self) -> None:
        os.environ["GOOGLE_API_KEYS"] = "AIzaKey1,AIzaKey2"
        os.environ["OPENAI_API_KEYS"] = "sk-OpenAIKey1"
        os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash,openai:gpt-4o-mini"

        reg = get_router_registry()
        # Cool down first key and mark second key disabled_invalid; cool down first model
        t1 = reg.select_attempt("chat")
        assert t1 is not None
        reg.record_failure(t1, classify_error("google", _FakeProviderError("rate", status_code=429)))
        t2 = reg.select_attempt("chat")
        assert t2 is not None
        reg.record_failure(t2, classify_error("google", _FakeProviderError("invalid", status_code=401)))
        t3 = reg.select_attempt("chat")
        assert t3 is not None
        reg.record_failure(t3, classify_error("openai", _FakeProviderError("busy", status_code=503)))

        main.app.dependency_overrides[main.get_current_user_id] = lambda: "alice"
        with TestClient(main.app) as client:
            # 1. Reorder chat models & switch strategy to round_robin
            bad_order = client.put(
                "/llm/models/order",
                json={"pool": "chat", "ordered_ids": ["nonexistent"]},
            )
            self.assertEqual(bad_order.status_code, 400)

            order_resp = client.put(
                "/llm/models/order",
                json={
                    "pool": "chat",
                    "ordered_ids": ["openai-gpt-4o-mini", "google-gemini-2.5-flash"],
                    "strategy": "round_robin",
                },
            )
            self.assertEqual(order_resp.status_code, 200)
            order_data = order_resp.json()
            self.assertEqual(order_data["models"][0]["id"], "openai-gpt-4o-mini")
            self.assertEqual(order_data["status"]["strategy"], "round_robin")

            # 2. Reset cooldowns (default include_disabled=False leaves 401 key disabled)
            reset_resp = client.post("/llm/cooldowns/reset", json={})
            self.assertEqual(reset_resp.status_code, 200)
            self.assertEqual(reset_resp.json()["reset"]["keys_reset"], 1)
            self.assertEqual(reset_resp.json()["reset"]["models_reset"], 1)
            g_keys = {k["label"]: k for k in reset_resp.json()["status"]["providers"]["google"]}
            self.assertEqual(g_keys["google#1"]["status"], "healthy")
            self.assertEqual(g_keys["google#2"]["status"], "disabled_invalid")

            # Include disabled resets 401 key too
            reset_all = client.post(
                "/llm/cooldowns/reset",
                json={"provider": "google", "key_label": "google#2", "include_disabled": True},
            )
            self.assertEqual(reset_all.status_code, 200)
            self.assertEqual(reset_all.json()["reset"]["keys_reset"], 1)

            # 3. Invalid reload aborts cleanly with 400 without corrupting active state
            os.environ["LLM_STRATEGY"] = "invalid_strategy"
            bad_reload = client.post("/llm/reload")
            self.assertEqual(bad_reload.status_code, 400)
            self.assertEqual(reg.config.strategy, "round_robin")

            # 4. Valid reload picks up new env config
            os.environ["LLM_STRATEGY"] = "priority"
            ok_reload = client.post("/llm/reload")
            self.assertEqual(ok_reload.status_code, 200)
            self.assertTrue(ok_reload.json()["reloaded"])
            self.assertEqual(ok_reload.json()["status"]["strategy"], "priority")

    def test_persisted_model_order_and_strategy_survive_restart(self) -> None:
        test_engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        TestSession = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
        orig_engine = database.engine
        orig_session_local = database.SessionLocal
        database.engine = test_engine
        database.SessionLocal = TestSession
        database.Base.metadata.create_all(bind=test_engine)

        try:
            os.environ["GOOGLE_API_KEYS"] = "AIzaPersistKey1"
            os.environ["OPENAI_API_KEYS"] = "sk-PersistOpenAIKey1"
            os.environ["LLM_CHAT_MODELS"] = "google:gemini-2.5-flash,openai:gpt-4o-mini"
            os.environ["LLM_MEMORY_MODELS"] = "google:gemini-2.5-flash-lite,openai:gpt-4o-mini"
            main.app.dependency_overrides[main.get_current_user_id] = lambda: "alice"

            with TestClient(main.app) as client:
                chat_resp = client.put(
                    "/llm/models/order",
                    json={
                        "pool": "chat",
                        "ordered_ids": ["openai-gpt-4o-mini", "google-gemini-2.5-flash"],
                        "strategy": "round_robin",
                    },
                )
                self.assertEqual(chat_resp.status_code, 200)
                mem_resp = client.put(
                    "/llm/models/order",
                    json={
                        "pool": "memory",
                        "ordered_ids": ["openai-gpt-4o-mini", "google-gemini-2.5-flash-lite"],
                    },
                )
                self.assertEqual(mem_resp.status_code, 200)

            # Simulate process restart with a fresh singleton registry and an added model in env
            reset_router_registry()
            os.environ["LLM_CHAT_MODELS"] = (
                "google:gemini-2.5-flash,openai:gpt-4o-mini,google:gemini-2.5-pro"
            )
            with TestClient(main.app) as client:
                status_resp = client.get("/llm/status")
                self.assertEqual(status_resp.status_code, 200)
                snap = status_resp.json()
                self.assertEqual(snap["strategy"], "round_robin")
                self.assertEqual(
                    [m["id"] for m in snap["pools"]["chat"]],
                    ["openai-gpt-4o-mini", "google-gemini-2.5-flash", "google-gemini-2.5-pro"],
                )
                self.assertEqual(
                    [m["id"] for m in snap["pools"]["memory"]],
                    ["openai-gpt-4o-mini", "google-gemini-2.5-flash-lite"],
                )

                # Explicit config reload clears persisted overrides
                reload_resp = client.post("/llm/reload")
                self.assertEqual(reload_resp.status_code, 200)
                reloaded_snap = reload_resp.json()["status"]
                self.assertEqual(reloaded_snap["strategy"], "priority")
                self.assertEqual(
                    [m["id"] for m in reloaded_snap["pools"]["chat"]],
                    ["google-gemini-2.5-flash", "openai-gpt-4o-mini", "google-gemini-2.5-pro"],
                )
        finally:
            database.Base.metadata.drop_all(bind=test_engine)
            test_engine.dispose()
            database.engine = orig_engine
            database.SessionLocal = orig_session_local

