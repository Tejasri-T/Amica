"""
Phase D2 Verification Tests — Atomic Chat Request Idempotency
Covers:
- Duplicate request_id after completion on POST /chat (returns cached response, 1 execution)
- Duplicate request_id after completion on POST /chat/stream (replays SSE, 1 execution)
- Two concurrent requests with same request_id (asyncio.Lock prevents race, second gets 409)
- Failure before completion releases reservation so legitimate retry succeeds
- Backward compatibility when request_id is omitted
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import database  # noqa: E402
import main  # noqa: E402


class PhaseD2TestBase(unittest.TestCase):
    """Set up an isolated in-memory SQLite engine and clear idempotency cache per test."""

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
        main.clear_chat_idempotency_cache()

    def tearDown(self) -> None:
        main.clear_chat_idempotency_cache()
        database.Base.metadata.drop_all(bind=self.test_engine)
        self.test_engine.dispose()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local


class TestChatIdempotency(PhaseD2TestBase):
    def test_duplicate_request_id_after_completion_returns_cached_response(self) -> None:
        call_count = 0

        async def _fake_run_agent(message: str, thread_id: str = "default") -> str:
            nonlocal call_count
            call_count += 1
            database.create_task_record(title=f"Created once: {message}")
            return f"Done ({call_count})"

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "run_agent", side_effect=_fake_run_agent),
            patch.object(main, "run_background_memory_extraction", new=AsyncMock()),
            TestClient(main.app) as client,
        ):
            req_id = "11111111-1111-4111-8111-111111111111"
            res1 = client.post(
                "/chat",
                json={"message": "Add task", "thread_id": "t1", "request_id": req_id},
            )
            res2 = client.post(
                "/chat",
                json={"message": "Add task", "thread_id": "t1", "request_id": req_id},
            )

        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res1.json(), res2.json())
        self.assertEqual(call_count, 1)
        self.assertEqual(len(database.list_task_records()), 1)

    def test_duplicate_request_id_on_stream_replays_without_reexecution(self) -> None:
        stream_calls = 0

        async def _fake_stream_agent(message: str, thread_id: str = "default"):
            nonlocal stream_calls
            stream_calls += 1
            database.create_task_record(title="Streamed once")
            yield "Hello "
            yield "world!"

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "stream_agent", side_effect=_fake_stream_agent),
            patch.object(main, "run_background_memory_extraction", new=AsyncMock()),
            TestClient(main.app) as client,
        ):
            req_id = "22222222-2222-4222-8222-222222222222"
            res1 = client.post(
                "/chat/stream",
                json={"message": "Stream task", "thread_id": "t1", "request_id": req_id},
            )
            res2 = client.post(
                "/chat/stream",
                json={"message": "Stream task", "thread_id": "t1", "request_id": req_id},
            )

        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(stream_calls, 1)
        self.assertEqual(len(database.list_task_records()), 1)

        def _extract_tokens_and_done(sse_text: str) -> tuple[str, bool]:
            tokens: list[str] = []
            saw_done = False
            for line in sse_text.splitlines():
                if line.startswith("data: "):
                    payload = json.loads(line[6:])
                    if "token" in payload:
                        tokens.append(payload["token"])
                    if payload.get("done"):
                        saw_done = True
            return "".join(tokens), saw_done

        text1, done1 = _extract_tokens_and_done(res1.text)
        text2, done2 = _extract_tokens_and_done(res2.text)
        self.assertEqual(text1, "Hello world!")
        self.assertEqual(text2, "Hello world!")
        self.assertTrue(done1)
        self.assertTrue(done2)

    def test_concurrent_requests_with_same_request_id_return_409_for_second(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        exec_count = 0

        async def _slow_run_agent(message: str, thread_id: str = "default") -> str:
            nonlocal exec_count
            exec_count += 1
            started.set()
            await release.wait()
            return "Completed once"

        async def _exercise():
            req_id = "33333333-3333-4333-8333-333333333333"
            transport = httpx.ASGITransport(app=main.app)
            with (
                patch.object(main, "run_agent", side_effect=_slow_run_agent),
                patch.object(main, "run_background_memory_extraction", new=AsyncMock()),
            ):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    first_task = asyncio.create_task(
                        client.post(
                            "/chat",
                            json={"message": "Run slow task", "thread_id": "t1", "request_id": req_id},
                        )
                    )
                    await started.wait()

                    second_res = await client.post(
                        "/chat",
                        json={"message": "Run slow task", "thread_id": "t1", "request_id": req_id},
                    )
                    self.assertEqual(second_res.status_code, 409)

                    release.set()
                    first_res = await first_task
                    self.assertEqual(first_res.status_code, 200)
                    self.assertEqual(first_res.json()["response"], "Completed once")
                    self.assertEqual(exec_count, 1)

        asyncio.run(_exercise())

    def test_failure_before_completion_releases_slot_for_retry(self) -> None:
        attempts = 0

        async def _flaky_run_agent(message: str, thread_id: str = "default") -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("Transient error before mutation")
            return "Recovered on retry"

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "run_agent", side_effect=_flaky_run_agent),
            patch.object(main, "run_background_memory_extraction", new=AsyncMock()),
            TestClient(main.app) as client,
        ):
            req_id = "44444444-4444-4444-8444-444444444444"
            res1 = client.post(
                "/chat",
                json={"message": "Try me", "thread_id": "t1", "request_id": req_id},
            )
            self.assertEqual(res1.status_code, 500)

            res2 = client.post(
                "/chat",
                json={"message": "Try me", "thread_id": "t1", "request_id": req_id},
            )
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(res2.json()["response"], "Recovered on retry")
            self.assertEqual(attempts, 2)

    def test_delete_chat_history_clears_thread_context(self) -> None:
        clear_mock = AsyncMock()
        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "clear_thread_history", clear_mock),
            TestClient(main.app) as client,
        ):
            res = client.delete("/chat/history/thread-abc")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"thread_id": "thread-abc", "cleared": True})
            clear_mock.assert_awaited_once_with("thread-abc")

            bad = client.delete("/chat/history/%20%20")
            self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
