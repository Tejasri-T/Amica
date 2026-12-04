"""
Phase B Verification Tests
Tests UserMemory DB operations, character-budgeted summary, memory tools,
LangMem extraction & privacy guardrails, memory/history REST endpoints,
and memory prompt injection.
Uses an isolated in-memory SQLite database and mocked LLM/LangMem manager.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langmem.knowledge.extraction import ExtractedMemory
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import memory_tools  # noqa: E402


class PhaseBTestBase(unittest.TestCase):
    """Set up a fresh in-memory SQLite engine for each test case."""

    def setUp(self) -> None:
        self.test_engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.TestSession = sessionmaker(
            bind=self.test_engine,
            autocommit=False,
            autoflush=False,
        )
        self.orig_engine = database.engine
        self.orig_session_local = database.SessionLocal
        database.engine = self.test_engine
        database.SessionLocal = self.TestSession
        database.Base.metadata.create_all(bind=self.test_engine)

    def tearDown(self) -> None:
        database.Base.metadata.drop_all(bind=self.test_engine)
        self.test_engine.dispose()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local


class TestMemoryDatabaseAndSummary(PhaseBTestBase):
    def test_upsert_normalizes_key_enforces_category_and_deduplicates(self) -> None:
        with self.assertRaises(ValueError):
            database.upsert_memory("invalid_cat", "k1", "value")

        first = database.upsert_memory(
            category="Preference",
            key="  Style!! Favorite Color  ",
            content="Likes sage green",
            source="explicit",
        )
        self.assertEqual(first["category"], "preference")
        self.assertEqual(first["key"], "style_favorite_color")
        self.assertEqual(first["user_id"], "default_user")

        second = database.upsert_memory(
            category="wardrobe",
            key="style_favorite_color",
            content="Prefers charcoal gray and sage green",
            source="explicit",
        )
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["category"], "wardrobe")
        self.assertEqual(second["content"], "Prefers charcoal gray and sage green")

        # Separate user_id is isolated
        other_user = database.upsert_memory(
            category="preference",
            key="style_favorite_color",
            content="Prefers navy blue",
            user_id="user_2",
        )
        self.assertNotEqual(other_user["id"], first["id"])
        self.assertEqual(len(database.list_memories(user_id="default_user")), 1)
        self.assertEqual(len(database.list_memories(user_id="user_2")), 1)

    def test_get_memory_summary_respects_budget_and_recency(self) -> None:
        database.upsert_memory(
            category="fact",
            key="oldest_fact",
            content="Oldest item that should drop when budget is tight",
        )
        time.sleep(0.02)
        database.upsert_memory(
            category="routine",
            key="middle_routine",
            content="Wakes up at 6:30 AM",
        )
        time.sleep(0.02)
        database.upsert_memory(
            category="nutrition",
            key="newest_diet",
            content="Prefers oat milk",
        )

        summary = database.get_memory_summary(max_chars=95)
        self.assertLessEqual(len(summary), 95)
        self.assertIn("newest_diet", summary)
        self.assertNotIn("oldest_fact", summary)


class TestMemoryToolsAndExtraction(PhaseBTestBase):
    def test_foreground_tools_allow_explicit_health_and_forget_by_key_or_uuid(self) -> None:
        res = memory_tools.save_memory.invoke(
            {
                "category": "health",
                "key": "allergy_peanuts",
                "content": "Allergic to peanuts",
            }
        )
        self.assertIn("Memory saved", res)

        recalled = memory_tools.recall_memories.invoke({"query": "peanuts"})
        self.assertIn("allergy_peanuts", recalled)

        forgotten = memory_tools.forget_memory.invoke({"memory_id_or_key": "allergy_peanuts"})
        self.assertIn("forgotten", forgotten)
        self.assertEqual(database.list_memories(), [])

    def test_deterministic_gate_skips_greetings_and_task_commands(self) -> None:
        self.assertFalse(memory_tools.should_extract_memories("hi"))
        self.assertFalse(memory_tools.should_extract_memories("Thanks!"))
        self.assertFalse(memory_tools.should_extract_memories("ok"))
        self.assertFalse(memory_tools.should_extract_memories("Show me my tasks"))
        self.assertFalse(memory_tools.should_extract_memories("List pending tasks for tomorrow"))
        self.assertTrue(memory_tools.should_extract_memories("I am vegetarian and prefer oat milk"))

    def test_extract_memories_with_langmem_formats_input_and_unwraps_results(self) -> None:
        existing = [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "category": "preference",
                "key": "coffee_milk",
                "content": "Drinks almond milk",
            }
        ]
        updated_fact = memory_tools.UserFact(
            category="preference",
            key="coffee_milk",
            content="Prefers oat milk in coffee",
            confidence="high",
        )
        mock_manager = MagicMock()
        mock_manager.ainvoke = AsyncMock(
            return_value=[
                ExtractedMemory(
                    id="11111111-1111-1111-1111-111111111111",
                    content=updated_fact,
                )
            ]
        )

        with patch.object(memory_tools, "get_memory_manager", return_value=mock_manager):
            # Normal turn: must NOT pass unconfirmed prev_assistant_question
            result = asyncio.run(
                memory_tools.extract_memories_with_langmem(
                    user_message="I switched to oat milk in my coffee",
                    existing_memories=existing,
                    prev_assistant_question="Should I note your favorite tea?",
                )
            )

        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], memory_tools.UserFact)
        self.assertEqual(result[0].content, "Prefers oat milk in coffee")

        call_payload = mock_manager.ainvoke.call_args.args[0]
        self.assertEqual(
            call_payload["messages"],
            [{"role": "user", "content": "I switched to oat milk in my coffee"}],
        )
        self.assertEqual(len(call_payload["existing"]), 1)
        self.assertEqual(call_payload["existing"][0][0], "11111111-1111-1111-1111-111111111111")
        self.assertIsInstance(call_payload["existing"][0][1], memory_tools.UserFact)

    def test_extract_memories_includes_prev_question_only_on_short_confirmation(self) -> None:
        mock_manager = MagicMock()
        mock_manager.ainvoke = AsyncMock(return_value=[])

        with patch.object(memory_tools, "get_memory_manager", return_value=mock_manager):
            asyncio.run(
                memory_tools.extract_memories_with_langmem(
                    user_message="yes",
                    existing_memories=[],
                    prev_assistant_question="Should I remember that you prefer morning workouts?",
                )
            )

        call_payload = mock_manager.ainvoke.call_args.args[0]
        self.assertEqual(
            call_payload["messages"],
            [
                {
                    "role": "assistant",
                    "content": "Should I remember that you prefer morning workouts?",
                },
                {"role": "user", "content": "yes"},
            ],
        )

    def test_validate_and_persist_filters_health_and_non_high_confidence(self) -> None:
        database.upsert_memory(
            category="preference",
            key="existing_explicit",
            content="Prefers dark mode",
            source="explicit",
        )
        candidates = [
            memory_tools.UserFact(
                category="health",
                key="asthma_note",
                content="Has mild asthma",
                confidence="high",
            ),
            memory_tools.UserFact(
                category="preference",
                key="maybe_tea",
                content="Might like green tea",
                confidence="low",
            ),
            memory_tools.UserFact(
                category="preference",
                key="existing_explicit",
                content="Prefers dark mode",
                confidence="high",
            ),
            memory_tools.UserFact(
                category="routine",
                key="morning_run",
                content="Runs 5k every morning",
                confidence="high",
            ),
        ]

        saved_count = memory_tools.validate_and_persist_memories(candidates, user_id="default_user")
        self.assertEqual(saved_count, 1)

        memories = {m["key"]: m for m in database.list_memories(user_id="default_user")}
        self.assertNotIn("asthma_note", memories)
        self.assertNotIn("maybe_tea", memories)
        self.assertEqual(memories["existing_explicit"]["source"], "explicit")
        self.assertEqual(memories["morning_run"]["source"], "auto_extracted")

    def test_background_pipeline_skips_greetings_and_catches_errors(self) -> None:
        with patch.object(memory_tools, "extract_memories_with_langmem") as mock_extract:
            res = asyncio.run(memory_tools.run_background_memory_extraction("Hello!", user_id="default_user"))
            self.assertEqual(res, 0)
            mock_extract.assert_not_called()

        with patch.object(
            memory_tools,
            "extract_memories_with_langmem",
            side_effect=RuntimeError("LLM outage"),
        ):
            res = asyncio.run(
                memory_tools.run_background_memory_extraction(
                    "I love running every morning",
                    user_id="default_user",
                )
            )
            self.assertEqual(res, 0)


class TestAgentAndRestMemoryEndpoints(PhaseBTestBase):
    def test_task_agent_node_injects_memory_summary(self) -> None:
        database.upsert_memory(
            category="nutrition",
            key="diet_vegan",
            content="Follows a plant-based diet",
        )
        fake_llm = AsyncMock()
        fake_llm.ainvoke = AsyncMock(return_value=AIMessage(content="Noted!"))

        async def _run():
            with patch.object(agent, "get_task_llm", return_value=fake_llm):
                await agent.task_agent_node({"messages": [HumanMessage(content="Suggest dinner")]})

        asyncio.run(_run())
        sent_messages = fake_llm.ainvoke.call_args.args[0]
        self.assertIn("Follows a plant-based diet", sent_messages[0].content)

    def test_memory_rest_endpoints_validation_and_scoping(self) -> None:
        m1 = database.upsert_memory(
            category="preference",
            key="theme_mode",
            content="Prefers dark mode",
            user_id="default_user",
        )
        database.upsert_memory(
            category="preference",
            key="other_secret",
            content="Other user secret",
            user_id="other_user",
        )

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            TestClient(main.app) as client,
        ):
            # Scoped to default_user via get_current_user_id
            res = client.get("/memories")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["count"], 1)
            self.assertEqual(res.json()["memories"][0]["key"], "theme_mode")

            # Invalid category filter -> 400
            self.assertEqual(client.get("/memories?category=bogus").status_code, 400)

            # Invalid UUID on PATCH -> 400
            self.assertEqual(
                client.patch("/memories/not-a-uuid", json={"content": "Updated"}).status_code,
                400,
            )
            # Invalid category on PATCH -> 400
            self.assertEqual(
                client.patch(f"/memories/{m1['id']}", json={"category": "nope"}).status_code,
                400,
            )
            # Missing UUID on PATCH -> 404
            self.assertEqual(
                client.patch(
                    "/memories/00000000-0000-0000-0000-000000000000",
                    json={"content": "Updated"},
                ).status_code,
                404,
            )

            # Valid PATCH
            patched = client.patch(
                f"/memories/{m1['id']}",
                json={"content": "Prefers high-contrast dark mode", "category": "lifestyle"},
            )
            self.assertEqual(patched.status_code, 200)
            self.assertEqual(
                patched.json()["memory"]["content"],
                "Prefers high-contrast dark mode",
            )
            self.assertEqual(patched.json()["memory"]["category"], "lifestyle")

            # Dependency override verifies server-side user scoping
            main.app.dependency_overrides[main.get_current_user_id] = lambda: "other_user"
            try:
                other_res = client.get("/memories")
                self.assertEqual(other_res.status_code, 200)
                self.assertEqual(other_res.json()["count"], 1)
                self.assertEqual(other_res.json()["memories"][0]["key"], "other_secret")
                # other_user cannot delete default_user's memory
                self.assertEqual(client.delete(f"/memories/{m1['id']}").status_code, 404)
            finally:
                main.app.dependency_overrides.clear()

            # Delete by key and check 404 afterwards
            deleted = client.delete("/memories/theme_mode")
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(client.delete("/memories/theme_mode").status_code, 404)

    def test_chat_history_preserves_order_and_filters_tool_artifacts(self) -> None:
        fake_state = SimpleNamespace(
            values={
                "messages": [
                    HumanMessage(content="Remember I love espresso"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {"name": "save_memory", "args": {}, "id": "tc1", "type": "tool_call"}
                        ],
                    ),
                    ToolMessage(content="✓ Memory saved", tool_call_id="tc1"),
                    AIMessage(content="Got it! I'll remember that you love espresso."),
                    HumanMessage(content="What's on my schedule?"),
                    AIMessage(content="Your schedule is clear today."),
                ]
            }
        )
        fake_graph = MagicMock()
        fake_graph.aget_state = AsyncMock(return_value=fake_state)

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(agent, "graph", fake_graph),
            TestClient(main.app) as client,
        ):
            res = client.get("/chat/history/thread-xyz")
            self.assertEqual(res.status_code, 200)
            msgs = res.json()["messages"]
            self.assertEqual(
                msgs,
                [
                    {"role": "user", "content": "Remember I love espresso"},
                    {"role": "assistant", "content": "Got it! I'll remember that you love espresso."},
                    {"role": "user", "content": "What's on my schedule?"},
                    {"role": "assistant", "content": "Your schedule is clear today."},
                ],
            )

    def test_chat_triggers_background_memory_extraction(self) -> None:
        bg_mock = AsyncMock(return_value=1)
        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "run_agent", new=AsyncMock(return_value="I'll keep that in mind!")),
            patch.object(main, "run_background_memory_extraction", bg_mock),
            TestClient(main.app) as client,
        ):
            res = client.post(
                "/chat",
                json={"message": "I prefer dark roast coffee", "thread_id": "t-bg"},
            )
            self.assertEqual(res.status_code, 200)

        bg_mock.assert_awaited_once_with(
            "I prefer dark roast coffee",
            user_id="default_user",
            prev_assistant_question=None,
        )


if __name__ == "__main__":
    unittest.main()
