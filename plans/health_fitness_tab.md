# Phase 3 Specification: Frontend Health & Fitness Panel (Finalized)

**Core Principle:** Chat and the Health tab are two interfaces to the same `/wellness/*` backend—never two independent implementations. Chat handles natural-language entry and complex workflows (meal logging, workout logging, diet-plan generation/restructuring); the Health tab provides visibility, lightweight quick-logging, and flat-field corrections. The backend remains the single source of truth for all totals, targets, and remaining values.

## 1. File Architecture

Keep the existing vanilla TypeScript + Vite panel architecture without introducing a UI framework or external state library. Split responsibilities cleanly without over-fragmenting into micro-files:

```text
frontend/src/
├── services/
│   └── wellness.ts              # Typed REST client for /wellness/*, error normalization
├── panels/
│   └── health.ts                # Tab lifecycle, sub-tab switching, cache/SWR, request guards
├── components/
│   └── health/
│       ├── dashboard.ts         # Overview cards, profile card, active conditions, recent metrics
│       ├── nutrition.ts         # Active diet plan + quick-log, macro progress bars, meal history
│       ├── workouts.ts          # Workout stats, activity history, custom SVG/CSS duration heatmap
│       └── charts.ts            # Tree-shaken Chart.js wrappers + strict .destroy() lifecycle
├── state.ts                     # TabId + HealthState interfaces & display unit preferences
├── icons.ts                     # health, emptyHealth, and lightweight sub-tab/action SVG icons
├── main.ts                      # Sidebar item ('health'), panel mount, switchTab('health') hook
└── style.css                    # HUD theme styles, progress bars, heatmap, responsive layout

```

## 2. Navigation, State & Data Lifecycle

### Navigation (`state.ts`, `main.ts`, `icons.ts`)

* Extend `TabId`: `'chat' | 'tasks' | 'calendar' | 'health' | 'memory' | 'settings'`.
* Add `createSidebarItem('health', ICONS.health, 'Health', 'nav-health')` under **Navigation** alongside Chat, Tasks, and Schedule.
* Persist display unit preferences (`weightUnit: 'kg' | 'lbs'`, `distanceUnit: 'km' | 'mi'`) in `localStorage`. Underlying values remain canonical metric (`kg`, `km`); convert strictly at render time.

### State Model (`state.ts`)

Track data, loading, error, and cache metadata independently per resource so a single failing endpoint never blocks the panel or masquerades as an empty state:

```typescript
export type HealthSubTab = 'dashboard' | 'nutrition' | 'workouts';

export interface ResourceState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  lastFetchedAt: number | null;
}

export interface HealthState {
  activeSubTab: HealthSubTab;
  metricTrendType: string;          // default: 'weight'
  metricTrendDays: number;          // default: 30 (options: 30 | 90)
  metricHistoryDays: number;        // default: 30
  mealHistoryDays: number;          // default: 7
  workoutDays: number;              // default: 30 (options: 7 | 30)
  context: ResourceState<WellnessContext>;
  metrics: ResourceState<HealthMetric[]>;
  metricTrend: ResourceState<MetricTrend>;
  dietPlan: ResourceState<DietPlanResponse>;
  meals: ResourceState<MealLog[]>;
  nutritionSummary: ResourceState<NutritionSummary>;
  workouts: ResourceState<WorkoutSession[]>;
  workoutSummary: ResourceState<WorkoutSummary>;
}

```

### Request Strategy & Cache Invalidation

Avoid firing all 8 endpoints on `switchTab('health')`. Fetch only what the active sub-tab needs using `Promise.allSettled()`:

| Trigger | Endpoints Fetched |
| --- | --- |
| Open `health` tab (`dashboard` active) | `GET /wellness/context`, `GET /wellness/metrics/trend?metric_type=weight&days=30`, `GET /wellness/metrics?days=30`, `GET /wellness/workouts/summary?days=7` |
| Switch to `nutrition` sub-tab | `GET /wellness/diet-plan`, `GET /wellness/nutrition/summary`, `GET /wellness/meals?days=7` |
| Switch to `workouts` sub-tab | `GET /wellness/workouts/summary?days=30`, `GET /wellness/workouts?days=30` |

Lifecycle rules:

