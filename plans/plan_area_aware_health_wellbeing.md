# Implementation Plan: Area-Aware Health, Fitness & Wellbeing Module

## Goal Description
Integrate external nutrition, weather, air-quality, and exercise capabilities into Amica's **existing LangGraph Conversational Agent** as **skill-scoped callable tools** backed by a **reusable external-service integration layer**, and pair them with the Health & Fitness persistence/UI plan in [health_fitness_tab.md](file:///d:/college_projects/major_project/Amica/plans/health_fitness_tab.md).

Core architectural principles incorporated from design review:
1. **Dynamic Tool Invocation (No Background Pollers):** Amica decides when external or regional data is needed and invokes domain tools dynamically via `activate_skill` + `ToolNode` inside the existing LangGraph agent—no separate health sub-agent and no scheduled background API polling.
2. **Never Expose Raw APIs to the LLM:** Do not expose `call_open_food_facts`, `call_usda_api`, `call_ifct_database`, or arbitrary URL callers. Expose high-level domain tools (e.g., `lookup_food_nutrition`, `calculate_meal_nutrition`, `get_weather`, `get_air_quality`) that encapsulate routing, normalization, caching, retries, and fallbacks internally.
3. **Separate Nutrition Lookup from Meal Logging:** Asking *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"* triggers `lookup_food_nutrition` + `calculate_meal_nutrition` and asks *"Would you like me to log this meal?"*—Amica does **not** auto-persist a `MealLog` unless the user's intent clearly requests logging or they confirm.
4. **Area-Aware Context Without Re-Asking:** `resolve_user_region()` reads `location_city` and `timezone` from `UserMemory` into `get_wellness_context_summary()` so Amica knows the user's city, country, cuisine context, and metric defaults (`kg`, `km`, `g`, `ml`, `kcal`) on every turn.
5. **Reusable External-Service Layer Across Amica:** Build a domain-agnostic `ExternalServiceClient` (`backend/server/external_services.py`) with fixed allowlisted base URLs, timeouts, bounded retries, and TTL caching so future skills (Finance/FX, Productivity/Calendar, Learning) reuse the exact same integration pattern without letting the LLM craft arbitrary URLs.

---

## User Review Required

> [!IMPORTANT]
> **Optional USDA API Key (`USDA_FDC_API_KEY`)**: The local regional food table (`regional_foods_in.json`), Open Food Facts API v2, and Open-Meteo Weather & Air Quality APIs are **100% keyless and free**. USDA FoodData Central (`api.nal.usda.gov/fdc/v2/`) uses a free `data.gov` key (`USDA_FDC_API_KEY`). If unset, Amica skips the USDA tier cleanly and falls back to Open Food Facts / flagged estimation without failing.

