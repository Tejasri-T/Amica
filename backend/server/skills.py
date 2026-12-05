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
    additional_restrictions: Optional[list[str]] = None,
    user_id: Optional[str] = None,
) -> dict[str, Any]:
    """Validate a meal's full ingredient list against the user's stored allergy/intolerance memories (and any restrictions stated in this conversation) BEFORE recommending it.

    Include every component ingredient (base items, sauces, dressings, oils, cheeses, nuts, and garnishes) so hidden allergens are caught. This is an automated guardrail only, not a medical guarantee.

    Returns:
        status: 'unsafe' (see `conflicts` for the ingredient and the restriction it violates), 'no_conflicts_found', or 'no_restrictions_on_file'. 'no_restrictions_on_file' means nothing was stored to check against; it is NOT confirmation that the meal is safe.
        conflicts: List of {ingredient, restriction} entries (empty unless unsafe).
        restrictions_checked: Number of restrictions the ingredients were checked against.

    Args:
        meal: Name of the meal or recipe being validated.
        ingredients: Complete list of individual ingredient names in the dish (not composite sauce names alone).
        additional_restrictions: Optional list of allergies or intolerances the user stated in this conversation that are not yet saved (e.g., ['peanuts']).
        user_id: Optional user ID scope (leave omitted to use the active user).
    """
    resolved_user_id = (user_id or get_scoped_user_id()).strip() or "default_user"
    memories = list_memories(limit=500, user_id=resolved_user_id)

    allergen_terms: list[str] = []
    seen_stems: set[str] = set()
    for mem in memories:
        for term in _extract_allergens_from_memory(mem):
            stem = _singularize_term(term)
            if stem and stem not in seen_stems:
                seen_stems.add(stem)
                allergen_terms.append(term)

    for raw_restriction in additional_restrictions or []:
        cleaned = _clean_allergen_fragment(str(raw_restriction or ""))
        if not cleaned or _NO_ALLERGY_RE.match(cleaned):
            continue
        stem = _singularize_term(cleaned)
        if stem and stem not in seen_stems:
            seen_stems.add(stem)
            allergen_terms.append(cleaned)

    restrictions_checked = len(allergen_terms)
    if restrictions_checked == 0:
        return {
            "status": "no_restrictions_on_file",
            "conflicts": [],
            "restrictions_checked": 0,
            "meal": meal,
        }

    conflicts: list[dict[str, str]] = []
    seen_conflicts: set[tuple[str, str]] = set()

    for raw_ing in ingredients or []:
        ing_label = str(raw_ing or "").strip()
        ing_norm = re.sub(r"[^a-z0-9\s-]", " ", ing_label.lower())
        ing_norm = re.sub(r"\s+", " ", ing_norm).strip()
        if not ing_norm:
            continue

        for allergen in allergen_terms:
            allergen_stem = _singularize_term(allergen)
            terms_to_check = [allergen]
            if allergen_stem in _ALLERGEN_SYNONYMS:
                terms_to_check.extend(_ALLERGEN_SYNONYMS[allergen_stem])

            if any(_ingredient_matches_term(ing_norm, candidate) for candidate in terms_to_check):
                pair = (ing_norm, allergen_stem)
                if pair not in seen_conflicts:
                    seen_conflicts.add(pair)
                    conflicts.append(
                        {
                            "ingredient": ing_label,
                            "restriction": allergen,
                        }
                    )

    status = "unsafe" if conflicts else "no_conflicts_found"
    return {
        "status": status,
        "conflicts": conflicts,
        "restrictions_checked": restrictions_checked,
        "meal": meal,
    }