* **Stale-while-revalidate (Chat ↔ Health sync):** Because most mutations happen in Chat, `switchTab('health')` immediately renders cached data (if present) and triggers a background refresh of the active sub-tab’s endpoints. If a chat turn executes a wellness tool, mark the health cache dirty so the next tab switch forces a fresh fetch.
* **Stale-response & duplicate-request guards:** Track an incrementing `requestSeq` per resource; ignore responses whose sequence ID is older than the latest request, and coalesce identical in-flight requests.
* **Targeted post-mutation refresh:** After a UI edit, delete, or quick-log, refetch only the affected resources (e.g., quick-logging a meal refreshes `nutritionSummary`, `meals`, and `context`; editing a workout refreshes `workouts`, `workoutSummary`, and `context`).
* **Error vs. empty separation:** Render a chat-first empty state **only** when the request succeeded (`error === null`) and returned zero records. On failure, render a compact inline error state with a Retry button while keeping any previously loaded data visible.

## 3. Sub-Tab Specifications

Each sub-tab renders its own independent chat-first empty state when it has no data (e.g., a user with meals logged but no workouts sees data on Nutrition and an empty state on Workouts).

### Sub-Tab 1: Dashboard

* **Overview Cards** (from `GET /wellness/context`):
* **Latest Weight:** Displays canonical `kg` with `kg`/`lbs` toggle.
* **Today's Calorie Balance:** Uses **Intake vs. Daily Target** (`remaining = target - intake` from backend) as the default calculation. Displays **Workout Burn** as a separate figure rather than adding it into the remaining calorie allowance (avoiding double-counting activity-adjusted TDEE).
* **Hydration Progress:** `today_ml` vs. `target_ml`, explicitly displaying `target_note` or labeling default estimates.
* **Sleep & Recovery:** Attributes sleep to `wake_date` (not sleep start date), showing `today_hours`, `latest_quality`, resting HR, and energy/fatigue/soreness scores.
* **Weekly Active Days:** `weekly_active_days` vs. `weekly_workout_days_target`.


* **Health Profile Card (`PUT /wellness/profile`):** Displays saved profile fields without forcing completion of every field; highlights missing fields only when relevant (e.g., missing weight for workout calorie estimates). Supports lightweight inline edits with client-side range/unit validation.
* **Active Conditions Card (`PATCH`/`DELETE /wellness/conditions/{id}`):** Clearly separates `active` and `resolved` conditions, links `medlineplus_url`, and provides one-click Resolve/Reopen and Delete actions.
* **Charts** (see Section 4): Weight/metric trend line chart, weekly calories burned bar chart, daily macro calorie-share doughnut chart, and workout duration heatmap.
* **Recent Metrics List (`GET /wellness/metrics?days=30`):** Ordered by `logged_at` desc, with inline edit (value, unit-validated, notes) and delete (`PATCH`/`DELETE /wellness/metrics/{id}`).

### Sub-Tab 2: Nutrition

* **Active Diet Plan Card (`GET /wellness/diet-plan`):** Displays daily targets and meal slots (`Breakfast`, `Lunch`, `Dinner`, `Snacks`) plus collapsible plan history.
* **"Log / Ate this" Quick Action (`POST /wellness/meals`):**
* Explicit logging only; viewing a plan never creates a `MealLog`.
* Generates a **per-click UUID** idempotency key (`client_request_id` / `calculation_id`) on click and disables the button while in-flight to prevent double-submits or timeout duplicates. *(Verify `POST /wellness/meals` deduplicates on client-supplied keys even without a `MealCalculationDraft`; if it only checks draft IDs, add a `UNIQUE(user_id, calculation_id)` check on `MealLog` for non-null keys.)*
* Shows temporary `"Logged ✓"` confirmation without permanently locking the button, so the user can legitimately log a planned snack twice or re-log after deleting a mistake.
* **Allergen Alerting:** If `POST /wellness/meals` returns a non-empty `allergen_warning` (e.g., an allergy added after the plan was created), immediately surface a prominent dismissible warning banner/toast in addition to the badge in meal history.


* **Scoped Plan Actions:** Inline controls are limited to rename, deactivate, and delete (`PATCH`/`DELETE /wellness/diet-plan/{id}`). Structural meal/macro edits direct the user back to Chat.


* **Daily Macro Progress Bars (`GET /wellness/nutrition/summary`):** `Calories`, `Protein`, `Carbs`, `Fat`, plus `Fiber` shown separately. Always pair visual progress bars with exact numeric text labels (never rely on color alone).
* **Meal History (`GET /wellness/meals?days=7`):** Groups today's meals first followed by recent days (with a date-range selector or "Load more"). Visually highlights `allergen_warning` badges and displays `fiber_g` and `logged_at`. Supports inline edit on flat fields (meal name, meal type, calories, protein, carbs, fat, fiber) and delete (`PATCH`/`DELETE /wellness/meals/{id}`).

### Sub-Tab 3: Workouts

