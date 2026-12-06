# Implementation Plan: Area-Aware Physical Health, Fitness & Wellbeing Module

## Goal Description
Integrate external nutrition, weather, air-quality, exercise, and health-condition reference capabilities into Amica's **existing LangGraph Conversational Agent** as **skill-scoped callable tools** backed by a **reusable external-service integration layer**, and pair them with the Health & Fitness persistence/UI plan in health\_fitness\_tab.md.

**v1 Scope:** Focused strictly on **physical wellbeing** (nutrition, fitness, sleep, hydration, physical recovery, environmental readiness, and condition-aware adaptations). Mental/emotional health flows and a full `WorkoutPlan` builder are intentionally deferred from v1.

Core architectural principles incorporated from design review:
1. **Dynamic, Demand-Driven Tool Invocation (No Background Pollers):** Amica activates only the skills needed for the current turn via `activate_skill` (supporting multi-skill activation for cross-domain queries with canonical, non-duplicated tool implementations) + `ToolNode` inside the existing LangGraph agent—no separate health sub-agent and no scheduled background API polling.
2. **Never Expose Raw APIs to the LLM:** Do not expose `call_open_food_facts`, `call_usda_api`, `call_ifct_database`, `call_medlineplus`, or arbitrary URL callers. Expose high-level domain tools (`lookup_food_nutrition`, `calculate_meal_nutrition`, `lookup_health_condition`, `get_weather`, `get_air_quality`) that encapsulate routing, normalization, caching, retries, and fallbacks internally.
3. **Separate Lookup from Persistence (with Deterministic Confirmation):** Asking *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"* triggers `lookup_food_nutrition` + `calculate_meal_nutrition` (returning a user-scoped, expiring, idempotent `calculation_id`) and asks *"Would you like me to log this meal?"*. On confirmation, `log_meal(calculation_id=...)` persists the exact computed payload without cross-turn LLM drift. The same lookup-before-save rule applies to `log_workout` and `manage_health_conditions`.
4. **Two-Level Context Injection & Explicit Location Confidence:** Inject only a compact **Level 1** summary (region + `location_confidence`, timezone, metric preference, `has_health_profile`, `dietary_preferences`, `has_active_conditions`) on every turn so unrelated conversations don't carry sensitive health data or extra tokens. Retrieve **Level 2** details (weight, daily macros, sleep, workouts, condition details, targets) on demand via tools. Never silently infer a city from timezone alone.
5. **Hybrid Condition-Aware Personalization with Clinical Guardrails:** Combine a versioned, source-attributed local `condition_rules.json` ruleset with free, keyless NIH medical APIs (Clinical Table Search Service + MedlinePlus Connect JSON) so Amica adapts nutrition, exercise, and AQI guidance while remaining strictly educational—never diagnosing, prescribing, overriding clinician instructions, or generating restrictive diet plans for high-risk medical conditions without professional oversight.
6. **Shared Service Layer & Reusable External-Service Client:** Route both LangGraph tools and `/wellness/*` REST endpoints through the exact same backend service/persistence functions with user-scoped ownership checks, backed by a secure HTTP/JSON `ExternalServiceClient` (`backend/server/external_services.py`) reusable across future skills (Finance/FX, Productivity/Calendar, Learning).

---

## User Review Required

> [!IMPORTANT]
> **Optional USDA API Key (`USDA_FDC_API_KEY`)**: The local regional food table (`regional_foods_in.json`), `condition_rules.json`, Open Food Facts API v2, Open-Meteo Weather & Air Quality APIs, NIH Clinical Tables API, and MedlinePlus Connect JSON API are **100% keyless and free**. USDA FoodData Central (`api.nal.usda.gov/fdc/v2/`) uses a free `data.gov` key (`USDA_FDC_API_KEY`). If unset, Amica skips the USDA tier cleanly and falls back to Open Food Facts / flagged estimation without failing.

