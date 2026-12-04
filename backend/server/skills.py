"""
Amica — Progressive Skill Registry & Dynamic Workflow Tools
Decoupled skill definitions, domain tools, and LangGraph Command-based
state transitions so skills can be reused by both the main agent and future subagents.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Annotated, Any, Literal, Optional, TypedDict

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command

from database import list_memories
from memory_tools import get_scoped_user_id, memory_tools
from task_tools import task_tools


# ---------------------------------------------------------------------------
# Skill Schema
# ---------------------------------------------------------------------------
class Skill(TypedDict):
    """Lightweight metadata and instruction definition for a modular skill."""

    name: str
    description: str
    instructions: str
    tools: list[BaseTool]
    requires_context: list[str]
    verification: list[str]


CORE_SKILL_NAMES: tuple[str, ...] = ("tasks", "memory")

# ---------------------------------------------------------------------------
# Allergy Parsing & Validation Helpers (Nutrition Domain)
# ---------------------------------------------------------------------------
_ALLERGY_RECORD_RE = re.compile(r"(allerg|intoleran)", re.IGNORECASE)
_NO_ALLERGY_RE = re.compile(
    r"^\s*(?:no\s+(?:known\s+)?(?:food\s+)?allerg(?:y|ies)|none|n/?a)\s*\.?\s*$",
    re.IGNORECASE,
)

_ALLERGY_FILLER_RE = re.compile(
    r"\b("
    r"severe|mild|moderate|strong|extreme|life[- ]threatening|known|any|"
    r"allergic to|allergy to|allergies to|allergies|allergy|allergen|allergens|"
    r"intolerant to|intolerance to|intolerant|intolerance|"
    r"avoids?|cannot eat|can't eat|do not eat|don't eat|"
    r"confirmed|yes|no|food|diet|dietary|health|user|has|have|is|are|to|with|from"
    r")\b",
    re.IGNORECASE,
)

_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "dairy": ("milk", "cheese", "butter", "cream", "yogurt", "whey", "casein"),
    "milk": ("dairy", "cheese", "butter", "cream", "yogurt", "whey", "casein"),
    "tree nut": (
        "almond",
        "walnut",
        "cashew",
        "pecan",
        "pistachio",
        "hazelnut",
        "macadamia",
        "brazil nut",
        "pine nut",
    ),
    "shellfish": (
        "shrimp",
        "prawn",
        "crab",
        "lobster",
        "scallop",
        "clam",
        "mussel",
        "oyster",
        "crawfish",
    ),
    "gluten": ("wheat", "barley", "rye", "malt", "semolina", "spelt"),
}

_PLANT_MILK_RE = re.compile(
    r"\b(almond|oat|soy|soya|coconut|rice|cashew|hemp|pea)\s+milk\b",
    re.IGNORECASE,
)
_NUT_OR_PLANT_BUTTER_RE = re.compile(
    r"\b(peanut|almond|cashew|sunflower|soy|cocoa|shea|apple|pumpkin)\s+butter\b",
    re.IGNORECASE,
)


def _singularize_term(term: str) -> str:
    """Return a simple singular stem for matching singular/plural food nouns."""
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 3 and term.endswith("es") and term[-3] in ("s", "x", "z", "h"):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


def _clean_allergen_fragment(fragment: str) -> str:
    """Strip wrapper phrasing and punctuation from a candidate allergen fragment."""
    cleaned = _ALLERGY_FILLER_RE.sub(" ", fragment.lower())
    cleaned = re.sub(r"[^a-z0-9\s-]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
    return cleaned


def _extract_allergens_from_memory(mem: dict[str, Any]) -> list[str]:
    """Extract normalized allergen terms from a user_memories allergy record."""
    key = str(mem.get("key") or "")
    content = str(mem.get("content") or "")
    if _NO_ALLERGY_RE.match(content):
        return []
    if not (_ALLERGY_RECORD_RE.search(key) or _ALLERGY_RECORD_RE.search(content)):
        return []

    candidates: list[str] = []

    # Extract from content (split parentheses and list delimiters)
    expanded_content = re.sub(r"[()]", ",", content)
    for chunk in re.split(r"[,;/\n]+|\band\b|\bor\b", expanded_content, flags=re.IGNORECASE):
        term = _clean_allergen_fragment(chunk)
        if term and len(term) >= 2:
            candidates.append(term)

    # Also extract from snake_case key (e.g., diet_allergy_peanuts -> peanuts)
    key_phrase = _clean_allergen_fragment(key.replace("_", " "))
    if key_phrase and len(key_phrase) >= 2:
        candidates.append(key_phrase)

    # Deduplicate by singular stem while preserving readable label
    deduped: list[str] = []
    seen_stems: set[str] = set()
    for term in candidates:
        stem = _singularize_term(term)
        if stem not in seen_stems:
            seen_stems.add(stem)
            deduped.append(term)
    return deduped


def _ingredient_matches_term(ingredient_norm: str, term: str) -> bool:
    """Check whether a normalized ingredient matches an allergen term or its stem."""
    stem = _singularize_term(term)
    if not stem:
        return False

    # Avoid false-positive dairy hits on plant milks or nut/cocoa butters
    filtered_ing = ingredient_norm
    if stem in ("milk", "dairy"):
        filtered_ing = _PLANT_MILK_RE.sub(" ", filtered_ing)
    if stem in ("butter", "dairy", "milk"):
        filtered_ing = _NUT_OR_PLANT_BUTTER_RE.sub(" ", filtered_ing)

    pattern = rf"\b{re.escape(stem)}(?:e?s)?\b"
    if re.search(pattern, filtered_ing):
        return True

    # Handle multi-word allergen vs single-word ingredient when exact token matches
    ing_stem = _singularize_term(filtered_ing.strip())
    if ing_stem and len(ing_stem) >= 3:
        if re.search(rf"\b{re.escape(ing_stem)}(?:e?s)?\b", term):
            return True
    return False


# ---------------------------------------------------------------------------
# Domain Tools (Bound Dynamically When Corresponding Skill Is Active)
# ---------------------------------------------------------------------------
@tool
def validate_meal_ingredients(
    meal: str,
    ingredients: list[str],
    user_id: Optional[str] = None,
) -> dict[str, Any]:
    """Check structured meal ingredients against the user's stored allergy records.

    Always invoke this guardrail before recommending a meal when the user has
    stored allergies or dietary restrictions. Note: this check is an automated
    guardrail, not a medical guarantee.

    Args:
        meal: Name of the meal or recipe being checked.
        ingredients: Structured list of ingredient names in the meal.
        user_id: Optional user ID scope (defaults to the active request's user_id).
    """
    resolved_user_id = (user_id or get_scoped_user_id()).strip() or "default_user"
    memories = list_memories(limit=500, user_id=resolved_user_id)

    allergen_terms: list[str] = []
    seen_stems: set[str] = set()
    for mem in memories:
        for term in _extract_allergens_from_memory(mem):
            stem = _singularize_term(term)
            if stem not in seen_stems:
                seen_stems.add(stem)
                allergen_terms.append(term)

    matched_allergens: list[str] = []
    matched_stems: set[str] = set()

    for raw_ing in ingredients or []:
        ing_norm = re.sub(r"[^a-z0-9\s-]", " ", str(raw_ing or "").lower())
        ing_norm = re.sub(r"\s+", " ", ing_norm).strip()
        if not ing_norm:
            continue

        for allergen in allergen_terms:
            allergen_stem = _singularize_term(allergen)
            terms_to_check = [allergen]
            if allergen_stem in _ALLERGEN_SYNONYMS:
                terms_to_check.extend(_ALLERGEN_SYNONYMS[allergen_stem])

            if any(_ingredient_matches_term(ing_norm, candidate) for candidate in terms_to_check):
                if allergen_stem not in matched_stems:
                    matched_stems.add(allergen_stem)
                    matched_allergens.append(allergen)

    return {
        "safe": len(matched_allergens) == 0,
        "matched_allergens": matched_allergens,
        "meal": meal,
    }


@tool
def get_weather(location: str) -> dict[str, Any]:
    """Look up current weather for a city using Open-Meteo (optional, zero hard dependency).

    Falls back cleanly with available=False if offline or the lookup fails so outfit
    guidance can still proceed with user-provided weather or general seasonal advice.

    Args:
        location: City or place name (e.g., 'Bengaluru', 'London').
    """
    clean_location = (location or "").strip()
    if not clean_location:
        return {
            "available": False,
            "location": "",
            "message": "No location provided; ask the user for local weather or give general guidance.",
        }

    try:
        geo_qs = urllib.parse.urlencode({"name": clean_location, "count": 1, "format": "json"})
        geo_url = f"https://geocoding-api.open-meteo.com/v1/search?{geo_qs}"
        with urllib.request.urlopen(geo_url, timeout=3) as resp:
            geo_data = json.loads(resp.read().decode("utf-8"))

        results = geo_data.get("results") or []
        if not results:
            return {
                "available": False,
                "location": clean_location,
                "message": "Location not found; use user-provided weather or general guidance.",
            }

        place = results[0]
        lat = place["latitude"]
        lon = place["longitude"]
        resolved_name = ", ".join(
            part for part in (place.get("name"), place.get("country")) if part
        )

        wx_qs = urllib.parse.urlencode(
            {
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
            }
        )
        wx_url = f"https://api.open-meteo.com/v1/forecast?{wx_qs}"
        with urllib.request.urlopen(wx_url, timeout=3) as resp:
            wx_data = json.loads(resp.read().decode("utf-8"))

        current = wx_data.get("current") or {}
        return {
            "available": True,
            "location": resolved_name or clean_location,
            "temperature_c": current.get("temperature_2m"),
            "apparent_temperature_c": current.get("apparent_temperature"),
            "precipitation_mm": current.get("precipitation"),
            "wind_speed_kmh": current.get("wind_speed_10m"),
            "weather_code": current.get("weather_code"),
        }
    except Exception:
        return {
            "available": False,
            "location": clean_location,
            "message": "Weather lookup unavailable; use user-provided weather or general seasonal guidance.",
        }


# ---------------------------------------------------------------------------
# Skill Registry
# ---------------------------------------------------------------------------
SKILL_REGISTRY: dict[str, Skill] = {
    "tasks": Skill(
        name="tasks",
        description="Task CRUD, scheduling conflict checking, dependencies, and anchored recurrence.",
        instructions=(
            "TASK MANAGEMENT RULES:\n"
            "- Use add_task, get_tasks, update_task, complete_task, delete_task, and check_conflicts.\n"
            "- Parse natural dates/times relative to local time into YYYY-MM-DD and 24-hour HH:MM.\n"
            "- Respect task dependencies: never introduce circular dependencies; if prerequisite tasks "
            "are incomplete, ask user confirmation before completing with force=True.\n"
            "- Support recurrence ('none', 'daily', 'weekly', 'monthly') and never claim a task write "
            "succeeded unless the tool call succeeded.\n"
            "- Report any scheduling overlap warnings clearly and suggest free slots when needed."
        ),
        tools=list(task_tools),
        requires_context=[],
        verification=[],
    ),
    "memory": Skill(
        name="memory",
        description="Personal fact recall, explicit saving, and deletion respecting Phase B privacy rules.",
        instructions=(
            "MEMORY & PRIVACY RULES:\n"
            "- Personalize naturally using known user context without awkwardly repeating it back.\n"
            "- Use save_memory only for durable, explicit first-person user facts/preferences; reuse "
            "existing keys when updating a fact so memories stay deduplicated.\n"
            "- Never store third-party facts or tentative/hypothetical plans.\n"
            "- Sensitive health rule: ask for explicit user confirmation before saving health, "
            "medical, or allergy facts unless the user directly instructed you to remember them.\n"
            "- Use recall_memories for deeper searches and forget_memory when asked to remove a fact."
        ),
        tools=list(memory_tools),
        requires_context=[],
        verification=[],
    ),
    "lifestyle": Skill(
        name="lifestyle",
        description="Outfit and daily decision guidance using wardrobe/style preferences, occasion, and weather.",
        instructions=(
            "LIFESTYLE & OUTFIT GUIDANCE:\n"
            "- Tailor outfit and daily style suggestions using stored wardrobe items, fit/color "
            "preferences, the planned occasion, and weather conditions.\n"
            "- Use weather provided by the user or call get_weather if a city is known; if weather "
            "lookup is unavailable, proceed gracefully without failing.\n"
            "- Keep recommendations practical, comfortable for the day's schedule, and cohesive."
        ),
        tools=[get_weather],
        requires_context=["wardrobe", "style_preferences"],
        verification=[],
    ),
    "nutrition": Skill(
        name="nutrition",
        description="Personalized meal planning grounded in allergies, dietary restrictions, fitness goals, prep time, and available ingredients.",
        instructions=(
            "NUTRITION & MEAL PLANNING:\n"
            "- Ground meal ideas in stored allergies, dietary restrictions, fitness goals, available "
            "prep time, and ingredients on hand.\n"
            "- Always call validate_meal_ingredients with the meal name and structured ingredient list "
            "before recommending a meal when allergies or dietary restrictions may apply.\n"
            "- If any allergen matches, do not recommend that dish; suggest safe alternatives instead.\n"
            "- Disclaimer: include a brief note that automated allergen checks are a guardrail, not a "
            "medical guarantee, and users should verify ingredient labels and cross-contact risks."
        ),
        tools=[validate_meal_ingredients],
        requires_context=["allergies", "dietary_preferences"],
        verification=["ingredient_allergy_check"],
    ),
    "planner": Skill(
        name="planner",
        description="Holistic daily and weekly organization balancing deadlines, priorities, energy routines, and overloaded days.",
        instructions=(
            "HOLISTIC DAILY & WEEKLY PLANNING:\n"
            "- Organize the user's day or week around hard deadlines, priorities, task dependencies, "
            "personal energy/routine preferences, and avoiding overloaded days.\n"
            "- For multi-step scheduling or cross-domain planning requests, call set_execution_plan "
            "with stable step IDs so progress is tracked cleanly.\n"
            "- Safety rule: always propose rescheduling changes and ask for user confirmation before "
            "moving, rescheduling, or overwriting existing appointments or tasks."
        ),
        tools=[],
        requires_context=[],
        verification=[],
    ),
}


# ---------------------------------------------------------------------------
# Command-Based State Tools (Always Bound in CORE_TOOLS)
# ---------------------------------------------------------------------------
@tool
def activate_skill(
    skill_names: list[str],
    state: Annotated[dict, InjectedState],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Activate one or more on-demand domain skills for the current turn.

    Available on-demand skills: 'lifestyle', 'nutrition', 'planner' (plus core
    skills 'tasks', 'memory'). Activating an already-active skill is idempotent.

    Args:
        skill_names: List of skill names to activate (e.g., ['planner', 'nutrition']).
    """
    existing = list((state or {}).get("active_skills") or [])

    valid_requested: list[str] = []
    invalid_names: list[str] = []
    for raw_name in skill_names or []:
        norm = str(raw_name).strip().lower()
        if not norm:
            continue
        if norm in SKILL_REGISTRY:
            valid_requested.append(norm)
        elif norm not in invalid_names:
            invalid_names.append(norm)

    updated: list[str] = []
    seen: set[str] = set()
    for name in existing:
        norm = str(name).strip().lower()
        if norm in SKILL_REGISTRY and norm not in seen:
            seen.add(norm)
            updated.append(norm)

    newly_added: list[str] = []
    already_active: list[str] = []
    for name in valid_requested:
        if name not in seen:
            seen.add(name)
            updated.append(name)
            newly_added.append(name)
        elif name not in already_active:
            already_active.append(name)

    parts: list[str] = []
    if newly_added:
        parts.append(f"✓ Activated skill(s): {', '.join(newly_added)}.")
    if already_active:
        parts.append(f"Skill(s) already active: {', '.join(already_active)}.")
    if invalid_names:
        available = ", ".join(sorted(SKILL_REGISTRY.keys()))
        parts.append(
            f"✗ Unknown skill(s): {', '.join(invalid_names)}. Available skills: {available}."
        )
    if not parts:
        available = ", ".join(sorted(SKILL_REGISTRY.keys()))
        parts.append(f"No skill names provided. Available skills: {available}.")

    return Command(
        update={
            "active_skills": updated,
            "messages": [
                ToolMessage(
                    content=" ".join(parts),
                    tool_call_id=tool_call_id,
                    name="activate_skill",
                )
            ],
        }
    )


@tool
def set_execution_plan(
    steps: list[dict[str, Any]],
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Switch workflow_mode to 'planned' and store structured execution steps.

    Use this for multi-step or cross-domain requests. Each step must contain:
      {"id": "<stable_id>", "description": "<action>", "status": "pending" | "completed"}

    Args:
        steps: Ordered list of step dicts with id, description, and status.
    """
    if not isinstance(steps, list) or not steps:
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content="✗ Invalid execution plan: 'steps' must be a non-empty list.",
                        tool_call_id=tool_call_id,
                        name="set_execution_plan",
                    )
                ]
            }
        )

    normalized_steps: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    allowed_statuses: tuple[Literal["pending", "completed"], ...] = ("pending", "completed")

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"✗ Invalid execution plan: step at index {idx} must be a dict.",
                            tool_call_id=tool_call_id,
                            name="set_execution_plan",
                        )
                    ]
                }
            )

        step_id = step.get("id")
        description = step.get("description")
        status = step.get("status")

        if not isinstance(step_id, str) or not step_id.strip():
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"✗ Invalid execution plan: step at index {idx} requires a non-empty string 'id'.",
                            tool_call_id=tool_call_id,
                            name="set_execution_plan",
                        )
                    ]
                }
            )
        clean_id = step_id.strip()
        if clean_id in seen_ids:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"✗ Invalid execution plan: duplicate step id '{clean_id}'.",
                            tool_call_id=tool_call_id,
                            name="set_execution_plan",
                        )
                    ]
                }
            )

        if not isinstance(description, str) or not description.strip():
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"✗ Invalid execution plan: step '{clean_id}' requires a non-empty string 'description'.",
                            tool_call_id=tool_call_id,
                            name="set_execution_plan",
                        )
                    ]
                }
            )

        if status not in allowed_statuses:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=(
                                f"✗ Invalid execution plan: step '{clean_id}' has invalid status "
                                f"'{status}'. Allowed: 'pending', 'completed'."
                            ),
                            tool_call_id=tool_call_id,
                            name="set_execution_plan",
                        )
                    ]
                }
            )

        seen_ids.add(clean_id)
        normalized_steps.append(
            {
                "id": clean_id,
                "description": description.strip(),
                "status": status,
            }
        )

    return Command(
        update={
            "workflow_mode": "planned",
            "plan_steps": normalized_steps,
            "messages": [
                ToolMessage(
                    content=f"✓ Execution plan set ({len(normalized_steps)} step(s)).",
                    tool_call_id=tool_call_id,
                    name="set_execution_plan",
                )
            ],
        }
    )


CORE_TOOLS: list[BaseTool] = [
    *task_tools,
    *memory_tools,
    activate_skill,
    set_execution_plan,
]


# ---------------------------------------------------------------------------
# Registry Query Helpers
# ---------------------------------------------------------------------------
def get_skill_instructions(active_skills: list[str]) -> str:
    """Assemble combined instructions for the currently active skills without duplicates."""
    blocks: list[str] = []
    seen: set[str] = set()
    for raw_name in active_skills or []:
        name = str(raw_name).strip().lower()
        if not name or name in seen:
            continue
        skill = SKILL_REGISTRY.get(name)
        if skill is None:
            continue
        seen.add(name)

        meta_parts: list[str] = []
        if skill["requires_context"]:
            meta_parts.append(f"Context Hints: {', '.join(skill['requires_context'])}")
        if skill["verification"]:
            meta_parts.append(f"Verification: {', '.join(skill['verification'])}")
        meta_line = f"\n({' | '.join(meta_parts)})" if meta_parts else ""

        blocks.append(f"[Skill: {skill['name']}]{meta_line}\n{skill['instructions']}")

    return "\n\n".join(blocks)


def get_tools_for_skills(active_skills: list[str]) -> list[BaseTool]:
    """Return deduplicated tools belonging strictly to the given active skills."""
    tools: list[BaseTool] = []
    seen_skill_names: set[str] = set()
    seen_tool_names: set[str] = set()

    for raw_name in active_skills or []:
        name = str(raw_name).strip().lower()
        if not name or name in seen_skill_names:
            continue
        skill = SKILL_REGISTRY.get(name)
        if skill is None:
            continue
        seen_skill_names.add(name)

        for tool_obj in skill["tools"]:
            tool_key = getattr(tool_obj, "name", None) or str(id(tool_obj))
            if tool_key not in seen_tool_names:
                seen_tool_names.add(tool_key)
                tools.append(tool_obj)

    return tools
