"""
Comprehensive Unit & Integration Tests for Area-Aware Physical Health, Fitness & Wellbeing
Covers:
- ExternalServiceClient (allowlist, redirect target check, timeouts, versioned TTL cache,
  GET-only retry + backoff, Retry-After, structured error envelope)
- resolve_user_region() confidence tiers & local-timezone day boundary precision (00:30 IST)
- Two-level context injection (Level 1 omits sensitive vitals/macros/condition specifics)
  & cross-user ownership enforcement across services and /wellness/* REST endpoints
- Food lookup routing (regional_foods_in.json 0-HTTP hit, USDA fallback, Open Food Facts
  country->global fallback + macro sanity check), deterministic meal calculation + idempotent
  calculation_id logging, allergen blocking vs log+warn
- Health condition lookup (ambiguous slang clarification, mocked NIH + MedlinePlus + rules),
  asthma-tightened AQI advisory, CKD high-risk clinical block on restrictive diet plans
- HealthMetric aggregation (water_ml sum, weight latest, steps cumulative max, sleep wake_date),
  MET missing-weight guardrail (no silent 70 kg default), backdating & undo/edit
- Multi-skill dynamic binding in LangGraph (nutrition + fitness in one turn)
- Fresh DB & existing Amica DB schema upgrade safety, unchanged GET /health, memory-privacy compliance
"""

from __future__ import annotations

import asyncio
import email.message
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import agent  # noqa: E402
import database  # noqa: E402
import external_services  # noqa: E402
import main  # noqa: E402
import memory_tools  # noqa: E402
import skills  # noqa: E402
import wellness_lookup  # noqa: E402


class HealthWellnessTestBase(unittest.TestCase):
    """Isolated in-memory SQLite database & cleared external cache per test."""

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
        external_services.get_external_client().clear_cache()

    def tearDown(self) -> None:
        external_services.get_external_client().clear_cache()
        database.Base.metadata.drop_all(bind=self.test_engine)
        self.test_engine.dispose()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local

    def _make_client(self) -> TestClient:
        return TestClient(main.app)


class _FakeHTTPResponse:
    def __init__(self, payload: object, url: str = "https://api.nal.usda.gov/fdc/v2/foods/search") -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self._url = url

    def read(self) -> bytes:
        return self._raw

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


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


class TestExternalServiceClient(unittest.TestCase):
    def test_host_allowlist_and_redirect_target_rejected(self) -> None:
        client = external_services.ExternalServiceClient()

        bad_initial = client.get_json("open_meteo_weather", "https://evil.example.com/steal")
        self.assertFalse(bad_initial["ok"])
        self.assertIn("not in service allowlist", bad_initial["error"])

        bad_scheme = client.get_json("open_meteo_weather", "file:///etc/passwd")
        self.assertFalse(bad_scheme["ok"])
        self.assertIn("Disallowed scheme", bad_scheme["error"])

        # Redirect to an unallowlisted host must be blocked
        with patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"ok": True}, url="https://attacker.invalid/secret"),
        ):
            bad_redirect = client.get_json(
                "open_meteo_weather",
                "https://api.open-meteo.com/v1/forecast?latitude=12&longitude=77",
            )
        self.assertFalse(bad_redirect["ok"])
        self.assertIn("redirect target", bad_redirect["error"])

    def test_per_service_timeout_cache_retry_and_retry_after(self) -> None:
        off_def = external_services.DEFAULT_SERVICES["open_food_facts"]
        self.assertEqual(off_def.timeout_seconds, 6.0)
        self.assertEqual(external_services.DEFAULT_SERVICES["open_meteo_weather"].timeout_seconds, 3.0)

        now_time = [100.0]
        sleeps: list[float] = []
        client = external_services.ExternalServiceClient(
            sleep_fn=lambda s: sleeps.append(s),
            clock_fn=lambda: now_time[0],
        )

        # GET retries once on 5xx and caches on success
        calls = {"n": 0}

        def _flaky_get(req, timeout=None):
            calls["n"] += 1
            self.assertEqual(timeout, 6.0)
            if calls["n"] == 1:
                raise urllib.error.URLError("transient network blip")
            return _FakeHTTPResponse(
                {"status": 1, "product": {"product_name": "Oats"}},
                url=req.full_url,
            )

        with patch("urllib.request.urlopen", side_effect=_flaky_get):
            res1 = client.get_json("open_food_facts", "https://world.openfoodfacts.org/api/v2/product/123.json")
            res2 = client.get_json("open_food_facts", "https://world.openfoodfacts.org/api/v2/product/123.json")

        self.assertTrue(res1["ok"])
        self.assertFalse(res1["cached"])
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["cached"])
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(sleeps), 1)

        # POST must NOT retry
        post_calls = {"n": 0}

        def _failing_post(req, timeout=None):
            post_calls["n"] += 1
            raise urllib.error.URLError("down")

        with patch("urllib.request.urlopen", side_effect=_failing_post):
            post_res = client.request_json(
                "usda_fdc",
                "https://api.nal.usda.gov/fdc/v2/foods/search",
                method="POST",
                body={"query": "rice"},
            )
        self.assertFalse(post_res["ok"])
        self.assertEqual(post_calls["n"], 1)

        # Retry-After > max_retry_after_sleep stops aggressively retrying
        headers = email.message.Message()
        headers["Retry-After"] = "60"
        http_429 = urllib.error.HTTPError(
            "https://api.nal.usda.gov/fdc/v2/foods/search",
            429,
            "Too Many Requests",
            headers,
            io.BytesIO(b""),
        )
        with patch("urllib.request.urlopen", side_effect=http_429):
            rate_res = client.get_json("usda_fdc", "https://api.nal.usda.gov/fdc/v2/foods/search?query=dal")
        http_429.close()
        self.assertFalse(rate_res["ok"])
        self.assertIn("Retry-After", rate_res["error"])

        # Timeout returns structured error envelope
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            timeout_res = client.get_json("usda_fdc", "https://api.nal.usda.gov/fdc/v2/foods/search?query=idli")
        self.assertEqual(
            set(timeout_res.keys()),
            {"ok", "data", "error", "cached", "source"},
        )
        self.assertFalse(timeout_res["ok"])
        self.assertEqual(timeout_res["source"], "usda_fdc")


