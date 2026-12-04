"""
Phase C3 Verification Tests — AgentState Expansion, Per-Turn Resets & Dynamic Tool Binding
Tests deterministic prepare_context (0 LLM calls), 3-turn thread_id state isolation
(planned -> simple chat -> task), dynamic skill prompt + tool binding preserving CORE_TOOLS,
and tool_executor Command handling + mutated_state tracking.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import skills  # noqa: E402


class PhaseC3TestBase(unittest.TestCase):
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


class _ScriptedBoundLLM:
    """Fake bound LLM returned by fake_base_llm.bind_tools(tools)."""

    def __init__(self, tool_names: list[str], handler) -> None:
        self.tool_names = tool_names
        self._handler = handler

    async def ainvoke(self, messages):
        return await self._handler(self.tool_names, messages)


class _ScriptedBaseLLM:
    """Fake base LLM recording bind_tools() calls on every agent_node invocation."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.bound_tool_history: list[list[str]] = []

    def bind_tools(self, tools):
        tool_names = [t.name for t in tools]
        self.bound_tool_history.append(tool_names)
        return _ScriptedBoundLLM(tool_names, self._handler)


class TestPrepareContext(PhaseC3TestBase):
    def test_prepare_context_zero_llm_calls_and_populates_snapshots(self) -> None:
        database.upsert_memory(
            category="preference",
            key="timezone",
            content="America/New_York",
            user_id="user_ny",
        )
        database.upsert_memory(
            category="nutrition",
            key="diet_preference",
            content="Vegetarian, avoids peanuts",
            user_id="user_ny",
        )

        # Create a task due "today" in America/New_York
        tz_ny, _ = database.resolve_timezone(tz_name=None, user_id="user_ny")
        today_ny = database.datetime.now(database.timezone.utc).astimezone(tz_ny).date().isoformat()
        database.create_task_record(
            title="Submit Project Proposal",
            due_date=today_ny,
            due_time="15:00",
            duration_minutes=45,
            priority="high",
        )

        base_llm_spy = MagicMock()
        task_llm_spy = MagicMock()

        dirty_state: agent.AgentState = {
            "messages": [HumanMessage(content="What is my day like?")],
            "user_id": "user_ny",
            "context_summary": "stale context",
            "active_skills": ["nutrition", "planner"],
            "workflow_mode": "planned",
            "plan_steps": [{"id": "step_1", "description": "Old step", "status": "completed"}],
            "mutated_state": True,
            "verify_attempts": 2,
        }

        with (
            patch.object(agent, "get_base_llm", base_llm_spy),
            patch.object(agent, "get_task_llm", task_llm_spy),
        ):
            out = agent.prepare_context(dirty_state)

        # 0 LLM calls
        base_llm_spy.assert_not_called()
        task_llm_spy.assert_not_called()

        # Explicit per-turn resets
        self.assertEqual(out["user_id"], "user_ny")
        self.assertEqual(out["active_skills"], [])
        self.assertEqual(out["workflow_mode"], "direct")
        self.assertEqual(out["plan_steps"], [])
        self.assertIs(out["mutated_state"], False)
        self.assertEqual(out["verify_attempts"], 0)
        self.assertNotIn("messages", out)

        # Context summary contains local datetime + TZ, memory snapshot, and daily task snapshot
        summary = out["context_summary"]
        self.assertIn("Current local date and time:", summary)
        self.assertIn("America/New_York", summary)
        self.assertIn("Vegetarian, avoids peanuts", summary)
        self.assertIn(f"Daily Snapshot ({today_ny}, America/New_York):", summary)
        self.assertIn("Submit Project Proposal", summary)
        self.assertIn("45 min scheduled", summary)

        # Default user without timezone memory falls back to Asia/Kolkata
        out_default = agent.prepare_context(
            {
                "messages": [HumanMessage(content="Hi")],
                "user_id": "user_no_tz",
                "context_summary": "",
                "active_skills": ["lifestyle"],
                "workflow_mode": "planned",
                "plan_steps": [{"id": "s1", "description": "x", "status": "pending"}],
                "mutated_state": True,
                "verify_attempts": 1,
            }
        )
        self.assertIn("Asia/Kolkata", out_default["context_summary"])
        self.assertEqual(out_default["active_skills"], [])
        self.assertEqual(out_default["workflow_mode"], "direct")
        self.assertEqual(out_default["plan_steps"], [])
        self.assertIs(out_default["mutated_state"], False)
        self.assertEqual(out_default["verify_attempts"], 0)


