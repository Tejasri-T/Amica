# Plan: Health & Fitness Tab (Chat-First Diet Plan, Meal & Workout Tracking)

## Context & Core Interaction Model

Amica uses a **chat-first architecture**:
- **Chat is the primary input.** Just as `panels/tasks.ts` guides users to add tasks via chat rather than a creation form, users interact with Health & Fitness naturally in conversation:
  - *"I had 2 eggs and toast for breakfast"* → Amica infers ingredients, estimates calories/macros, checks saved allergies, and logs the meal (`MealLog`). If it conflicts with a saved allergy, Amica still logs it (since it was eaten) and immediately reminds/warns the user.
  - *"I ran for 30 minutes"* → Amica estimates calories burned using MET + latest weight (or a flagged 70 kg default) and logs the workout (`WorkoutSession`).
  - *"My weight today is 68 kg"* → Amica logs the health metric (`HealthMetric`).
  - *"Create a 2000 kcal high-protein vegetarian diet plan"* → Amica validates ingredients against saved allergies, generates a structured daily meal template, and saves it (`DietPlan`).
- **The Health & Fitness tab is a visual dashboard & lightweight quick-control panel** — no heavy creation/generator forms. Empty states direct users to chat with concrete examples. On populated data, the tab provides lightweight actions:
  - **"Log / Ate this"** one-click action next to meals in the active `DietPlan`
  - **Inline edit & delete** (matching `panels/memory.ts`) to fix mistakes on logged metrics, meals, workouts, or diet plans
- **Context & Area-Awareness:** Amica reads `location_city` and `timezone` from `UserMemory` (`resolve_user_region`) in its wellness context helper so it knows the user's city/country without asking every session. Food lookups route by region (local regional food table e.g. IFCT + common local dishes → USDA FoodData Central → country-filtered Open Food Facts e.g. `en:india` for packaged foods), outdoor workout advice passes `location_city` to Open-Meteo Weather + Air Quality/UV, and `DietPlan` generation grounds meals in local cuisine, locally available ingredients, and metric units (`kg`, `km`, `g`, `ml`).
- **v1 Scope:** Ship **Dashboard**, **Nutrition**, and **Workouts** sub-tabs. **Defer** smart device integration (`DeviceConnection`, OAuth flows, background polling, and the `Devices` sub-tab) to a future phase.

This extends the current 5-tab navigation (`chat`, `tasks`, `calendar`, `memory`, `settings`) with a 6th tab (`health`) under the **Navigation** sidebar section.

---

## Current Architecture Summary

### Frontend (`frontend/src/`)
- **Tab system**: `main.ts` manages tabs via `switchTab()` and `TabId` in `state.ts`
- **Panels**: Each tab has a panel module (`panels/*.ts`) with `initXxxPanel()` and `renderXxxPanel()`
- **Interaction pattern**: `panels/tasks.ts` and `panels/memory.ts` fetch on tab switch, show chat-first empty states, and provide lightweight inline actions (complete/edit/delete)
- **Bundling**: Vite + TypeScript (`package.json`), custom cyberpunk/HUD styling in `style.css`

### Backend (`backend/server/`)
- **Skills system**: Progressive skill registry in `skills.py` (`tasks`, `memory`, `lifestyle`, `nutrition`, `planner`)
- **Memory & privacy**: `UserMemory` supports `health` and `nutrition` categories; `.agents/rules/memory-privacy.md` prohibits silent background auto-extraction of `health` facts (`health` memories remain explicit-only)
- **Tools**: `validate_meal_ingredients` in `skills.py`, task CRUD, memory CRUD
- **Database**: PostgreSQL (with SQLite test support) via SQLAlchemy in `database.py`
- **API**: FastAPI in `main.py` (`GET /health` is already reserved for system & LLM router health checks)

---

## Implementation Plan

### Phase 1: Backend Data Models & `/wellness/*` REST API