> [!NOTE]
> **Privacy & Untrusted Context Boundary**: Per [memory-privacy.md](file:///d:/college_projects/major_project/Amica/.agents/rules/memory-privacy.md) and [agent.py](file:///d:/college_projects/major_project/Amica/backend/server/agent.py), `location_city` comes from `UserMemory` (user-authored text). `get_wellness_context_summary()` is injected inside `<untrusted_user_data>` in `build_context_summary()`, and background LangMem extraction of `category="health"` facts remains disabled.

---

## Architecture & Tool Interaction Flow

```mermaid
flowchart TB
    User["User: 'I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?'"]
    Agent["Existing LangGraph Conversational Agent<br/>(Context: location_city + timezone from UserMemory)"]
    User --> Agent
    Agent -->|"activate_skill(['nutrition'])"| Skill["Nutrition Skill Tools"]

    subgraph Tools["Domain Tools Exposed to LLM"]
        LFN["lookup_food_nutrition(query, is_packaged=False)"]
        CMN["calculate_meal_nutrition(items)"]
        VMI["validate_meal_ingredients(meal, ingredients)"]
        LM["log_meal(...)  -- ONLY on explicit log intent / confirmation"]
    end

    Skill --> LFN
    Skill --> CMN
    Skill --> VMI
    Skill -.->|"after user confirms"| LM

    subgraph Routing["Internal Source Selection (Hidden from LLM)"]
        PK{"Packaged / Barcode?"}
        OFF["Open Food Facts v2<br/>(country filter e.g. india -> global fallback)"]
        REG["Local Regional Food DB<br/>(IFCT + Indian dishes JSON)"]
        USDA["USDA FoodData Central API"]
        LFN --> PK
        PK -->|"Yes"| OFF
        PK -->|"No"| REG
        REG -->|"Miss"| USDA
    end

    subgraph Infra["Reusable External Service Layer (external_services.py)"]
        OFF --> ESC["ExternalServiceClient<br/>(allowlisted hosts, timeout, retry, TTL cache)"]
        USDA --> ESC
        OMW["get_weather / get_air_quality (Open-Meteo)"] --> ESC
    end
```

### Tool-to-Source Matrix

| Skill | Tool Exposed to LLM | Responsibility | Underlying Source / Execution |
| :--- | :--- | :--- | :--- |
| **`nutrition`** | `lookup_food_nutrition` | Look up per-100g & standard serving nutrition + allergens | `is_packaged=True`/barcode: Open Food Facts (country-filtered → global). `is_packaged=False`: local regional table (IFCT) → USDA fallback |
| **`nutrition`** | `calculate_meal_nutrition` | Sum calories, protein, carbs, fat, fiber across items & quantities | Deterministic Python calculation |
| **`nutrition`** | `validate_meal_ingredients` | Check ingredients against saved/stated allergies & intolerances | `UserMemory` + allergen rules |
| **`nutrition`** | `calculate_nutrition_targets` | Compute BMR/TDEE & daily macro targets in metric units | Deterministic Mifflin-St Jeor calculation |
| **`nutrition`** | `save_diet_plan` | Save region-grounded daily meal plan (blocked if `unsafe`) | PostgreSQL / SQLAlchemy (`DietPlan`) |
| **`nutrition`** | `log_meal` | Persist a consumed meal (with `allergen_warning` if conflicted) | PostgreSQL / SQLAlchemy (`MealLog`) |
| **`nutrition`** | `get_nutrition_summary` | Retrieve daily macro totals vs active `DietPlan` targets | PostgreSQL / SQLAlchemy |
| **`fitness`** | `get_weather` | Retrieve current weather (defaults to `location_city`) | Open-Meteo Forecast via `external_services.py` |
| **`fitness`** | `get_air_quality` | Retrieve AQI, PM2.5, UV index & outdoor advisory (defaults to `location_city`) | Open-Meteo Air Quality via `external_services.py` |
| **`fitness`** | `estimate_workout_calories` | Estimate energy expenditure using latest weight (or flagged 70 kg) | Local Compendium of Physical Activities MET dataset |
| **`fitness`** | `log_workout` | Persist workout session | PostgreSQL / SQLAlchemy (`WorkoutSession`) |
| **`fitness`** | `log_health_metric` | Persist normalized metric (`kg`, `km`, `%`, `bpm`, `hrs`, `steps`, `ml`) | PostgreSQL / SQLAlchemy (`HealthMetric`) |
| **`fitness`** | `get_health_metrics` | Retrieve metric history & trends | PostgreSQL / SQLAlchemy |
| **`fitness`** | `get_workout_summary` | Retrieve recent workout sessions & totals | PostgreSQL / SQLAlchemy |
| **`wellbeing`** | `log_sleep` | Log sleep duration & optional quality | PostgreSQL / SQLAlchemy (`HealthMetric`) |
| **`wellbeing`** | `log_hydration` | Log water intake in `ml` (normalizing `L`/`fl oz`/`cups`) | PostgreSQL / SQLAlchemy (`HealthMetric`) |
| **`wellbeing`** | `log_wellbeing_checkin` | Log daily energy, stress, soreness, and mood check-in | PostgreSQL / SQLAlchemy (`HealthMetric` / summary) |
| **`wellbeing`** | `get_readiness_summary` | Summarize sleep, resting HR, workout load & nutrition balance | PostgreSQL / SQLAlchemy |

---

## Proposed Changes

### Component 1: Reusable External-Service Integration Layer
#### [NEW] [external_services.py](file:///d:/college_projects/major_project/Amica/backend/server/external_services.py)
- Domain-agnostic HTTP/JSON client designed for reuse across Health, Productivity, Finance, Learning, and General skills:
  - `ServiceDefinition` dataclass (`name`, `allowed_hosts: frozenset[str]`, `timeout_seconds`, `max_retries`, `cache_ttl_seconds`, `default_headers`).
  - `ExternalServiceClient`:
    - Validates every request URL against the service's `allowed_hosts` (prevents arbitrary SSRF/LLM-constructed URLs).
    - Enforces bounded timeouts (`3.0s` default) and `max_retries` (1 transient retry on `URLError` / 5xx).
    - Provides bounded LRU/TTL in-memory caching (`OrderedDict`, configurable max entries & TTL) so repeated lookups don't hit API rate limits.
    - Returns a uniform structured result: `{"ok": bool, "data": Any, "error": str | None, "cached": bool, "source": str}`.
  - Pre-registered `ServiceDefinition` configs for `open_meteo_geo`, `open_meteo_weather`, `open_meteo_air_quality`, `open_food_facts`, and `usda_fdc` (easily extended later for `frankfurter_fx`, `google_calendar`, etc.).

---

### Component 2: Region Resolution & Wellness Database Layer
#### [MODIFY] [database.py](file:///d:/college_projects/major_project/Amica/backend/server/database.py)
- Add the 4 Health & Fitness SQLAlchemy models from `health_fitness_tab.md`:
  - `HealthMetric` (`weight`, `body_fat`, `hr_resting`, `sleep_hours`, `steps`, `water_ml`, `energy_score`, `stress_score`, `soreness_score`)
  - `WorkoutSession`
  - `DietPlan`
  - `MealLog`
- Add canonical metric unit normalization helpers (`lbs` → `kg`, `mi` → `km`, `l` / `fl_oz` → `ml`).
- Add `resolve_user_region(user_id: str = "default_user") -> dict[str, Any]`:
  - Reads `UserMemory` (`location_city`, plus `city`, `user_city`, `location`, `country`, `location_country`), stripping prefixes (`"Lives in "`, `"Located in "`, etc.), and calls `resolve_timezone(user_id=scoped_user_id)`.
  - Returns `{city, country_code, country_name, off_country_tag, timezone, cuisine_region, unit_system: "metric", location_source}`.
- Add `get_wellness_context_summary(user_id: str = "default_user") -> str`:
  - Injects resolved region (`city`, `country_name`, `timezone`, metric units `kg, km, g, ml`), latest weight, active `DietPlan` targets, today's consumed macros, hydration/sleep (if logged), and today's workouts.

---

### Component 3: Regional Nutrition, MET & Environmental Lookup Adapters
#### [NEW] [regional_foods_in.json](file:///d:/college_projects/major_project/Amica/backend/server/data/regional_foods_in.json)
- Curated JSON reference dataset grounded in **IFCT (Indian Food Composition Tables)** + common cooked regional staples/dishes (`roti`/`chapati`/`phulka`, `idli`, `dosa`, `masala dosa`, `poha`, `upma`, `dal tadka`, `moong dal`, `rajma`, `chole`, `paneer`, `palak paneer`, `curd`/`dahi`, `buttermilk`/`chaas`, `boiled egg`, `egg bhurji`, `steamed rice`, `brown rice`, `besan chilla`, `ragi`, `sprouts`, `sambar`, `coconut chutney`, `chicken curry`, `grilled chicken breast`, `almonds`, `ghee`, `milk`).
- Each entry stores `default_serving_g`, `serving_label` (e.g., `"1 medium roti (40 g)"`, `"1 bowl / katori (150 g)"`), `per_100g` macros (`calories`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`), and `allergens`.

#### [NEW] [wellness_lookup.py](file:///d:/college_projects/major_project/Amica/backend/server/wellness_lookup.py)
- Uses `ExternalServiceClient` (`external_services.py`) internally—never exposed directly as raw API tools:
  - `lookup_food_nutrition_data(query, is_packaged=False, barcode=None, country_code="IN", off_country_tag="india", cuisine_region="indian")`:
    - **If `is_packaged=True` or `barcode` is set**: Queries Open Food Facts v2 (`/api/v2/product/{barcode}` or `/api/v2/search?search_terms=...&countries_tags_en={off_country_tag}` with custom `User-Agent`), falling back to global Open Food Facts search if country-filtered returns 0 results.
    - **If `is_packaged=False` (whole / cooked food)**: Searches `data/regional_foods_{country_code.lower()}.json` first (normalized name + alias matching); on miss, queries USDA FoodData Central (`USDA_FDC_API_KEY`, if set); if still unfound, falls back cleanly to `found=False, source="estimate_required"`.
    - Normalizes all outputs into one consistent schema: `{found, food_name, source, default_serving_g, serving_label, per_100g, allergens, region_applied}`.
  - `calculate_meal_nutrition_data(items)`:
    - Deterministic summation given `[{name, quantity, grams_per_unit, per_100g}]` → returns exact rounded totals (`calories`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`) and per-item breakdown.
  - `fetch_weather_data(location)` & `fetch_air_quality_data(location)`:
    - Shared Open-Meteo Geocoding + Forecast and Open-Meteo Air Quality (`us_aqi`, `european_aqi`, `pm2_5`, `pm10`, `uv_index`, plus deterministic outdoor suitability `advisory`: `good` / `caution` / `move_indoors`).
  - `lookup_activity_met(activity_type)`:
    - Compendium of Physical Activities MET table.

---

### Component 4: Agent Skills, Tools & Prompt Orchestration
#### [MODIFY] [skills.py](file:///d:/college_projects/major_project/Amica/backend/server/skills.py)
- **`nutrition` skill**:
  - Expose: `lookup_food_nutrition`, `calculate_meal_nutrition`, `validate_meal_ingredients`, `calculate_nutrition_targets`, `save_diet_plan`, `log_meal`, `get_nutrition_summary`.
  - Instructions enforce:
    1. **Lookup vs. Logging separation**: When the user asks about nutrition, calories, or macros (e.g., *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"*), call `lookup_food_nutrition` for each item + `calculate_meal_nutrition`, present the breakdown clearly, and ask *"Would you like me to log this meal?"*—do **not** call `log_meal` unless the user explicitly intends to log or confirms.
    2. **Area-aware diet planning**: Read `Region & Location` from `Known User Context` without re-asking city/country; ground `DietPlan` meals in local cuisine, locally available ingredients, and metric units (`kg`, `km`, `g`, `ml`, `kcal`).
    3. **Allergen safety**: Strict block on `save_diet_plan` when `validate_meal_ingredients` returns `unsafe`; on `log_meal` (already-eaten meals), persist with `allergen_warning` and alert the user immediately.
- **`fitness` skill**:
  - Expose: `get_weather` (enhanced so `location` defaults to `location_city` from `UserMemory` while preserving exact backward-compatible schema), `get_air_quality` (defaults `location` to `location_city`), `estimate_workout_calories`, `log_workout`, `log_health_metric`, `get_health_metrics`, `get_workout_summary`.
  - Same lookup-vs-logging rule: estimating calories or checking weather/AQI does not auto-log a workout unless requested/confirmed.
- **`wellbeing` skill**:
  - Expose: `log_sleep`, `log_hydration`, `log_wellbeing_checkin`, `get_readiness_summary` (and share `get_weather`, `get_air_quality` for outdoor recovery/walk advice).
- Update `lifestyle` skill to reuse the upgraded `get_weather` (which now optionally defaults to `location_city` if omitted and keeps its exact existing response keys).

#### [MODIFY] [agent.py](file:///d:/college_projects/major_project/Amica/backend/server/agent.py)
- Inject `get_wellness_context_summary(scoped_user_id)` inside `<untrusted_user_data>` in `build_context_summary()`.
- Update `AMICA_SYSTEM_PROMPT_TEMPLATE` skill orchestration list (`lifestyle`, `nutrition`, `fitness`, `wellbeing`, `planner`)—no new sub-agent introduced.
- Keep `save_diet_plan` covered by the deterministic allergen verification guardrail in `verify_plan`.

---

### Component 5: `/wellness/*` REST API & Frontend Health Tab (Stage B)
#### [MODIFY] [main.py](file:///d:/college_projects/major_project/Amica/backend/server/main.py)
- Keep `GET /health` unchanged; add `/wellness/*` REST endpoints (`GET /wellness/context`, `/wellness/metrics`, `/wellness/metrics/trend`, `/wellness/workouts`, `/wellness/workouts/summary`, `/wellness/diet-plan`, `/wellness/meals`, `/wellness/nutrition/summary`, plus `POST /wellness/meals` quick-log and `PATCH`/`DELETE` inline corrections).

#### [MODIFY] Frontend (`package.json`, `state.ts`, `main.ts`, `icons.ts`, `style.css`) + [NEW] `frontend/src/panels/health.ts`
- Built cleanly after Stage A without altering the agent/tool architecture: Dashboard, Nutrition, and Workouts sub-tabs with bundled `chart.js`, custom CSS/SVG heatmap, `"Log / Ate this"` quick-log, and inline edit/delete.

---

## Verification Plan

### Automated Tests
1. **Unit & Integration Tests** (`backend/tests/test_health_wellness.py`, run via `python -m unittest discover -s backend/tests -p "test_*.py"`):
   - `ExternalServiceClient`: host allowlist rejects unallowlisted URLs, caches repeated requests within TTL, retries transient errors once, returns structured error envelope on timeout.
   - `resolve_user_region()`: reads `location_city` + `timezone` from `UserMemory`, strips `"Lives in "`, falls back to `DEFAULT_TIMEZONE`.
   - `lookup_food_nutrition`:
     - `is_packaged=False` hits `regional_foods_in.json` (`roti`, `dal tadka`) with **0 external HTTP calls**, and falls back to mocked USDA on miss.
     - `is_packaged=True` / barcode hits mocked Open Food Facts with `countries_tags_en=india`, and retries globally on 0 results.
   - `calculate_meal_nutrition`: verifies exact deterministic macro summation for multi-item meals (e.g., 2 rotis + 1 bowl dal).
   - `get_weather` & `get_air_quality`: default to `location_city` from `UserMemory` when `location` is omitted; return `available=False` gracefully when offline.
   - Tool routing & lookup-vs-log separation: scripted LLM tests verifying an informational query (*"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"*) invokes `lookup_food_nutrition` + `calculate_meal_nutrition` without writing to `MealLog`, while an explicit log request persists `MealLog`.
   - DB models, unit normalization, single-active `DietPlan`, allergen block/warning, MET fallback flag, `/wellness/*` endpoints, unchanged `GET /health`, and `.agents/rules/memory-privacy.md` compliance.
2. **Existing Regression Suite**: Run all `backend/tests/test_phase_*.py` tests.
3. **Frontend Build**: Run `npm run build` (`tsc && vite build`) in `frontend/`.

### Manual Verification
1. Save `"Lives in Bengaluru"` in Memory and ask in a fresh chat: *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"* → verify Amica calls `lookup_food_nutrition` + `calculate_meal_nutrition`, returns macros, and asks *"Would you like me to log this meal?"* without writing a `MealLog` yet.
2. Reply *"Yes, log it"* → verify `MealLog` appears in Health → Nutrition.
3. Ask *"Create a 2000 kcal vegetarian diet plan"* → verify Amica does not re-ask city/country and produces locally grounded Indian meals in metric units (`g`, `ml`, `kcal`).
4. Ask *"How are conditions for a 5 km run right now?"* → verify Amica calls `get_weather` and `get_air_quality` using Bengaluru automatically.
