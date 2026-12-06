"""
Phase C2 Verification Tests — Progressive Skill Registry
Tests skill registry metadata, idempotent activate_skill + unknown skill handling,
set_execution_plan Command validation, validate_meal_ingredients allergen guardrail,
get_tools_for_skills / get_skill_instructions, and StateGraph ToolNode integration.
"""

from __future__ import annotations

import operator
import os
import sys
import unittest
from pathlib import Path
from typing import Annotated, Literal, Sequence, TypedDict
from unittest.mock import patch

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import database  # noqa: E402
import skills  # noqa: E402


class _SkillGraphState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], operator.add]
    active_skills: list[str]
    workflow_mode: Literal["direct", "planned"]
    plan_steps: list[dict]


def _build_skill_tool_graph():
    graph = StateGraph(_SkillGraphState)
    graph.add_node("tools", ToolNode(skills.CORE_TOOLS))
    graph.set_entry_point("tools")
    graph.add_edge("tools", END)
    return graph.compile()


class PhaseC2TestBase(unittest.TestCase):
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


class TestSkillRegistryMetadata(unittest.TestCase):
    def test_registry_contains_expected_skills_and_metadata(self) -> None:
        self.assertEqual(
            set(skills.SKILL_REGISTRY.keys()),
            {"tasks", "memory", "lifestyle", "nutrition", "fitness", "wellbeing", "planner"},
        )
        for name, skill in skills.SKILL_REGISTRY.items():
            self.assertEqual(skill["name"], name)
            self.assertIsInstance(skill["description"], str)
            self.assertTrue(skill["description"].strip())
            self.assertIsInstance(skill["instructions"], str)
            self.assertTrue(skill["instructions"].strip())
            self.assertIsInstance(skill["tools"], list)
            self.assertIsInstance(skill["requires_context"], list)
            self.assertIsInstance(skill["verification"], list)

        self.assertEqual(
            skills.SKILL_REGISTRY["lifestyle"]["requires_context"],
            ["wardrobe", "style_preferences"],
        )
        self.assertEqual(
            skills.SKILL_REGISTRY["nutrition"]["requires_context"],
            ["allergies", "dietary_preferences"],
        )
        self.assertEqual(
            skills.SKILL_REGISTRY["nutrition"]["verification"],
            ["ingredient_allergy_check"],
        )
        self.assertIn(
            "not a medical guarantee",
            skills.SKILL_REGISTRY["nutrition"]["instructions"].lower(),
        )
        self.assertIn(
            "confirmation",
            skills.SKILL_REGISTRY["planner"]["instructions"].lower(),
        )

    def test_skills_module_is_decoupled_from_agent(self) -> None:
        source = (SERVER_DIR / "skills.py").read_text(encoding="utf-8")
        self.assertNotIn("import agent", source)
        self.assertNotIn("from agent", source)