#### 1.1 Add Health & Fitness Database Models
**Files**: `backend/server/database.py`

Add 4 new SQLAlchemy models (following `Uuid(as_uuid=True)` and `to_dict()` conventions):
- `HealthMetric` — canonical metric units (`kg`, `km`, `hrs`, `bpm`, `%`), e.g., `weight`, `body_fat`, `hr_resting`, `sleep_hours`, `steps`
- `WorkoutSession` — `activity_type`, `duration_minutes`, `calories_burned`, optional HR/distance/notes, `started_at`, `ended_at`, `source`
- `DietPlan` — active daily meal template (`target_calories`, `target_protein_g`, `target_carbs_g`, `target_fat_g`, `meals_json`, `is_active`, `active_from`, `active_until`)
- `MealLog` — consumed meal history (`meal_name`, `meal_type`, `ingredients_json`, `calories`, `protein_g`, `carbs_g`, `fat_g`, `allergen_warning`, `eaten_at`, `source`)

```python
class HealthMetric(Base):
    __tablename__ = "health_metrics"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), nullable=False, default="default_user", index=True)
    metric_type = Column(String(50), nullable=False)  # weight, body_fat, hr_resting, sleep_hours, steps
    value = Column(Float, nullable=False)
    unit = Column(String(20), nullable=False)         # canonical metric: kg, %, bpm, hrs, steps
    recorded_at = Column(DateTime, default=utcnow, index=True)
    source = Column(String(30), nullable=False, default="chat")  # chat, manual_ui, device

class WorkoutSession(Base):
    __tablename__ = "workout_sessions"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), nullable=False, default="default_user", index=True)
    activity_type = Column(String(50), nullable=False)  # running, cycling, swimming, strength, yoga, walking, hiit, etc.
    duration_minutes = Column(Integer, nullable=False)
    calories_burned = Column(Integer, nullable=True)
    estimated_with_default_weight = Column(Boolean, nullable=False, default=False)
    avg_heart_rate = Column(Integer, nullable=True)
    max_heart_rate = Column(Integer, nullable=True)
    distance_km = Column(Float, nullable=True)
    notes = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    ended_at = Column(DateTime, nullable=True)
    source = Column(String(30), nullable=False, default="chat")

class DietPlan(Base):
    __tablename__ = "diet_plans"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), nullable=False, default="default_user", index=True)
    name = Column(String(100), nullable=False)          # e.g. "2000 kcal Vegetarian Cut"
    goal = Column(String(30), nullable=True)            # cut, maintain, bulk, recomp
    target_calories = Column(Integer, nullable=True)
    target_protein_g = Column(Integer, nullable=True)
    target_carbs_g = Column(Integer, nullable=True)
    target_fat_g = Column(Integer, nullable=True)
    meals_json = Column(Text, nullable=False)           # JSON daily template: [{meal_type, meal_name, ingredients, calories, protein_g, carbs_g, fat_g, swaps}]
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    active_from = Column(Date, nullable=False)
    active_until = Column(Date, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

class MealLog(Base):
    __tablename__ = "meal_logs"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), nullable=False, default="default_user", index=True)
    meal_name = Column(String(150), nullable=False)
    meal_type = Column(String(30), nullable=False)      # breakfast, lunch, dinner, snack
    ingredients_json = Column(Text, nullable=True)      # JSON list of ingredients
    calories = Column(Integer, nullable=False, default=0)
    protein_g = Column(Float, nullable=False, default=0.0)
    carbs_g = Column(Float, nullable=False, default=0.0)
    fat_g = Column(Float, nullable=False, default=0.0)
    allergen_warning = Column(Text, nullable=True)      # JSON conflicts if an already-eaten meal matched a saved allergy
    eaten_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    source = Column(String(30), nullable=False, default="chat")  # chat, diet_plan_quick_log
```

#### 1.2 Add Database Helpers
**Files**: `backend/server/database.py`