@tool
def get_weather(location: str) -> dict[str, Any]:
    """Fetch current weather (temperature, feels-like, precipitation, wind) for a city via Open-Meteo.

    Returns `available=False` if offline or the city is unresolved; when unavailable, proceed with user-provided weather or adaptable layered clothing advice rather than failing.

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
            "TASK MANAGEMENT DETAILS:\n"
            "- Dependencies: Link prerequisites only via `depends_on_ids` with valid existing task UUIDs (look them up with `get_tasks`; never guess a UUID), and never create circular chains. If `complete_task` returns a blocked notice, tell the user which prerequisites are still open and ask whether to complete the task anyway; retry with `force=True` only after they explicitly say yes.\n"
            "- Recurring tasks: Completing a 'daily', 'weekly', or 'monthly' task automatically schedules the next occurrence. Mention that in your summary and do not create the next occurrence yourself.\n"
            "- Overlaps: When `add_task` or `update_task` returns an overlap warning, name the conflicting task(s) and offer conflict-free alternative slots. Keep the user's requested slot unless they ask to move it.\n"
            "- Large lists: `get_tasks` can be truncated. If the result says `truncated`, narrow the filters or tell the user you are showing a partial list."
        ),
        tools=list(task_tools),
        requires_context=[],
        verification=[],
    ),
    "memory": Skill(
        name="memory",
        description="Personal fact recall, explicit saving, and deletion respecting Phase B privacy rules.",
        instructions=(
            "MEMORY & PRIVACY DETAILS:\n"
            "- Search when updating or uncertain: Call `recall_memories` before `save_memory` when an existing preference might be updated, the relevant key is unknown, or a conflict is possible (skip retrieval for clearly new, unambiguous facts).\n"
            "- Key hygiene: Use concise domain-prefixed `snake_case` keys (e.g., `diet_allergy_peanuts`, `routine_wake_time`, `style_favorite_color`) and overwrite existing keys on updates instead of creating duplicates.\n"
            "- Empty results: An empty `recall_memories` result means nothing is stored, never that the user has no allergies, conditions, or restrictions.\n"
            "- Scope and gates: Follow the health gate and sensitive-attribute rules in the main instructions. Save only durable, explicit first-person facts; never third-party details or tentative plans. Use `forget_memory` when asked to remove a fact."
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
            "- Use relevant available context when it materially improves the recommendation. Retrieve additional wardrobe or preference memories, or call `get_weather(location)`, only when needed to answer accurately (skip unnecessary lookups for simple styling questions).\n"
            "- Never fabricate temperatures or forecasts. If weather lookup is unavailable and conditions are unknown, give adaptable layered guidance and briefly ask for local weather.\n"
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
            "1. Know the restrictions first: Review `Known User Context`, and call `recall_memories` for `category=\"health\"` and `category=\"nutrition\"` if stored details might be truncated, so no allergy or intolerance is missed.\n"
            "2. Nothing on file: If no allergies or intolerances are stored, say so plainly (e.g., \"I don't have any food allergies or intolerances saved for you\") and ask once whether there is anything to avoid before your first specific meal recommendation in the conversation. Do not repeat the question later in the same conversation. If the user says there is nothing, proceed normally.\n"
            "3. Stated now: If the user mentions an allergy or intolerance in this conversation, apply it immediately (pass it in `additional_restrictions` even if it is not saved) and offer to save it. The health gate in the main instructions applies: ask before saving unless they told you to remember it.\n"
            "4. Validate: For allergies and ingredient-level intolerances (stored or stated), call `validate_meal_ingredients(meal=..., ingredients=[...], additional_restrictions=[...])` BEFORE recommending a specific meal. Break composite dishes down into every underlying ingredient (sauces, dressings, oils, dairy, nuts, garnishes; e.g., pesto includes pine nuts and parmesan). For general dietary preferences (e.g., vegetarian, low-sugar), enforce the restriction directly without a validation call.\n"
            "5. Read the result:\n"
            "   - `status=\"unsafe\"`: do NOT recommend that dish. Pivot to safe alternatives and validate them too.\n"
            "   - `status=\"no_conflicts_found\"`: the dish may be recommended.\n"
            "   - `status=\"no_restrictions_on_file\"`: nothing was checked. Handle it as in step 2 instead of presenting the dish as verified; if the user has confirmed they have no restrictions, proceed normally.\n"
            "6. Grounding & disclaimer: Tailor suggestions to fitness goals, prep time, and available ingredients. Always include a brief note that automated allergen checks are a guardrail, not a medical guarantee, and that the user should verify ingredient labels and cross-contact risks."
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
            "1. Audit before proposing: Inspect open tasks (`get_tasks`), overdue items, task dependencies (`depends_on_ids`), daily workload, and energy/routine preferences in memory.\n"
            "2. Distinguish hard vs. soft constraints: Protect hard constraints (fixed meetings, hard deadlines, prerequisite order) first, then optimize around soft preferences (preferred study hours, breaks, workload balance). Flag overloaded days rather than cramming extra blocks.\n"
            "3. Track multi-step plans: For multi-step or cross-domain planning requests, call `set_execution_plan` with stable step IDs and update statuses at logical checkpoints after observing confirmed tool success. Use `blocked` for steps waiting on the user's decision.\n"
            "4. Authorization: Follow the confirmation gates in the main instructions. Execute explicitly requested changes for unambiguous targets directly; present proposed adjustments and get confirmation before agent-initiated changes to existing appointments or tasks; never overwrite unrelated existing records."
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
    """Activate one or more domain skills for the current turn so their specialized instructions and tools are loaded. Idempotent if already active.

    Use: 'lifestyle' (outfits/wardrobe/weather), 'nutrition' (meals/recipes/allergies), 'planner' (daily/weekly schedule balancing & conflict resolution), plus core 'tasks' / 'memory'.

    Args:
        skill_names: One or more skill names to enable (e.g., ['nutrition', 'planner']).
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
    state: Annotated[Optional[dict], InjectedState] = None,
) -> Command:
    """Switch `workflow_mode` to 'planned' and store ordered execution steps for multi-step or cross-domain requests (do not call for simple single-step queries).

    Keep each step's `id` stable across updates. Steps already 'completed' or 'skipped' keep their status and cannot be reset to 'pending'. Mark a step 'completed' only after observing confirmed tool success.

    Statuses:
        'pending': not started.
        'completed': tool success confirmed.
        'blocked': waiting on the user's answer or confirmation (return to 'pending' once they respond).
        'failed': the tool still failed after the allowed retry.
        'skipped': no longer needed (e.g., the user declined it).

    Args:
        steps: Non-empty ordered list of dicts: {"id": "<stable_id>", "description": "<action>", "status": "pending" | "completed" | "blocked" | "failed" | "skipped"}.
    """
    def _invalid(msg: str) -> Command:
        return Command(
            update={
                "messages": [
                    ToolMessage(
                        content=f"✗ Invalid execution plan: {msg}",
                        tool_call_id=tool_call_id,
                        name="set_execution_plan",
                    )
                ]
            }
        )

    if not isinstance(steps, list) or not steps:
        return _invalid("'steps' must be a non-empty list.")

    existing_finished: dict[str, str] = {}
    for prev_step in (state or {}).get("plan_steps") or []:
        if isinstance(prev_step, dict):
            prev_id = str(prev_step.get("id") or "").strip()
            prev_status = str(prev_step.get("status") or "").strip()
            if prev_id and prev_status in ("completed", "skipped"):
                existing_finished[prev_id] = prev_status

    normalized_steps: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    allowed_statuses: tuple[
        Literal["pending", "completed", "blocked", "failed", "skipped"], ...
    ] = ("pending", "completed", "blocked", "failed", "skipped")

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            return _invalid(f"step at index {idx} must be a dict.")

        step_id = step.get("id")
        description = step.get("description")
        status = step.get("status")

        if not isinstance(step_id, str) or not step_id.strip():
            return _invalid(f"step at index {idx} requires a non-empty string 'id'.")
        clean_id = step_id.strip()
        if clean_id in seen_ids:
            return _invalid(f"duplicate step id '{clean_id}'.")

        if not isinstance(description, str) or not description.strip():
            return _invalid(f"step '{clean_id}' requires a non-empty string 'description'.")

        if status not in allowed_statuses:
            allowed_list = ", ".join(f"'{s}'" for s in allowed_statuses)
            return _invalid(
                f"step '{clean_id}' has invalid status '{status}'. Allowed: {allowed_list}."
            )

        if clean_id in existing_finished and status != existing_finished[clean_id]:
            return _invalid(
                f"step '{clean_id}' is already '{existing_finished[clean_id]}' and cannot be changed to '{status}'."
            )

        seen_ids.add(clean_id)
        normalized_steps.append(
            {
                "id": clean_id,
                "description": description.strip(),
                "status": status,
            }
        )

    missing_finished = [sid for sid in existing_finished if sid not in seen_ids]
    if missing_finished:
        return _invalid(
            f"finished step(s) must be preserved when replanning: {', '.join(missing_finished)}."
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