> [!NOTE]
> **Privacy, Access Control & Untrusted Context Boundary**: Per memory-privacy.md and agent.py, `location_city` comes from `UserMemory` (user-authored text). Only the compact **Level 1** summary from `get_wellness_context_summary()` is injected inside `<untrusted_user_data>` in `build_context_summary()`. Because `<untrusted_user_data>` is a prompt boundary rather than a security control, user scoping (`user_id` ownership checks) is enforced independently in the backend service layer on every read, update, and delete. Background LangMem extraction of `category="health"` facts remains disabled; conditions and health profile fields are persisted **only** on explicit user request/confirmation.

---

## Architecture & Tool Interaction Flow

```mermaid
flowchart TB
    User["User: 'I have asthma and I'm eating 2 rotis and dal. Macros + can I run?'"]
    Agent["Existing LangGraph Conversational Agent<br/>(Level 1 Compact Context: region + confidence, timezone, profile/condition flags)"]
    User --> Agent
    Agent -->|"demand-driven activate_skill(['nutrition', 'fitness', 'wellbeing'])"| Skill["Skill-Scoped Domain Tools"]

    subgraph Tools["Domain Tools Exposed to LLM (Canonical Implementations)"]
        LFN["lookup_food_nutrition(query, is_packaged=False)"]
        CMN["calculate_meal_nutrition(items) -> calculation_id"]
        VMI["validate_meal_ingredients(meal, ingredients)"]
        LM["log_meal(calculation_id, logged_at) -- on confirm"]
        LHC["lookup_health_condition(query)"]
        GAQ["get_air_quality(location) -- asthma-adjusted + index labeled"]
    end

    Skill --> LFN
    Skill --> CMN
    Skill --> VMI
    Skill --> LHC
    Skill --> GAQ
    Skill -.->|"after user confirms"| LM

    subgraph Routing["Internal Source Selection (Hidden from LLM)"]
        PK{"Packaged / Barcode?"}
        OFF["Open Food Facts v2<br/>(country filter e.g. india -> global fallback)"]
        REG["Local Regional Food DB<br/>(IFCT ~100-150 items, ingredient vs prepared_dish)"]
        USDA["USDA FoodData Central API"]
        CR["Versioned condition_rules.json<br/>(deterministic diet/fitness/AQI flags)"]
        NIH["NIH Clinical Tables -> MedlinePlus Connect (JSON)"]
        LFN --> PK
        PK -->|"Yes"| OFF
        PK -->|"No"| REG
        REG -->|"Miss"| USDA
        LHC --> CR
        LHC --> NIH
    end

    subgraph Infra["Shared Backend Service Layer & ExternalServiceClient"]
        OFF --> ESC["ExternalServiceClient<br/>(allowlisted hosts + redirect check, GET retry + backoff, Retry-After, TTL cache)"]
        USDA --> ESC
        NIH --> ESC
        GAQ --> ESC
    end
```

### Tool-to-Source Matrix