Add scoped CRUD and aggregation helpers:
- Metrics: `create_health_metric()`, `list_health_metrics()`, `get_latest_weight_kg()`, `get_health_metric_trend()`, `update_health_metric()`, `delete_health_metric()`
  - Normalize incoming units (`lbs` → `kg`, `mi` → `km`) on write so stored metrics stay canonical.
- Workouts: `create_workout_session()`, `list_workout_sessions()`, `get_workout_summary()`, `update_workout_session()`, `delete_workout_session()`
- Diet plans: `save_diet_plan()` (atomically sets `is_active=False` and `active_until=today` on prior active plans for that user), `get_active_diet_plan()`, `list_diet_plans()`, `update_diet_plan()`, `delete_diet_plan()`
- Meals: `create_meal_log()`, `list_meal_logs()`, `get_nutrition_summary(date)`, `update_meal_log()`, `delete_meal_log()`
- Compact summary & region resolution:
  - `resolve_user_region(user_id)` — reads `location_city` / `country` + `resolve_timezone(user_id)` from `UserMemory`, returning `{city, country_code, country_name, off_country_tag, timezone, cuisine_region, unit_system: "metric"}` so Amica never re-asks for city/country each session.
  - `get_wellness_context_summary(user_id)` — returns resolved region (`city`, `country_name`, `timezone`, metric units `kg`/`km`/`g`/`ml`), latest weight, active diet plan targets, today's consumed macros, hydration/sleep metrics (when recorded), and today's workouts for agent context injection.

#### 1.3 Add `/wellness/*` REST Endpoints
**Files**: `backend/server/main.py`

Keep `GET /health` strictly for system & LLM health checks. Add `/wellness/*` endpoints for dashboard reads, inline corrections, and one-click plan meal logging:
- `GET /wellness/metrics` — list health metrics (filter by `metric_type`, date range)
- `GET /wellness/metrics/trend` — time-series data for charts (e.g., 30/90 days)
- `PATCH /wellness/metrics/{metric_id}` — inline edit a logged metric
- `DELETE /wellness/metrics/{metric_id}` — delete a logged metric
- `GET /wellness/workouts` — list workout sessions
- `GET /wellness/workouts/summary` — weekly/monthly stats (total calories, duration, session count, daily heatmap data)
- `PATCH /wellness/workouts/{workout_id}` — inline edit a workout
- `DELETE /wellness/workouts/{workout_id}` — delete a workout
- `GET /wellness/diet-plan` — get active diet plan (daily template + macro targets)
- `PATCH /wellness/diet-plan/{plan_id}` — inline edit targets/meals or deactivate
- `DELETE /wellness/diet-plan/{plan_id}` — delete a diet plan
- `GET /wellness/meals` — list logged meals (filter by date/range)
- `GET /wellness/nutrition/summary` — daily macro & calorie totals vs active diet plan targets
- `POST /wellness/meals` — lightweight quick-log endpoint (used by **"Log / Ate this"** on a meal in the active diet plan; runs `validate_meal_ingredients` too)
- `PATCH /wellness/meals/{meal_id}` — inline edit a logged meal
- `DELETE /wellness/meals/{meal_id}` — delete a logged meal

---

### Phase 2: Chat Agent Skills, Regional Routing & Privacy Rules

