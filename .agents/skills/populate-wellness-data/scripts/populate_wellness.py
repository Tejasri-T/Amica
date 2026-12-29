#!/usr/bin/env python3
"""
Amica — Profile-Aligned Wellness & Fitness Data Populator

Reads a user's live UserHealthProfile, active DietPlan, UserCondition rows,
wellness-relevant UserMemory hints, and latest recorded metrics from PostgreSQL,
then generates coherent, realistic daily health metrics, workouts, and meals
covering the requested local calendar date range.

All inserted records are tagged with a dedicated source label (default: demo_seed)
so real user records (chat, manual_ui, etc.) are never modified or deleted.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

# Locate Amica backend/server regardless of current working directory
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]
BACKEND_SERVER_DIR = REPO_ROOT / "backend" / "server"
if not BACKEND_SERVER_DIR.exists():
    # Fallback when invoked from inside backend/
    alt = Path.cwd() / "server"
    if alt.exists():
        BACKEND_SERVER_DIR = alt
    else:
        raise FileNotFoundError(
            f"Could not locate backend/server directory (tried {BACKEND_SERVER_DIR})"
        )

sys.path.insert(0, str(BACKEND_SERVER_DIR))

from database import (  # noqa: E402
    DietPlan,
    HealthMetric,
    MealLog,
    UserCondition,
    UserHealthProfile,
    UserMemory,
    WorkoutSession,
    create_health_metric,
    create_meal_log,
    create_workout_session,
    get_db_session,
    get_health_metric_trend,
    get_local_day_bounds,
    get_nutrition_summary,
    get_readiness_summary,
    get_workout_summary,
    resolve_timezone,
    utcnow,
)
from wellness_lookup import lookup_activity_met  # noqa: E402


# ---------------------------------------------------------------------------
# Privacy-filtered wellness memory extraction
# ---------------------------------------------------------------------------
WELLNESS_MEMORY_CATEGORIES = frozenset(
    {"health", "nutrition", "routine", "lifestyle", "goal"}
)
SENSITIVE_SKIP_PATTERN = re.compile(
    r"email|@|gmail|password|token|phone|address|bank|boss", re.IGNORECASE
)


@dataclass
class ProfileSnapshot:
    user_id: str
    tz_name: str
    tz: ZoneInfo
    age: int
    sex: str
    height_cm: float
    activity_level: str
    goal: str
    dietary_preferences: list[str]
    allergies: list[str]
    water_target_ml: int
    sleep_target_hrs: float
    weekly_workout_days: int
    anchor_weight_kg: float
    anchor_body_fat_pct: Optional[float]
    active_plan: Optional[dict[str, Any]]
    active_conditions: list[dict[str, Any]]
    fitness_flags: set[str]
    nutrition_flags: set[str]
    allows_eggs: bool
    is_vegetarian: bool
    is_vegan: bool
    sunday_hiking: bool
    wake_time: time
    notes: list[str] = field(default_factory=list)


def _parse_wake_time(text_blobs: list[str]) -> time:
    for blob in text_blobs:
        m = re.search(r"wake(?:s|d)?\s*(?:up)?\s*(?:at)?\s*(\d{1,2}):(\d{2})", blob, re.I)
        if m:
            hr, mn = int(m.group(1)), int(m.group(2))
            if 4 <= hr <= 11 and 0 <= mn <= 59:
                return time(hr, mn)
    return time(7, 0)


def load_profile_snapshot(user_id: str, tz_override: Optional[str]) -> ProfileSnapshot:
    """Read live user profile, diet plan, conditions, and wellness-only memories."""
    tz, resolved_tz = resolve_timezone(tz_name=tz_override, user_id=user_id)

    with get_db_session() as session:
        prof = (
            session.query(UserHealthProfile)
            .filter(UserHealthProfile.user_id == user_id)
            .first()
        )
        prof_dict = prof.to_dict() if prof else {}

        plan = (
            session.query(DietPlan)
            .filter(DietPlan.user_id == user_id, DietPlan.is_active.is_(True))
            .order_by(DietPlan.created_at.desc())
            .first()
        )
        plan_dict = plan.to_dict() if plan else None

        cond_rows = (
            session.query(UserCondition)
            .filter(UserCondition.user_id == user_id, UserCondition.status == "active")
            .all()
        )
        conditions = [c.to_dict() for c in cond_rows]

        mem_rows = (
            session.query(UserMemory)
            .filter(
                UserMemory.user_id == user_id,
                UserMemory.category.in_(WELLNESS_MEMORY_CATEGORIES),
            )
            .all()
        )
        wellness_memories = [
            f"{m.key}: {m.content}"
            for m in mem_rows
            if not SENSITIVE_SKIP_PATTERN.search(f"{m.key} {m.content}")
        ]

        latest_weight = (
            session.query(HealthMetric)
            .filter(HealthMetric.user_id == user_id, HealthMetric.metric_type == "weight")
            .order_by(HealthMetric.logged_at.desc())
            .first()
        )
        latest_weight_val = float(latest_weight.value) if latest_weight is not None else None
        latest_bf = (
            session.query(HealthMetric)
            .filter(HealthMetric.user_id == user_id, HealthMetric.metric_type == "body_fat")
            .order_by(HealthMetric.logged_at.desc())
            .first()
        )
        latest_bf_val = float(latest_bf.value) if latest_bf is not None else None

    age = int(prof_dict.get("age") or 24)
    sex = str(prof_dict.get("sex") or "unspecified").lower()
    height_cm = float(prof_dict.get("height_cm") or (165.0 if sex == "female" else 174.0))
    activity_level = str(prof_dict.get("activity_level") or "light").lower()
    goal = str(prof_dict.get("goal") or "maintain").lower()
    dietary_prefs = [str(p).strip().lower() for p in (prof_dict.get("dietary_preferences") or [])]
    allergies = [str(a).strip().lower() for a in (prof_dict.get("allergies") or [])]
    water_target_ml = int(prof_dict.get("water_target_ml") or 2200)
    sleep_target_hrs = float(prof_dict.get("sleep_target_hrs") or 7.5)
    weekly_workout_days = int(prof_dict.get("weekly_workout_days") or 4)

    # Derive anchor weight cleanly if unrecorded
    if latest_weight_val is not None:
        anchor_weight = latest_weight_val
    else:
        h_m = height_cm / 100.0
        target_bmi = 21.0 if sex == "female" else 22.5
        anchor_weight = round(target_bmi * h_m * h_m, 1)

    if latest_bf_val is not None:
        anchor_bf: Optional[float] = latest_bf_val
    else:
        anchor_bf = 24.0 if sex == "female" else 17.5

    mem_joined = " | ".join(wellness_memories).lower()
    pref_joined = " ".join(dietary_prefs)

    is_vegan = "vegan" in pref_joined or "vegan" in mem_joined
    is_vegetarian = is_vegan or "vegetarian" in pref_joined or "vegetarian" in mem_joined
    allows_eggs = (not is_vegan) and (
        not is_vegetarian
        or "egg" in mem_joined
        or "lacto-ovo" in mem_joined
        or "eggetarian" in pref_joined
    )
    sunday_hiking = "hik" in mem_joined and "sunday" in mem_joined
    wake_time = _parse_wake_time(wellness_memories)

    fitness_flags: set[str] = set()
    nutrition_flags: set[str] = set()
    for c in conditions:
        tags = c.get("constraint_tags") or {}
        if isinstance(tags, dict):
            fitness_flags.update(str(x).lower() for x in (tags.get("fitness_flags") or []))
            nutrition_flags.update(str(x).lower() for x in (tags.get("nutrition_flags") or []))

    notes: list[str] = []
    if sunday_hiking:
        notes.append("Honoring Sunday hiking routine from memory.")
    if is_vegetarian and allows_eggs:
        notes.append("Lacto-ovo vegetarian: dairy + eggs allowed, meat/fish excluded.")
    elif is_vegan:
        notes.append("Vegan: animal products excluded.")
    elif is_vegetarian:
        notes.append("Vegetarian: meat/fish/eggs excluded.")
    if allergies:
        notes.append(f"Excluding allergens: {', '.join(allergies)}.")
    if fitness_flags:
        notes.append(f"Condition fitness flags respected: {', '.join(sorted(fitness_flags))}.")
    notes.append(f"Wake time anchored to {wake_time.strftime('%H:%M')} ({resolved_tz}).")

    return ProfileSnapshot(
        user_id=user_id,
        tz_name=resolved_tz,
        tz=tz,
        age=age,
        sex=sex,
        height_cm=height_cm,
        activity_level=activity_level,
        goal=goal,
        dietary_preferences=dietary_prefs,
        allergies=allergies,
        water_target_ml=water_target_ml,
        sleep_target_hrs=sleep_target_hrs,
        weekly_workout_days=max(0, min(7, weekly_workout_days)),
        anchor_weight_kg=anchor_weight,
        anchor_body_fat_pct=anchor_bf,
        active_plan=plan_dict,
        active_conditions=conditions,
        fitness_flags=fitness_flags,
        nutrition_flags=nutrition_flags,
        allows_eggs=allows_eggs,
        is_vegetarian=is_vegetarian,
        is_vegan=is_vegan,
        sunday_hiking=sunday_hiking,
        wake_time=wake_time,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Curated meal catalog (macro-checked & diet/allergen tagged)
# ---------------------------------------------------------------------------
MEAL_CATALOG: dict[str, list[dict[str, Any]]] = {
    "breakfast": [
        {
            "meal_name": "Masala 2-Egg Bhurji & 2 Whole Wheat Rotis",
            "ingredients": ["Egg Bhurji (Indian Scrambled Eggs)", "Whole Wheat Roti (Chapati/Phulka)"],
            "calories": 430, "protein_g": 20.5, "carbs_g": 48.0, "fat_g": 16.5, "fiber_g": 6.5,
            "tags": {"egg", "gluten"},
        },
        {
            "meal_name": "Pesarattu (Moong Dal Dosa) & Ginger Chutney",
            "ingredients": ["Pesarattu (Moong Dal Dosa)", "Fresh Tomato", "Ginger Chutney"],
            "calories": 355, "protein_g": 17.8, "carbs_g": 52.0, "fat_g": 8.8, "fiber_g": 9.1,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Steamed Idli (3), Sambar & Coconut Chutney",
            "ingredients": ["Steamed Idli", "Sambar (South Indian Lentil Stew)", "Coconut Chutney"],
            "calories": 415, "protein_g": 13.1, "carbs_g": 62.5, "fat_g": 12.1, "fiber_g": 8.5,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Besan Chilla (2) with Mint Chutney & Plain Curd",
            "ingredients": ["Besan Chilla (Gram Flour Crepe)", "Plain Curd / Dahi (Whole Milk)"],
            "calories": 425, "protein_g": 21.9, "carbs_g": 46.2, "fat_g": 16.5, "fiber_g": 8.2,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Vegetable Poha with Roasted Peanuts & Banana",
            "ingredients": ["Kanda/Vegetable Poha (Flattened Rice)", "Banana (Robusta / Elaichi)"],
            "calories": 351, "protein_g": 6.3, "carbs_g": 69.1, "fat_g": 6.4, "fiber_g": 5.9,
            "tags": {"vegan", "peanuts"},
        },
        {
            "meal_name": "Masala Omelette (2 Eggs) & 2 Whole Wheat Toasts",
            "ingredients": ["Masala Omelette (2 Eggs)", "Whole Wheat / Brown Bread"],
            "calories": 352, "protein_g": 18.5, "carbs_g": 30.4, "fat_g": 17.2, "fiber_g": 4.1,
            "tags": {"egg", "gluten"},
        },
        {
            "meal_name": "Oats Porridge with Toned Milk, Banana & Chia Seeds",
            "ingredients": ["Rolled Oats (Dry)", "Toned Milk (3% Fat)", "Banana", "Chia Seeds"],
            "calories": 467, "protein_g": 17.0, "carbs_g": 70.5, "fat_g": 15.0, "fiber_g": 12.1,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Vegetable Dalia (Broken Wheat) & 2 Boiled Eggs",
            "ingredients": ["Vegetable Dalia (Broken Wheat Porridge)", "Boiled Whole Egg"],
            "calories": 391, "protein_g": 20.0, "carbs_g": 44.1, "fat_g": 14.4, "fiber_g": 6.8,
            "tags": {"egg", "gluten"},
        },
        {
            "meal_name": "Rava Upma & Coconut Chutney",
            "ingredients": ["Rava Upma (Semolina Upma)", "Coconut Chutney"],
            "calories": 363, "protein_g": 8.5, "carbs_g": 46.4, "fat_g": 15.9, "fiber_g": 5.2,
            "tags": {"vegan", "gluten"},
        },
    ],
    "lunch": [
        {
            "meal_name": "Moong Dal Tadka, Steamed Rice & Bhindi Masala",
            "ingredients": ["Cooked Moong Dal (Yellow Split)", "Steamed White Rice (Cooked)", "Bhindi Masala (Okra Stir-Fry)"],
            "calories": 535, "protein_g": 16.0, "carbs_g": 78.5, "fat_g": 16.0, "fiber_g": 9.8,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Rajma Masala, Brown Rice & Cucumber Raita",
            "ingredients": ["Rajma Masala (Kidney Bean Curry)", "Cooked Brown Rice", "Cucumber / Boondi Raita"],
            "calories": 489, "protein_g": 18.0, "carbs_g": 75.5, "fat_g": 12.1, "fiber_g": 11.5,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Chole Masala, 2 Whole Wheat Rotis & Cucumber Salad",
            "ingredients": ["Chole / Chana Masala (Chickpea Curry)", "Whole Wheat Roti (Chapati/Phulka)", "Cucumber (Kheera)"],
            "calories": 496, "protein_g": 18.5, "carbs_g": 81.2, "fat_g": 10.6, "fiber_g": 14.7,
            "tags": {"vegan", "gluten"},
        },
        {
            "meal_name": "Bisi Bele Bath, Cucumber Raita & Roasted Papad",
            "ingredients": ["Bisi Bele Bath", "Cucumber / Boondi Raita"],
            "calories": 412, "protein_g": 13.0, "carbs_g": 56.5, "fat_g": 14.6, "fiber_g": 5.8,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Curd Rice, Mixed Vegetable Sabzi & Sprouts Side",
            "ingredients": ["Curd Rice (Thayir Sadam)", "Mixed Vegetable Sabzi", "Moong Sprouts Salad"],
            "calories": 488, "protein_g": 19.2, "carbs_g": 70.2, "fat_g": 14.4, "fiber_g": 10.6,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Soya Chunks Curry, 2 Whole Wheat Rotis & Dal",
            "ingredients": ["Soya Chunks (Nutrela, Boiled)", "Whole Wheat Roti (Chapati/Phulka)", "Cooked Masoor Dal"],
            "calories": 518, "protein_g": 35.1, "carbs_g": 78.6, "fat_g": 6.5, "fiber_g": 15.1,
            "tags": {"vegan", "soy", "gluten"},
        },
        {
            "meal_name": "Vegetable Pulao, Cucumber Raita & Plain Dal",
            "ingredients": ["Vegetable Pulao", "Cucumber / Boondi Raita", "Cooked Moong Dal"],
            "calories": 560, "protein_g": 19.8, "carbs_g": 80.5, "fat_g": 17.1, "fiber_g": 8.6,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Kadala Curry, 2 Steamed Rice Appams & Cabbage Stir-Fry",
            "ingredients": ["Kadala Curry (Black Chickpea Coconut Gravy)", "Steamed Rice Appam"],
            "calories": 425, "protein_g": 12.9, "carbs_g": 65.2, "fat_g": 12.4, "fiber_g": 8.9,
            "tags": {"vegan"},
        },
    ],
    "snack": [
        {
            "meal_name": "Roasted Chana & Spiced Buttermilk",
            "ingredients": ["Roasted Chana (Bengal Gram)", "Chaas / Spiced Buttermilk"],
            "calories": 170, "protein_g": 9.2, "carbs_g": 22.0, "fat_g": 4.1, "fiber_g": 4.6,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Moong Sprouts Chaat (Lemon & Chilli)",
            "ingredients": ["Moong Sprouts Salad", "Fresh Tomato", "Cucumber (Kheera)"],
            "calories": 135, "protein_g": 8.5, "carbs_g": 18.0, "fat_g": 2.2, "fiber_g": 5.0,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Roasted Makhana & Black Coffee",
            "ingredients": ["Roasted Makhana (Fox Nuts)", "Black Coffee (Unsweetened)"],
            "calories": 111, "protein_g": 3.1, "carbs_g": 23.1, "fat_g": 0.2, "fiber_g": 2.3,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Guava & Roasted Peanuts",
            "ingredients": ["Guava (Amrood)", "Roasted Peanuts (Moongfali)"],
            "calories": 257, "protein_g": 10.2, "carbs_g": 23.6, "fat_g": 16.1, "fiber_g": 8.9,
            "tags": {"vegan", "peanuts"},
        },
        {
            "meal_name": "Plain Greek Yogurt & Pomegranate Arils",
            "ingredients": ["Plain Greek Yogurt / Hung Curd", "Pomegranate (Anar)"],
            "calories": 228, "protein_g": 15.2, "carbs_g": 24.1, "fat_g": 8.7, "fiber_g": 4.0,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Khaman Dhokla (3 pcs) & Masala Chai",
            "ingredients": ["Khaman Dhokla", "Masala Chai (With Milk & 1 tsp Sugar)"],
            "calories": 224, "protein_g": 8.2, "carbs_g": 35.0, "fat_g": 5.8, "fiber_g": 2.2,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Apple Slices & Soaked Almonds (12)",
            "ingredients": ["Apple", "Almonds (Badam)"],
            "calories": 165, "protein_g": 3.6, "carbs_g": 23.9, "fat_g": 7.8, "fiber_g": 5.5,
            "tags": {"vegan", "tree nut", "almond"},
        },
        {
            "meal_name": "Fresh Tender Coconut Water & Roasted Chana",
            "ingredients": ["Fresh Tender Coconut Water", "Roasted Chana (Bengal Gram)"],
            "calories": 158, "protein_g": 7.9, "carbs_g": 26.7, "fat_g": 2.1, "fiber_g": 7.3,
            "tags": {"vegan"},
        },
        {
            "meal_name": "Banana & Unsweetened Peanut Butter (1 tbsp)",
            "ingredients": ["Banana (Robusta / Elaichi)", "Unsweetened Peanut Butter"],
            "calories": 192, "protein_g": 5.2, "carbs_g": 28.3, "fat_g": 8.3, "fiber_g": 3.8,
            "tags": {"vegan", "peanuts"},
        },
    ],
    "dinner": [
        {
            "meal_name": "Palak Paneer & 2 Whole Wheat Rotis",
            "ingredients": ["Palak Paneer", "Whole Wheat Roti (Chapati/Phulka)"],
            "calories": 555, "protein_g": 23.0, "carbs_g": 55.0, "fat_g": 23.5, "fiber_g": 9.8,
            "tags": {"dairy", "gluten"},
        },
        {
            "meal_name": "Grilled Paneer Tikka & 2 Whole Wheat Rotis",
            "ingredients": ["Grilled Paneer Tikka", "Whole Wheat Roti (Chapati/Phulka)"],
            "calories": 590, "protein_g": 30.6, "carbs_g": 52.6, "fat_g": 28.2, "fiber_g": 7.1,
            "tags": {"dairy", "gluten"},
        },
        {
            "meal_name": "Moong Dal Khichdi, Cucumber Raita & Roasted Chana Salad",
            "ingredients": ["Moong Dal Khichdi", "Cucumber / Boondi Raita", "Fresh Tomato"],
            "calories": 412, "protein_g": 15.8, "carbs_g": 59.5, "fat_g": 11.1, "fiber_g": 6.4,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Paneer Bhurji & 2 Jowar Bhakris",
            "ingredients": ["Paneer Bhurji", "Jowar Bhakri (Sorghum Roti)"],
            "calories": 592, "protein_g": 28.4, "carbs_g": 61.1, "fat_g": 25.8, "fiber_g": 9.3,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Matar Paneer, Jeera Rice & Mixed Veg Salad",
            "ingredients": ["Matar Paneer", "Jeera Rice (Cumin Tempered Rice)", "Cucumber (Kheera)"],
            "calories": 592, "protein_g": 19.9, "carbs_g": 66.5, "fat_g": 27.2, "fiber_g": 5.6,
            "tags": {"dairy"},
        },
        {
            "meal_name": "Masoor Dal Tadka, 2 Methi Theplas & Aloo Gobi",
            "ingredients": ["Cooked Masoor Dal (Red Lentil)", "Methi Thepla", "Aloo Gobi (Dry Potato Cauliflower)"],
            "calories": 601, "protein_g": 21.2, "carbs_g": 86.9, "fat_g": 18.6, "fiber_g": 12.6,
            "tags": {"vegan", "gluten"},
        },
        {
            "meal_name": "Tofu & Mixed Veg Stir-Fry with 2 Whole Wheat Rotis",
            "ingredients": ["Firm Tofu", "Mixed Vegetable Sabzi", "Whole Wheat Roti (Chapati/Phulka)"],
            "calories": 515, "protein_g": 24.5, "carbs_g": 65.3, "fat_g": 17.0, "fiber_g": 12.0,
            "tags": {"vegan", "soy", "gluten"},
        },
    ],
}


def _meal_allowed(meal: dict[str, Any], profile: ProfileSnapshot) -> bool:
    tags = meal.get("tags") or set()
    if profile.is_vegan and (tags & {"dairy", "egg", "meat", "fish"}):
        return False
    if profile.is_vegetarian and (tags & {"meat", "fish"}):
        return False
    if not profile.allows_eggs and "egg" in tags:
        return False
    blob = " ".join([meal["meal_name"], *meal["ingredients"], *tags]).lower()
    for allergen in profile.allergies:
        clean = allergen.strip().lower()
        if not clean:
            continue
        stem = clean.rstrip("s")
        if clean in blob or (len(stem) >= 4 and stem in blob):
            return False
    return True


def _choose_day_meals(
    profile: ProfileSnapshot,
    rng: random.Random,
    day_index: int,
    is_end_date: bool,
    workout_duration: int,
) -> list[tuple[str, dict[str, Any], time]]:
    """Select 5 balanced meals (breakfast, lunch, 2 snacks, dinner) aligned with profile & plan."""
    # If today is the presentation anchor day and an active plan exists, echo it cleanly
    if is_end_date and profile.active_plan and profile.active_plan.get("meals"):
        plan_meals = profile.active_plan["meals"]
        slot_times = {
            "breakfast": time(8, 0),
            "lunch": time(13, 10),
            "snack": [time(16, 0), time(17, 20)],
            "dinner": time(19, 45),
        }
        snack_idx = 0
        chosen: list[tuple[str, dict[str, Any], time]] = []
        for pm in plan_meals:
            mtype = str(pm.get("meal_type") or "snack").lower()
            if mtype == "snack":
                st = slot_times["snack"][min(snack_idx, 1)]
                snack_idx += 1
            else:
                st = slot_times.get(mtype, time(12, 30))
            meal_obj = {
                "meal_name": pm["meal_name"],
                "ingredients": list(pm.get("ingredients") or []),
                "calories": int(pm.get("calories") or 0),
                "protein_g": float(pm.get("protein_g") or 0.0),
                "carbs_g": float(pm.get("carbs_g") or 0.0),
                "fat_g": float(pm.get("fat_g") or 0.0),
                "fiber_g": float(pm.get("fiber_g") or 0.0),
            }
            chosen.append((mtype, meal_obj, st))
        return chosen

    target_cal = int((profile.active_plan or {}).get("target_calories") or 1800)
    if workout_duration >= 60:
        target_cal += 120

    pools = {
        slot: [m for m in items if _meal_allowed(m, profile)]
        for slot, items in MEAL_CATALOG.items()
    }
    for slot, pool in pools.items():
        if not pool:
            raise RuntimeError(
                f"No compliant {slot} meals found for dietary prefs={profile.dietary_preferences}, allergies={profile.allergies}"
            )

    best: Optional[list[tuple[str, dict[str, Any], time]]] = None
    best_diff = 10**9
    for _ in range(18):
        bf = rng.choice(pools["breakfast"])
        lu = rng.choice(pools["lunch"])
        sn1, sn2 = rng.sample(pools["snack"], k=2) if len(pools["snack"]) >= 2 else (pools["snack"][0], pools["snack"][0])
        dn = rng.choice(pools["dinner"])
        total = bf["calories"] + lu["calories"] + sn1["calories"] + sn2["calories"] + dn["calories"]
        diff = abs(total - target_cal)
        if diff < best_diff:
            best_diff = diff
            jitter_m = (day_index * 7) % 18
            base_d = date(2000, 1, 1)
            best = [
                ("breakfast", bf, (datetime.combine(base_d, time(7, 45)) + timedelta(minutes=jitter_m)).time()),
                ("lunch", lu, (datetime.combine(base_d, time(13, 0)) + timedelta(minutes=jitter_m)).time()),
                ("snack", sn1, (datetime.combine(base_d, time(16, 10)) + timedelta(minutes=jitter_m // 2)).time()),
                ("snack", sn2, (datetime.combine(base_d, time(17, 30)) + timedelta(minutes=jitter_m // 2)).time()),
                ("dinner", dn, (datetime.combine(base_d, time(19, 45)) + timedelta(minutes=jitter_m // 2)).time()),
            ]
    assert best is not None
    return best


# ---------------------------------------------------------------------------
# Workout template generator
# ---------------------------------------------------------------------------
LIGHT_WEEKDAY_POOL = [
    {"activity_type": "yoga", "dur_range": (25, 35), "time": time(7, 25), "hr": (94, 118), "note": "Morning hatha yoga & mobility flow"},
    {"activity_type": "walking_brisk", "dur_range": (35, 45), "time": time(17, 35), "hr": (110, 134), "speed_kmh": 5.5, "note": "Evening brisk park walk"},
    {"activity_type": "pilates", "dur_range": (30, 40), "time": time(7, 30), "hr": (102, 128), "note": "Core & posture pilates session"},
    {"activity_type": "cycling_light", "dur_range": (40, 50), "time": time(7, 20), "hr": (122, 149), "speed_kmh": 13.5, "note": "Morning easy neighborhood ride"},
    {"activity_type": "bodyweight", "dur_range": (25, 35), "time": time(17, 45), "hr": (116, 144), "note": "Home bodyweight circuit"},
    {"activity_type": "badminton", "dur_range": (45, 55), "time": time(17, 15), "hr": (128, 158), "note": "Friendly doubles badminton match"},
    {"activity_type": "dancing", "dur_range": (30, 40), "time": time(18, 0), "hr": (120, 148), "note": "Light cardio dance workout"},
]

MODERATE_WEEKDAY_POOL = [
    {"activity_type": "jogging", "dur_range": (30, 45), "time": time(7, 15), "hr": (136, 165), "speed_kmh": 8.0, "note": "Steady morning jog"},
    {"activity_type": "strength", "dur_range": (40, 55), "time": time(17, 30), "hr": (122, 154), "note": "Full-body strength training"},
    {"activity_type": "cycling", "dur_range": (40, 55), "time": time(7, 10), "hr": (132, 160), "speed_kmh": 18.0, "note": "Moderate endurance ride"},
    {"activity_type": "power_yoga", "dur_range": (40, 50), "time": time(7, 20), "hr": (116, 142), "note": "Vinyasa strength & flow"},
    {"activity_type": "badminton", "dur_range": (50, 65), "time": time(17, 15), "hr": (135, 168), "note": "Competitive badminton session"},
]

HIGH_IMPACT_ACTIVITIES = frozenset({"running", "running_fast", "sprinting", "jogging", "hiit", "jump_rope", "basketball", "football"})


def _build_workout_schedule(
    dates: list[date],
    profile: ProfileSnapshot,
    rng: random.Random,
) -> dict[date, Optional[dict[str, Any]]]:
    """Assign workouts matching weekly_workout_days, activity_level, conditions, and Sunday hike memory."""
    schedule: dict[date, Optional[dict[str, Any]]] = {}
    target_days = profile.weekly_workout_days
    avoid_high_impact = any(
        k in flag for flag in profile.fitness_flags for k in ("low_impact", "joint", "knee", "impact")
    )

    pool = list(
        MODERATE_WEEKDAY_POOL
        if profile.activity_level in ("moderate", "active", "very_active")
        else LIGHT_WEEKDAY_POOL
    )
    if avoid_high_impact:
        filtered = [p for p in pool if p["activity_type"] not in HIGH_IMPACT_ACTIVITIES]
        if filtered:
            pool = filtered

    # Deterministic rest weekday: Friday (weekday 4) gives a crisp midpoint rest bar on 7-day charts
    rest_weekdays: set[int] = set()
    if target_days <= 6:
        rest_weekdays.add(4)  # Friday
    if target_days <= 5:
        rest_weekdays.add(1)  # Tuesday
    if target_days <= 4:
        rest_weekdays.add(3)  # Thursday
    if target_days <= 3:
        rest_weekdays.add(0)  # Monday
    if target_days <= 2:
        rest_weekdays.add(2)  # Wednesday
    if target_days <= 1:
        rest_weekdays.add(5)  # Saturday
    if target_days == 0:
        rest_weekdays = set(range(7))

    # Varied curated cadence for standard light-activity 6-day profile so heatmap shows levels 0..4
    curated_by_weekday = {
        0: "yoga",          # Mon: gentle recovery after Sunday hike
        1: "walking_brisk", # Tue: brisk walk
        2: "pilates",       # Wed: midweek core
        3: "cycling_light", # Thu: longer cardio
        4: None,            # Fri: rest day (if target <= 6)
        5: "badminton",     # Sat: fun higher-burn social sport
        6: "hiking",        # Sun: signature Sunday hike
    }

    pool_by_type = {p["activity_type"]: p for p in pool}

    for i, d in enumerate(dates):
        wd = d.weekday()
        if wd in rest_weekdays and not (profile.sunday_hiking and wd == 6 and target_days > 0):
            schedule[d] = None
            continue

        if wd == 6 and profile.sunday_hiking:
            dur = rng.randint(68, 78)
            schedule[d] = {
                "activity_type": "hiking",
                "duration_minutes": dur,
                "start_time": time(7, 15),
                "avg_hr": rng.randint(126, 138),
                "max_hr": rng.randint(152, 166),
                "distance_km": round(dur * rng.uniform(0.060, 0.068), 1),
                "notes": "Sunday morning trail hike",
            }
            continue

        preferred_key = curated_by_weekday.get(wd)
        if preferred_key and preferred_key in pool_by_type:
            tpl = pool_by_type[preferred_key]
        else:
            tpl = pool[i % len(pool)]

        dur = rng.randint(*tpl["dur_range"])
        # Ensure clean heatmap level spread (Mon recovery shorter, Thu/Sat longer)
        if wd == 0 and tpl["activity_type"] == "yoga":
            dur = 25 if i >= 5 else 30
        elif wd == 3 and tpl["activity_type"] == "cycling_light":
            dur = 45
        elif wd == 5 and tpl["activity_type"] == "badminton":
            dur = 50
        elif wd == 1 and tpl["activity_type"] == "walking_brisk":
            dur = 40 if i >= 5 else 35

        dist = (
            round((dur / 60.0) * tpl["speed_kmh"], 1)
            if tpl.get("speed_kmh")
            else None
        )
        schedule[d] = {
            "activity_type": tpl["activity_type"],
            "duration_minutes": dur,
            "start_time": tpl["time"],
            "avg_hr": rng.randint(tpl["hr"][0], tpl["hr"][0] + 10),
            "max_hr": rng.randint(tpl["hr"][1] - 8, tpl["hr"][1] + 4),
            "distance_km": dist,
            "notes": tpl["note"],
        }
    return schedule


# ---------------------------------------------------------------------------
# Cleanup helper (strictly scoped to --source tag)
# ---------------------------------------------------------------------------
def cleanup_seeded_range(
    user_id: str,
    start_d: date,
    end_d: date,
    tz_name: str,
    source_tag: str,
) -> dict[str, int]:
    """Delete only rows created by `source_tag` within [start_d, end_d] local time."""
    start_utc, _, _, _ = get_local_day_bounds(tz_name=tz_name, target_date=start_d, user_id=user_id)
    _, end_utc, _, _ = get_local_day_bounds(tz_name=tz_name, target_date=end_d, user_id=user_id)

    deleted = {"health_metrics": 0, "workout_sessions": 0, "meal_logs": 0}
    with get_db_session() as session:
        deleted["health_metrics"] = (
            session.query(HealthMetric)
            .filter(
                HealthMetric.user_id == user_id,
                HealthMetric.source == source_tag,
                HealthMetric.logged_at >= start_utc,
                HealthMetric.logged_at < end_utc,
            )
            .delete(synchronize_session=False)
        )
        deleted["workout_sessions"] = (
            session.query(WorkoutSession)
            .filter(
                WorkoutSession.user_id == user_id,
                WorkoutSession.source == source_tag,
                WorkoutSession.logged_at >= start_utc,
                WorkoutSession.logged_at < end_utc,
            )
            .delete(synchronize_session=False)
        )
        deleted["meal_logs"] = (
            session.query(MealLog)
            .filter(
                MealLog.user_id == user_id,
                MealLog.source == source_tag,
                MealLog.logged_at >= start_utc,
                MealLog.logged_at < end_utc,
            )
            .delete(synchronize_session=False)
        )
    return deleted


# ---------------------------------------------------------------------------
# Generation & insertion
# ---------------------------------------------------------------------------
def _local_iso(d: date, t: time) -> str:
    return datetime.combine(d, t).isoformat(timespec="seconds")


def populate_range(
    profile: ProfileSnapshot,
    dates: list[date],
    *,
    source_tag: str,
    seed: int,
    dry_run: bool,
    skip_today_meals: bool,
    include_all_today: bool,
) -> dict[str, Any]:
    rng = random.Random(seed)
    now_local = datetime.now(profile.tz)
    today_local = now_local.date()

    workout_schedule = _build_workout_schedule(dates, profile, rng)
    weight = profile.anchor_weight_kg
    body_fat = profile.anchor_body_fat_pct

    # Goal-consistent drift per day
    daily_drift = {"lose": -0.04, "gain": 0.04, "maintain": 0.0}.get(profile.goal, 0.0)
    prev_workout_dur = 0
    prev_activity = ""

    plan_days: list[dict[str, Any]] = []
    counts = {"metrics": 0, "workouts": 0, "meals": 0}

    for idx, d in enumerate(dates):
        is_today = d == today_local
        is_end_date = idx == len(dates) - 1
        wk = workout_schedule.get(d)
        wk_dur = int(wk["duration_minutes"]) if wk else 0
        wk_act = wk["activity_type"] if wk else ""

        # Sleep anchored to wake_time (longer on weekends)
        is_weekend = d.weekday() in (5, 6)
        raw_sleep = profile.sleep_target_hrs + rng.uniform(-0.75 if not is_weekend else -0.25, 0.5)
        sleep_hrs = round(max(6.0, min(9.5, round(raw_sleep * 4) / 4)), 2)
        wake_dt_local = datetime.combine(d, profile.wake_time) + timedelta(
            minutes=rng.randint(0, 25 if is_weekend else 10)
        )
        sleep_start_local = wake_dt_local - timedelta(hours=sleep_hrs)
        sleep_quality = max(6, min(10, round(6.5 + (sleep_hrs - 6.5) * 1.15 + rng.uniform(-0.4, 0.5))))

        # Weight drift (goal-consistent)
        weight = round(
            max(38.0, weight + daily_drift + rng.uniform(-0.15, 0.15)),
            1,
        )
        # Keep maintenance weight anchored tightly within +-0.3 kg of baseline
        if profile.goal == "maintain":
            weight = round(max(profile.anchor_weight_kg - 0.2, min(profile.anchor_weight_kg + 0.2, weight)), 1)

        log_bf = body_fat is not None and (idx % 3 == 0 or is_end_date)
        if log_bf and body_fat is not None:
            bf_drift = -0.05 if profile.goal == "lose" else (0.03 if profile.goal == "gain" else 0.0)
            body_fat = round(max(8.0, min(45.0, body_fat + bf_drift + rng.choice([-0.1, 0.0, 0.0, 0.1]))), 1)

        # Recovery metrics coherent with sleep & previous day's load
        post_hike = prev_activity == "hiking" or prev_workout_dur >= 60
        rhr_base = 65 if profile.sex == "female" else 61
        rhr = max(50, min(82, rhr_base + (2 if sleep_hrs < 7.25 else 0) + (1 if post_hike else 0) + rng.randint(-1, 1)))
        energy = max(5, min(10, round(6.8 + (sleep_hrs - 7.0) * 0.8 + (0 if not post_hike else -0.4) + rng.uniform(-0.4, 0.5))))
        fatigue = max(1, min(7, round(2.4 + (1.6 if post_hike else 0) + (1.0 if sleep_hrs < 7.25 else 0) + rng.uniform(-0.3, 0.4))))
        soreness = max(1, min(7, round(1.8 + (2.0 if post_hike else 0.5 if prev_workout_dur >= 40 else 0) + rng.uniform(-0.2, 0.4))))

        # Hydration: 4 realistic entries summing ~92%-118% of water target (higher on big workout days)
        water_factor = rng.uniform(0.95, 1.15) + (0.10 if wk_dur >= 60 else 0.04 if wk_dur >= 40 else 0.0)
        water_total = int(round((profile.water_target_ml * water_factor) / 50.0) * 50)
        w1 = int(round(water_total * 0.22 / 50) * 50)
        w2 = int(round(water_total * 0.28 / 50) * 50)
        w3 = int(round(water_total * 0.27 / 50) * 50)
        w4 = max(150, water_total - w1 - w2 - w3)
        hydration_entries = [
            (time(wake_dt_local.hour, min(55, wake_dt_local.minute + 20)), w1, "Morning water"),
            (time(11, 30), w2, "Mid-morning hydration"),
            (time(15, 45), w3, "Afternoon water bottle"),
            (time(19, 15), w4, "Evening hydration"),
        ]

        # Steps: coherent with workout type & rest days (cumulative single daily log)
        if wk_act == "hiking":
            steps = rng.randint(9200, 11400)
            steps_note = "Sunday trail hike steps"
        elif wk_act == "walking_brisk":
            steps = rng.randint(7800, 9300)
            steps_note = "Daily steps incl. brisk walk"
        elif wk_act == "badminton":
            steps = rng.randint(7200, 8600)
            steps_note = "Daily steps incl. badminton"
        elif wk_act in ("cycling_light", "cycling"):
            steps = rng.randint(5800, 7200)
            steps_note = "Light day walking steps"
        elif wk_dur > 0:
            steps = rng.randint(5400, 6900)
            steps_note = "Regular daily steps"
        else:
            steps = rng.randint(3900, 5100)
            steps_note = "Rest day steps"

        # Workout calorie burn using Amica's MET formula
        workout_entry = None
        if wk:
            met_info = lookup_activity_met(wk["activity_type"])
            burn = int(round(met_info["net_met"] * weight * (wk_dur / 60.0)))
            wk_time: time = wk["start_time"]
            if (not is_today) or include_all_today or (wk_time <= now_local.time()):
                workout_entry = {
                    **wk,
                    "calories_burned": burn,
                    "logged_at": _local_iso(d, wk_time),
                }

        # Meals
        meals_out: list[dict[str, Any]] = []
        if not (is_today and skip_today_meals):
            raw_meals = _choose_day_meals(profile, rng, idx, is_end_date, wk_dur)
            for mtype, meal, mtime in raw_meals:
                if is_today and (not include_all_today) and (mtime > now_local.time()):
                    continue
                meals_out.append(
                    {
                        "meal_type": mtype,
                        **{k: v for k, v in meal.items() if k != "tags"},
                        "logged_at": _local_iso(d, mtime),
                    }
                )

        # Build metric list for the day
        day_metrics: list[dict[str, Any]] = [
            {
                "metric_type": "sleep_hours",
                "value": sleep_hrs,
                "unit": "hrs",
                "measurement_type": "point",
                "sleep_start": sleep_start_local.isoformat(timespec="seconds"),
                "sleep_end": wake_dt_local.isoformat(timespec="seconds"),
                "wake_date": d.isoformat(),
                "logged_at": wake_dt_local.isoformat(timespec="seconds"),
                "notes": (
                    f"Slept in on weekend, woke at {wake_dt_local.strftime('%H:%M')}"
                    if is_weekend
                    else f"Woke at {wake_dt_local.strftime('%H:%M')}"
                ),
            },
            {
                "metric_type": "sleep_quality",
                "value": sleep_quality,
                "unit": "score",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=5)).isoformat(timespec="seconds"),
            },
            {
                "metric_type": "hr_resting",
                "value": rhr,
                "unit": "bpm",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=6)).isoformat(timespec="seconds"),
            },
            {
                "metric_type": "weight",
                "value": weight,
                "unit": "kg",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=15)).isoformat(timespec="seconds"),
                "notes": "Morning fasted weigh-in",
            },
            {
                "metric_type": "energy_score",
                "value": energy,
                "unit": "score",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=55)).isoformat(timespec="seconds"),
                "notes": "Mild soreness after Sunday hike" if post_hike else None,
            },
            {
                "metric_type": "fatigue_score",
                "value": fatigue,
                "unit": "score",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=56)).isoformat(timespec="seconds"),
            },
            {
                "metric_type": "soreness_score",
                "value": soreness,
                "unit": "score",
                "measurement_type": "point",
                "logged_at": (wake_dt_local + timedelta(minutes=57)).isoformat(timespec="seconds"),
            },
        ]
        if log_bf and body_fat is not None:
            day_metrics.append(
                {
                    "metric_type": "body_fat",
                    "value": body_fat,
                    "unit": "%",
                    "measurement_type": "point",
                    "logged_at": (wake_dt_local + timedelta(minutes=18)).isoformat(timespec="seconds"),
                    "notes": "Smart scale estimate",
                }
            )
        for wt, wml, wnote in hydration_entries:
            if is_today and (not include_all_today) and (wt > now_local.time()):
                continue
            day_metrics.append(
                {
                    "metric_type": "water_ml",
                    "value": wml,
                    "unit": "ml",
                    "measurement_type": "incremental",
                    "logged_at": _local_iso(d, wt),
                    "notes": wnote,
                }
            )

        steps_time = min(time(20, 15), now_local.time()) if (is_today and not include_all_today) else time(21, 0)
        day_metrics.append(
            {
                "metric_type": "steps",
                "value": steps,
                "unit": "steps",
                "measurement_type": "cumulative",
                "logged_at": _local_iso(d, steps_time),
                "notes": steps_note,
            }
        )

        # Persist if not dry-run
        if not dry_run:
            for m in day_metrics:
                create_health_metric(
                    user_id=profile.user_id,
                    metric_type=m["metric_type"],
                    value=m["value"],
                    unit=m["unit"],
                    measurement_type=m["measurement_type"],
                    sleep_start=m.get("sleep_start"),
                    sleep_end=m.get("sleep_end"),
                    wake_date=m.get("wake_date"),
                    notes=m.get("notes"),
                    source=source_tag,
                    logged_at=m["logged_at"],
                    tz_name=profile.tz_name,
                )
                counts["metrics"] += 1

            if workout_entry:
                create_workout_session(
                    user_id=profile.user_id,
                    activity_type=workout_entry["activity_type"],
                    duration_minutes=workout_entry["duration_minutes"],
                    calories_burned=workout_entry["calories_burned"],
                    estimated_with_default_weight=False,
                    avg_heart_rate=workout_entry.get("avg_hr"),
                    max_heart_rate=workout_entry.get("max_hr"),
                    distance_km=workout_entry.get("distance_km"),
                    notes=workout_entry.get("notes"),
                    source=source_tag,
                    logged_at=workout_entry["logged_at"],
                    tz_name=profile.tz_name,
                )
                counts["workouts"] += 1

            for meal_idx, ml in enumerate(meals_out):
                calc_id = f"{source_tag}:{d.isoformat()}:{meal_idx}:{ml['meal_type']}"
                create_meal_log(
                    user_id=profile.user_id,
                    meal_name=ml["meal_name"],
                    meal_type=ml["meal_type"],
                    ingredients=ml["ingredients"],
                    calories=int(ml["calories"]),
                    protein_g=float(ml["protein_g"]),
                    carbs_g=float(ml["carbs_g"]),
                    fat_g=float(ml["fat_g"]),
                    fiber_g=float(ml["fiber_g"]),
                    calculation_id=calc_id,
                    source=source_tag,
                    logged_at=ml["logged_at"],
                    tz_name=profile.tz_name,
                )
                counts["meals"] += 1
        else:
            counts["metrics"] += len(day_metrics)
            counts["workouts"] += 1 if workout_entry else 0
            counts["meals"] += len(meals_out)

        plan_days.append(
            {
                "date": d.isoformat(),
                "weekday": d.strftime("%a"),
                "sleep_hrs": sleep_hrs,
                "sleep_quality": sleep_quality,
                "weight_kg": weight,
                "body_fat_pct": body_fat if log_bf else None,
                "rhr_bpm": rhr,
                "energy": energy,
                "fatigue": fatigue,
                "soreness": soreness,
                "water_ml": sum(m["value"] for m in day_metrics if m["metric_type"] == "water_ml"),
                "steps": steps,
                "workout": workout_entry,
                "meal_count": len(meals_out),
                "meal_calories": sum(m["calories"] for m in meals_out),
                "meal_protein_g": round(sum(m["protein_g"] for m in meals_out), 1),
                "meal_carbs_g": round(sum(m["carbs_g"] for m in meals_out), 1),
                "meal_fat_g": round(sum(m["fat_g"] for m in meals_out), 1),
                "meal_fiber_g": round(sum(m["fiber_g"] for m in meals_out), 1),
            }
        )

        prev_workout_dur = wk_dur
        prev_activity = wk_act

    return {"counts": counts, "days": plan_days}


def collect_verification(user_id: str, tz_name: str) -> dict[str, Any]:
    trend_types = ["weight", "water_ml", "sleep_hours", "steps", "hr_resting", "body_fat", "energy_score"]
    trends = {}
    for mt in trend_types:
        tr = get_health_metric_trend(user_id=user_id, metric_type=mt, days=30, tz_name=tz_name)
        trends[mt] = {"points_30d": len(tr["points"]), "latest": tr["points"][-1] if tr["points"] else None}

    return {
        "readiness": get_readiness_summary(user_id=user_id, tz_name=tz_name),
        "workout_summary_7d": get_workout_summary(user_id=user_id, days=7, tz_name=tz_name),
        "workout_summary_30d": get_workout_summary(user_id=user_id, days=30, tz_name=tz_name),
        "nutrition_today": get_nutrition_summary(user_id=user_id, tz_name=tz_name),
        "trends_30d": trends,
    }


def _parse_iso_date(val: str) -> date:
    return datetime.strptime(val.strip(), "%Y-%m-%d").date()


def main() -> int:
    parser = argparse.ArgumentParser(description="Populate profile-aligned wellness data in Amica.")
    parser.add_argument("--user-id", default="default_user")
    parser.add_argument("--days", type=int, default=7, help="Trailing local days ending today if start/end omitted.")
    parser.add_argument("--start-date", type=str, default=None, help="Inclusive start date (YYYY-MM-DD).")
    parser.add_argument("--end-date", type=str, default=None, help="Inclusive end date (YYYY-MM-DD).")
    parser.add_argument("--tz", type=str, default=None, help="IANA timezone override.")
    parser.add_argument("--source", type=str, default="demo_seed", help="Source tag for generated rows.")
    parser.add_argument("--seed", type=int, default=20261229, help="Random seed for reproducibility.")
    parser.add_argument("--dry-run", action="store_true", help="Preview generated plan without writing to DB.")
    parser.add_argument("--replace-seeded", action="store_true", help="Delete existing rows with --source in range first.")
    parser.add_argument("--cleanup-only", action="store_true", help="Delete existing rows with --source in range and exit.")
    parser.add_argument("--skip-today-meals", action="store_true", help="Do not generate meals for today's date.")
    parser.add_argument("--include-all-today", action="store_true", help="Generate full day even if current time is earlier.")
    parser.add_argument("--export-json", type=str, default=None, help="Write JSON report to path.")
    args = parser.parse_args()

    if args.source in ("chat", "manual_ui", "api"):
        print(f"[ERROR] Refusing to use protected source tag '{args.source}'. Use e.g. 'demo_seed'.", file=sys.stderr)
        return 2

    profile = load_profile_snapshot(args.user_id, args.tz)
    today_local = datetime.now(profile.tz).date()

    if args.start_date and args.end_date:
        start_d = _parse_iso_date(args.start_date)
        end_d = _parse_iso_date(args.end_date)
    elif args.start_date:
        start_d = _parse_iso_date(args.start_date)
        end_d = today_local
    elif args.end_date:
        end_d = _parse_iso_date(args.end_date)
        start_d = end_d - timedelta(days=max(1, args.days) - 1)
    else:
        end_d = today_local
        start_d = end_d - timedelta(days=max(1, args.days) - 1)

    if end_d < start_d:
        print("[ERROR] end-date must be >= start-date.", file=sys.stderr)
        return 2

    dates = [start_d + timedelta(days=i) for i in range((end_d - start_d).days + 1)]

    print("=== PROFILE SNAPSHOT ===")
    print(f"User: {profile.user_id} | TZ: {profile.tz_name} | Range: {start_d} .. {end_d} ({len(dates)} days)")
    print(
        f"Demographics: age={profile.age}, sex={profile.sex}, height={profile.height_cm}cm, "
        f"activity={profile.activity_level}, goal={profile.goal}"
    )
    print(
        f"Targets: water={profile.water_target_ml}ml, sleep={profile.sleep_target_hrs}h, "
        f"workouts={profile.weekly_workout_days}d/wk"
    )
    print(f"Anchor: weight={profile.anchor_weight_kg}kg, body_fat={profile.anchor_body_fat_pct}%")
    if profile.active_plan:
        ap = profile.active_plan
        print(
            f"Active Diet Plan: {ap['name']} "
            f"({ap.get('target_calories')} kcal, P {ap.get('target_protein_g')}g, "
            f"C {ap.get('target_carbs_g')}g, F {ap.get('target_fat_g')}g)"
        )
    else:
        print("Active Diet Plan: None (defaulting ~1800 kcal balanced targets)")
    for n in profile.notes:
        print(f"  - {n}")

    if args.cleanup_only:
        deleted = cleanup_seeded_range(profile.user_id, start_d, end_d, profile.tz_name, args.source)
        print(f"\n[OK] Cleaned up source='{args.source}' in {start_d}..{end_d}: {deleted}")
        return 0

    deleted = None
    if args.replace_seeded and not args.dry_run:
        deleted = cleanup_seeded_range(profile.user_id, start_d, end_d, profile.tz_name, args.source)
        print(f"\n[INFO] Removed prior source='{args.source}' rows in range: {deleted}")

    result = populate_range(
        profile,
        dates,
        source_tag=args.source,
        seed=args.seed,
        dry_run=args.dry_run,
        skip_today_meals=args.skip_today_meals,
        include_all_today=args.include_all_today,
    )

    mode = "DRY-RUN" if args.dry_run else "INSERTED"
    print(f"\n=== {mode} DAILY PLAN ===")
    print(f"{'Date':10s} {'Day':3s} {'Sleep':5s} {'Wt':5s} {'Water':6s} {'Steps':6s} {'Workout':24s} {'Meals':12s}")
    for row in result["days"]:
        wk_str = (
            f"{row['workout']['activity_type']} {row['workout']['duration_minutes']}m ({row['workout']['calories_burned']}kcal)"
            if row["workout"]
            else "Rest"
        )
        print(
            f"{row['date']:10s} {row['weekday']:3s} {row['sleep_hrs']:4.2f}h "
            f"{row['weight_kg']:4.1f}  {int(row['water_ml']):5d}  {int(row['steps']):5d}  "
            f"{wk_str:24s} {row['meal_count']} ({row['meal_calories']} kcal)"
        )
    print(f"\nTotals ({mode}): {result['counts']}")

    report: dict[str, Any] = {
        "mode": mode,
        "source": args.source,
        "range": {"start": start_d.isoformat(), "end": end_d.isoformat(), "days": len(dates)},
        "profile_notes": profile.notes,
        "deleted_prior": deleted,
        "result": result,
    }

    if not args.dry_run:
        verification = collect_verification(profile.user_id, profile.tz_name)
        report["verification"] = verification
        print("\n=== LIVE API VERIFICATION ===")
        r = verification["readiness"]
        print(f"Readiness Date: {r['date']} ({r['timezone']})")
        print(f"  Weight: {r['metrics'].get('weight', {}).get('value')} kg | Body Fat: {r['metrics'].get('body_fat', {}).get('value')}%")
        print(f"  Hydration today: {r['hydration']['today_ml']} / {r['hydration']['target_ml']} ml")
        print(f"  Sleep today (wake_date): {r['sleep']['today_hours']} / {r['sleep']['target_hours']} hrs (quality {r['sleep']['latest_quality']}/10)")
        print(f"  Nutrition today: {r['nutrition']['totals']['calories']} / {(r['nutrition']['targets'] or {}).get('calories')} kcal ({r['nutrition']['meal_count']} meals)")
        w7 = verification["workout_summary_7d"]
        print(f"  Workouts (7d): {w7['session_count']} sessions, {w7['active_days']} / {w7['weekly_workout_days_target']} active days, {w7['total_duration_minutes']} min, {w7['total_calories_burned']} kcal")
        print("  30d Trend Points:", {k: v["points_30d"] for k, v in verification["trends_30d"].items()})

    if args.export_json:
        out_path = Path(args.export_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(f"\n[OK] Exported JSON report to {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