class TestRegionTimezoneAndContextPrivacy(HealthWellnessTestBase):
    def test_region_resolution_confidence_never_guesses_city_from_timezone(self) -> None:
        # Unknown user
        unknown = database.resolve_user_region(user_id="u_unknown")
        self.assertEqual(unknown["location_confidence"], "unknown")
        self.assertIsNone(unknown["city"])

        # Timezone fallback only -> country inferred, city MUST remain None
        database.upsert_memory(
            category="lifestyle",
            key="timezone",
            content="Asia/Kolkata",
            user_id="u_tz",
        )
        tz_only = database.resolve_user_region(user_id="u_tz")
        self.assertEqual(tz_only["location_confidence"], "timezone_fallback")
        self.assertEqual(tz_only["country_code"], "IN")
        self.assertIsNone(tz_only["city"])

        # Explicit country only
        database.upsert_memory(
            category="lifestyle",
            key="location_country",
            content="India",
            user_id="u_country",
        )
        c_only = database.resolve_user_region(user_id="u_country")
        self.assertEqual(c_only["location_confidence"], "explicit_country_only")
        self.assertEqual(c_only["country_code"], "IN")
        self.assertIsNone(c_only["city"])

        # Geocoded city only
        database.upsert_memory(
            category="lifestyle",
            key="location_city",
            content="Bengaluru",
            user_id="u_city",
        )
        geocoded = database.resolve_user_region(user_id="u_city")
        self.assertEqual(geocoded["location_confidence"], "geocoded")
        self.assertEqual(geocoded["city"], "Bengaluru")
        self.assertEqual(geocoded["country_code"], "IN")

        # Explicit city + country
        database.upsert_memory(
            category="lifestyle",
            key="location_city",
            content="Lives in Bengaluru, India",
            user_id="u_explicit",
        )
        explicit = database.resolve_user_region(user_id="u_explicit")
        self.assertEqual(explicit["location_confidence"], "explicit")
        self.assertEqual(explicit["city"], "Bengaluru")
        self.assertEqual(explicit["country_code"], "IN")

    def test_midnight_ist_meal_counts_toward_local_day_not_previous_utc_day(self) -> None:
        database.upsert_memory(
            category="lifestyle",
            key="timezone",
            content="Asia/Kolkata",
            user_id="u_ist",
        )
        # 2026-12-06 00:30 IST == 2026-12-05 19:00 UTC
        database.create_meal_log(
            user_id="u_ist",
            meal_name="Midnight Banana",
            meal_type="snack",
            calories=98,
            protein_g=1.2,
            carbs_g=25.0,
            fat_g=0.3,
            logged_at="2026-12-06T00:30:00+05:30",
        )

        dec6_summary = database.get_nutrition_summary(user_id="u_ist", target_date="2026-12-06")
        dec5_summary = database.get_nutrition_summary(user_id="u_ist", target_date="2026-12-05")
        self.assertEqual(dec6_summary["meal_count"], 1)
        self.assertEqual(dec6_summary["totals"]["calories"], 98)
        self.assertEqual(dec5_summary["meal_count"], 0)
        self.assertEqual(dec5_summary["totals"]["calories"], 0)

    def test_level1_context_omits_sensitive_vitals_and_condition_names(self) -> None:
        database.upsert_memory(
            category="lifestyle",
            key="location_city",
            content="Lives in Bengaluru, India",
            user_id="u_l1",
        )
        database.upsert_health_profile(
            user_id="u_l1",
            age=29,
            sex="female",
            height_cm=164,
            dietary_preferences=["vegetarian"],
            allergies=["peanuts"],
        )
        database.create_health_metric(user_id="u_l1", metric_type="weight", value=62.5, unit="kg")
        database.create_or_update_user_condition(
            user_id="u_l1",
            canonical_name="Asthma",
            condition_key="asthma",
            icd10_code="J45",
        )
        database.create_meal_log(
            user_id="u_l1",
            meal_name="Poha",
            meal_type="breakfast",
            calories=260,
            protein_g=5.0,
            carbs_g=44.0,
            fat_g=6.0,
        )

        summary = database.get_wellness_context_summary(user_id="u_l1")
        self.assertIn("Bengaluru, India", summary)
        self.assertIn("location_confidence=explicit", summary)
        self.assertIn("has_health_profile=true", summary)
        self.assertIn("vegetarian", summary)
        self.assertIn("has_active_conditions=true (active_count=1)", summary)
        # Must NOT leak Level 2 sensitive details
        self.assertNotIn("Asthma", summary)
        self.assertNotIn("J45", summary)
        self.assertNotIn("62.5", summary)
        self.assertNotIn("260", summary)
        self.assertNotIn("peanuts", summary)

    def test_cross_user_isolation_in_services_and_rest_api(self) -> None:
        cond_b = database.create_or_update_user_condition(
            user_id="user_b",
            canonical_name="Hypertension",
            condition_key="hypertension",
        )
        metric_b = database.create_health_metric(user_id="user_b", metric_type="weight", value=75, unit="kg")
        workout_b = database.create_workout_session(user_id="user_b", activity_type="running", duration_minutes=30)
        meal_b, _ = database.create_meal_log(user_id="user_b", meal_name="Idli", calories=150)

        # Service-level ownership checks reject user_a accessing user_b IDs
        self.assertIsNone(database.update_user_condition(cond_b["id"], user_id="user_a", status="resolved"))
        self.assertFalse(database.delete_user_condition(cond_b["id"], user_id="user_a"))
        self.assertIsNone(database.update_health_metric(metric_b["id"], user_id="user_a", value=70))
        self.assertFalse(database.delete_health_metric(metric_b["id"], user_id="user_a"))
        self.assertIsNone(database.update_workout_session(workout_b["id"], user_id="user_a", duration_minutes=45))
        self.assertFalse(database.delete_workout_session(workout_b["id"], user_id="user_a"))
        self.assertIsNone(database.update_meal_log(meal_b["id"], user_id="user_a", calories=200))
        self.assertFalse(database.delete_meal_log(meal_b["id"], user_id="user_a"))

        # REST API ownership checks when active user is user_a
        main.app.dependency_overrides[main.get_current_user_id] = lambda: "user_a"
        try:
            with (
                patch.object(main, "init_db"),
                patch.object(main, "initialize_graph", new=AsyncMock()),
                patch.object(main, "shutdown_graph", new=AsyncMock()),
                self._make_client() as client,
            ):
                self.assertEqual(client.get("/wellness/metrics").json()["count"], 0)
                self.assertEqual(
                    client.patch(f"/wellness/metrics/{metric_b['id']}", json={"value": 70}).status_code,
                    404,
                )
                self.assertEqual(
                    client.delete(f"/wellness/meals/{meal_b['id']}").status_code,
                    404,
                )
                self.assertEqual(
                    client.delete(f"/wellness/conditions/{cond_b['id']}").status_code,
                    404,
                )
                self.assertEqual(
                    client.delete(f"/wellness/workouts/{workout_b['id']}").status_code,
                    404,
                )
        finally:
            main.app.dependency_overrides.clear()


