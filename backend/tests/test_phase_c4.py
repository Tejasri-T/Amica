"""
Phase C4 Verification Tests — Planned Execution, Mid-Turn Skill Activation & Adaptive Replanning
Tests plan_steps injection into agent_node system context when workflow_mode == 'planned',
direct fast path (prepare_context -> agent_node -> END), mid-turn skill activation
(planner -> nutrition), and adaptive replanning without re-executing completed steps.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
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


class PhaseC4TestBase(unittest.TestCase):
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
    """Fake bound LLM returned by _ScriptedBaseLLM.bind_tools(tools)."""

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


class TestPlannedPromptInjection(unittest.TestCase):
    def test_build_system_prompt_injects_plan_steps_only_in_planned_mode(self) -> None:
        steps = [
            {"id": "step_1", "description": "Check 3pm deadline", "status": "completed"},
            {"id": "step_2", "description": "Suggest dinner", "status": "pending"},
        ]

        # Direct mode must NOT inject plan_steps even if a list is passed
        direct_prompt = agent.build_system_prompt(
            workflow_mode="direct",
            plan_steps=steps,
        )
        self.assertNotIn("CURRENT EXECUTION PLAN", direct_prompt)
        self.assertNotIn("step_1", direct_prompt)

        # Planned mode with empty plan_steps must NOT inject plan block
        empty_planned_prompt = agent.build_system_prompt(
            workflow_mode="planned",
            plan_steps=[],
        )
        self.assertNotIn("CURRENT EXECUTION PLAN", empty_planned_prompt)

        # Planned mode with non-empty plan_steps injects steps and replanning guidance
        planned_prompt = agent.build_system_prompt(
            workflow_mode="planned",
            plan_steps=steps,
        )
        self.assertIn("CURRENT EXECUTION PLAN (workflow_mode=planned):", planned_prompt)
        self.assertIn("- [completed] step_1: Check 3pm deadline", planned_prompt)
        self.assertIn("- [pending] step_2: Suggest dinner", planned_prompt)
        self.assertIn("'pending' to 'completed'", planned_prompt)
        self.assertIn("activate_skill", planned_prompt)
        self.assertIn("never re-run completed write operations", planned_prompt)


class TestMilestoneC4Integration(PhaseC4TestBase):
    def test_direct_fast_path_skips_tool_executor(self) -> None:
        executed_nodes: list[str] = []
        observed_prompts: list[str] = []

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            observed_prompts.append(messages[0].content)
            return AIMessage(content="Hi there! Doing great—how can I help you today?")

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_prepare = agent.prepare_context
        orig_agent = agent.agent_node
        orig_executor = agent.tool_executor

        def _spy_prepare(state: agent.AgentState):
            executed_nodes.append("prepare_context")
            return orig_prepare(state)

        async def _spy_agent(state: agent.AgentState):
            executed_nodes.append("agent_node")
            return await orig_agent(state)

        async def _spy_executor(state: agent.AgentState, config=None):
            executed_nodes.append("tool_executor")
            return await orig_executor(state, config=config)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "prepare_context", _spy_prepare),
                patch.object(agent, "agent_node", _spy_agent),
                patch.object(agent, "tool_executor", _spy_executor),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Hey Amica, how's it going?")],
                        "user_id": "user_fast",
                    },
                    config={"configurable": {"thread_id": "thread-c4-fast"}},
                )

        final_state = asyncio.run(_run())

        self.assertEqual(executed_nodes, ["prepare_context", "agent_node"])
        self.assertEqual(final_state["workflow_mode"], "direct")
        self.assertIs(final_state["mutated_state"], False)
        self.assertEqual(final_state["active_skills"], [])
        self.assertEqual(final_state["plan_steps"], [])
        self.assertEqual(len(observed_prompts), 1)
        self.assertNotIn("CURRENT EXECUTION PLAN", observed_prompts[0])
        self.assertNotIn("ACTIVE SKILL INSTRUCTIONS", observed_prompts[0])
        self.assertEqual(
            final_state["messages"][-1].content,
            "Hi there! Doing great—how can I help you today?",
        )

    def test_mid_turn_skill_activation_planner_then_nutrition(self) -> None:
        database.upsert_memory(
            category="health",
            key="allergy_peanuts",
            content="Allergic to peanuts",
            source="explicit",
            user_id="user_cross",
        )
        database.create_task_record(
            title="Submit Architecture Deck",
            due_date="2026-12-05",
            due_time="15:00",
            duration_minutes=60,
            priority="high",
        )

        observed_prompts: list[str] = []
        observed_bindings: list[list[str]] = []
        executed_nodes: list[str] = []
        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            step = call_counter["n"]
            observed_prompts.append(messages[0].content)
            observed_bindings.append(bound_names)

            if step == 1:
                # Start in planner skill + set initial execution plan
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_names": ["planner"]},
                            "id": "tc_c4_s1_skill",
                            "type": "tool_call",
                        },
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Review schedule around 3pm deadline",
                                        "status": "pending",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Suggest a healthy dinner",
                                        "status": "pending",
                                    },
                                ]
                            },
                            "id": "tc_c4_s1_plan",
                            "type": "tool_call",
                        },
                    ],
                )
            if step == 2:
                # Mid-turn: planner is active, nutrition is NOT yet active.
                # Inspect tasks and activate nutrition mid-turn for the dinner requirement.
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "get_tasks",
                            "args": {"due_date": "2026-12-05"},
                            "id": "tc_c4_s2_tasks",
                            "type": "tool_call",
                        },
                        {
                            "name": "activate_skill",
                            "args": {"skill_names": ["nutrition"]},
                            "id": "tc_c4_s2_nutr",
                            "type": "tool_call",
                        },
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Review schedule around 3pm deadline",
                                        "status": "completed",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Suggest a healthy dinner",
                                        "status": "pending",
                                    },
                                ]
                            },
                            "id": "tc_c4_s2_plan",
                            "type": "tool_call",
                        },
                    ],
                )
            if step == 3:
                # Now both planner & nutrition are active; validate_meal_ingredients is bound!
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "validate_meal_ingredients",
                            "args": {
                                "meal": "Grilled Lemon Salmon",
                                "ingredients": ["salmon", "lemon", "broccoli", "olive oil"],
                            },
                            "id": "tc_c4_s3_meal",
                            "type": "tool_call",
                        },
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Review schedule around 3pm deadline",
                                        "status": "completed",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Suggest a healthy dinner",
                                        "status": "completed",
                                    },
                                ]
                            },
                            "id": "tc_c4_s3_plan",
                            "type": "tool_call",
                        },
                    ],
                )

            return AIMessage(
                content=(
                    "You have 'Submit Architecture Deck' at 15:00. I've left buffer time before "
                    "3 PM and recommend peanut-free Grilled Lemon Salmon for dinner (note: "
                    "automated allergen checks are a guardrail, not a medical guarantee)."
                )
            )

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_prepare = agent.prepare_context
        orig_agent = agent.agent_node
        orig_executor = agent.tool_executor

        def _spy_prepare(state: agent.AgentState):
            executed_nodes.append("prepare_context")
            return orig_prepare(state)

        async def _spy_agent(state: agent.AgentState):
            executed_nodes.append("agent_node")
            return await orig_agent(state)

        async def _spy_executor(state: agent.AgentState, config=None):
            executed_nodes.append("tool_executor")
            return await orig_executor(state, config=config)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "prepare_context", _spy_prepare),
                patch.object(agent, "agent_node", _spy_agent),
                patch.object(agent, "tool_executor", _spy_executor),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [
                            HumanMessage(
                                content="Plan my day around my 3pm deadline and suggest a healthy dinner"
                            )
                        ],
                        "user_id": "user_cross",
                    },
                    config={"configurable": {"thread_id": "thread-c4-midturn"}},
                )

        final_state = asyncio.run(_run())

        self.assertEqual(
            executed_nodes,
            [
                "prepare_context",
                "agent_node",
                "tool_executor",
                "agent_node",
                "tool_executor",
                "agent_node",
                "tool_executor",
                "agent_node",
            ],
        )
        # Call 1: no skills yet, no plan yet
        self.assertNotIn("validate_meal_ingredients", observed_bindings[0])
        self.assertNotIn("CURRENT EXECUTION PLAN", observed_prompts[0])

        # Call 2: planner active + planned steps injected, nutrition not yet bound
        self.assertIn("[Skill: planner]", observed_prompts[1])
        self.assertNotIn("[Skill: nutrition]", observed_prompts[1])
        self.assertNotIn("validate_meal_ingredients", observed_bindings[1])
        self.assertIn("CURRENT EXECUTION PLAN (workflow_mode=planned):", observed_prompts[1])
        self.assertIn("- [pending] step_1: Review schedule around 3pm deadline", observed_prompts[1])

        # Call 3: mid-turn nutrition activated while keeping planner + core tools
        self.assertIn("[Skill: planner]", observed_prompts[2])
        self.assertIn("[Skill: nutrition]", observed_prompts[2])
        self.assertIn("validate_meal_ingredients", observed_bindings[2])
        for core_tool in skills.CORE_TOOLS:
            self.assertIn(core_tool.name, observed_bindings[2])
        self.assertIn("- [completed] step_1: Review schedule around 3pm deadline", observed_prompts[2])
        self.assertIn("- [pending] step_2: Suggest a healthy dinner", observed_prompts[2])

        # Call 4: all steps completed
        self.assertIn("- [completed] step_2: Suggest a healthy dinner", observed_prompts[3])

        # Verify validate_meal_ingredients actually ran and returned no_conflicts_found
        meal_tool_msgs = [
            m
            for m in final_state["messages"]
            if isinstance(m, ToolMessage) and m.name == "validate_meal_ingredients"
        ]
        self.assertEqual(len(meal_tool_msgs), 1)
        meal_payload = json.loads(meal_tool_msgs[0].content)
        self.assertEqual(meal_payload["status"], "no_conflicts_found")
        self.assertEqual(meal_payload["conflicts"], [])
        self.assertEqual(meal_payload["meal"], "Grilled Lemon Salmon")

        self.assertEqual(final_state["active_skills"], ["planner", "nutrition"])
        self.assertEqual(final_state["workflow_mode"], "planned")
        self.assertEqual(
            [s["status"] for s in final_state["plan_steps"]],
            ["completed", "completed"],
        )

    def test_adaptive_replanning_revises_step_without_rerunning_completed_step(self) -> None:
        # Existing 15:00 appointment causes a conflict on step_2
        database.create_task_record(
            title="Client Sync",
            due_date="2026-12-05",
            due_time="15:00",
            duration_minutes=60,
            priority="high",
        )

        observed_prompts: list[str] = []
        executed_tool_calls: list[tuple[str, dict]] = []
        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            step = call_counter["n"]
            observed_prompts.append(messages[0].content)

            if step == 1:
                # Create initial plan
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Add Morning Workout at 08:00",
                                        "status": "pending",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Schedule Deep Work at 15:00",
                                        "status": "pending",
                                    },
                                ]
                            },
                            "id": "tc_replan_1",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 2:
                # Execute step_1 write operation (only once!)
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Morning Workout",
                                "due_date": "2026-12-05",
                                "due_time": "08:00",
                                "duration_minutes": 45,
                            },
                            "id": "tc_replan_2_add1",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 3:
                # Mark step_1 completed while step_2 remains pending
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Add Morning Workout at 08:00",
                                        "status": "completed",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Schedule Deep Work at 15:00",
                                        "status": "pending",
                                    },
                                ]
                            },
                            "id": "tc_replan_3_plan",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 4:
                # Attempt step_2: check slot 15:00 (conflict) and also test error recovery
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "check_conflicts",
                            "args": {
                                "due_date": "2026-12-05",
                                "due_time": "15:00",
                                "duration_minutes": 60,
                            },
                            "id": "tc_replan_4_conflict",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 5:
                # Replan step_2 to 16:30 while preserving completed step_1 (never re-run step_1)
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Add Morning Workout at 08:00",
                                        "status": "completed",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Schedule Deep Work at 16:30 (avoid 15:00 conflict)",
                                        "status": "pending",
                                    },
                                ]
                            },
                            "id": "tc_replan_5_revise",
                            "type": "tool_call",
                        },
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Deep Work",
                                "due_date": "2026-12-05",
                                "due_time": "16:30",
                                "duration_minutes": 60,
                            },
                            "id": "tc_replan_5_add2",
                            "type": "tool_call",
                        },
                    ],
                )
            if step == 6:
                # Mark revised step_2 completed
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "set_execution_plan",
                            "args": {
                                "steps": [
                                    {
                                        "id": "step_1",
                                        "description": "Add Morning Workout at 08:00",
                                        "status": "completed",
                                    },
                                    {
                                        "id": "step_2",
                                        "description": "Schedule Deep Work at 16:30 (avoid 15:00 conflict)",
                                        "status": "completed",
                                    },
                                ]
                            },
                            "id": "tc_replan_6_done",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(
                content=(
                    "Scheduled Morning Workout at 08:00, skipped 15:00 due to Client Sync, "
                    "and moved Deep Work to 16:30."
                )
            )

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_executor = agent.tool_executor

        async def _spy_executor(state: agent.AgentState, config=None):
            last_msg = state["messages"][-1]
            for tc in getattr(last_msg, "tool_calls", []) or []:
                executed_tool_calls.append((tc["name"], tc["args"]))
            return await orig_executor(state, config=config)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "tool_executor", _spy_executor),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [
                            HumanMessage(
                                content="Schedule Morning Workout at 8am and Deep Work at 3pm tomorrow"
                            )
                        ],
                        "user_id": "user_replan",
                    },
                    config={"configurable": {"thread_id": "thread-c4-replan"}},
                )

        final_state = asyncio.run(_run())

        # Verify step_1 completed and step_2 pending were injected into agent_node system prompt
        self.assertIn("- [completed] step_1: Add Morning Workout at 08:00", observed_prompts[3])
        self.assertIn("- [pending] step_2: Schedule Deep Work at 15:00", observed_prompts[3])

        # Verify revised step_2 description appeared after replanning
        self.assertIn(
            "- [pending] step_2: Schedule Deep Work at 16:30 (avoid 15:00 conflict)",
            observed_prompts[5],
        )

        # Verify check_conflicts actually detected the Client Sync overlap at 15:00
        conflict_msgs = [
            m
            for m in final_state["messages"]
            if isinstance(m, ToolMessage) and m.name == "check_conflicts"
        ]
        self.assertEqual(len(conflict_msgs), 1)
        self.assertIn("Client Sync", conflict_msgs[0].content)

        # Verify step_1 write operation ('Morning Workout') was executed EXACTLY ONCE
        workout_adds = [
            args
            for name, args in executed_tool_calls
            if name == "add_task" and args.get("title") == "Morning Workout"
        ]
        self.assertEqual(len(workout_adds), 1)

        # Verify persisted tasks: Client Sync + Morning Workout + Deep Work (no duplicates)
        tasks = database.list_task_records()
        titles = sorted(t["title"] for t in tasks)
        self.assertEqual(titles, ["Client Sync", "Deep Work", "Morning Workout"])
        self.assertIs(final_state["mutated_state"], True)
        self.assertEqual(final_state["workflow_mode"], "planned")
        self.assertEqual(
            final_state["plan_steps"],
            [
                {
                    "id": "step_1",
                    "description": "Add Morning Workout at 08:00",
                    "status": "completed",
                },
                {
                    "id": "step_2",
                    "description": "Schedule Deep Work at 16:30 (avoid 15:00 conflict)",
                    "status": "completed",
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
