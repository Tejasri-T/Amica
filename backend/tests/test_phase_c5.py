"""
Phase C5 Verification Tests — Deterministic verify_plan Node & Bounded Correction Loop
Tests deterministic verification (0 LLM calls) against persisted DB state:
- Conditional routing: (workflow_mode == 'planned' or mutated_state) and verify_attempts < 2
- Schedule overlap detection & self-correction loop
- Dependency scheduling invariant (incomplete scheduled parent vs child start)
- Allergen guardrail (structured validate_meal_ingredients outputs + draft-text fallback)
- requires_user_input direct exit without burning retries
- Bounded retry cap termination (max 2 retries)
- Thread history filtering of internal verify_plan feedback messages
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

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


class PhaseC5TestBase(unittest.TestCase):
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


def _today_local_iso(user_id: str = "default_user") -> str:
    tz, _ = database.resolve_timezone(user_id=user_id)
    return datetime.now(timezone.utc).astimezone(tz).date().isoformat()


class TestVerifyPlanDeterministicChecks(PhaseC5TestBase):
    def test_verify_plan_runs_with_zero_llm_calls_and_reports_overlap_and_dependency_order(self) -> None:
        today = _today_local_iso("user_c5_unit")
        parent, _ = database.create_task_record(
            title="Draft Architecture Doc",
            due_date=today,
            due_time="14:00",
            duration_minutes=60,
        )
        child, _ = database.create_task_record(
            title="Review Architecture Doc",
            due_date=today,
            due_time="10:00",
            duration_minutes=45,
            depends_on_ids=[parent["id"]],
        )
        overlap_task, _ = database.create_task_record(
            title="Design Sync",
            due_date=today,
            due_time="14:30",
            duration_minutes=60,
        )

        base_llm_spy = MagicMock()
        task_llm_spy = MagicMock()
        state: agent.AgentState = {
            "messages": [
                HumanMessage(content="Organize my tasks today"),
                AIMessage(content="I have scheduled your tasks for today."),
            ],
            "user_id": "user_c5_unit",
            "context_summary": "",
            "active_skills": ["tasks", "memory"],
            "workflow_mode": "planned",
            "plan_steps": [],
            "mutated_state": True,
            "verify_attempts": 0,
            "verification_result": None,
        }

        with (
            patch.object(agent, "get_base_llm", base_llm_spy),
            patch.object(agent, "get_task_llm", task_llm_spy),
        ):
            out = agent.verify_plan(state)

        base_llm_spy.assert_not_called()
        task_llm_spy.assert_not_called()

        validation = out["verification_result"]
        self.assertIs(validation["valid"], False)
        issue_types = {issue["type"] for issue in validation["issues"]}
        self.assertEqual(issue_types, {"schedule_overlap", "dependency_order"})

        overlap_issue = next(i for i in validation["issues"] if i["type"] == "schedule_overlap")
        self.assertEqual(set(overlap_issue["task_ids"]), {parent["id"], overlap_task["id"]})
        self.assertEqual(overlap_issue["severity"], "error")
        self.assertIs(overlap_issue["requires_user_input"], False)
        self.assertIn("14:30", overlap_issue["message"])
        self.assertIn("15:00", overlap_issue["message"])

        dep_issue = next(i for i in validation["issues"] if i["type"] == "dependency_order")
        self.assertEqual(dep_issue["task_ids"], [child["id"], parent["id"]])
        self.assertEqual(dep_issue["severity"], "error")
        self.assertIs(dep_issue["requires_user_input"], False)

        # Completing parent resolves dependency_order; moving overlap_task resolves overlap
        database.complete_task_record(parent["id"])
        database.update_task_record(overlap_task["id"], due_time="16:00")
        out_clean = agent.verify_plan(state)
        self.assertEqual(out_clean["verification_result"], {"valid": True, "issues": []})

    def test_unscheduled_dependency_does_not_trigger_dependency_order_issue(self) -> None:
        today = _today_local_iso("user_unsched")
        unsched_parent, _ = database.create_task_record(title="Buy Paint")
        child, _ = database.create_task_record(
            title="Paint Fence",
            due_date=today,
            due_time="11:00",
            duration_minutes=60,
            depends_on_ids=[unsched_parent["id"]],
        )
        self.assertIsNotNone(child)

        result = agent.evaluate_plan_verification(
            {
                "messages": [HumanMessage(content="Schedule painting"), AIMessage(content="Done.")],
                "user_id": "user_unsched",
                "context_summary": "",
                "active_skills": [],
                "workflow_mode": "direct",
                "plan_steps": [],
                "mutated_state": True,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertEqual(result, {"valid": True, "issues": []})

    def test_allergen_guardrail_tool_output_and_draft_fallback_boundaries(self) -> None:
        database.upsert_memory(
            category="health",
            key="allergy_peanuts",
            content="Allergic to peanuts",
            user_id="user_alg",
        )
        database.upsert_memory(
            category="health",
            key="allergy_dairy",
            content="Lactose intolerance (dairy)",
            user_id="user_alg",
        )

        # 1. No meal tool called + affirmative allergen in draft -> flagged
        bad_draft = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Dinner ideas?"),
                    AIMessage(content="Try Thai Peanut Noodles with creamy cheese sauce."),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertIs(bad_draft["valid"], False)
        self.assertEqual(bad_draft["issues"][0]["type"], "allergen_conflict")
        self.assertIn("peanuts", bad_draft["issues"][0]["message"])

        # 2. Negated mentions + plant milk ("almond milk") -> safe (no false positive)
        safe_draft = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Dinner ideas?"),
                    AIMessage(
                        content=(
                            "Since you are allergic to peanuts and dairy, avoid peanuts and "
                            "enjoy peanut-free grilled salmon with steamed broccoli and almond milk."
                        )
                    ),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertEqual(safe_draft, {"valid": True, "issues": []})

        # 3. Structured validate_meal_ingredients returned safe=False -> flagged
        tool_fail = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Check pad thai"),
                    ToolMessage(
                        content=json.dumps(
                            {
                                "safe": False,
                                "matched_allergens": ["peanuts"],
                                "meal": "Peanut Pad Thai",
                            }
                        ),
                        tool_call_id="tc_1",
                        name="validate_meal_ingredients",
                    ),
                    AIMessage(content="You could have Pad Thai tonight."),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertIs(tool_fail["valid"], False)
        self.assertEqual(tool_fail["issues"][0]["type"], "allergen_conflict")
        self.assertIn("Peanut Pad Thai", tool_fail["issues"][0]["message"])

        # 4. Prior turn's unsafe validate_meal_ingredients does NOT leak into a new turn
        new_turn_clean = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Check pad thai"),
                    ToolMessage(
                        content=json.dumps(
                            {
                                "safe": False,
                                "matched_allergens": ["peanuts"],
                                "meal": "Peanut Pad Thai",
                            }
                        ),
                        tool_call_id="tc_old",
                        name="validate_meal_ingredients",
                    ),
                    AIMessage(content="Skip Peanut Pad Thai."),
                    HumanMessage(content="Give me a safe breakfast"),
                    ToolMessage(
                        content=json.dumps(
                            {
                                "safe": True,
                                "matched_allergens": [],
                                "meal": "Berry Oat Bowl",
                            }
                        ),
                        tool_call_id="tc_new",
                        name="validate_meal_ingredients",
                    ),
                    AIMessage(content="Enjoy a Berry Oat Bowl with almond milk!"),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertEqual(new_turn_clean, {"valid": True, "issues": []})

        # 5. New status/conflicts schema: 'unsafe' flags, 'no_restrictions_on_file' does not clear unsafe draft
        new_schema_unsafe = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Check pad thai"),
                    ToolMessage(
                        content=json.dumps(
                            {
                                "status": "unsafe",
                                "conflicts": [{"ingredient": "peanuts", "restriction": "peanuts"}],
                                "restrictions_checked": 2,
                                "meal": "Peanut Pad Thai",
                            }
                        ),
                        tool_call_id="tc_new_unsafe",
                        name="validate_meal_ingredients",
                    ),
                    AIMessage(content="You could have Pad Thai tonight."),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertIs(new_schema_unsafe["valid"], False)
        self.assertEqual(new_schema_unsafe["issues"][0]["type"], "allergen_conflict")

        unverified_draft = agent.evaluate_plan_verification(
            {
                "messages": [
                    HumanMessage(content="Check noodles"),
                    ToolMessage(
                        content=json.dumps(
                            {
                                "status": "no_restrictions_on_file",
                                "conflicts": [],
                                "restrictions_checked": 0,
                                "meal": "Peanut Noodles",
                            }
                        ),
                        tool_call_id="tc_unverified",
                        name="validate_meal_ingredients",
                    ),
                    AIMessage(content="Try Peanut Noodles."),
                ],
                "user_id": "user_alg",
                "context_summary": "",
                "active_skills": ["nutrition"],
                "workflow_mode": "planned",
                "plan_steps": [],
                "mutated_state": False,
                "verify_attempts": 0,
                "verification_result": None,
            }
        )
        self.assertIs(unverified_draft["valid"], False)
        self.assertEqual(unverified_draft["issues"][0]["type"], "allergen_conflict")

    def test_should_continue_routing_gate(self) -> None:
        base_msg = [AIMessage(content="Done.")]
        self.assertEqual(
            agent.should_continue(
                {
                    "messages": base_msg,
                    "workflow_mode": "direct",
                    "mutated_state": False,
                    "verify_attempts": 0,
                }
            ),
            "__end__",
        )
        self.assertEqual(
            agent.should_continue(
                {
                    "messages": base_msg,
                    "workflow_mode": "planned",
                    "mutated_state": False,
                    "verify_attempts": 0,
                }
            ),
            "verify_plan",
        )
        self.assertEqual(
            agent.should_continue(
                {
                    "messages": base_msg,
                    "workflow_mode": "direct",
                    "mutated_state": True,
                    "verify_attempts": 1,
                }
            ),
            "verify_plan",
        )
        self.assertEqual(
            agent.should_continue(
                {
                    "messages": base_msg,
                    "workflow_mode": "planned",
                    "mutated_state": True,
                    "verify_attempts": 2,
                }
            ),
            "__end__",
        )


class TestVerifyPlanBoundedLoopIntegration(PhaseC5TestBase):
    def test_overlap_caught_and_self_corrected_in_loop(self) -> None:
        today = _today_local_iso("user_loop_overlap")
        database.create_task_record(
            title="Client Sync",
            due_date=today,
            due_time="15:00",
            duration_minutes=60,
        )

        executed_nodes: list[str] = []
        observed_feedback: list[str] = []
        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            step = call_counter["n"]
            if step == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Deep Work",
                                "due_date": today,
                                "due_time": "15:30",
                                "duration_minutes": 60,
                            },
                            "id": "tc_ov_1",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 2:
                # Draft ignores the overlap warning -> triggers verify_plan failure
                return AIMessage(content="I have scheduled Deep Work at 15:30.")
            if step == 3:
                # Agent receives verify_plan feedback and updates Deep Work to 16:30
                observed_feedback.append(messages[-1].content)
                deep_work = next(
                    t for t in database.list_task_records() if t["title"] == "Deep Work"
                )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "update_task",
                            "args": {
                                "task_id": deep_work["id"],
                                "due_time": "16:30",
                            },
                            "id": "tc_ov_2",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(content="Moved Deep Work to 16:30 so it no longer overlaps Client Sync.")

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_verify = agent.verify_plan
        orig_agent = agent.agent_node

        async def _spy_agent(state: agent.AgentState):
            executed_nodes.append("agent_node")
            return await orig_agent(state)

        def _spy_verify(state: agent.AgentState):
            executed_nodes.append("verify_plan")
            return orig_verify(state)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "agent_node", _spy_agent),
                patch.object(agent, "verify_plan", _spy_verify),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                config = {"configurable": {"thread_id": "thread-c5-overlap-fix"}}
                final_state = await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Schedule Deep Work at 3:30pm today")],
                        "user_id": "user_loop_overlap",
                    },
                    config=config,
                )
                # Also verify get_thread_history hides internal verify_plan feedback
                with patch.object(agent, "graph", graph):
                    history = await agent.get_thread_history("thread-c5-overlap-fix")
                return final_state, history

        final_state, history = asyncio.run(_run())

        self.assertEqual(
            executed_nodes,
            ["agent_node", "agent_node", "verify_plan", "agent_node", "agent_node", "verify_plan"],
        )
        self.assertEqual(len(observed_feedback), 1)
        self.assertIn("schedule_overlap", observed_feedback[0])
        self.assertEqual(final_state["verify_attempts"], 1)
        self.assertEqual(final_state["verification_result"], {"valid": True, "issues": []})

        tasks_by_title = {t["title"]: t for t in database.list_task_records()}
        self.assertEqual(tasks_by_title["Deep Work"]["due_time"], "16:30:00")
        self.assertEqual([h["role"] for h in history], ["user", "assistant", "assistant"])

    def test_dependency_order_caught_and_self_corrected_in_loop(self) -> None:
        today = _today_local_iso("user_loop_dep")
        parent, _ = database.create_task_record(
            title="Write Draft",
            due_date=today,
            due_time="14:00",
            duration_minutes=60,
        )

        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            step = call_counter["n"]
            if step == 1:
                # Non-overlapping (10:00 vs 14:00), but child starts before incomplete parent ends
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Submit Final",
                                "due_date": today,
                                "due_time": "10:00",
                                "duration_minutes": 30,
                                "depends_on_ids": [parent["id"]],
                            },
                            "id": "tc_dep_1",
                            "type": "tool_call",
                        }
                    ],
                )
            if step == 2:
                return AIMessage(content="Scheduled Submit Final at 10:00.")
            if step == 3:
                self.assertIn("dependency_order", messages[-1].content)
                child = next(
                    t for t in database.list_task_records() if t["title"] == "Submit Final"
                )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "update_task",
                            "args": {
                                "task_id": child["id"],
                                "due_time": "15:00",
                            },
                            "id": "tc_dep_2",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(content="Moved Submit Final to 15:00, right after Write Draft ends.")

        fake_base_llm = _ScriptedBaseLLM(_handler)

        async def _run():
            with patch.object(agent, "get_base_llm", return_value=fake_base_llm):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Schedule Submit Final dependent on Write Draft")],
                        "user_id": "user_loop_dep",
                    },
                    config={"configurable": {"thread_id": "thread-c5-dep-fix"}},
                )

        final_state = asyncio.run(_run())
        self.assertEqual(final_state["verify_attempts"], 1)
        self.assertEqual(final_state["verification_result"], {"valid": True, "issues": []})
        tasks_by_title = {t["title"]: t for t in database.list_task_records()}
        self.assertEqual(tasks_by_title["Submit Final"]["due_time"], "15:00:00")

    def test_requires_user_input_exits_directly_without_retrying(self) -> None:
        today = _today_local_iso("user_confirm")
        database.create_task_record(
            title="Team Standup",
            due_date=today,
            due_time="09:00",
            duration_minutes=60,
        )

        executed_nodes: list[str] = []
        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Laundry",
                                "due_date": today,
                                "due_time": "09:15",
                                "duration_minutes": 30,
                            },
                            "id": "tc_req_1",
                            "type": "tool_call",
                        }
                    ],
                )
            return AIMessage(
                content=(
                    "Laundry at 09:15 overlaps with Team Standup (09:00-10:00). "
                    "Would you like me to move Laundry to 10:00 or keep both?"
                )
            )

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_agent = agent.agent_node
        orig_verify = agent.verify_plan

        async def _spy_agent(state: agent.AgentState):
            executed_nodes.append("agent_node")
            return await orig_agent(state)

        def _spy_verify(state: agent.AgentState):
            executed_nodes.append("verify_plan")
            return orig_verify(state)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "agent_node", _spy_agent),
                patch.object(agent, "verify_plan", _spy_verify),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Add Laundry at 9:15am")],
                        "user_id": "user_confirm",
                    },
                    config={"configurable": {"thread_id": "thread-c5-user-input"}},
                )

        final_state = asyncio.run(_run())

        self.assertEqual(executed_nodes, ["agent_node", "agent_node", "verify_plan"])
        self.assertEqual(call_counter["n"], 2)
        self.assertEqual(final_state["verify_attempts"], 0)
        self.assertIs(final_state["verification_result"]["valid"], False)
        self.assertTrue(final_state["verification_result"]["issues"][0]["requires_user_input"])

    def test_retry_cap_terminates_after_two_retries(self) -> None:
        today = _today_local_iso("user_cap")
        database.create_task_record(
            title="Existing Block",
            due_date=today,
            due_time="11:00",
            duration_minutes=60,
        )

        executed_nodes: list[str] = []
        call_counter = {"n": 0}

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            call_counter["n"] += 1
            if call_counter["n"] == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "add_task",
                            "args": {
                                "title": "Conflicting Task",
                                "due_date": today,
                                "due_time": "11:15",
                                "duration_minutes": 45,
                            },
                            "id": "tc_cap_1",
                            "type": "tool_call",
                        }
                    ],
                )
            # Stubbornly ignore verification feedback on initial + retry 1 + retry 2
            return AIMessage(content="Conflicting Task remains at 11:15.")

        fake_base_llm = _ScriptedBaseLLM(_handler)
        orig_agent = agent.agent_node
        orig_verify = agent.verify_plan

        async def _spy_agent(state: agent.AgentState):
            executed_nodes.append("agent_node")
            return await orig_agent(state)

        def _spy_verify(state: agent.AgentState):
            executed_nodes.append("verify_plan")
            return orig_verify(state)

        async def _run():
            with (
                patch.object(agent, "get_base_llm", return_value=fake_base_llm),
                patch.object(agent, "agent_node", _spy_agent),
                patch.object(agent, "verify_plan", _spy_verify),
            ):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Add Conflicting Task at 11:15am")],
                        "user_id": "user_cap",
                    },
                    config={"configurable": {"thread_id": "thread-c5-retry-cap"}},
                )

        final_state = asyncio.run(_run())

        # Initial (2 LLM calls w/ tool) -> verify_plan (1) -> retry 1 -> verify_plan (2) -> retry 2 -> END
        self.assertEqual(
            executed_nodes,
            ["agent_node", "agent_node", "verify_plan", "agent_node", "verify_plan", "agent_node"],
        )
        self.assertEqual(call_counter["n"], 4)
        self.assertEqual(final_state["verify_attempts"], 2)
        self.assertIs(final_state["verification_result"]["valid"], False)
        self.assertEqual(
            final_state["verification_result"]["issues"][0]["type"],
            "schedule_overlap",
        )


if __name__ == "__main__":
    unittest.main()