* **Stats Summary Cards (`GET /wellness/workouts/summary?days=30`):** `session_count`, `active_days` vs. `weekly_workout_days_target`, `total_duration_minutes`, and `total_calories_burned`, with a `7d` / `30d` range toggle.
* **Workout Volume Heatmap:** Custom CSS/SVG grid built from `daily_breakdown`. Maps **daily workout duration** to cell intensity (no opaque `duration × frequency` multiplication) and displays exact date, session count, and total minutes on hover/focus.
* **Workout History (`GET /wellness/workouts?days=30`):** Lists `activity_type`, `duration_minutes`, `calories_burned` (or a `"No weight recorded"` badge when `null`), optional `distance_km` (respecting `km`/`mi` toggle), `avg_heart_rate`, and `logged_at`. Supports inline edit on flat fields (activity type, duration, calories, distance, HR, notes) and delete (`PATCH`/`DELETE /wellness/workouts/{id}`).

## 4. Charting & Visualization Rules (`components/health/charts.ts`)

* **Dependency & Bundle Size:** Install `chart.js` in `frontend/package.json` (offline-bundled by Vite, no CDN). Use explicit tree-shaken registration (`Chart.register(LineController, BarController, DoughnutController, CategoryScale, LinearScale, PointElement, LineElement, BarElement, ArcElement, Tooltip, Legend)`) instead of `chart.js/auto`.
* **Instance Lifecycle:** Maintain a `Map<string, Chart>` registry; always call `chart.destroy()` before re-creating a chart on the same canvas or when switching away from a sub-tab to prevent memory leaks and canvas-reuse errors.
* **Macro Doughnut Calculation:** Compute slices by **calorie contribution**, not grams:

$$\text{Protein kcal} = 4P, \quad \text{Carbs kcal} = 4C, \quad \text{Fat kcal} = 9F$$



Display each macro's percentage of total macro calories; keep fiber out of the doughnut as a separate stat.
* **States & Accessibility:** Every chart container must support `loading`, `no-data`, and `error` states, include a concise text summary / `aria-label` of the underlying values, and stack cleanly on narrow/mobile viewports without squishing desktop aspect ratios.

## 5. Implementation Order

1. **Foundation:** Add `health` tab to `state.ts`, `icons.ts`, `main.ts`; create `services/wellness.ts`; scaffold `panels/health.ts` with sub-tab navigation, SWR cache, request guards, and per-tab empty/error states.
2. **Dashboard:** Build `components/health/dashboard.ts` with overview cards (intake-vs-target balance, `wake_date` sleep, hydration source), profile card, active/resolved conditions, and recent metrics with inline edit/delete.
3. **Nutrition:** Build `components/health/nutrition.ts` with active diet plan, per-click UUID **"Log / Ate this"** quick-log + allergen toast, macro progress bars, and bounded meal history with flat-field inline edit/delete.
4. **Workouts:** Build `components/health/workouts.ts` with 7d/30d stats, duration-intensity SVG/CSS heatmap, and workout history with `"No weight recorded"` badge and inline edit/delete.
5. **Charts, Polish & Verification:** Install `chart.js`, build `components/health/charts.ts` (tree-shaken, `.destroy()`-safe, 4/4/9 macro doughnut, `localStorage` unit toggles), responsive HUD styling in `style.css`, and run end-to-end checks.

## 6. Frontend Verification Checklist

* [ ] `npm run build` (`tsc && vite build`) passes cleanly with tree-shaken `chart.js`.
* [ ] Switching to `health` only fetches the active sub-tab's endpoints; switching sub-tabs lazily fetches Nutrition/Workouts data and preserves prior data during refresh.
* [ ] Logging a meal, workout, or weight in **Chat** and immediately switching to **Health** reflects the new entry via SWR/invalidation without a manual page reload.
* [ ] Simulating a failed endpoint displays an inline error + Retry state without rendering a false empty state or crashing sibling cards.
* [ ] Dashboard calorie balance uses intake vs. target (not double-counting workout burn), macro doughnut uses 4/4/9 calorie shares, and sleep attributes to `wake_date`.
* [ ] Clicking **"Log / Ate this"** rapidly twice sends a single deduplicated meal log, updates nutrition/dashboard totals, and surfaces an immediate alert if `allergen_warning` is returned; deleting the log allows re-logging the same meal.
* [ ] Repeatedly switching between tabs/sub-tabs destroys Chart.js instances cleanly with no console errors or canvas leaks.
* [ ] Display toggles (`kg`/`lbs`, `km`/`mi`) persist in `localStorage` and never mutate canonical backend units on inline edit.