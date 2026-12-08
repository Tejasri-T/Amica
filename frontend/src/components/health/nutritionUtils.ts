import type { DietPlanMeal, MealLog, NutritionSummary } from '../../state.ts';

export interface GroupedPlanMealItem {
  meal: DietPlanMeal;
  index: number;
}

export interface GroupedPlanMealSlot {
  slotLabel: string;
  items: GroupedPlanMealItem[];
}

export function normalizeMealType(raw: string | null | undefined): string {
  const t = (raw ?? 'snack').trim().toLowerCase();
  if (t === 'snacks') return 'snack';
  return t || 'snack';
}

export function normalizeMealName(raw: string | null | undefined): string {
  return (raw ?? '').trim().toLowerCase().replace(/\s+/g, ' ');
}

export function getLocalDateKey(iso: string | null | undefined): string {
  if (!iso) return 'Unknown Date';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return 'Unknown Date';
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

export function getLocalTodayDateKey(now = new Date()): string {
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, '0');
  const dd = String(now.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

export function groupPlanMeals(meals: DietPlanMeal[]): GroupedPlanMealSlot[] {
  const order = ['breakfast', 'lunch', 'dinner', 'snack', 'snacks'];
  const groups = new Map<string, GroupedPlanMealItem[]>();

  meals.forEach((meal, index) => {
    const rawType = (meal.meal_type || 'snack').trim().toLowerCase();
    const key = rawType === 'snack' ? 'snacks' : rawType;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push({ meal, index });
  });

  const sortedKeys = [
    ...order.filter((k) => groups.has(k)),
    ...[...groups.keys()].filter((k) => !order.includes(k)),
  ];

  return sortedKeys.map((k) => ({
    slotLabel: k.charAt(0).toUpperCase() + k.slice(1),
    items: groups.get(k)!,
  }));
}

/**
 * Resolve today's logged meals from the authoritative nutrition summary when available,
 * falling back to local-today entries in meal history if the summary hasn't loaded.
 */
export function getTodayLoggedMeals(
  nutritionSummary: NutritionSummary | null,
  mealsHistory: MealLog[] | null,
  now = new Date()
): MealLog[] {
  if (nutritionSummary && Array.isArray(nutritionSummary.meals)) {
    return nutritionSummary.meals;
  }
  if (Array.isArray(mealsHistory)) {
    const todayKey = getLocalTodayDateKey(now);
    return mealsHistory.filter((m) => getLocalDateKey(m.logged_at) === todayKey);
  }
  return [];
}

function mealMatchKey(mealType: string | null | undefined, mealName: string | null | undefined): string {
  return `${normalizeMealType(mealType)}::${normalizeMealName(mealName)}`;
}

/**
 * Determine which planned meal indices have already been logged today.
 * Consumes matches 1-to-1 so duplicate planned items require separate logs.
 */
export function getLoggedPlanMealIndices(
  grouped: GroupedPlanMealSlot[],
  planId: string,
  todayMeals: MealLog[],
  fallbackLoggedKeys?: ReadonlySet<string>
): Set<number> {
  const remainingCounts = new Map<string, number>();
  for (const logged of todayMeals) {
    const key = mealMatchKey(logged.meal_type, logged.meal_name);
    remainingCounts.set(key, (remainingCounts.get(key) ?? 0) + 1);
  }

  const loggedIndices = new Set<number>();
  for (const group of grouped) {
    for (const { meal, index } of group.items) {
      const title = meal.meal_name || `${group.slotLabel} Meal`;
      const key = mealMatchKey(meal.meal_type, title);
      const count = remainingCounts.get(key) ?? 0;
      if (count > 0) {
        remainingCounts.set(key, count - 1);
        loggedIndices.add(index);
      } else if (fallbackLoggedKeys?.has(`${planId}:${index}`)) {
        loggedIndices.add(index);
      }
    }
  }

  return loggedIndices;
}