class TestActivateSkillCommand(unittest.TestCase):
    def test_activate_skill_idempotent_and_graceful_unknown_error(self) -> None:
        app = _build_skill_tool_graph()

        # First activation
        ai_1 = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "activate_skill",
                    "args": {"skill_names": ["nutrition"]},
                    "id": "call_act_1",
                    "type": "tool_call",
                }
            ],
        )
        res_1 = app.invoke(
            {
                "messages": [ai_1],
                "active_skills": [],
                "workflow_mode": "direct",
                "plan_steps": [],
            }
        )
        self.assertEqual(res_1["active_skills"], ["nutrition"])
        tool_msg_1 = res_1["messages"][-1]
        self.assertIsInstance(tool_msg_1, ToolMessage)
        self.assertEqual(tool_msg_1.tool_call_id, "call_act_1")
        self.assertIn("Activated skill(s): nutrition", tool_msg_1.content)

        # Activating same skill again + a new skill must not duplicate entries
        ai_2 = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "activate_skill",
                    "args": {"skill_names": ["nutrition", "planner", "nutrition"]},
                    "id": "call_act_2",
                    "type": "tool_call",
                }
            ],
        )
        res_2 = app.invoke(
            {
                "messages": [ai_2],
                "active_skills": res_1["active_skills"],
                "workflow_mode": "direct",
                "plan_steps": [],
            }
        )
        self.assertEqual(res_2["active_skills"], ["nutrition", "planner"])
        self.assertIn("already active: nutrition", res_2["messages"][-1].content)

        # Unknown skill returns graceful error Command without mutating active_skills
        cmd_unknown = skills.activate_skill.func(
            skill_names=["nonexistent_skill"],
            state={"active_skills": ["nutrition", "planner"]},
            tool_call_id="call_act_3",
        )
        self.assertIsInstance(cmd_unknown, Command)
        self.assertEqual(
            cmd_unknown.update["active_skills"],
            ["nutrition", "planner"],
        )
        unknown_msg = cmd_unknown.update["messages"][0]
        self.assertIsInstance(unknown_msg, ToolMessage)
        self.assertIn("Unknown skill(s): nonexistent_skill", unknown_msg.content)

        # Mixed valid + unknown activates valid skill and flags unknown skill
        cmd_mixed = skills.activate_skill.func(
            skill_names=["lifestyle", "bogus_skill"],
            state={"active_skills": ["nutrition"]},
            tool_call_id="call_act_4",
        )
        self.assertEqual(cmd_mixed.update["active_skills"], ["nutrition", "lifestyle"])
        mixed_msg = cmd_mixed.update["messages"][0].content
        self.assertIn("Activated skill(s): lifestyle", mixed_msg)
        self.assertIn("Unknown skill(s): bogus_skill", mixed_msg)


class TestSetExecutionPlanCommand(unittest.TestCase):
    def test_set_execution_plan_returns_valid_command_with_stable_ids(self) -> None:
        steps = [
            {"id": "step_1", "description": "Add workout task", "status": "completed"},
            {"id": "step_2", "description": "Schedule dinner prep", "status": "pending"},
        ]

        cmd = skills.set_execution_plan.invoke(
            {
                "name": "set_execution_plan",
                "args": {"steps": steps},
                "id": "call_plan_1",
                "type": "tool_call",
            }
        )
        self.assertIsInstance(cmd, Command)
        self.assertEqual(cmd.update["workflow_mode"], "planned")
        self.assertEqual(cmd.update["plan_steps"], steps)
        self.assertEqual(cmd.update["messages"][0].tool_call_id, "call_plan_1")

        # Also verify end-to-end inside StateGraph ToolNode
        app = _build_skill_tool_graph()
        ai_msg = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "set_execution_plan",
                    "args": {"steps": steps},
                    "id": "call_plan_graph",
                    "type": "tool_call",
                }
            ],
        )
        state_out = app.invoke(
            {
                "messages": [ai_msg],
                "active_skills": [],
                "workflow_mode": "direct",
                "plan_steps": [],
            }
        )
        self.assertEqual(state_out["workflow_mode"], "planned")
        self.assertEqual(state_out["plan_steps"], steps)
        self.assertEqual([s["id"] for s in state_out["plan_steps"]], ["step_1", "step_2"])

    def test_set_execution_plan_supports_extended_statuses_and_preserves_finished(self) -> None:
        initial_steps = [
            {"id": "step_1", "description": "Check calendar", "status": "completed"},
            {"id": "step_2", "description": "Confirm reschedule", "status": "blocked"},
            {"id": "step_3", "description": "Optional meal check", "status": "skipped"},
            {"id": "step_4", "description": "Retry sync", "status": "failed"},
        ]
        cmd_ok = skills.set_execution_plan.func(
            steps=initial_steps,
            tool_call_id="call_ext_ok",
            state={"plan_steps": []},
        )
        self.assertEqual(cmd_ok.update["workflow_mode"], "planned")
        self.assertEqual(cmd_ok.update["plan_steps"], initial_steps)

        # Attempting to reset a completed step to pending must be rejected
        cmd_reset = skills.set_execution_plan.func(
            steps=[
                {"id": "step_1", "description": "Check calendar", "status": "pending"},
                {"id": "step_3", "description": "Optional meal check", "status": "skipped"},
            ],
            tool_call_id="call_ext_reset",
            state={"plan_steps": initial_steps},
        )
        self.assertNotIn("plan_steps", cmd_reset.update)
        self.assertIn("already 'completed'", cmd_reset.update["messages"][0].content)

        # Attempting to drop a skipped step when replanning must be rejected
        cmd_drop = skills.set_execution_plan.func(
            steps=[
                {"id": "step_1", "description": "Check calendar", "status": "completed"},
                {"id": "step_2", "description": "Confirm reschedule", "status": "pending"},
            ],
            tool_call_id="call_ext_drop",
            state={"plan_steps": initial_steps},
        )
        self.assertNotIn("plan_steps", cmd_drop.update)
        self.assertIn("must be preserved", cmd_drop.update["messages"][0].content)

    def test_set_execution_plan_rejects_invalid_steps_gracefully(self) -> None:
        invalid_cases = [
            [],
            [{"id": "step_1", "description": "Bad status", "status": "in_progress"}],
            [{"id": "", "description": "Missing id", "status": "pending"}],
            [
                {"id": "step_1", "description": "First", "status": "pending"},
                {"id": "step_1", "description": "Duplicate ID", "status": "completed"},
            ],
        ]
        for idx, bad_steps in enumerate(invalid_cases):
            cmd = skills.set_execution_plan.func(
                steps=bad_steps,
                tool_call_id=f"call_bad_{idx}",
            )
            self.assertIsInstance(cmd, Command)
            self.assertNotIn("workflow_mode", cmd.update)
            self.assertNotIn("plan_steps", cmd.update)
            self.assertIn("Invalid execution plan", cmd.update["messages"][0].content)


