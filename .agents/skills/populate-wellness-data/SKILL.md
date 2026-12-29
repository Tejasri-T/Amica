---
name: populate-wellness-data
description: Populate realistic, profile-aligned wellness, nutrition, fitness, sleep, hydration, and recovery data in Amica's PostgreSQL database for demos, presentations, screenshots, or testing charts. Make sure to use this skill whenever the user asks to seed, generate, backfill, or populate last week's or recent wellness/health/fitness/meal/workout data in Amica, wants graphs or dashboard metrics filled for a demo or presentation, or wants dummy data tailored to a user's health profile, diet plan, memories, or conditions.
compatibility: Requires Python from Amica's backend environment (backend/myenv) and a running PostgreSQL instance configured in backend/.env.
---

# Populate Wellness Data

Generate realistic, internally coherent wellness and fitness records directly inside Amica's PostgreSQL database so every chart, card, and summary on the Health HUD reflects the user's actual profile.

## Why Profile-First Generation Matters

Hardcoded sample data breaks immersion during demos and can contradict a user's real settings—for example, logging chicken for a vegetarian, skipping Sunday hikes when the user has a hiking routine, triggering allergen warnings, or storing UTC timestamps that land on the wrong calendar day in `Asia/Kolkata`. Reading the live profile, active diet plan, health conditions, and wellness memories first ensures every meal, workout, hydration log, sleep record, and recovery score tells one believable story.

## Privacy Boundary

When reading `user_memories`, read only wellness-relevant categories (`health`, `nutrition`, `routine`, `lifestyle`, `goal`) and extract behavioral signals (e.g., vegetarian/egg rules, wake time, Sunday hiking). Ignore unrelated personal or contact details (such as email addresses, contacts, or messaging routines).

## Workflow

### 1. Run a Dry-Run Inspection First

Always inspect the user's live profile and preview the planned dataset before modifying the database:

```powershell
cd "d:\college_projects\major_project\Amica\backend"
.\myenv\Scripts\python.exe "..\.agents\skills\populate-wellness-data\scripts\populate_wellness.py" --days 7 --dry-run
```

If the user specifies a calendar window (for example, "last week" for a presentation tomorrow), pass explicit dates covering both the requested week and today so 7-day rolling charts on the dashboard have no gaps:

```powershell
.\myenv\Scripts\python.exe "..\.agents\skills\populate-wellness-data\scripts\populate_wellness.py" --start-date YYYY-MM-DD --end-date YYYY-MM-DD --dry-run
```

Review the dry-run summary for:
- Detected profile fields (`age`, `sex`, `height_cm`, `activity_level`, `goal`, `water_target_ml`, `sleep_target_hrs`, `weekly_workout_days`).
- Dietary constraints (preferences, allergies, lacto-ovo egg allowance from memories).
- Active `DietPlan` calorie/macro targets (used to anchor daily meals).
- Active `UserCondition` flags (used to avoid contraindicated activities or foods).
- Routine cues from memories (e.g., wake time, preferred Sunday hiking).
- Latest recorded weight and body fat (anchors drift without jarring jumps).

### 2. Populate Idempotently

Once the preview matches the profile, run the script without `--dry-run`. Use `--replace-seeded` when re-running the same window so demo rows tagged with `--source` (default `demo_seed`) are replaced cleanly without touching real user records (`chat`, `manual_ui`, etc.):

```powershell
.\myenv\Scripts\python.exe "..\.agents\skills\populate-wellness-data\scripts\populate_wellness.py" --start-date YYYY-MM-DD --end-date YYYY-MM-DD --replace-seeded
```

Useful options:
- `--user-id <id>`: Target user (default: `default_user`).
- `--days <N>`: Populate trailing `N` local days ending today (default: `7`).
- `--start-date YYYY-MM-DD --end-date YYYY-MM-DD`: Explicit local calendar date range.
- `--tz <IANA>`: Timezone override (default: `resolve_timezone()` from DB/env, e.g. `Asia/Kolkata`).
- `--source <tag>`: Source label for inserted rows (default: `demo_seed`). Never reuse `chat` or `manual_ui`.
- `--seed <int>`: Deterministic RNG seed (default: `20261229`).
- `--skip-today-meals`: Skip meals for the end date when running early in the morning before meals occur.
- `--skip-future-today`: Omit entries scheduled later than the current local clock time on today's date (enabled by default).
- `--include-all-today`: Include all meals/workouts for today regardless of current local time (useful for full-day presentation snapshots).
- `--export-json <path>`: Save a JSON report of generated totals and Amica API summaries for slide prep or verification.

### 3. Respect Every Amica Data Invariant

The bundled script enforces these invariants automatically via `backend/server/database.py` and `backend/server/wellness_lookup.py`:
- **Timezone alignment**: Passes local timestamps with `tz_name` to `parse_logged_at()` so naive UTC storage maps back to the intended local calendar date in every dashboard chart.
- **Sleep attribution**: Sets `wake_date`, `sleep_start`, and `sleep_end` explicitly on `sleep_hours` rows so morning wake-date rollups stay accurate.
- **Steps aggregation**: Logs daily totals with `measurement_type="cumulative"` so `steps_hybrid` never double-counts.
- **MET calorie burn**: Computes `calories_burned = round(net_met * weight_kg * duration_minutes / 60)` using `lookup_activity_met()` from the Compendium of Physical Activities table.
- **Non-destructive tagging**: Tags all seeded rows with `source="demo_seed"` (or the custom `--source`) so real user entries remain untouched and cleanup is trivial.
- **Coherent recovery curves**: Links resting HR, sleep quality, energy, fatigue, and soreness to the previous night's sleep and previous day's workout intensity.
- **Chart completeness**: Populates all 7 trend metrics (`weight`, `water_ml`, `sleep_hours`, `steps`, `hr_resting`, `body_fat`, `energy_score`), daily workout calories and durations (with varied heatmap levels 0–4 matching `weekly_workout_days`), and full daily macro breakdowns for the Nutrition tab and Macro Share doughnut.

### 4. Verify Live Dashboard Outputs

After seeding, confirm every endpoint helper returns clean, non-empty data by checking the verification block printed at the end of the script:
- `get_readiness_summary()` — Weight, Today's Calorie Balance, Hydration, Sleep & Recovery, Weekly Active Days.
- `get_workout_summary(days=7)` and `(days=30)` — Bar chart values, heatmap buckets, and active day target hit rate.
- `get_nutrition_summary()` — Today's calories, protein, carbs, fat, fiber, and remaining targets.
- `get_health_metric_trend(metric_type=..., days=30)` — Non-empty point counts for all 7 selectable dropdown metrics.

### 5. Clean Up After Demos (Optional)

To remove only seeded demo records later without affecting user-logged data:

```powershell
.\myenv\Scripts\python.exe "..\.agents\skills\populate-wellness-data\scripts\populate_wellness.py" --start-date YYYY-MM-DD --end-date YYYY-MM-DD --cleanup-only
```
