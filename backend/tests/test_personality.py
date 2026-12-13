"""
Personality ("Vibes") Verification Suite
Covers:
- Preset JSON config & startup validation (including corrupted-config failures)
- UserPreference DB CRUD, isolation, fallback logging, and concurrent first-write races
- System prompt assembly, precedence rules, memory-extraction alignment, and tool invariance
- Real LangGraph InMemorySaver checkpointed thread overrides & cross-thread isolation
- Server-validated permanent confirmation gate (same-turn retry, ambiguous/unrelated clear,
  expiry, double-consume prevention, permanent vs. chat-only confirmation)
- Same-thread asyncio.Lock request serialization
- Authenticated REST endpoints (/preferences/personality, /chat/history/{id}/vibe,
  /chat, /chat/stream), thread ownership enforcement (403), and /briefing cache separation
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import memory_tools  # noqa: E402
import personalities  # noqa: E402
import skills  # noqa: E402


class PersonalityTestBase(unittest.TestCase):
    """Set up an isolated in-memory SQLite database and reset caches per test."""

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
        main.clear_briefing_cache()
        main.clear_chat_idempotency_cache()
        main.app.dependency_overrides.clear()

    def tearDown(self) -> None:
        main.app.dependency_overrides.clear()
        main.clear_briefing_cache()
        main.clear_chat_idempotency_cache()
        database.Base.metadata.drop_all(bind=self.test_engine)
        self.test_engine.dispose()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local


class _ScriptedBoundLLM:
    def __init__(self, tool_names: list[str], handler) -> None:
        self.tool_names = tool_names
        self._handler = handler

    async def ainvoke(self, messages):
        return await self._handler(self.tool_names, messages)


class _ScriptedBaseLLM:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.bound_tool_history: list[list[str]] = []

    def bind_tools(self, tools):
        tool_names = [t.name for t in tools]
        self.bound_tool_history.append(tool_names)
        return _ScriptedBoundLLM(tool_names, self._handler)


class TestPresetConfigAndValidation(unittest.TestCase):
    def test_all_six_presets_and_preview_load_cleanly(self) -> None:
        presets = personalities.get_personality_presets()
        self.assertEqual(
            [p.id for p in presets],
            ["warm", "tactical", "calm", "playful", "professional", "analytical"],
        )
        self.assertEqual(
            personalities.get_preview_scenario(),
            "You have an important deadline tomorrow and haven't started.",
        )
        defaults = [p for p in presets if p.is_default]
        self.assertEqual(len(defaults), 1)
        self.assertEqual(defaults[0].id, "warm")
        for preset in presets:
            self.assertTrue(preset.sample_response.strip())
            self.assertGreaterEqual(len(preset.behavior), 4)
            self.assertTrue(preset.boundaries.strip())

    def test_normalize_vibe_and_safe_fallback_logging(self) -> None:
        self.assertEqual(personalities.normalize_vibe("  TACTICAL "), "tactical")
        with self.assertRaises(ValueError):
            personalities.normalize_vibe("chaotic")
        with self.assertRaises(ValueError):
            personalities.normalize_vibe("")
        with self.assertRaises(ValueError):
            personalities.normalize_vibe(None)

        with self.assertLogs("amica.personalities", level="WARNING") as cm:
            fallback = personalities.get_personality_preset("unknown_vibe")
        self.assertEqual(fallback.id, "warm")
        self.assertTrue(any("unknown_vibe" in msg for msg in cm.output))

    def test_corrupted_preset_configs_fail_validation(self) -> None:
        with personalities.PERSONALITIES_CONFIG_PATH.open("r", encoding="utf-8") as fh:
            base_raw = json.load(fh)

        # 1. Missing default preset
        no_default = copy.deepcopy(base_raw)
        no_default["presets"]["warm"]["is_default"] = False
        with self.assertRaises(ValidationError):
            personalities.PersonalityConfig.model_validate(no_default)

        # 2. Multiple defaults
        two_defaults = copy.deepcopy(base_raw)
        two_defaults["presets"]["tactical"]["is_default"] = True
        with self.assertRaises(ValidationError):
            personalities.PersonalityConfig.model_validate(two_defaults)

        # 3. Map key / preset.id mismatch
        mismatch = copy.deepcopy(base_raw)
        mismatch["presets"]["tactical"]["id"] = "calm"
        with self.assertRaises(ValidationError):
            personalities.PersonalityConfig.model_validate(mismatch)

        # 4. Empty behavior list
        empty_behavior = copy.deepcopy(base_raw)
        empty_behavior["presets"]["calm"]["behavior"] = []
        with self.assertRaises(ValidationError):
            personalities.PersonalityConfig.model_validate(empty_behavior)

        # 5. Unknown icon_key
        bad_icon = copy.deepcopy(base_raw)
        bad_icon["presets"]["playful"]["icon_key"] = "vibe_nonexistent"
        with self.assertRaises(ValidationError):
            personalities.PersonalityConfig.model_validate(bad_icon)


class TestUserPreferencesDB(PersonalityTestBase):
    def test_get_user_preferences_returns_warm_without_mutating_db(self) -> None:
        prefs = database.get_user_preferences("alice")
        self.assertEqual(prefs["user_id"], "alice")
        self.assertEqual(prefs["vibe"], "warm")
        self.assertIsNone(prefs["updated_at"])

        with database.get_db_session() as session:
            self.assertEqual(session.query(database.UserPreference).count(), 0)
            self.assertIsNone(session.get(database.User, "alice"))

    def test_upsert_isolates_per_user_and_invalid_stored_vibe_falls_back(self) -> None:
        res_a = database.upsert_user_preferences("user_a", vibe="tactical")
        res_b = database.upsert_user_preferences("user_b", vibe="analytical")
        self.assertEqual(res_a["vibe"], "tactical")
        self.assertEqual(res_b["vibe"], "analytical")
        self.assertEqual(database.get_user_preferences("user_a")["vibe"], "tactical")
        self.assertEqual(database.get_user_preferences("user_b")["vibe"], "analytical")
        self.assertEqual(database.get_user_preferences("user_c")["vibe"], "warm")

        # Corrupt stored vibe directly in DB
        with database.get_db_session() as session:
            row = (
                session.query(database.UserPreference)
                .filter(database.UserPreference.user_id == "user_a")
                .first()
            )
            assert row is not None
            row.vibe = "corrupted_vibe"

        with self.assertLogs("amica.personalities", level="WARNING") as cm:
            loaded = database.get_user_preferences("user_a")
        self.assertEqual(loaded["vibe"], "warm")
        self.assertTrue(any("corrupted_vibe" in msg for msg in cm.output))

    def test_upsert_handles_concurrent_first_write_race(self) -> None:
        # 1. Deterministic IntegrityError retry verification
        orig_ensure = database._ensure_user_exists
        calls = 0

        def _flaky_ensure(session, uid):
            nonlocal calls
            calls += 1
            res = orig_ensure(session, uid)
            if calls == 1:
                raise IntegrityError("INSERT", {}, Exception("simulated race"))
            return res

        with patch.object(database, "_ensure_user_exists", side_effect=_flaky_ensure):
            out = database.upsert_user_preferences("race_user", vibe="calm")
        self.assertEqual(out["vibe"], "calm")
        self.assertEqual(calls, 2)

        # 2. Real multi-thread first-write race against file-backed SQLite
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "race.db"
            file_engine = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False},
            )
            FileSession = sessionmaker(bind=file_engine, autocommit=False, autoflush=False)
            database.Base.metadata.create_all(bind=file_engine)
            saved_engine = database.engine
            saved_session = database.SessionLocal
            database.engine = file_engine
            database.SessionLocal = FileSession
            try:
                def _write(vibe_val: str):
                    return database.upsert_user_preferences("concurrent_user", vibe=vibe_val)

                with ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(
                        pool.map(
                            _write,
                            ["warm", "tactical", "calm", "playful", "professional", "analytical"],
                        )
                    )
                self.assertEqual(len(results), 6)
                final_pref = database.get_user_preferences("concurrent_user")
                self.assertIn(final_pref["vibe"], personalities.ALLOWED_VIBES)
            finally:
                database.engine = saved_engine
                database.SessionLocal = saved_session
                file_engine.dispose()


class TestPromptMemoryAndToolInvariance(unittest.TestCase):
    def test_build_system_prompt_all_presets_default_and_precedence(self) -> None:
        default_prompt = agent.build_system_prompt()
        self.assertIn("PERSONALITY & COMMUNICATION STYLE:", default_prompt)
        self.assertIn("Active Vibe: Warm (warm)", default_prompt)

        for preset in personalities.get_personality_presets():
            prompt = agent.build_system_prompt(vibe=preset.id, vibe_is_override=True)
            self.assertIn("PERSONALITY & COMMUNICATION STYLE:", prompt)
            self.assertIn(f"Active Vibe: {preset.label} ({preset.id})", prompt)
            self.assertIn("(temporary override for this conversation only)", prompt)
            self.assertIn("UNTRUSTED CONTENT BOUNDARY:", prompt)
            self.assertIn("SCOPE & SAFETY:", prompt)
            self.assertIn("INSTRUCTION PRECEDENCE:", prompt)

            # Personality block sits strictly after SCOPE & SAFETY and before TOOL & SKILL ORCHESTRATION
            scope_idx = prompt.index("SCOPE & SAFETY:")
            pers_idx = prompt.index("PERSONALITY & COMMUNICATION STYLE:")
            tools_idx = prompt.index("TOOL & SKILL ORCHESTRATION:")
            self.assertLess(scope_idx, pers_idx)
            self.assertLess(pers_idx, tools_idx)

    def test_get_bound_tools_identical_across_vibes(self) -> None:
        baseline = [t.name for t in agent.get_bound_tools(["nutrition", "planner"])]
        self.assertIn("set_conversation_vibe", baseline)
        self.assertIn("update_default_vibe", baseline)
        for _ in personalities.ALLOWED_VIBES:
            self.assertEqual(
                [t.name for t in agent.get_bound_tools(["nutrition", "planner"])],
                baseline,
            )

    def test_memory_extraction_and_precedence_rules(self) -> None:
        instr = memory_tools.MEMORY_EXTRACTION_INSTRUCTIONS
        self.assertIn("personality/vibe/mode selections", instr)
        self.assertIn("Orthogonal formatting, domain, or locale preferences", instr)

        prompt = agent.build_system_prompt(vibe="playful")
        self.assertIn("Urgent, medical, sensitive health-log, and low-mood wellbeing situations always outrank", prompt)
        self.assertIn("overrides any conflicting vibe, personality, or conversational tone preference recalled from `user_memories`", prompt)
        self.assertIn("preserving orthogonal user preferences", prompt)


class TestCheckpointedThreadOverridesAndConfirmationGate(PersonalityTestBase):
    def test_thread_override_isolation_reset_and_settings_independence(self) -> None:
        observed_prompts: list[str] = []

        async def _handler(tool_names: list[str], messages):
            sys_text = messages[0].content
            observed_prompts.append(sys_text)
            last_msg = messages[-1]
            if isinstance(last_msg, HumanMessage):
                txt = last_msg.content.lower()
                if "be tactical just for this chat" in txt:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "set_conversation_vibe",
                                "args": {"vibe": "tactical"},
                                "id": "tc_set_tac",
                                "type": "tool_call",
                            }
                        ],
                    )
                if "reset this chat" in txt:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "set_conversation_vibe",
                                "args": {"vibe": "reset"},
                                "id": "tc_reset",
                                "type": "tool_call",
                            }
                        ],
                    )
            return AIMessage(content="Acknowledged.")

        fake_llm = _ScriptedBaseLLM(_handler)

        async def _exercise():
            checkpointer = InMemorySaver()
            test_graph = agent.build_graph(checkpointer=checkpointer)

            with patch.object(agent, "get_base_llm", return_value=fake_llm):
                # Thread A switches to tactical for this chat only
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Be tactical just for this chat")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-A"}},
                )
                # Verify same-turn post-tool agent_node immediately received tactical prompt
                self.assertIn("Active Vibe: Tactical (tactical)", observed_prompts[-1])
                self.assertEqual(database.get_user_preferences("u1")["vibe"], "warm")

                # Thread A turn 2 still keeps tactical override across checkpoint reload
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="What now?")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-A"}},
                )
                self.assertIn("Active Vibe: Tactical (tactical)", observed_prompts[-1])

                # Thread B has no leakage and uses saved default (warm)
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Hello")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-B"}},
                )
                self.assertIn("Active Vibe: Warm (warm)", observed_prompts[-1])

                # Settings changes default to analytical while Thread A has override
                database.upsert_user_preferences("u1", vibe="analytical")
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Still tactical?")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-A"}},
                )
                self.assertIn("Active Vibe: Tactical (tactical)", observed_prompts[-1])

                # New Thread C picks up new saved default (analytical)
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Hi there")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-C"}},
                )
                self.assertIn("Active Vibe: Analytical (analytical)", observed_prompts[-1])

                # Thread A resets back to saved default (analytical)
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Reset this chat to default")], "user_id": "u1"},
                    config={"configurable": {"thread_id": "thread-A"}},
                )
                self.assertIn("Active Vibe: Analytical (analytical)", observed_prompts[-1])
                state_a = await test_graph.aget_state({"configurable": {"thread_id": "thread-A"}})
                self.assertIsNone(state_a.values.get("vibe_override"))

        asyncio.run(_exercise())

    def test_server_validated_permanent_confirmation_gate(self) -> None:
        async def _exercise():
            checkpointer = InMemorySaver()
            test_graph = agent.build_graph(checkpointer=checkpointer)

            # Helper to invoke graph with scripted tool calls on Turn 1 and controlled actions
            mode = {"step": ""}

            async def _handler(tool_names: list[str], messages):
                last_msg = messages[-1]
                if isinstance(last_msg, HumanMessage):
                    if mode["step"] == "propose_twice_same_turn":
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_p1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    if mode["step"] == "confirm_perm":
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_c1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    if mode["step"] == "confirm_chat_only":
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "set_conversation_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_co1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    if mode["step"] == "rogue_update_without_confirm":
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_rogue",
                                    "type": "tool_call",
                                }
                            ],
                        )
                elif mode["step"] == "propose_twice_same_turn":
                    # Simulate model trying to call update_default_vibe a second time in same turn
                    turn_msgs = agent._get_current_turn_messages(messages)
                    if len([m for m in turn_msgs if getattr(m, "name", None) == "update_default_vibe"]) == 1:
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_p2",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    return AIMessage(content="Do you want tactical permanently or just for this chat?")
                elif mode["step"] == "confirm_perm":
                    # Simulate model attempting to call update_default_vibe twice on confirmation turn
                    turn_msgs = agent._get_current_turn_messages(messages)
                    if len([m for m in turn_msgs if getattr(m, "name", None) == "update_default_vibe"]) == 1:
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_c2",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    return AIMessage(content="Updated default vibe.")
                return AIMessage(content="Done.")

            fake_llm = _ScriptedBaseLLM(_handler)

            with patch.object(agent, "get_base_llm", return_value=fake_llm):
                # Scenario A: Turn 1 stages pending_vibe_change; same-turn retry refuses DB write
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "warm")
                st = await test_graph.aget_state({"configurable": {"thread_id": "t-gate-1"}})
                self.assertEqual(st.values["pending_vibe_change"]["status"], "awaiting_confirmation")
                self.assertEqual(st.values["pending_vibe_change"]["proposed_turn_id"], 1)

                # Turn 2 ambiguous reply ("okay") clears pending_vibe_change; rogue tool call cannot update DB
                mode["step"] = "rogue_update_without_confirm"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="okay")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "warm")

                # Re-stage and test unrelated reply ("Actually, help me plan my assignment")
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                mode["step"] = "plain"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Actually, help me plan my assignment")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                st = await test_graph.aget_state({"configurable": {"thread_id": "t-gate-1"}})
                self.assertIsNone(st.values.get("pending_vibe_change"))
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "warm")

                # Re-stage and test expiry (>1 turn): Turn N unrelated, Turn N+1 "yes, permanently" is rejected!
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                mode["step"] = "plain"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Wait a second")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                mode["step"] = "confirm_perm"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="yes, permanently")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-1"}},
                )
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "warm")

                # Scenario B: Chat-only confirmation sets only vibe_override and clears pending_vibe_change
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-chat"}},
                )
                mode["step"] = "confirm_chat_only"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="just for this chat")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-chat"}},
                )
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "warm")
                st_chat = await test_graph.aget_state({"configurable": {"thread_id": "t-gate-chat"}})
                self.assertEqual(st_chat.values.get("vibe_override"), "tactical")
                self.assertIsNone(st_chat.values.get("pending_vibe_change"))

                # Scenario C: Permanent confirmation updates DB, clears current thread override & pending, preserves other thread's override
                await test_graph.aupdate_state(
                    {"configurable": {"thread_id": "t-other-thread"}},
                    {"user_id": "u_gate", "vibe_override": "playful"},
                )
                await test_graph.aupdate_state(
                    {"configurable": {"thread_id": "t-gate-perm"}},
                    {"user_id": "u_gate", "vibe_override": "calm"},
                )
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-perm"}},
                )
                mode["step"] = "confirm_perm_single"
                # Single validated confirmation updates DB and clears pending_vibe_change + vibe_override
                async def _single_confirm_handler(tool_names: list[str], messages):
                    last_msg = messages[-1]
                    if isinstance(last_msg, HumanMessage):
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "update_default_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_single_c1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    return AIMessage(content="Updated default vibe.")

                with patch.object(
                    agent,
                    "get_base_llm",
                    return_value=_ScriptedBaseLLM(_single_confirm_handler),
                ):
                    await test_graph.ainvoke(
                        {"messages": [HumanMessage(content="yes, permanently")], "user_id": "u_gate"},
                        config={"configurable": {"thread_id": "t-gate-perm"}},
                    )
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "tactical")
                st_perm = await test_graph.aget_state({"configurable": {"thread_id": "t-gate-perm"}})
                self.assertIsNone(st_perm.values.get("vibe_override"))
                self.assertIsNone(st_perm.values.get("pending_vibe_change"))
                # Other thread's override remains intact
                st_other = await test_graph.aget_state({"configurable": {"thread_id": "t-other-thread"}})
                self.assertEqual(st_other.values.get("vibe_override"), "playful")

                # Scenario D: Repeated confirmation tool call on same turn cannot consume pending action twice
                database.upsert_user_preferences("u_gate", vibe="warm")
                mode["step"] = "propose_twice_same_turn"
                await test_graph.ainvoke(
                    {"messages": [HumanMessage(content="Switch to tactical")], "user_id": "u_gate"},
                    config={"configurable": {"thread_id": "t-gate-double"}},
                )
                mode["step"] = "confirm_perm"
                with patch.object(
                    skills,
                    "upsert_user_preferences",
                    wraps=skills.upsert_user_preferences,
                ) as upsert_spy:
                    res = await test_graph.ainvoke(
                        {"messages": [HumanMessage(content="yes, permanently")], "user_id": "u_gate"},
                        config={"configurable": {"thread_id": "t-gate-double"}},
                    )
                self.assertEqual(upsert_spy.call_count, 1)
                self.assertEqual(database.get_user_preferences("u_gate")["vibe"], "tactical")
                tool_msgs = [m for m in res["messages"] if getattr(m, "name", None) == "update_default_vibe"]
                last_two = [json.loads(m.content)["status"] for m in tool_msgs[-2:]]
                self.assertEqual(last_two, ["updated", "confirmation_required"])

        asyncio.run(_exercise())


class TestRestConcurrencyOwnershipAndBriefing(PersonalityTestBase):
    def test_personality_preferences_rest_endpoints(self) -> None:
        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            TestClient(main.app) as client,
        ):
            res_get = client.get("/preferences/personality")
            self.assertEqual(res_get.status_code, 200)
            body = res_get.json()
            self.assertEqual(body["vibe"], "warm")
            self.assertEqual(len(body["presets"]), 6)
            self.assertTrue(body["preview_scenario"])

            res_put = client.put("/preferences/personality", json={"vibe": "analytical"})
            self.assertEqual(res_put.status_code, 200)
            self.assertEqual(res_put.json()["vibe"], "analytical")

            res_bad = client.put("/preferences/personality", json={"vibe": "invalid_vibe"})
            self.assertEqual(res_bad.status_code, 422)

    def test_thread_ownership_and_same_thread_concurrency(self) -> None:
        async def _exercise():
            checkpointer = InMemorySaver()
            test_graph = agent.build_graph(checkpointer=checkpointer)

            overlap_detected = False
            in_flight = 0

            async def _slow_handler(tool_names: list[str], messages):
                nonlocal overlap_detected, in_flight
                in_flight += 1
                if in_flight > 1:
                    overlap_detected = True
                try:
                    last = messages[-1]
                    if isinstance(last, HumanMessage) and "tactical" in last.content.lower():
                        await asyncio.sleep(0.05)
                        return AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "name": "set_conversation_vibe",
                                    "args": {"vibe": "tactical"},
                                    "id": "tc_conc",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    await asyncio.sleep(0.05)
                    return AIMessage(content="Serialized reply")
                finally:
                    in_flight -= 1

            fake_llm = _ScriptedBaseLLM(_slow_handler)

            with (
                patch.object(agent, "graph", test_graph),
                patch.object(agent, "get_base_llm", return_value=fake_llm),
                patch.object(main, "run_background_memory_extraction", new=AsyncMock()),
            ):
                transport = httpx.ASGITransport(app=main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    main.app.dependency_overrides[main.get_current_user_id] = lambda: "owner_a"

                    # Simultaneous requests to the same thread_id must serialize cleanly
                    r1, r2 = await asyncio.gather(
                        client.post("/chat", json={"message": "Be tactical just for this chat", "thread_id": "t-sync"}),
                        client.post("/chat", json={"message": "Plan my day", "thread_id": "t-sync"}),
                    )
                    self.assertFalse(overlap_detected)
                    self.assertEqual(r1.status_code, 200)
                    self.assertEqual(r2.status_code, 200)
                    self.assertEqual(r1.json()["vibe_override"], "tactical")
                    self.assertEqual(r2.json()["effective_vibe"], "tactical")

                    # SSE stream emits final resolved saved_vibe, vibe_override, effective_vibe
                    sse = await client.post(
                        "/chat/stream",
                        json={"message": "Quick check", "thread_id": "t-sync"},
                    )
                    self.assertEqual(sse.status_code, 200)
                    events = [
                        json.loads(line[6:])
                        for line in sse.text.splitlines()
                        if line.startswith("data: ")
                    ]
                    done_events = [e for e in events if e.get("done")]
                    self.assertEqual(len(done_events), 1)
                    self.assertEqual(done_events[0]["saved_vibe"], "warm")
                    self.assertEqual(done_events[0]["vibe_override"], "tactical")
                    self.assertEqual(done_events[0]["effective_vibe"], "tactical")

                    # Unauthorized user_b rejected on history & vibe endpoints (403)
                    main.app.dependency_overrides[main.get_current_user_id] = lambda: "intruder_b"
                    res_hist = await client.get("/chat/history/t-sync")
                    self.assertEqual(res_hist.status_code, 403)
                    res_vibe = await client.put("/chat/history/t-sync/vibe", json={"vibe": None})
                    self.assertEqual(res_vibe.status_code, 403)

                    # Owner can inspect history and clear override via PUT /chat/history/{id}/vibe
                    main.app.dependency_overrides[main.get_current_user_id] = lambda: "owner_a"
                    res_owner_hist = await client.get("/chat/history/t-sync")
                    self.assertEqual(res_owner_hist.status_code, 200)
                    self.assertEqual(res_owner_hist.json()["vibe_override"], "tactical")

                    res_clear = await client.put("/chat/history/t-sync/vibe", json={"vibe": None})
                    self.assertEqual(res_clear.status_code, 200)
                    self.assertIsNone(res_clear.json()["vibe_override"])
                    self.assertEqual(res_clear.json()["effective_vibe"], "warm")

                    # Next turn after UI 'x' clear must see saved default (no temporary override) in system prompt
                    captured_prompts: list[str] = []

                    async def _capture_handler(tool_names: list[str], messages):
                        captured_prompts.append(messages[0].content)
                        return AIMessage(content="Back to Warm.")

                    with patch.object(agent, "get_base_llm", return_value=_ScriptedBaseLLM(_capture_handler)):
                        res_after = await client.post(
                            "/chat",
                            json={"message": "What is the vibe now?", "thread_id": "t-sync"},
                        )
                    self.assertEqual(res_after.status_code, 200)
                    self.assertIsNone(res_after.json()["vibe_override"])
                    self.assertEqual(res_after.json()["effective_vibe"], "warm")
                    self.assertIn("Active Vibe: Warm (warm) (saved Settings default; no temporary chat override active)", captured_prompts[-1])
                    self.assertNotIn("(temporary override for this conversation only)", captured_prompts[-1])

        asyncio.run(_exercise())

    def test_briefing_preserves_signal_payloads_and_separates_cache_per_vibe(self) -> None:
        database.create_task_record(
            title="Overdue report",
            due_date="2020-01-01",
            due_time="09:00",
            duration_minutes=30,
            priority="high",
        )

        observed_calls: list[tuple[dict, str]] = []

        async def _fake_generate(signals: dict, memory_summary: str, vibe: str = "warm"):
            observed_calls.append((signals, vibe))
            return f"Summary ({vibe})", ["Check overdue tasks"]

        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            patch.object(main, "_generate_llm_briefing", side_effect=_fake_generate),
            TestClient(main.app) as client,
        ):
            r_warm_1 = client.get("/briefing")
            r_warm_2 = client.get("/briefing")
            self.assertEqual(r_warm_1.status_code, 200)
            self.assertEqual(r_warm_1.json()["summary"], "Summary (warm)")
            self.assertEqual(r_warm_2.json()["summary"], "Summary (warm)")
            self.assertEqual(len(observed_calls), 1)

            # Changing default vibe invalidates cache key and passes identical signal payload
            database.upsert_user_preferences("default_user", vibe="tactical")
            r_tac = client.get("/briefing")
            self.assertEqual(r_tac.status_code, 200)
            self.assertEqual(r_tac.json()["summary"], "Summary (tactical)")
            self.assertEqual(len(observed_calls), 2)
            self.assertEqual(observed_calls[0][0]["signal_fingerprint"], observed_calls[1][0]["signal_fingerprint"])
            self.assertEqual(observed_calls[0][0]["overdue_tasks"], observed_calls[1][0]["overdue_tasks"])


if __name__ == "__main__":
    unittest.main()