class TestValidateMealIngredients(PhaseC2TestBase):
    def test_flags_known_allergy_and_passes_safe_ingredients(self) -> None:
        database.upsert_memory(
            category="health",
            key="diet_allergy_peanuts",
            content="Allergic to peanuts",
            source="explicit",
            user_id="user_1",
        )
        database.upsert_memory(
            category="nutrition",
            key="diet_goal",
            content="Prefers high protein vegetarian meals",
            source="explicit",
            user_id="user_1",
        )

        unsafe = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Pad Thai",
                "ingredients": ["rice noodles", "peanut sauce", "tofu", "lime"],
                "user_id": "user_1",
            }
        )
        self.assertEqual(unsafe["status"], "unsafe")
        self.assertEqual(unsafe["meal"], "Pad Thai")
        self.assertEqual(unsafe["restrictions_checked"], 1)
        self.assertTrue(
            any("peanut" in item["restriction"].lower() for item in unsafe["conflicts"])
        )
        self.assertTrue(
            any("peanut sauce" == item["ingredient"].lower() for item in unsafe["conflicts"])
        )

        safe = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Vegetable Stir Fry",
                "ingredients": ["rice noodles", "tofu", "broccoli", "sesame oil"],
                "user_id": "user_1",
            }
        )
        self.assertEqual(
            safe,
            {
                "status": "no_conflicts_found",
                "conflicts": [],
                "restrictions_checked": 1,
                "meal": "Vegetable Stir Fry",
            },
        )

        # User scoping: another user with no stored restrictions returns no_restrictions_on_file
        other_user_res = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Pad Thai",
                "ingredients": ["rice noodles", "peanuts"],
                "user_id": "user_2",
            }
        )
        self.assertEqual(
            other_user_res,
            {
                "status": "no_restrictions_on_file",
                "conflicts": [],
                "restrictions_checked": 0,
                "meal": "Pad Thai",
            },
        )

        # Session-stated additional_restrictions apply even when not yet saved to DB
        session_unsafe = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Pad Thai",
                "ingredients": ["rice noodles", "peanuts"],
                "additional_restrictions": ["peanuts"],
                "user_id": "user_2",
            }
        )
        self.assertEqual(session_unsafe["status"], "unsafe")
        self.assertEqual(session_unsafe["restrictions_checked"], 1)
        self.assertEqual(
            session_unsafe["conflicts"],
            [{"ingredient": "peanuts", "restriction": "peanuts"}],
        )

    def test_synonym_and_false_positive_boundaries(self) -> None:
        database.upsert_memory(
            category="health",
            key="allergies_list",
            content="Allergic to dairy and tree nuts",
            source="explicit",
            user_id="user_dairy",
        )
        database.upsert_memory(
            category="health",
            key="egg_allergy",
            content="Severe egg allergy",
            source="explicit",
            user_id="user_egg",
        )

        # Almond milk should not false-positive as dairy, but does match tree nuts
        almond_res = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Oatmeal",
                "ingredients": ["oats", "almond milk", "blueberries"],
                "user_id": "user_dairy",
            }
        )
        self.assertEqual(almond_res["status"], "unsafe")
        self.assertEqual(
            almond_res["conflicts"],
            [{"ingredient": "almond milk", "restriction": "tree nuts"}],
        )

        # Plant-based oat milk is safe for dairy + tree nut allergy
        oat_res = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Oatmeal",
                "ingredients": ["oats", "oat milk", "blueberries"],
                "user_id": "user_dairy",
            }
        )
        self.assertEqual(oat_res["status"], "no_conflicts_found")

        # Whole milk triggers dairy
        milk_res = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Latte",
                "ingredients": ["espresso", "whole milk"],
                "user_id": "user_dairy",
            }
        )
        self.assertEqual(milk_res["status"], "unsafe")
        self.assertIn("dairy", [c["restriction"] for c in milk_res["conflicts"]])

        # Eggplant must not false-positive as egg
        eggplant_res = skills.validate_meal_ingredients.invoke(
            {
                "meal": "Roasted Eggplant",
                "ingredients": ["eggplant", "olive oil", "garlic"],
                "user_id": "user_egg",
            }
        )
        self.assertEqual(eggplant_res["status"], "no_conflicts_found")