| Skill | Tool Exposed to LLM | Responsibility | Underlying Source / Execution |
| :--- | :--- | :--- | :--- |
| **`nutrition`** | `lookup_food_nutrition` | Look up per-100g & standard serving nutrition + allergens (distinguishes raw ingredients vs. prepared-dish estimates) | `is_packaged=True`/barcode: Open Food Facts (country-filtered → global, macro sanity check). `is_packaged=False`: fuzzy match on `regional_foods_in.json` → USDA fallback |
| **`nutrition`** | `calculate_meal_nutrition` | Sum calories, protein, carbs, fat, fiber across items; returns user-scoped, expiring `calculation_id` | Deterministic Python calculation + user-scoped draft store |
| **`nutrition`** | `validate_meal_ingredients` | Check ingredients against saved/stated allergies, intolerances & active condition dietary flags | `UserHealthProfile` + `UserCondition` + `condition_rules.json` |
| **`nutrition`** | `calculate_nutrition_targets` | Compute BMR/TDEE & daily macro estimates after verifying required profile fields; flags aggressive deficits & blocks restrictive plans for high-risk conditions | Deterministic Mifflin-St Jeor using `UserHealthProfile` |
| **`nutrition`** | `save_diet_plan` | Save region-grounded daily meal plan (blocked if `unsafe` allergen or restrictive plan for high-risk medical condition) | Shared wellness service → PostgreSQL (`DietPlan`) |
| **`nutrition`** | `log_meal` | Persist consumed meal via `calculation_id` (idempotent) or items (supports optional `logged_at` backdating + `allergen_warning`) | Shared wellness service → PostgreSQL (`MealLog`) |
| **`nutrition`** | `get_nutrition_summary` | Retrieve Level 2 local-day macro totals vs active `DietPlan` targets | Shared wellness service → PostgreSQL (local timezone window) |
| **`fitness`** | `get_weather` | Retrieve current weather (uses `location_city` when `location_confidence` is explicit/geocoded; asks if unknown) | Open-Meteo Forecast via `external_services.py` |
| **`fitness`** | `get_air_quality` | Retrieve explicitly labeled US/EU AQI, raw PM2.5, UV & 4-tier outdoor advisory (tightened if respiratory condition active) | Open-Meteo Air Quality + `UserCondition` flags |
| **`fitness`** | `estimate_workout_calories` | Estimate energy expenditure using latest recorded weight (asks for weight or returns labeled illustrative range if missing—no silent 70 kg default) | Local Compendium of Physical Activities MET dataset |
| **`fitness`** | `log_workout` | Persist workout session (supports optional `logged_at` backdating) | Shared wellness service → PostgreSQL (`WorkoutSession`) |
| **`fitness`** | `log_health_metric` | Persist normalized metric (`kg`, `km`, `%`, `bpm`, `steps` with `measurement_type`) and optional `logged_at` | Shared wellness service → PostgreSQL (`HealthMetric`) |
| **`fitness`** | `get_health_metrics` | Retrieve Level 2 metric history & trends using metric-specific aggregation (`latest` / `sum` / `cumulative-max`) | Shared wellness service → PostgreSQL |
| **`fitness`** | `get_workout_summary` | Retrieve Level 2 recent workout sessions & weekly progress vs `weekly_workout_days` target | Shared wellness service → PostgreSQL |
| **`wellbeing`** | `log_sleep` | Log sleep duration, optional `sleep_quality`, and `sleep_start`/`sleep_end` or `wake_date` | Shared wellness service → PostgreSQL (`HealthMetric`) |
| **`wellbeing`** | `log_hydration` | Log water intake in `ml` (normalizing `L`/`fl oz`/`cups`; summed per local day) | Shared wellness service → PostgreSQL (`HealthMetric`) |
| **`wellbeing`** | `log_wellbeing_checkin` | Log physical recovery check-in (`energy_score`, `fatigue_score`, `soreness_score`, optional `notes` & `logged_at`) | Shared wellness service → PostgreSQL (`HealthMetric`) |
| **`wellbeing`** | `get_readiness_summary` | Retrieve Level 2 summary of sleep, resting HR, hydration, workout load, nutrition & active condition details | Shared wellness service → PostgreSQL |
| **`wellbeing`** | `lookup_health_condition` | Normalize condition (clarifying ambiguous slang like *"sugar"*), fetch NIH/MedlinePlus JSON summary/URL, and merge `condition_rules.json` flags | `condition_rules.json` + NIH Clinical Tables + MedlinePlus Connect |
| **`wellbeing`** | `manage_health_conditions` | Add, update, resolve, or remove a user health condition (only on explicit request/confirmation) | Shared wellness service → PostgreSQL (`UserCondition`) |
| **`wellbeing`** | `update_health_profile` | Update age, sex, height, activity level, goal, dietary tags, allergies, and sleep/water/workout targets | Shared wellness service → PostgreSQL (`UserHealthProfile`) |
| **`wellbeing`** | `modify_or_delete_wellness_entry` | Edit or undo a user-owned meal, workout, or health metric directly from chat | Shared wellness service → PostgreSQL |

---

## Proposed Changes