class TestNutritionLookupCalculationAndGuardrails(HealthWellnessTestBase):
    def test_regional_food_lookup_zero_http_and_usda_fallback(self) -> None:
        with patch("urllib.request.urlopen", side_effect=AssertionError("Must not call HTTP on regional hit")):
            roti = wellness_lookup.lookup_food_nutrition_data("chappati", is_packaged=False)
            dal = wellness_lookup.lookup_food_nutrition_data("dal tadka", is_packaged=False)
            egg = wellness_lookup.lookup_food_nutrition_data("boiled egg", is_packaged=False)

        self.assertTrue(roti["found"])
        self.assertEqual(roti["source"], "regional_table")
        self.assertEqual(roti["entry_type"], "prepared_dish")
        self.assertTrue(roti["is_estimate"])

        self.assertTrue(dal["found"])
        self.assertEqual(dal["entry_type"], "prepared_dish")

        self.assertTrue(egg["found"])
        self.assertEqual(egg["entry_type"], "ingredient")
        self.assertFalse(egg["is_estimate"])

        # Miss without USDA key returns estimate_required cleanly
        with patch.dict(os.environ, {"USDA_FDC_API_KEY": ""}, clear=False):
            miss = wellness_lookup.lookup_food_nutrition_data("dragonfruit chia smoothie", is_packaged=False)
        self.assertFalse(miss["found"])
        self.assertEqual(miss["source"], "estimate_required")

        # Miss with USDA_FDC_API_KEY queries mocked USDA FDC
        usda_payload = {
            "foods": [
                {
                    "description": "Dragonfruit raw",
                    "servingSize": 100,
                    "foodNutrients": [
                        {"nutrientId": 1008, "unitName": "KCAL", "value": 60},
                        {"nutrientId": 1003, "value": 1.2},
                        {"nutrientId": 1005, "value": 13.0},
                        {"nutrientId": 1004, "value": 0.4},
                        {"nutrientId": 1079, "value": 3.0},
                    ],
                }
            ]
        }
        with (
            patch.dict(os.environ, {"USDA_FDC_API_KEY": "demo_key"}, clear=False),
            patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(
                    usda_payload,
                    url="https://api.nal.usda.gov/fdc/v2/foods/search?api_key=demo_key&query=dragonfruit",
                ),
            ),
        ):
            usda_res = wellness_lookup.lookup_food_nutrition_data("dragonfruit", is_packaged=False)
        self.assertTrue(usda_res["found"])
        self.assertEqual(usda_res["source"], "usda_fdc")
        self.assertEqual(usda_res["per_100g"]["calories"], 60.0)

    def test_open_food_facts_country_global_fallback_and_macro_sanity_check(self) -> None:
        calls: list[str] = []

        def _mock_off(req, timeout=None):
            calls.append(req.full_url)
            if "countries_tags_en=india" in req.full_url:
                return _FakeHTTPResponse({"products": []}, url=req.full_url)
            # Global fallback returns one corrupted item and one valid item
            return _FakeHTTPResponse(
                {
                    "products": [
                        {
                            "product_name": "Corrupted Bar",
                            "nutriments": {
                                "energy-kcal_100g": 50,
                                "proteins_100g": 30,
                                "carbohydrates_100g": 40,
                                "fat_100g": 30,  # 4*30+4*40+9*30 = 550 kcal vs 50 -> reject!
                            },
                        },
                        {
                            "product_name": "Clean Protein Bar",
                            "serving_size": "50 g",
                            "serving_quantity": 50,
                            "allergens_tags": ["en:milk", "en:peanuts"],
                            "nutriments": {
                                "energy-kcal_100g": 380,
                                "proteins_100g": 32,
                                "carbohydrates_100g": 36,
                                "fat_100g": 12,
                                "fiber_100g": 6,
                            },
                        },
                    ]
                },
                url=req.full_url,
            )

        with patch("urllib.request.urlopen", side_effect=_mock_off):
            res = wellness_lookup.lookup_food_nutrition_data(
                "protein bar",
                is_packaged=True,
                country_code="IN",
                off_country_tag="india",
            )

        self.assertTrue(res["found"])
        self.assertEqual(res["source"], "open_food_facts")
        self.assertEqual(res["food_name"], "Clean Protein Bar")
        self.assertEqual(res["allergens"], ["milk", "peanuts"])
        self.assertEqual(len(calls), 2)
        self.assertIn("countries_tags_en=india", calls[0])
        self.assertNotIn("countries_tags_en", calls[1])

    def test_calculate_meal_nutrition_and_idempotent_log_meal(self) -> None:
        token = memory_tools.current_user_id_var.set("u_meal")
        try:
            calc = skills.calculate_meal_nutrition.invoke(
                {
                    "items": [
                        {"query": "roti", "quantity": 2},
                        {"query": "dal tadka", "quantity": 1},
                    ],
                    "meal_type": "lunch",
                }
            )
            calc_id = calc["calculation_id"]
            self.assertTrue(calc_id.startswith("calc_"))
            self.assertEqual(len(database.list_meal_logs(user_id="u_meal")), 0)

            # Log with calculation_id -> persists exact computed totals
            log1 = skills.log_meal.invoke({"calculation_id": calc_id})
            self.assertTrue(log1["ok"])
            self.assertFalse(log1["idempotent_replay"])
            self.assertEqual(log1["meal"]["calories"], calc["totals"]["calories"])

            # Re-submitting same calculation_id is idempotent (no duplicate)
            log2 = skills.log_meal.invoke({"calculation_id": calc_id})
            self.assertTrue(log2["ok"])
            self.assertTrue(log2["idempotent_replay"])
            self.assertEqual(log2["meal"]["id"], log1["meal"]["id"])
            self.assertEqual(len(database.list_meal_logs(user_id="u_meal")), 1)
        finally:
            memory_tools.current_user_id_var.reset(token)

        # Cross-user calculation_id cannot be consumed by another user
        other_token = memory_tools.current_user_id_var.set("u_other")
        try:
            other_log = skills.log_meal.invoke({"calculation_id": calc_id})
            self.assertFalse(other_log["ok"])
        finally:
            memory_tools.current_user_id_var.reset(other_token)

    def test_allergen_log_and_warn_vs_diet_plan_block(self) -> None:
        database.upsert_memory(
            category="health",
            key="diet_allergy_peanuts",
            content="Allergic to peanuts",
            user_id="u_allergy",
        )
        token = memory_tools.current_user_id_var.set("u_allergy")
        try:
            # Already eaten -> logs AND attaches allergen_warning
            eaten = skills.log_meal.invoke(
                {
                    "meal_name": "Kanda Poha",
                    "meal_type": "breakfast",
                    "ingredients": ["flattened rice", "peanuts", "onion"],
                    "calories": 250,
                }
            )
            self.assertTrue(eaten["ok"])
            self.assertIsNotNone(eaten["allergen_warning"])
            self.assertEqual(eaten["allergen_warning"][0]["restriction"], "peanuts")

            # Diet plan with allergen -> strictly blocked
            blocked_plan = skills.save_diet_plan.invoke(
                {
                    "name": "High Protein Plan",
                    "goal": "maintain",
                    "target_calories": 2000,
                    "meals": [
                        {
                            "meal_type": "breakfast",
                            "meal_name": "Peanut Butter Toast",
                            "ingredients": ["whole wheat bread", "peanut butter"],
                            "calories": 350,
                        }
                    ],
                }
            )
            self.assertFalse(blocked_plan["ok"])
            self.assertEqual(blocked_plan["blocked_reason"], "allergen_conflict")
            self.assertIsNone(database.get_active_diet_plan(user_id="u_allergy"))
        finally:
            memory_tools.current_user_id_var.reset(token)

    def test_nutrition_skill_enforces_explicit_only_disclosure_and_internal_logging(self) -> None:
        instr = skills.SKILL_REGISTRY["nutrition"]["instructions"].lower()
        self.assertIn("only when explicitly asked", instr)
        self.assertIn("without reciting calorie or macro", instr)

        # Direct log_meal(items=...) computes and stores accurate nutrition internally
        token = memory_tools.current_user_id_var.set("u_quiet_log")
        try:
            res = skills.log_meal.invoke(
                {
                    "meal_type": "breakfast",
                    "items": [{"query": "boiled egg", "quantity": 2}],
                }
            )
            self.assertTrue(res["ok"])
            self.assertGreater(res["meal"]["calories"], 0)
            self.assertGreater(res["meal"]["protein_g"], 0)
        finally:
            memory_tools.current_user_id_var.reset(token)