class TestThreeTurnThreadIsolation(PhaseC3TestBase):
    def test_three_turn_thread_id_state_isolation_planned_to_chat_to_task(self) -> None:
        observed_agent_states: list[dict] = []
        observed_prompts: list[str] = []
        call_counter = {"n": 0}

        async def _scripted_handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            step = call_counter["n"]
            observed_prompts.append(messages[0].content)

            if step == 1:
                # Turn 1, call 1: activate planner + nutrition and set_execution_plan
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_names": ["planner", "nutrition"]},
                            "id": "tc_t1_skills",
                            "type": "tool_call",
                        },
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Suggest allergy-safe dinner",
                                        "status": "pending",
                                    }
                                ]
                            },
                            "id": "tc_t1_plan",
                            "type": "tool_call",
                        },
                    ],
                )
            if step == 2:
                # Turn 1, call 2: nutrition is active so validate_meal_ingredients is bound
                self.assertIn("validate_meal_ingredients", bound_names)
                return AIMessage(content="Here is your evening plan and safe dinner idea!")
            if step == 3:
                # Turn 2: simple chat turn -> back to CORE_TOOLS only
                self.assertNotIn("validate_meal_ingredients", bound_names)
                return AIMessage(content="I am doing well, thanks for asking!")
            if step == 4:
                # Turn 3, call 1: task turn -> add_task
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Buy groceries",
                                "due_date": "2026-12-05",
                                "due_time": "10:00",
                                "duration_minutes": 30,
                            },
                            "id": "tc_t3_add",
                            "type": "tool_call",
                        }
                    ],
                )
            # Turn 3, call 2: summarize added task
            return AIMessage(content="I added 'Buy groceries' for tomorrow at 10:00.")

        fake_base_llm = _ScriptedBaseLLM(_scripted_handler)
        orig_agent_node = agent.agent_node

        async def _spied_agent_node(state: agent.AgentState):
            observed_agent_states.append(
                {
                    "active_skills": list(state.get("active_skills") or []),
                    "workflow_mode": state.get("workflow_mode"),
                    "plan_steps": list(state.get("plan_steps") or []),
                    "mutated_state": state.get("mutated_state"),
                    "verify_attempts": state.get("verify_attempts"),
                    "message_count": len(state.get("messages") or []),
                }
            )
            return await orig_agent_node(state)

        async def _exercise():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "agent_node", _spied_agent_node),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                config = {"configurable": {"thread_id": "thread-c3-isolation"}}

                # Turn 1: Planned turn
                t1 = await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Plan my evening and dinner")],
                        "user_id": "user_c3",
                    },
                    config=config,
                )
                self.assertEqual(t1["active_skills"], ["planner", "nutrition"])
                self.assertEqual(t1["workflow_mode"], "planned")
                self.assertEqual(len(t1["plan_steps"]), 1)
                self.assertIs(t1["mutated_state"], False)
                self.assertIn("[Skill: planner]", observed_prompts[1])
                self.assertIn("[Skill: nutrition]", observed_prompts[1])

                # Simulate dirty verify_attempts and mutated_state from Turn 1 before Turn 2
                await graph.aupdate_state(
                    config,
                    {"verify_attempts": 2, "mutated_state": True},
                )

                # Turn 2: Simple chat turn on SAME thread_id
                t2 = await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="How are you?")],
                        "user_id": "user_c3",
                    },
                    config=config,
                )
                self.assertEqual(t2["active_skills"], [])
                self.assertEqual(t2["workflow_mode"], "direct")
                self.assertEqual(t2["plan_steps"], [])
                self.assertIs(t2["mutated_state"], False)
                self.assertEqual(t2["verify_attempts"], 0)
                self.assertNotIn("[Skill: planner]", observed_prompts[2])
                self.assertNotIn("[Skill: nutrition]", observed_prompts[2])

                # Turn 3: Task turn on SAME thread_id
                t3 = await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Add task Buy groceries tomorrow at 10am")],
                        "user_id": "user_c3",
                    },
                    config=config,
                )
                self.assertEqual(t3["active_skills"], [])
                self.assertEqual(t3["workflow_mode"], "direct")
                self.assertEqual(t3["plan_steps"], [])
                self.assertIs(t3["mutated_state"], True)
                self.assertEqual(t3["verify_attempts"], 0)

                return t1, t2, t3

        _, _, t3 = asyncio.run(_exercise())

        # Check state snapshot observed at the start of EVERY turn (right after prepare_context)
        # Call indices: 0 (T1 initial), 1 (T1 post-tools), 2 (T2 initial), 3 (T3 initial), 4 (T3 post-add_task)
        for turn_start_idx in (0, 2, 3):
            entry = observed_agent_states[turn_start_idx]
            self.assertEqual(entry["active_skills"], [])
            self.assertEqual(entry["workflow_mode"], "direct")
            self.assertEqual(entry["plan_steps"], [])
            self.assertIs(entry["mutated_state"], False)
            self.assertEqual(entry["verify_attempts"], 0)

        # Turn 3 post-add_task sees mutated_state == True
        self.assertIs(observed_agent_states[4]["mutated_state"], True)

        # Messages persisted across all 3 turns
        human_contents = [
            m.content for m in t3["messages"] if isinstance(m, HumanMessage)
        ]
        self.assertEqual(
            human_contents,
            [
                "Plan my evening and dinner",
                "How are you?",
                "Add task Buy groceries tomorrow at 10am",
            ],
        )
        # Task was actually persisted
        tasks = database.list_task_records()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["title"], "Buy groceries")