#### 2.0 Reusable External Services & Regional Adapters (`backend/server/external_services.py`, `backend/server/wellness_lookup.py`, `backend/server/data/regional_foods_in.json`)
- **Reusable `ExternalServiceClient` (`external_services.py`)**: Domain-agnostic HTTP/JSON client (reusable across Health, Finance, Calendar, Learning skills) enforcing allowlisted hostnames (never allowing LLM-constructed URLs), `3s` timeouts, 1 transient retry, custom headers (`User-Agent`), and bounded TTL caching.
- **Unified `lookup_food_nutrition` adapter (`wellness_lookup.py`)**: Never expose raw API tools (`call_open_food_facts`, `call_usda_api`, `call_ifct_database`) to the LLM. Internally routes:
  - `is_packaged=True` or barcode → **Open Food Facts API v2** with region filtering (`countries_tags_en=<country>` e.g. `india`, falling back to global if empty).
  - `is_packaged=False` (whole/cooked food) → local regional food table (`data/regional_foods_<country_code>.json`, starting with `regional_foods_in.json` seeded from IFCT + common local dishes) → **USDA FoodData Central API** (`USDA_FDC_API_KEY`, optional) fallback.
  - Returns normalized macros + allergens + `source` (`regional_table`, `usda_fdc`, `open_food_facts`, or `estimate_required`).
- **Area-aware `get_weather` & `get_air_quality` (`wellness_lookup.py`)**:
  - Default `location` to `resolve_user_region(user_id)["city"]` when omitted.
  - Query Open-Meteo Geocoding + Forecast (`get_weather`) and Open-Meteo Air Quality (`get_air_quality`: `pm2_5`, `pm10`, `us_aqi`, `european_aqi`, `uv_index`, plus outdoor advisory) via `ExternalServiceClient`.

#### 2.1 Expand `nutrition` Skill in `skills.py`
**Files**: `backend/server/skills.py`

Keep `validate_meal_ingredients` and add:
- `lookup_food_nutrition(query, is_packaged=False, barcode=None)` — unified nutrition & allergen lookup routing internally across regional IFCT data, USDA, and country-filtered Open Food Facts.
- `calculate_meal_nutrition(items)` — deterministic macro/calorie summation across food items and serving quantities.
- `calculate_nutrition_targets` — deterministic Mifflin-St Jeor BMR/TDEE & macro split using metric units (`kg`, `cm`, `kcal`, `g`).
- `save_diet_plan` — saves a personalized daily meal template (`goal`, `target_calories`, `target_protein_g`, `target_carbs_g`, `target_fat_g`, `meals`) after validating all meal ingredients against allergies/intolerances. **Strict block** on unsafe ingredients (`status == "unsafe"`): pivot to safe alternatives before saving.
- `log_meal` — records a consumed meal (`meal_name`, `meal_type`, `ingredients`, `calories`, `protein_g`, `carbs_g`, `fat_g`, `eaten_at`). Runs `validate_meal_ingredients` against saved allergies:
  - **Lookup vs. logging separation**: When the user asks about nutrition (e.g., *"I'm eating 2 rotis and a bowl of dal. How much nutrition am I getting?"*), Amica calls `lookup_food_nutrition` + `calculate_meal_nutrition` and asks *"Would you like me to log this meal?"*—calling `log_meal` only on explicit logging intent or confirmation.
  - Because the user **already ate** the meal, `log_meal` still persists the `MealLog` and populates `allergen_warning` if conflicts exist, returning the conflict details so Amica immediately alerts the user in chat (e.g., *"Logged your breakfast — quick heads-up, you have a saved allergy to..."*).
- `get_nutrition_summary` — returns today's (or specified date's) logged meals, macro totals vs active `DietPlan` targets, and remaining calories/macros.
- **Region-grounded `nutrition` instructions**: Ground `DietPlan` generation in the user's region (`Known User Context`) for locally available ingredients, authentic local meal patterns, and canonical metric units (`kg`, `km`, `g`, `ml`, `kcal`).

#### 2.2 Add `fitness` & `wellbeing` Skills in `skills.py`
**Files**: `backend/server/skills.py`