class TestHelpersAndWeatherFallback(unittest.TestCase):
    def test_get_tools_for_skills_filters_and_deduplicates(self) -> None:
        nutrition_tools = skills.get_tools_for_skills(["nutrition"])
        self.assertEqual(
            [t.name for t in nutrition_tools],
            [
                "lookup_food_nutrition",
                "calculate_meal_nutrition",
                "validate_meal_ingredients",
                "calculate_nutrition_targets",
                "save_diet_plan",
                "log_meal",
                "get_nutrition_summary",
            ],
        )

        deduped = skills.get_tools_for_skills(
            ["nutrition", "tasks", "nutrition", "tasks", "unknown_skill"]
        )
        tool_names = [t.name for t in deduped]
        self.assertEqual(len(tool_names), len(set(tool_names)))
        self.assertIn("validate_meal_ingredients", tool_names)
        self.assertIn("add_task", tool_names)
        self.assertNotIn("get_weather", tool_names)

        self.assertEqual(skills.get_tools_for_skills(["planner"]), [])
        self.assertEqual(skills.get_tools_for_skills([]), [])

    def test_get_skill_instructions_assembles_without_duplicates(self) -> None:
        rendered = skills.get_skill_instructions(
            ["nutrition", "planner", "nutrition", "missing"]
        )
        self.assertEqual(rendered.count("[Skill: nutrition]"), 1)
        self.assertEqual(rendered.count("[Skill: planner]"), 1)
        self.assertIn("validate_meal_ingredients", rendered)
        self.assertIn("confirmation", rendered.lower())
        self.assertEqual(skills.get_skill_instructions(["missing"]), "")

    def test_get_weather_fails_gracefully_offline(self) -> None:
        with patch("skills.urllib.request.urlopen", side_effect=OSError("offline")):
            res = skills.get_weather.invoke({"location": "Bengaluru"})
        self.assertFalse(res["available"])
        self.assertEqual(res["location"], "Bengaluru")
        self.assertIn("unavailable", res["message"].lower())


if __name__ == "__main__":
    unittest.main()
