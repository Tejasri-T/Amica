"""
Tests for Load Thread by ID backend history snapshot & existence semantics.
Covers:
- Single graph.aget_state read per GET /chat/history/{thread_id} request
- Default must_exist=false returns 200 with exists: False and messages: [] for missing threads
- must_exist=true returns 404 for unknown threads and vibe-only threads
- must_exist=true returns 403 when a thread (with messages or vibe-only) belongs to another user
- must_exist=true returns 200 with exists: True, messages, and vibe metadata for valid owned threads
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402


class TestLoadThreadById(unittest.TestCase):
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
        main.app.dependency_overrides.clear()

    def tearDown(self) -> None:
        main.app.dependency_overrides.clear()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local
        self.test_engine.dispose()

    def _build_test_graph_and_seed(self):
        saver = InMemorySaver()
        test_graph = agent.build_graph(checkpointer=saver)

        async def _seed():
            # Owned thread with real conversation messages + vibe override
            await test_graph.aupdate_state(
                {"configurable": {"thread_id": "thread-existing-1"}},
                {
                    "user_id": "owner_a",
                    "vibe_override": "tactical",
                    "messages": [
                        HumanMessage(content="Hello Amica"),
                        AIMessage(content="Standing by. What is the objective?"),
                    ],
                },
                as_node="prepare_context",
            )
            # Vibe-only checkpoint with no conversation messages
            await test_graph.aupdate_state(
                {"configurable": {"thread_id": "thread-vibe-only"}},
                {
                    "user_id": "owner_a",
                    "vibe_override": "calm",
                    "messages": [],
                },
                as_node="prepare_context",
            )
            # Another user's thread
            await test_graph.aupdate_state(
                {"configurable": {"thread_id": "thread-other-user"}},
                {
                    "user_id": "owner_b",
                    "messages": [
                        HumanMessage(content="Private prompt"),
                        AIMessage(content="Private reply"),
                    ],
                },
                as_node="prepare_context",
            )

        asyncio.run(_seed())
        return test_graph

    def test_history_existence_and_ownership_semantics(self) -> None:
        test_graph = self._build_test_graph_and_seed()
        main.app.dependency_overrides[main.get_current_user_id] = lambda: "owner_a"

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(agent, "graph", test_graph),
            TestClient(main.app) as client,
        ):
            # 1. Unknown thread with must_exist=true -> 404
            res_unknown_strict = client.get("/chat/history/thread-unknown-999?must_exist=true")
            self.assertEqual(res_unknown_strict.status_code, 404)
            self.assertEqual(res_unknown_strict.json()["detail"], "Thread not available")

            # 2. Vibe-only thread (empty messages) with must_exist=true -> 404 for owner
            res_vibe_only = client.get("/chat/history/thread-vibe-only?must_exist=true")
            self.assertEqual(res_vibe_only.status_code, 404)
            self.assertEqual(res_vibe_only.json()["detail"], "Thread not available")

            # 3. Other user's thread with must_exist=true -> 403
            res_other = client.get("/chat/history/thread-other-user?must_exist=true")
            self.assertEqual(res_other.status_code, 403)
            self.assertEqual(
                res_other.json()["detail"],
                "Not authorized to access this conversation thread",
            )

            # 4. Existing owned thread with must_exist=true -> 200 with exists: True & messages
            res_existing = client.get("/chat/history/thread-existing-1?must_exist=true")
            self.assertEqual(res_existing.status_code, 200)
            payload = res_existing.json()
            self.assertTrue(payload["exists"])
            self.assertEqual(payload["thread_id"], "thread-existing-1")
            self.assertEqual(payload["vibe_override"], "tactical")
            self.assertEqual(
                payload["messages"],
                [
                    {"role": "user", "content": "Hello Amica"},
                    {"role": "assistant", "content": "Standing by. What is the objective?"},
                ],
            )

            # 5. Unknown thread with default must_exist=false -> 200 with exists: False & []
            res_unknown_default = client.get("/chat/history/thread-unknown-999")
            self.assertEqual(res_unknown_default.status_code, 200)
            default_payload = res_unknown_default.json()
            self.assertFalse(default_payload["exists"])
            self.assertEqual(default_payload["messages"], [])

            # 6. Other user's vibe-only thread with must_exist=true -> 403
            main.app.dependency_overrides[main.get_current_user_id] = lambda: "owner_b"
            res_vibe_forbidden = client.get("/chat/history/thread-vibe-only?must_exist=true")
            self.assertEqual(res_vibe_forbidden.status_code, 403)

    def test_get_chat_history_reads_checkpoint_once_per_request(self) -> None:
        test_graph = self._build_test_graph_and_seed()
        main.app.dependency_overrides[main.get_current_user_id] = lambda: "owner_a"

        orig_aget_state = test_graph.aget_state
        call_count = 0

        async def _counted_aget_state(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return await orig_aget_state(*args, **kwargs)

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(agent, "graph", test_graph),
            patch.object(test_graph, "aget_state", side_effect=_counted_aget_state),
            TestClient(main.app) as client,
        ):
            res = client.get("/chat/history/thread-existing-1?must_exist=true")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(call_count, 1)

            res_missing = client.get("/chat/history/thread-missing?must_exist=false")
            self.assertEqual(res_missing.status_code, 200)
            self.assertEqual(call_count, 2)


if __name__ == "__main__":
    unittest.main()