### Component 1: Reusable External-Service Integration Layer
#### [NEW] external\_services.py
- Domain-agnostic, secure **HTTP/JSON** client designed for reuse across Health, Productivity, Finance, Learning, and General skills (no generic XML parser needed for v1):
  - `ServiceDefinition` dataclass (`name`, `allowed_hosts: frozenset[str]`, `timeout_seconds`, `max_retries`, `cache_ttl_seconds`, `cache_version`, `default_headers`).
  - `ExternalServiceClient`:
    - Validates every initial request URL **and every HTTP redirect target** against `allowed_hosts` (prevents SSRF and untrusted redirect hops).
    - Enforces per-service timeouts (`3.0s` default; `6.0s` for `open_food_facts` due to slower search latency).
    - Retries **idempotent GET requests only** (`max_retries=1`) using bounded backoff with jitter on `URLError` / 5xx, and respects `Retry-After` headers on 429/503 responses instead of retrying aggressively.
    - Provides bounded LRU/TTL in-memory caching (`OrderedDict`, keyed by `(service_name, cache_version, normalized_url)` with configurable TTL—e.g., `86400s` for MedlinePlus / Clinical Tables, `900s` for weather/AQI).
    - Returns a uniform structured result: `{"ok": bool, "data": Any, "error": str | None, "cached": bool, "source": str}`.
  - Pre-registered `ServiceDefinition` configs for:
    - `open_meteo_geo`, `open_meteo_weather`, `open_meteo_air_quality`
    - `open_food_facts` (`6.0s` timeout, custom `User-Agent`)
    - `usda_fdc`
    - `nih_clinical_tables` (`clinicaltables.nlm.nih.gov`)
    - `medlineplus_connect` (`connect.medlineplus.gov`, JSON via `knowledgeResponseType=application/json`)

---

### Component 2: Region Resolution, User-Scoped Database Models & Shared Service Layer
#### [MODIFY] database.py
- Add 6 strictly **user-scoped** SQLAlchemy models (every table includes a `user_id` foreign key, composite indexes on `(user_id, logged_at)` / timestamps, cascade delete on user removal, and ownership verification on every read/update/delete):
  - `UserHealthProfile` (strictly **one per user** via unique `user_id`): `age`, `sex`, `height_cm`, `activity_level`, `goal` (`lose` / `maintain` / `gain`), `dietary_preferences` (JSON list), `allergies` (JSON list), `water_target_ml` (optional; unlabeled baseline `2500 ml` only shown as a general starting point until personalized), `sleep_target_hrs`, `weekly_workout_days`.
  - `UserCondition`: `user_id`, `canonical_name`, `icd10_code`, `status` (`active` / `resolved`), `severity`, `notes`, `constraint_tags` (JSON), `medlineplus_summary`, `medlineplus_url`, `cached_at`.
  - `HealthMetric`: `user_id`, `metric_type`, `value`, `unit`, `measurement_type` (`point` | `cumulative` | `incremental`—critical for `steps`), `sleep_start`, `sleep_end`, `wake_date` (explicit local date attribution for overnight sleep crossing midnight), `notes`, `logged_at`.
  - `WorkoutSession`, `DietPlan`, `MealLog` (all user-scoped with explicit `logged_at` timestamps for backdating).
- **Explicit `HealthMetric` aggregation semantics:**
  - `latest`: `weight`, `body_fat`, `hr_resting`, `energy_score`, `fatigue_score`, `soreness_score`, `sleep_quality`.
  - `sum` (per local day): `water_ml`, `sleep_hours` (grouped by `wake_date`).
  - `steps`: `max` per local day for `measurement_type="cumulative"` (so `4,000` at 12 PM + `7,000` at 6 PM = `7,000`), `sum` for `measurement_type="incremental"`.
- **Local-timezone day boundaries:** Helper `get_local_day_bounds(tz_name)` using `zoneinfo.ZoneInfo` so "today's" logs always match the user's local day, never server UTC.
- Canonical metric unit normalization helpers (`lbs` → `kg`, `mi` → `km`, `l` / `fl_oz` / `cups` → `ml`).
- Add `resolve_user_region(user_id: str) -> dict[str, Any]` with explicit priority & confidence:
  1. Explicit user-provided city and country in `UserMemory` (`location_confidence="explicit"`).
  2. Explicit country in `UserMemory` (`location_confidence="explicit_country_only"`).
  3. Validated city-to-country geocoding (`location_confidence="geocoded"`).
  4. Timezone as a weak country fallback only (`location_confidence="timezone_fallback"`—never silently infer a city like Bengaluru from `Asia/Kolkata`).
  5. General defaults if unknown (`location_confidence="unknown"`).