Add `fitness` and `wellbeing` skills to `SKILL_REGISTRY`:
- `get_weather(location=None)` & `get_air_quality(location=None)` — auto-default `location` to `location_city` from `UserMemory` via `resolve_user_region`, fetching Open-Meteo weather and AQI/UV/advisory for outdoor workouts.
- `estimate_workout_calories(activity_type, duration_minutes, weight_kg=None)` — Compendium of Physical Activities MET lookup + `met * weight_kg * (duration_minutes / 60)`. Reads latest `weight` from `HealthMetric`; falls back to `70.0 kg` with `used_default_weight=True` so Amica transparently notes when an estimate used default weight.
- `log_workout(activity_type, duration_minutes, calories_burned=None, distance_km=None, avg_heart_rate=None, max_heart_rate=None, notes=None, started_at=None)` — auto-computes calories via MET if omitted, saves `WorkoutSession` (only on explicit logging intent or confirmation).
- `log_health_metric(metric_type, value, unit, recorded_at=None)` — normalizes unit to canonical metric (`lbs` → `kg`, `mi` → `km`, `fl oz` → `ml`) and saves `HealthMetric` (`weight`, `body_fat`, `hr_resting`, `sleep_hours`, `steps`, `water_ml`).
- `get_health_metrics(metric_type=None, days=30)` — retrieves recent metric history & trend.
- `get_workout_summary(days=7)` — retrieves recent workouts and totals (calories burned, minutes, sessions).
- `log_sleep` / `log_hydration` / `log_wellbeing_checkin` / `get_readiness_summary` (`wellbeing` skill) — tracks sleep, hydration (`ml`), energy/stress/soreness check-ins, and recovery context.

#### 2.3 Context Injection & Privacy Guardrails
**Files**: `backend/server/agent.py`, `backend/server/memory_tools.py`