class TestDynamicToolBindingAndMutationTracking(PhaseC3TestBase):
    def test_dynamic_tool_binding_exposes_nutrition_tool_while_keeping_core_tools(self) -> None:
        core_names = [t.name for t in skills.CORE_TOOLS]
        captured_bindings: list[list[str]] = []

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            captured_bindings.append(bound_names)
            if len(captured_bindings) == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_names": ["nutrition"]},
                            "id": "tc_nutr_1",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(content="Nutrition skill is ready.")

        fake_base_llm = _ScriptedBaseLLM(_handler)

        async def _run():
            with patch.object(agent, "get_base_llm", return_value=fake_base_llm):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Check my dinner ingredients")],
                        "user_id": "user_nutr",
                    },
                    config={"configurable": {"thread_id": "thread-dynamic-tools"}},
                )

        asyncio.run(_run())

        self.assertEqual(len(captured_bindings), 2)
        initial_tools, post_activation_tools = captured_bindings

        # Before activation: all CORE_TOOLS bound, validate_meal_ingredients NOT bound
        for name in core_names:
            self.assertIn(name, initial_tools)
        self.assertNotIn("validate_meal_ingredients", initial_tools)

        # After activate_skill(["nutrition"]): validate_meal_ingredients IS bound AND all CORE_TOOLS stay bound
        for name in core_names:
            self.assertIn(name, post_activation_tools)
        self.assertIn("validate_meal_ingredients", post_activation_tools)
        self.assertNotIn("get_weather", post_activation_tools)

        # Activating core skill + nutrition must not produce duplicate tool bindings
        deduped = [t.name for t in agent.get_bound_tools(["tasks", "nutrition", "memory"])]
        self.assertEqual(len(deduped), len(set(deduped)))
        self.assertIn("validate_meal_ingredients", deduped)
        for name in core_names:
            self.assertIn(name, deduped)

    def test_tool_executor_sets_mutated_state_only_on_successful_task_writes(self) -> None:
        async def _run_executor(tool_calls):
            state: agent.AgentState = {
                "messages": [AIMessage(content="", tool_calls=tool_calls)],
                "user_id": "user_exec",
                "context_summary": "",
                "active_skills": [],
                "workflow_mode": "direct",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
            }
            return await agent.tool_executor(state)

        # 1. Read tool (get_tasks) does NOT set mutated_state
        res_get = asyncio.run(
            _run_executor(
                [{"name": "get_tasks", "args": {}, "id": "tc_get", "type": "tool_call"}]
            )
        )
        self.assertIsInstance(res_get, dict)
        self.assertNotIn("mutated_state", res_get)

        # 2. Failed write tool (invalid UUID on update_task) does NOT set mutated_state
        res_bad_update = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "update_task",
                        "args": {"task_id": "not-a-uuid", "title": "Nope"},
                        "id": "tc_bad_upd",
                        "type": "tool_call",
                    }
                ]
            )
        )
        self.assertNotIn("mutated_state", res_bad_update)

        # 3. Successful add_task sets mutated_state=True
        res_add = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "add_task",
                        "args": {"title": "Write tests", "due_date": "2026-12-06"},
                        "id": "tc_add",
                        "type": "tool_call",
                    }
                ]
            )
        )
        self.assertIs(res_add["mutated_state"], True)
        task_id = database.list_task_records()[0]["id"]

        # 4. Successful update_task sets mutated_state=True
        res_upd = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "update_task",
                        "args": {"task_id": task_id, "title": "Write C3 tests"},
                        "id": "tc_upd",
                        "type": "tool_call",
                    }
                ]
            )
        )
        self.assertIs(res_upd["mutated_state"], True)

        # 5. Successful complete_task sets mutated_state=True
        res_comp = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "complete_task",
                        "args": {"task_id": task_id},
                        "id": "tc_comp",
                        "type": "tool_call",
                    }
                ]
            )
        )
        self.assertIs(res_comp["mutated_state"], True)

        # 6. Successful delete_task sets mutated_state=True
        res_del = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "delete_task",
                        "args": {"task_id": task_id},
                        "id": "tc_del",
                        "type": "tool_call",
                    }
                ]
            )
        )
        self.assertIs(res_del["mutated_state"], True)

        # 7. Command tool (activate_skill) alongside successful add_task returns list with mutated_state=True
        res_mixed = asyncio.run(
            _run_executor(
                [
                    {
                        "name": "activate_skill",
                        "args": {"skill_names": ["planner"]},
                        "id": "tc_mix_act",
                        "type": "tool_call",
                    },
                    {
                        "name": "add_task",
                        "args": {"title": "Mixed command write"},
                        "id": "tc_mix_add",
                        "type": "tool_call",
                    },
                ]
            )
        )
        self.assertIsInstance(res_mixed, list)
        self.assertIn({"mutated_state": True}, res_mixed)


if __name__ == "__main__":
    unittest.main()
