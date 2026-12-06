"""
Tests for Stop Response cancellation and partial reply persistence.
Covers:
- agent.save_partial_assistant_message persists partial text into checkpoint
- agent.save_partial_assistant_message closes trailing ToolMessage when stopped before final text
- agent.save_partial_assistant_message skips saving when empty and no trailing ToolMessage
- POST /chat/stream cancellation releases idempotency lock and persists partial output
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import main  # noqa: E402


class TestStopResponsePersistence(unittest.TestCase):
    def setUp(self) -> None:
        main.clear_chat_idempotency_cache()

    def tearDown(self) -> None:
        main.clear_chat_idempotency_cache()

    def test_save_partial_assistant_message_persists_text(self) -> None:
        async def _run():
            graph = agent.build_graph(checkpointer=InMemorySaver())
            cfg = {"configurable": {"thread_id": "stop-partial-1"}}
            await graph.aupdate_state(
                cfg,
                {"messages": [HumanMessage(content="Tell me a story")]},
                as_node="prepare_context",
            )

            with patch.object(agent, "graph", graph):
                await agent.save_partial_assistant_message("stop-partial-1", "Once upon a time")
                history = await agent.get_thread_history("stop-partial-1")

            self.assertEqual(
                history,
                [
                    {"role": "user", "content": "Tell me a story"},
                    {"role": "assistant", "content": "Once upon a time"},
                ],
            )

        asyncio.run(_run())

    def test_save_partial_assistant_message_handles_empty_states(self) -> None:
        async def _run():
            graph = agent.build_graph(checkpointer=InMemorySaver())

            # Case 1: Trailing HumanMessage + empty partial -> no assistant message added
            cfg_human = {"configurable": {"thread_id": "stop-empty-human"}}
            await graph.aupdate_state(
                cfg_human,
                {"messages": [HumanMessage(content="Hello")]},
                as_node="prepare_context",
            )

            # Case 2: Trailing ToolMessage + empty partial -> closes tool turn cleanly
            cfg_tool = {"configurable": {"thread_id": "stop-empty-tool"}}
            await graph.aupdate_state(
                cfg_tool,
                {
                    "messages": [
                        HumanMessage(content="Add task"),
                        AIMessage(
                            content="",
                            tool_calls=[{"name": "add_task", "args": {"title": "Gym"}, "id": "call_1"}],
                        ),
                        ToolMessage(content="✓ Task added", tool_call_id="call_1", name="add_task"),
                    ]
                },
                as_node="tool_executor",
            )

            with patch.object(agent, "graph", graph):
                await agent.save_partial_assistant_message("stop-empty-human", "   ")
                human_history = await agent.get_thread_history("stop-empty-human")

                await agent.save_partial_assistant_message("stop-empty-tool", "")
                tool_history = await agent.get_thread_history("stop-empty-tool")

            self.assertEqual(human_history, [{"role": "user", "content": "Hello"}])
            self.assertEqual(
                tool_history,
                [
                    {"role": "user", "content": "Add task"},
                    {"role": "assistant", "content": "Response stopped."},
                ],
            )

        asyncio.run(_run())

    def test_chat_stream_cancellation_saves_partial_and_releases_idempotency(self) -> None:
        async def _run():
            saved_calls: list[tuple[str, str]] = []

            async def _fake_save_partial(thread_id: str, partial_text: str) -> None:
                saved_calls.append((thread_id, partial_text))

            async def _slow_stream(message: str, thread_id: str = "default"):
                yield "Partial "
                yield "reply"
                await asyncio.sleep(10)

            with (
                patch.object(main, "stream_agent", side_effect=_slow_stream),
                patch.object(agent, "save_partial_assistant_message", side_effect=_fake_save_partial),
            ):
                req = main.ChatRequest(
                    message="Long question",
                    thread_id="stop-stream-thread",
                    request_id="req-stop-1",
                )
                from fastapi import BackgroundTasks

                response = await main.chat_stream(
                    request=req,
                    background_tasks=BackgroundTasks(),
                    user_id="default_user",
                )
                gen = response.body_iterator
                first = await anext(gen)
                second = await anext(gen)
                self.assertEqual(json.loads(first.removeprefix("data: ").strip()), {"token": "Partial "})
                self.assertEqual(json.loads(second.removeprefix("data: ").strip()), {"token": "reply"})

                # Simulate client disconnect closing the SSE body iterator
                await gen.aclose()

            self.assertEqual(saved_calls, [("stop-stream-thread", "Partial reply")])
            self.assertEqual(main._chat_idempotency_cache, {})

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