class TestConditionPersonalizationMetricsAndGuardrails(HealthWellnessTestBase):
    def test_ambiguous_slang_and_nih_medlineplus_condition_lookup(self) -> None:
        # "sugar" must ask for clarification instead of guessing Type 2 diabetes
        ambig = skills.lookup_health_condition.invoke({"query": "sugar"})
        self.assertFalse(ambig["found"])
        self.assertTrue(ambig["needs_clarification"])
        self.assertIn("Type 2 diabetes", ambig["candidates"])

        # "hypertension" hits rules + mocked NIH Clinical Tables + mocked MedlinePlus Connect JSON
        def _mock_medical_apis(req, timeout=None):
            if "clinicaltables.nlm.nih.gov" in req.full_url:
                return _FakeHTTPResponse(
                    [1, ["I10"], None, [["Essential hypertension", "I10", "High blood pressure"]]],
                    url=req.full_url,
                )
            if "connect.medlineplus.gov" in req.full_url:
                return _FakeHTTPResponse(
                    {
                        "feed": {
                            "entry": [
                                {
                                    "summary": {"_value": "<p>High blood pressure increases strain on blood vessels.</p>"},
                                    "link": [{"href": "https://medlineplus.gov/highbloodpressure.html"}],
                                }
                            ]
                        }
                    },
                    url=req.full_url,
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=_mock_medical_apis):
            htn = skills.lookup_health_condition.invoke({"query": "hypertension"})

        self.assertTrue(htn["found"])
        self.assertFalse(htn["needs_clarification"])
        self.assertEqual(htn["icd10_code"], "I10")
        self.assertIn("low_sodium", htn["nutrition_flags"])
        self.assertIn("High blood pressure increases strain", htn["summary"])
        self.assertEqual(htn["source_url"], "https://medlineplus.gov/highbloodpressure.html")

    def test_asthma_tightens_aqi_advisory_and_ckd_blocks_restrictive_plan(self) -> None:
        database.upsert_memory(
            category="lifestyle",
            key="location_city",
            content="Lives in Bengaluru, India",
            user_id="u_cond",
        )
        database.create_or_update_user_condition(
            user_id="u_cond",
            canonical_name="Asthma",
            condition_key="asthma",
            icd10_code="J45",
            constraint_tags={
                "nutrition_flags": [],
                "fitness_flags": ["carry_prescribed_reliever_inhaler"],
                "aqi_sensitivity": "high",
                "high_risk_clinical": False,
            },
        )

        def _mock_aqi(req, timeout=None):
            if "geocoding-api.open-meteo.com" in req.full_url:
                return _FakeHTTPResponse(
                    {"results": [{"name": "Bengaluru", "country": "India", "latitude": 12.97, "longitude": 77.59}]},
                    url=req.full_url,
                )
            return _FakeHTTPResponse(
                {
                    "current": {
                        "us_aqi": 88,
                        "european_aqi": 62,
                        "pm2_5": 29.0,
                        "pm10": 45.0,
                        "uv_index": 6.0,
                    }
                },
                url=req.full_url,
            )

        token = memory_tools.current_user_id_var.set("u_cond")
        try:
            with patch("urllib.request.urlopen", side_effect=_mock_aqi):
                aq = skills.get_air_quality.invoke({})
            self.assertTrue(aq["available"])
            self.assertEqual(aq["aqi_index_used"], "US AQI")
            self.assertEqual(aq["pm2_5"], 29.0)
            self.assertEqual(aq["aqi_sensitivity_applied"], "high")
            # At US AQI 88 / PM2.5 29.0: normal is moderate_caution, asthma tightens to limit_intense_outdoor
            self.assertEqual(aq["advisory"], "limit_intense_outdoor")
            self.assertIn("clinician's action plan", aq["advisory_message"])

            # CKD blocks autonomous restrictive diet plan
            database.create_or_update_user_condition(
                user_id="u_cond",
                canonical_name="Chronic kidney disease",
                condition_key="chronic_kidney_disease",
                icd10_code="N18.9",
                constraint_tags={
                    "nutrition_flags": ["clinician_guided_protein_potassium_phosphorus_sodium"],
                    "fitness_flags": [],
                    "aqi_sensitivity": "normal",
                    "high_risk_clinical": True,
                },
            )
            blocked = skills.save_diet_plan.invoke(
                {
                    "name": "1300 kcal Fat Loss Plan",
                    "goal": "lose",
                    "target_calories": 1300,
                    "meals": [
                        {
                            "meal_type": "lunch",
                            "meal_name": "Dal Chawal",
                            "ingredients": ["rice", "toor dal"],
                            "calories": 400,
                        }
                    ],
                }
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["blocked_reason"], "high_risk_clinical")
        finally:
            memory_tools.current_user_id_var.reset(token)

    def test_health_metric_aggregation_met_missing_weight_backdate_and_undo(self) -> None:
        token = memory_tools.current_user_id_var.set("u_metrics")
        try:
            # Missing weight: estimate_workout_calories must NOT silently assume 70 kg
            est = skills.estimate_workout_calories.invoke(
                {"activity_type": "running", "duration_minutes": 30}
            )
            self.assertTrue(est["needs_weight"])
            self.assertIn("illustrative_range_kcal", est)

            # Weight (lbs -> kg) returns latest
            skills.log_health_metric.invoke({"metric_type": "weight", "value": 154.32, "unit": "lbs"})
            skills.log_health_metric.invoke({"metric_type": "weight", "value": 68.5, "unit": "kg"})

            # Hydration (L + cups -> ml) sums per local day
            skills.log_hydration.invoke({"amount": 1.5, "unit": "L"})
            skills.log_hydration.invoke({"amount": 2, "unit": "cups"})

            # Cumulative steps (4000 then 7000 -> 7000 max)
            skills.log_health_metric.invoke(
                {"metric_type": "steps", "value": 4000, "unit": "steps", "measurement_type": "cumulative"}
            )
            skills.log_health_metric.invoke(
                {"metric_type": "steps", "value": 7000, "unit": "steps", "measurement_type": "cumulative"}
            )

            # Sleep attributed to explicit wake_date
            skills.log_sleep.invoke(
                {
                    "hours": 7.5,
                    "sleep_quality": 8,
                    "sleep_start": "2026-12-05T23:15:00+05:30",
                    "sleep_end": "2026-12-06T06:45:00+05:30",
                    "wake_date": "2026-12-06",
                }
            )

            summary = database.get_health_metrics_summary(user_id="u_metrics", target_date="2026-12-06")
            self.assertEqual(summary["metrics"]["weight"]["value"], 68.5)
            self.assertAlmostEqual(summary["metrics"]["water_ml"]["today_value"], 1980.0, places=1)
            self.assertEqual(summary["metrics"]["steps"]["today_value"], 7000.0)
            self.assertEqual(summary["metrics"]["sleep_hours"]["today_value"], 7.5)

            # Now weight exists -> estimate_workout_calories computes personalized burn
            est_with_wt = skills.estimate_workout_calories.invoke(
                {"activity_type": "running", "duration_minutes": 30}
            )
            self.assertFalse(est_with_wt["needs_weight"])
            self.assertEqual(est_with_wt["weight_kg"], 68.5)

            # Backdated workout + edit/undo via modify_or_delete_wellness_entry
            logged_w = skills.log_workout.invoke(
                {
                    "activity_type": "cycling",
                    "duration_minutes": 40,
                    "distance_km": 10,
                    "distance_unit": "mi",
                    "logged_at": "2026-12-04",
                }
            )
            wid = logged_w["workout"]["id"]
            self.assertAlmostEqual(logged_w["workout"]["distance_km"], 16.093, places=2)

            edited = skills.modify_or_delete_wellness_entry.invoke(
                {
                    "entry_type": "workout",
                    "entry_id": wid,
                    "action": "edit",
                    "updates": {"duration_minutes": 45},
                }
            )
            self.assertTrue(edited["ok"])
            self.assertEqual(edited["entry"]["duration_minutes"], 45)

            deleted = skills.modify_or_delete_wellness_entry.invoke(
                {
                    "entry_type": "workout",
                    "entry_id": wid,
                    "action": "delete",
                }
            )
            self.assertTrue(deleted["ok"])
            self.assertEqual(len(database.list_workout_sessions(user_id="u_metrics")), 0)
        finally:
            memory_tools.current_user_id_var.reset(token)


