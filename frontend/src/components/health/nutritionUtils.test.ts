import assert from 'node:assert/strict';
import test from 'node:test';

import type { DietPlanMeal, MealLog, NutritionSummary } from '../../state.ts';
import {
  getLoggedPlanMealIndices,
  getTodayLoggedMeals,
  groupPlanMeals,
} from './nutritionUtils.ts';

function makeMealLog(overrides: Partial<MealLog> = {}): MealLog {
  return {
    id: 'meal-1',
    user_id: 'default_user',
    meal_name: 'Masala 2-Egg Bhurji & 2 Whole Wheat Rotis',
    meal_type: 'breakfast',
    ingredients: ['egg', 'roti'],
    calories: 430,
    protein_g: 20.5,
    carbs_g: 48,
    fat_g: 16.5,
    fiber_g: 6.5,
    allergen_warning: null,
    calculation_id: null,
    source: 'manual_ui',
    logged_at: '2026-12-07T06:22:00+05:30',
    ...overrides,
  };
}

function makeSummary(meals: MealLog[]): NutritionSummary {
  return {
    date: '2026-12-07',
    timezone: 'Asia/Kolkata',
    meal_count: meals.length,
    totals: {
      calories: meals.reduce((s, m) => s + m.calories, 0),
      protein_g: meals.reduce((s, m) => s + m.protein_g, 0),
      carbs_g: meals.reduce((s, m) => s + m.carbs_g, 0),
      fat_g: meals.reduce((s, m) => s + m.fat_g, 0),
      fiber_g: meals.reduce((s, m) => s + m.fiber_g, 0),
    },
    targets: null,
    remaining: null,
    meals,
  };
}

test('marks planned meal as logged today from nutrition summary across reloads', () => {
  const planMeals: DietPlanMeal[] = [
    {
      meal_type: 'breakfast',
      meal_name: 'Masala 2-Egg Bhurji & 2 Whole Wheat Rotis',
      calories: 430,
    },
    {
      meal_type: 'lunch',
      meal_name: 'Dal Tadka & Brown Rice',
      calories: 550,
    },
  ];
  const grouped = groupPlanMeals(planMeals);
  const summary = makeSummary([makeMealLog()]);
  const todayMeals = getTodayLoggedMeals(summary, null);

  const logged = getLoggedPlanMealIndices(grouped, 'plan-1', todayMeals);
  assert.equal(logged.has(0), true);
  assert.equal(logged.has(1), false);
});

test('matches snack/snacks variants and whitespace/casing differences', () => {
  const planMeals: DietPlanMeal[] = [
    { meal_type: 'snacks', meal_name: 'Roasted   Chana & Tea' },
  ];
  const grouped = groupPlanMeals(planMeals);
  const summary = makeSummary([
    makeMealLog({
      id: 'meal-snack',
      meal_type: 'snack',
      meal_name: 'roasted chana & tea',
    }),
  ]);

  const logged = getLoggedPlanMealIndices(
    grouped,
    'plan-1',
    getTodayLoggedMeals(summary, null)
  );
  assert.equal(logged.has(0), true);
});

test('falls back to meals history filtered to local today and ignores prior days', () => {
  const now = new Date(2026, 11, 7, 12, 0, 0);
  const yesterdayIso = new Date(2026, 11, 6, 9, 0, 0).toISOString();
  const todayIso = new Date(2026, 11, 7, 8, 30, 0).toISOString();

  const history: MealLog[] = [
    makeMealLog({ id: 'old', meal_name: 'Oats Bowl', meal_type: 'breakfast', logged_at: yesterdayIso }),
    makeMealLog({ id: 'today', meal_name: 'Dal Tadka', meal_type: 'lunch', logged_at: todayIso }),
  ];

  const todayMeals = getTodayLoggedMeals(null, history, now);
  assert.equal(todayMeals.length, 1);
  assert.equal(todayMeals[0].id, 'today');

  const grouped = groupPlanMeals([
    { meal_type: 'breakfast', meal_name: 'Oats Bowl' },
    { meal_type: 'lunch', meal_name: 'Dal Tadka' },
  ]);
  const logged = getLoggedPlanMealIndices(grouped, 'plan-1', todayMeals);
  assert.equal(logged.has(0), false);
  assert.equal(logged.has(1), true);
});

test('consumes duplicate planned meals 1-to-1 and unmarks after deletion', () => {
  const planMeals: DietPlanMeal[] = [
    { meal_type: 'snack', meal_name: 'Apple & Almonds' },
    { meal_type: 'snack', meal_name: 'Apple & Almonds' },
  ];
  const grouped = groupPlanMeals(planMeals);

  const oneLogged = getLoggedPlanMealIndices(grouped, 'plan-1', [
    makeMealLog({ id: 's1', meal_type: 'snack', meal_name: 'Apple & Almonds' }),
  ]);
  assert.equal(oneLogged.has(0), true);
  assert.equal(oneLogged.has(1), false);

  const afterDelete = getLoggedPlanMealIndices(grouped, 'plan-1', []);
  assert.equal(afterDelete.size, 0);
});

test('uses fallbackLoggedKeys only when provided', () => {
  const grouped = groupPlanMeals([
    { meal_type: 'dinner', meal_name: 'Grilled Paneer Salad' },
  ]);
  const logged = getLoggedPlanMealIndices(
    grouped,
    'plan-9',
    [],
    new Set(['plan-9:0'])
  );
  assert.equal(logged.has(0), true);
});