- Inject compact `get_wellness_context_summary(user_id)` (resolved `location_city`/`country`/`timezone`, active diet plan targets, latest weight, today's calories/macros & workout burn) inside `<untrusted_user_data>` in `build_context_summary()`.
- Update `CORE_TOOLS` / skill activation guidance so fitness/nutrition/wellbeing requests seamlessly activate `fitness`, `nutrition`, and/or `wellbeing`.
- **Privacy rule compliance** (`.agents/rules/memory-privacy.md`): Keep background LangMem auto-extraction of `health` memories **disabled**. Foreground `fitness` / `nutrition` / `wellbeing` logging tools execute directly when the user explicitly states/requests logging a meal, workout, metric, or diet plan in chat.

---

### Phase 3: Frontend Health & Fitness Panel

#### 3.1 Add Tab to Navigation & State
**Files**: `frontend/src/state.ts`, `frontend/src/main.ts`, `frontend/src/icons.ts`

```typescript
// state.ts
export type TabId = 'chat' | 'tasks' | 'calendar' | 'health' | 'memory' | 'settings';

// main.ts — under Navigation section alongside Chat, Tasks, Schedule
createSidebarItem('health', ICONS.health, 'Health', 'nav-health')
```
- `switchTab('health')` triggers `fetchHealthData()` (matching `tasks`, `calendar`, `memory`).
- Add SVG icons in `icons.ts`: `health`, `emptyHealth` (and lightweight action/sub-tab icons as needed).

#### 3.2 Create `frontend/src/panels/health.ts`
**Files**: `frontend/src/panels/health.ts` (NEW), `frontend/src/style.css`

Three sub-tabs:
1. **Dashboard**
   - Empty state (when no metrics/workouts/meals exist): HUD empty view instructing the user to start in Chat with concrete example prompts.
   - Overview cards: Latest weight (with optional `kg`/`lbs` display toggle), Today's calorie balance (intake vs target & workout burn), Weekly active minutes/calories, Resting HR / Sleep summary (when recorded).
   - Charts (via bundled `chart.js` npm package + HUD theme colors):
     - Weight / metric trend line chart
     - Weekly calories burned bar chart
     - Workout volume (duration × frequency) custom CSS/SVG grid heatmap
     - Daily macro distribution doughnut/pie chart
   - Recent health metrics list with inline **edit** & **delete** (for correcting wrong entries).
2. **Nutrition**
   - Active `DietPlan` card showing daily calorie/macro targets and daily meal template (`Breakfast`, `Lunch`, `Dinner`, `Snacks`), each with a **"Log / Ate this"** quick-action button (`POST /wellness/meals`).
   - Daily macro progress bars (`Calories`, `Protein`, `Carbs`, `Fat` consumed vs target).
   - Today's & recent `MealLog` history with allergen warning badge (if flagged) and inline **edit** / **delete**.
   - Empty state directing users to Chat (e.g., *"Ask Amica to create a diet plan or tell her what you ate"*).
3. **Workouts**
   - Weekly/monthly stats summary cards (total sessions, duration, calories burned).
   - Workout log list (`WorkoutSession`) showing activity, duration, calories (badged if estimated with default 70 kg weight), optional distance/HR, with inline **edit** & **delete**.
   - Empty state directing users to Chat (e.g., *"Tell Amica: 'I ran 5 km in 30 minutes'"*).

#### 3.3 Charting Dependency
**Files**: `frontend/package.json`

- Install `chart.js` via `npm install chart.js` (bundled by Vite with full TypeScript types, offline-safe, no CDN script tags).
- Build the workout volume heatmap as a custom CSS/SVG grid component matching Amica's HUD aesthetic.

---

### Phase 4: Future — Smart Device Integration (Deferred)
> Explicitly out of scope for v1; tracked here for future expansion.

- `DeviceConnection` model with encrypted OAuth tokens, `/wellness/devices/*` endpoints, `Devices` sub-tab, and `backend/server/device_sync/` adapter layer (`Google Fit` / `Health Connect`, `Apple Health`, `Fitbit`, `Garmin`, `Oura`).
- Background sync scheduler + SSE/WebSocket push updates.

---

## File Changes Summary

### New Files
```text
backend/server/external_services.py        # Reusable ExternalServiceClient (allowlisted hosts, timeouts, retries, TTL cache)
backend/server/wellness_lookup.py          # Regional food router (IFCT -> USDA / OFF), deterministic meal math, Open-Meteo Weather/AQI & METs
backend/server/data/regional_foods_in.json # Curated IFCT + common Indian dishes macro & allergen reference table
frontend/src/panels/health.ts              # Health & Fitness panel (Dashboard, Nutrition, Workouts)
```

### Modified Files
```text
backend/server/database.py           # +4 models (HealthMetric, WorkoutSession, DietPlan, MealLog), +resolve_user_region(), +helpers
backend/server/main.py               # +/wellness/* REST endpoints (GET, PATCH, DELETE, quick-log POST /wellness/meals)
backend/server/skills.py             # Expand nutrition skill (region-grounded) + add fitness & wellbeing skills
backend/server/agent.py              # Compact region + wellness context summary + skill routing & allergen guardrail updates
frontend/package.json                # +chart.js dependency
frontend/src/state.ts                # TabId + health/wellness state interfaces
frontend/src/main.ts                 # Sidebar item ('health') + panel mount + switchTab fetch
frontend/src/icons.ts                # +health & emptyHealth HUD SVG icons
frontend/src/style.css               # Health panel, sub-tabs, progress bars, heatmap & chart styles
```

---

## Verification Plan

### Backend Tests
- [ ] Unit tests for `HealthMetric`, `WorkoutSession`, `DietPlan`, `MealLog` CRUD, unit normalization (`lbs` → `kg`, `mi` → `km`), and single-active-`DietPlan` transition
- [ ] Integration tests for `/wellness/*` endpoints (`GET`, `PATCH`, `DELETE`, `POST /wellness/meals`) and verification that `GET /health` remains unchanged
- [ ] Nutrition skill tests: `save_diet_plan` blocks allergen conflicts; `log_meal` persists already-eaten meals while setting `allergen_warning`; `get_nutrition_summary` matches daily totals vs targets
- [ ] Fitness skill tests: MET calorie estimation with user weight and `70 kg` fallback flag
- [ ] Area-aware tests: `resolve_user_region()` reads `location_city` + `timezone` from `UserMemory`; `ExternalServiceClient` enforces host allowlists, TTL caching, and retries; `lookup_food_nutrition()` hits `regional_foods_in.json` before USDA and passes `countries_tags_en` to Open Food Facts for packaged foods; `calculate_meal_nutrition()` sums quantities accurately; `get_weather()` & `get_air_quality()` default to `location_city` with offline fallback; informational queries do not auto-log meals without confirmation
- [ ] Privacy check: background memory extraction still skips `health` facts

### Frontend Verification
- [ ] `npm run build` (`tsc && vite build`) passes cleanly with `chart.js`
- [ ] Health tab appears in sidebar Navigation, switches cleanly, and shows chat-first empty states
- [ ] Sub-tabs render: Dashboard, Nutrition, Workouts (no Devices tab, no heavy creation forms)
- [ ] Quick-log ("Log / Ate this") and inline edit/delete update backend and re-render totals & charts

### End-to-End Flow
1. User opens Health tab → Dashboard, Nutrition, and Workouts show chat-first empty states.
2. User says in Chat: *"My weight is 68 kg"* → Weight metric appears on Dashboard & trend chart.
3. User says in Chat: *"Create a 2000 kcal high-protein vegetarian diet plan"* → Active plan appears in Nutrition tab with daily meals & targets.
4. User clicks **"Log / Ate this"** on breakfast OR says in Chat: *"I had 2 eggs and toast for breakfast"* → `MealLog` appears, macro bars & Dashboard calorie balance update (and allergen warning appears if conflicted).
5. User says in Chat: *"I ran for 30 minutes"* → Calories estimated from 68 kg weight, `WorkoutSession` appears in Workouts + Dashboard charts.
6. User inline-edits or deletes a mislogged entry in the Health tab → Backend & charts update immediately.

---

## Decisions Made

1. **Interaction Model**: **Chat-first input + Dashboard/Quick-control UI** — Mirrors Amica's `tasks.ts`/`memory.ts` architecture; no heavy creation forms in the Health tab, only "Log / Ate this" quick-log and inline edit/delete.
2. **v1 Scope**: **Dashboard, Nutrition, and Workouts** — Smart device integration (`DeviceConnection`, OAuth, `Devices` sub-tab) deferred to a future phase.
3. **Meal Persistence**: **Add `MealLog` model & `/wellness/meals` endpoints** — Required for meal history, daily macro progress bars, and dashboard calorie balance.
4. **API Namespace**: **`/wellness/*`** — Avoids conflict/confusion with the existing `GET /health` system health-check endpoint in `main.py`.
5. **Allergen Handling**: **Strict block on recommendations/plans; log + warn on already-eaten meals** — `save_diet_plan` rejects unsafe ingredients, while `log_meal` persists what the user ate and attaches `allergen_warning` so Amica immediately reminds them in chat.
6. **Units & Missing Weight**: **Canonical metric storage (`kg`, `km`, `hrs`, `bpm`, `%`)** — Optional UI unit conversion (`kg`/`lbs`, `km`/`mi`) and a `70 kg` fallback (flagged as an estimate) for MET calorie calculation when no weight is recorded.
7. **Charting**: **Bundled `chart.js` via npm + custom CSS/SVG heatmap** — Full TypeScript support and offline bundling in Vite without CDN dependencies.
8. **Area-Aware Routing**: **Regional table → USDA → Country-filtered Open Food Facts + Open-Meteo Weather/AQI/UV** — Reads `location_city` and `timezone` from `UserMemory`, prioritizes curated regional nutrition data (`regional_foods_in.json` / IFCT) for whole/cooked dishes, filters Open Food Facts by country for packaged foods, and passes `location_city` to Open-Meteo for outdoor workout advisories.