class TestMultiSkillGraphMigrationAndRest(HealthWellnessTestBase):
    def test_multi_skill_activation_binds_nutrition_and_fitness_in_same_turn(self) -> None:
        captured_bindings: list[list[str]] = []

        async def _handler(bound_names: list[str], messages: list) -> AIMessage:
            captured_bindings.append(bound_names)
            if len(captured_bindings) == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "activate_skill",
                            "args": {"skill_names": ["nutrition", "fitness"]},
                            "id": "tc_multi_1",
                            "type": "tool_call",
                        }
                    ],
                )
            if len(captured_bindings) == 2:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "lookup_food_nutrition",
                            "args": {"query": "roti"},
                            "id": "tc_food_1",
                            "type": "tool_call",
                        },
                        {
                            "name": "estimate_workout_calories",
                            "args": {"activity_type": "running", "duration_minutes": 30},
                            "id": "tc_fit_1",
                            "type": "tool_call",
                        },
                    ],
                )
            return AIMessage(content="Checked roti nutrition and running calorie estimate.")

        fake_llm = _ScriptedBaseLLM(_handler)

        async def _run():
            with patch.object(agent, "get_base_llm", return_value=fake_llm):
                graph = agent.build_graph(checkpointer=InMemorySaver())
                return await graph.ainvoke(
                    {
                        "messages": [HumanMessage(content="Rotis nutrition + 30 min run calories?")],
                        "user_id": "u_multi",
                    },
                    config={"configurable": {"thread_id": "thread-multi-skill"}},
                )

        result = asyncio.run(_run())
        self.assertEqual(len(captured_bindings), 3)
        self.assertIn("lookup_food_nutrition", captured_bindings[1])
        self.assertIn("estimate_workout_calories", captured_bindings[1])
        self.assertEqual(len(captured_bindings[1]), len(set(captured_bindings[1])))
        self.assertIn("Checked roti nutrition", result["messages"][-1].content)

    def test_schema_init_on_fresh_and_existing_db_and_memory_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            existing_db_path = Path(tmpdir) / "legacy_amica.db"
            legacy_engine = create_engine(
                f"sqlite:///{existing_db_path}",
                connect_args={"check_same_thread": False},
            )
            # Simulate an existing pre-wellness Amica DB (tasks + user_memories, no users/wellness tables)
            with legacy_engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE TABLE tasks (id CHAR(32) PRIMARY KEY, title VARCHAR(255) NOT NULL, "
                        "description TEXT, due_date DATE, due_time TIME, duration_minutes INTEGER, "
                        "priority VARCHAR(20) NOT NULL, status VARCHAR(20) NOT NULL)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE TABLE user_memories (id CHAR(32) PRIMARY KEY, user_id VARCHAR(120) NOT NULL, "
                        "category VARCHAR(50) NOT NULL, key VARCHAR(120) NOT NULL, content TEXT NOT NULL, "
                        "source VARCHAR(30) NOT NULL, created_at DATETIME, updated_at DATETIME)"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO user_memories (id, user_id, category, key, content, source) "
                        "VALUES ('00000000000000000000000000000001', 'legacy_user', 'lifestyle', 'location_city', 'Pune, India', 'explicit')"
                    )
                )

            orig_eng = database.engine
            orig_sess = database.SessionLocal
            database.engine = legacy_engine
            database.SessionLocal = sessionmaker(bind=legacy_engine, autocommit=False, autoflush=False)
            try:
                database.init_db()
                table_names = set(inspect(legacy_engine).get_table_names())
                for expected in (
                    "users",
                    "user_health_profiles",
                    "user_conditions",
                    "health_metrics",
                    "workout_sessions",
                    "diet_plans",
                    "meal_logs",
                    "meal_calculation_drafts",
                ):
                    self.assertIn(expected, table_names)

                # Legacy user should be seeded and usable immediately
                metric = database.create_health_metric(
                    user_id="legacy_user",
                    metric_type="weight",
                    value=64.0,
                    unit="kg",
                )
                self.assertEqual(metric["user_id"], "legacy_user")
            finally:
                database.engine = orig_eng
                database.SessionLocal = orig_sess
                legacy_engine.dispose()

        # Verify background LangMem persistence still strictly skips category='health'
        persisted = memory_tools.validate_and_persist_memories(
            [
                memory_tools.UserFact(
                    category="health",
                    key="cond_asthma",
                    content="Has asthma",
                    confidence="high",
                ),
                memory_tools.UserFact(
                    category="lifestyle",
                    key="location_city",
                    content="Lives in Pune, India",
                    confidence="high",
                ),
            ],
            user_id="u_priv",
        )
        self.assertEqual(persisted, 1)
        health_mems = database.list_memories(category="health", user_id="u_priv")
        self.assertEqual(health_mems, [])

    def test_wellness_rest_endpoints_and_unchanged_system_health(self) -> None:
        with (
            patch.object(main, "init_db"),
            patch.object(main, "initialize_graph", new=AsyncMock()),
            patch.object(main, "shutdown_graph", new=AsyncMock()),
            self._make_client() as client,
        ):
            # GET /health remains unchanged for system/LLM status
            sys_health = client.get("/health")
            self.assertEqual(sys_health.status_code, 200)
            self.assertEqual(sys_health.json()["status"], "healthy")
            self.assertIn("llm_ready", sys_health.json())

            # Profile PUT/GET
            put_prof = client.put(
                "/wellness/profile",
                json={"age": 30, "sex": "male", "height_cm": 175, "goal": "maintain"},
            )
            self.assertEqual(put_prof.status_code, 200)
            self.assertEqual(put_prof.json()["profile"]["age"], 30)

            # Metrics POST/GET/PATCH/DELETE + trend
            m_res = client.post(
                "/wellness/metrics",
                json={"metric_type": "weight", "value": 70.2, "unit": "kg"},
            )
            self.assertEqual(m_res.status_code, 201)
            mid = m_res.json()["metric"]["id"]
            self.assertEqual(len(client.get("/wellness/metrics/trend?metric_type=weight").json()["points"]), 1)
            self.assertEqual(client.patch(f"/wellness/metrics/{mid}", json={"value": 69.8}).json()["metric"]["value"], 69.8)
            self.assertEqual(client.delete(f"/wellness/metrics/{mid}").status_code, 200)

            # Meals quick-log + idempotent quicklog:<uuid> deduplication + summary
            qk = "quicklog:11111111-2222-4333-8444-555555555555"
            meal_payload = {
                "meal_name": "2 Idlis & Sambar",
                "meal_type": "breakfast",
                "ingredients": ["idli", "sambar"],
                "calories": 250,
                "protein_g": 9.0,
                "carbs_g": 45.0,
                "fat_g": 3.5,
                "calculation_id": qk,
            }
            meal_res = client.post("/wellness/meals", json=meal_payload)
            self.assertEqual(meal_res.status_code, 201)
            self.assertFalse(meal_res.json()["deduplicated"])
            meal_dup = client.post("/wellness/meals", json=meal_payload)
            self.assertEqual(meal_dup.status_code, 201)
            self.assertTrue(meal_dup.json()["deduplicated"])
            self.assertEqual(meal_dup.json()["meal"]["id"], meal_res.json()["meal"]["id"])
            self.assertEqual(
                client.get("/wellness/nutrition/summary").json()["totals"]["calories"],
                250,
            )

            # Deleting the meal allows re-logging with the same or new key
            del_res = client.delete(f"/wellness/meals/{meal_res.json()['meal']['id']}")
            self.assertEqual(del_res.status_code, 200)
            relog_res = client.post("/wellness/meals", json=meal_payload)
            self.assertEqual(relog_res.status_code, 201)
            self.assertFalse(relog_res.json()["deduplicated"])


if __name__ == "__main__":
    unittest.main()