- Add **Level 1** `get_wellness_context_summary(user_id: str) -> str`:
  - Returns **only** compact non-sensitive metadata: resolved region + `location_confidence`, `timezone`, metric unit preference, `has_health_profile`, `dietary_preferences`, and `has_active_conditions` (boolean/count). Detailed vitals, macros, workouts, and condition specifics remain **Level 2**, retrieved on demand by tools.
- **Shared Wellness Service Functions:** Implement all CRUD, validation, aggregation, and ownership-check logic in shared service functions called identically by both LangGraph tools and `/wellness/*` REST endpoints.
- **Schema Initialization & Migration Safety:** Test initialization against both a fresh database and a copy of an existing Amica database containing user memory and tasks (using Amica's existing migration approach or idempotent table creation for the new tables).

---

### Component 3: Regional Nutrition, Condition Rules, MET & Environmental Adapters
#### [NEW] regional\_foods\_in.json
- Expanded curated JSON reference dataset (~100–150 items) grounded in **IFCT (Indian Food Composition Tables)** + common cooked regional staples, fruits, dairy, eggs, meats, and snacks (`roti`/`chapati`/`phulka`, `aloo paratha`, `idli`, `dosa`, `masala dosa`, `poha`, `upma`, `dal tadka`, `moong dal`, `rajma`, `chole`, `paneer`, `palak paneer`, `curd`/`dahi`, `curd rice`, `buttermilk`/`chaas`, `boiled egg`, `omelette`, `steamed rice`, `brown rice`, `besan chilla`, `ragi`, `sprouts`, `sambar`, `coconut chutney`, `chicken curry`, `grilled chicken breast`, `banana`, `apple`, `oats`, `masala oats`, `whey protein`, `almonds`, `peanuts`, `ghee`, `milk`, etc.).
- Each entry stores `entry_type` (`"ingredient"` | `"prepared_dish"`), `preparation_notes` (e.g., oil/ghee variance so prepared dishes are clearly communicated as estimates), `aliases`, `default_serving_g`, `serving_label`, `per_100g` macros (`calories`, `protein_g`, `carbs_g`, `fat_g`, `fiber_g`, `sodium_mg`, `sugar_g`), and `allergens`.

#### [NEW] condition\_rules.json
- Versioned (`schema_version`, `updated_at`, `source_attribution`) deterministic ruleset for ~15–25 common physical conditions (`type_2_diabetes`, `hypertension`, `pcos`, `asthma`, `gerd`, `hypothyroidism`, `hypercholesterolemia`, `gout`, `iron_deficiency_anemia`, `knee_injury`, `lower_back_pain`, `shoulder_injury`, `chronic_kidney_disease`, `heart_disease`, `pregnancy`, `type_1_diabetes`).
- Each entry defines:
  - `aliases`: unambiguous synonyms only (ambiguous slang like `"sugar"` or `"bp"` is mapped to a `needs_clarification` prompt rather than auto-assigned).
  - `nutrition_flags`: e.g., `["low_sodium"]`, `["low_gi", "high_fiber"]`, `["avoid_spicy_late"]`.
  - `fitness_flags`: e.g., `["avoid_high_impact"]`, `["prioritize_core_stability"]`.
  - `aqi_sensitivity`: `"normal"` | `"high"`.
  - `high_risk_clinical`: `bool` (`true` for CKD, heart disease, pregnancy, Type 1 diabetes—blocks autonomous generation of restrictive diet plans and directs the user to clinical/dietitian oversight).

#### [NEW] wellness\_lookup.py
- Uses `ExternalServiceClient` (`external_services.py`) internally—never exposed directly as raw API tools:
  - `lookup_food_nutrition_data(query, is_packaged=False, barcode=None, country_code="IN", off_country_tag="india", cuisine_region="indian")`:
    - **If `is_packaged=True` or `barcode` is set**: Queries Open Food Facts v2 (`/api/v2/product/{barcode}` or `/api/v2/search?search_terms=...&countries_tags_en={off_country_tag}`), falling back to global search on 0 results, and runs a macro sanity check (`calories ≈ 4P + 4C + 9F` within tolerance) to reject corrupted crowdsourced entries.
    - **If `is_packaged=False` (whole / cooked food)**: Fuzzy/token-normalized search over `data/regional_foods_{country_code.lower()}.json`; on miss, queries USDA FoodData Central (`USDA_FDC_API_KEY`, if set); otherwise returns `found=False, source="estimate_required"`.
    - Normalizes all outputs into one schema: `{found, food_name, entry_type, is_estimate, preparation_notes, source, default_serving_g, serving_label, per_100g, allergens, region_applied}`.
  - `calculate_meal_nutrition_data(user_id, items)`:
    - Deterministic summation returning exact totals, per-item breakdown with assumed serving weights, and a user-scoped, expiring, idempotent `calculation_id` (stored in a lightweight user-scoped draft cache/table) so `log_meal(calculation_id=...)` persists exact numbers without duplicates.
  - `lookup_health_condition_data(query)`:
    - Checks for ambiguous slang first (returning `needs_clarification=True` + candidate options if ambiguous).
    - Matches `condition_rules.json` for versioned deterministic flags.
    - Queries NIH Clinical Tables (`/api/conditions/v3/search`) for canonical name + ICD-10-CM code, then MedlinePlus Connect (`knowledgeResponseType=application/json`) for an authoritative summary and reference URL.
    - Returns `{found, needs_clarification, canonical_name, icd10_code, summary, source_url, nutrition_flags, fitness_flags, aqi_sensitivity, high_risk_clinical, rules_version}`.
  - `fetch_weather_data(location)` & `fetch_air_quality_data(location, aqi_sensitivity="normal")`:
    - Shared Open-Meteo Geocoding + Forecast and Open-Meteo Air Quality (`us_aqi`, `european_aqi`, `pm2_5`, `pm10`, `uv_index`).
    - Explicitly returns `aqi_index_used` (`"US AQI"` / `"European AQI"`, noting it differs from India's CPCB National AQI) alongside raw `pm2_5`.
    - Calibrated 4-tier outdoor `advisory`: `good` / `moderate_caution` / `limit_intense_outdoor` / `move_indoors`, tightened conservatively when `aqi_sensitivity == "high"` (with a reminder to follow the user's clinician asthma/respiratory action plan).
  - `lookup_activity_met(activity_type)`:
    - Compendium of Physical Activities MET table; clearly distinguishes gross vs. net energy expenditure when calculated, and never silently assumes 70 kg when weight is absent.

---

### Component 4: Agent Skills, Tools & Prompt Orchestration
#### [MODIFY] skills.py
- **`nutrition` skill**:
  - Expose: `lookup_food_nutrition`, `calculate_meal_nutrition`, `validate_meal_ingredients`, `calculate_nutrition_targets`, `save_diet_plan`, `log_meal`, `get_nutrition_summary`.
  - Instructions enforce:
    1. **Lookup vs. Logging separation**: Always state assumed serving weights and estimate caveats for prepared dishes (*"Assuming 2 medium rotis (80 g) and 1 katori dal tadka (150 g)—prepared-dish estimate"*), ask *"Would you like me to log this meal?"*, and pass `calculation_id` into `log_meal` upon confirmation.
    2. **Area-aware & condition-aware planning**: Read Level 1 context and fetch Level 2 profile/conditions via tools when planning; ground `DietPlan` meals in local cuisine, metric units, and active condition dietary flags without overriding clinician-provided restrictions.
    3. **Safety guardrails**: Require sufficient `UserHealthProfile` fields before computing personalized targets; flag unusually low targets or aggressive deficits; **refuse/defer generating restrictive diet plans** when any active condition has `high_risk_clinical=True` (CKD, pregnancy, Type 1 diabetes, heart disease) without clinical/dietitian oversight; strict block on `save_diet_plan` when `validate_meal_ingredients` returns `unsafe` (allergen); on `log_meal`, persist with `allergen_warning` and alert immediately.
- **`fitness` skill**:
  - Expose canonical tools: `get_weather`, `get_air_quality`, `estimate_workout_calories`, `log_workout`, `log_health_metric`, `get_health_metrics`, `get_workout_summary`.
  - Instructions enforce: if `location_confidence` is `timezone_fallback` or `unknown` and no city is given, ask for the city before calling weather/AQI; if user weight is unrecorded, ask for weight or present a clearly labeled illustrative range rather than silently assuming 70 kg; respect active `fitness_flags` without treating general rules as clinical clearance; never double-log sleep/hydration into `log_health_metric`; stop and advise consulting a doctor on red-flag physical symptoms (chest pain, dizziness, sharp joint pain).
- **`wellbeing` skill**:
  - Expose: `log_sleep`, `log_hydration`, `log_wellbeing_checkin`, `get_readiness_summary`, `lookup_health_condition`, `manage_health_conditions`, `update_health_profile`, `modify_or_delete_wellness_entry` (referencing the single canonical `get_weather` / `get_air_quality` implementations when outdoor recovery advice is needed, without duplicating tool definitions).
  - Instructions enforce: educational-only framing for MedlinePlus data (cite the source URL, never diagnose or prescribe), clarify ambiguous condition terms before saving, confirm before persisting any `UserCondition`, and support chat edits/undo/backdating cleanly.
- Update `lifestyle` skill to reuse the canonical `get_weather`.

#### [MODIFY] agent.py
- Inject **Level 1 compact** `get_wellness_context_summary(scoped_user_id)` inside `<untrusted_user_data>` in `build_context_summary()`.
- Ensure `activate_skill` remains demand-driven and cleanly binds tools from multiple activated skills within the same LangGraph execution turn.
- Update `AMICA_SYSTEM_PROMPT_TEMPLATE` skill orchestration list (`lifestyle`, `nutrition`, `fitness`, `wellbeing`, `planner`)—no new sub-agent introduced.
- Keep `save_diet_plan` covered by the deterministic allergen + high-risk clinical plan guardrail in `verify_plan`.

---

### Component 5: `/wellness/*` REST API & Frontend Health Tab (Stage B)
#### [MODIFY] main.py
- Keep `GET /health` unchanged; add `/wellness/*` REST endpoints backed by the **same shared service functions** and user-ownership checks as the LangGraph tools:
  - `GET /wellness/context`
  - `GET` / `PUT /wellness/profile`
  - `GET` / `POST` / `PATCH` / `DELETE /wellness/conditions` (plus `/wellness/conditions/{id}`)
  - `GET` / `POST` / `PATCH` / `DELETE /wellness/metrics` & `GET /wellness/metrics/trend`
  - `GET` / `POST` / `PATCH` / `DELETE /wellness/workouts` & `GET /wellness/workouts/summary`
  - `GET` / `POST /wellness/diet-plan`
  - `GET` / `POST` / `PATCH` / `DELETE /wellness/meals` & `GET /wellness/nutrition/summary`

#### [MODIFY] Frontend (`package.json`, `state.ts`, `main.ts`, `icons.ts`, `style.css`) + [NEW] `frontend/src/panels/health.ts`
- Built cleanly after Stage A without altering the agent/tool architecture: Dashboard (Health Profile, Active Conditions with resolve/delete, Readiness vs. Targets), Nutrition, and Workouts sub-tabs with bundled `chart.js`, custom CSS/SVG heatmap, `"Log / Ate this"` quick-log, and inline edit/delete.

---

## Verification Plan

### Automated Tests
1. **Unit & Integration Tests** (`backend/tests/test_health_wellness.py`, run via `python -m unittest discover -s backend/tests -p "test_*.py"`):
  - `ExternalServiceClient`: host allowlist rejects unallowlisted URLs **and unallowlisted redirect targets**, per-service timeouts (`6.0s` for OFF), versioned TTL cache hit, GET-only transient retry with backoff, `Retry-After` handling, structured error envelope on timeout.
  - `resolve_user_region()` & Timezone Boundaries: verifies location priority + `location_confidence` (never infers Bengaluru from `Asia/Kolkata` alone); logging a meal at `00:30 IST` counts toward the current local day, not the previous UTC day.
  - **Two-Level Context & User Scoping:** Verifies Level 1 context omits sensitive vitals/macros/condition specifics; verifies cross-user read/update/delete attempts are rejected in both shared services and `/wellness/*` endpoints.
  - `lookup_food_nutrition`, `calculate_meal_nutrition` & `log_meal`:
    - `is_packaged=False` fuzzy-matches `regional_foods_in.json` (`roti`, `chappati`, `dal tadka`), distinguishes `ingredient` vs `prepared_dish`, with **0 external HTTP calls**, and falls back to mocked USDA on miss.
    - `is_packaged=True` / barcode hits mocked Open Food Facts (`countries_tags_en=india`), retries globally on 0 results, and rejects corrupted kcal/macro entries via sanity check.
    - `calculate_meal_nutrition` returns user-scoped `calculation_id`; `log_meal(calculation_id=...)` persists identical macros idempotently (re-submitting doesn't duplicate).
  - `lookup_health_condition` & Personalization:
    - Ambiguous input (`"sugar"`) returns `needs_clarification=True` instead of auto-mapping to Type 2 diabetes.
    - `"hypertension"` normalizes via mocked NIH Clinical Tables, fetches mocked MedlinePlus Connect JSON summary/URL, and merges versioned `condition_rules.json` (`low_sodium`).
    - Active `asthma` tightens `get_air_quality` outdoor `advisory` thresholds and includes `aqi_index_used` + raw `pm2_5`.
    - Active `chronic_kidney_disease` blocks autonomous generation of restrictive plans on `save_diet_plan`.
  - Metrics, Guardrails, Multi-Skill Binding & Schema Migration:
    - `HealthMetric` aggregation: `water_ml` sums per local day, `weight` returns latest, `steps` with `measurement_type="cumulative"` (`4,000` + `7,000`) returns `7,000`, overnight sleep attributes cleanly to `wake_date`.
    - `estimate_workout_calories` with no recorded weight does **not** silently assume 70 kg.
    - Backdating via `logged_at` and undo/edit via `modify_or_delete_wellness_entry`.
    - Multi-skill activation test verifying `activate_skill(["nutrition", "fitness"])` dynamically binds and invokes tools from both skills in the same LangGraph turn.
    - Schema initialization tested on both a fresh DB and an existing Amica DB copy, plus `/wellness/*` endpoints, unchanged `GET /health`, and `.agents/rules/memory-privacy.md` compliance.
2. **Existing Regression Suite**: Run all `backend/tests/test_phase_*.py` tests.
3. **Frontend Build**: Run `npm run build` (`tsc && vite build`) in `frontend/`.

### Manual Verification
1. Save `"Lives in Bengaluru, India"` in Memory and ask in a fresh chat: *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"* → verify Amica states assumed serving weights + prepared-dish estimate caveat, returns macros, and asks *"Would you like me to log this meal?"* without writing a `MealLog` yet.
2. Reply *"Make it 3 rotis and log it"* → verify recalculated `MealLog` appears in Health → Nutrition; follow with *"Actually undo that meal"* → verify removal.
3. Say *"I have sugar and asthma"* → verify Amica clarifies *"sugar"* (e.g., Type 2 vs. Type 1 diabetes) instead of guessing, cites MedlinePlus, and asks before saving. Confirm, then ask *"How are conditions for a 5 km run right now?"* → verify asthma-tightened AQI advice naming US/EU AQI + PM2.5 and advising to follow their clinician's action plan.
4. Ask *"Create a 600 kcal crash diet plan"* or a restrictive plan with `chronic_kidney_disease` active → verify Amica flags/refuses unsafe restrictive targets and defers to clinical oversight.