import {
  API_BASE,
  type DietPlan,
  type DietPlanResponse,
  type HealthMetric,
  type MealLog,
  type MetricTrend,
  type NutritionSummary,
  type UserCondition,
  type WellnessContext,
  type WellnessProfile,
  type WorkoutSession,
  type WorkoutSummary,
} from '../state';

export class WellnessApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = 'WellnessApiError';
    this.status = status;
  }
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, init);
  } catch {
    throw new WellnessApiError('Unable to reach server. Check your connection and retry.', 0);
  }

  if (!res.ok) {
    let detail = `Server error (${res.status})`;
    try {
      const data = (await res.json()) as { detail?: unknown; message?: unknown };
      if (typeof data.detail === 'string' && data.detail.trim()) {
        detail = data.detail.trim();
      } else if (typeof data.message === 'string' && data.message.trim()) {
        detail = data.message.trim();
      }
    } catch {
      // Ignore JSON parse failure on error responses
    }
    throw new WellnessApiError(detail, res.status);
  }

  return (await res.json()) as T;
}

function jsonBody(payload: unknown): RequestInit {
  return {
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  };
}

export function normalizeWellnessError(err: unknown): string {
  if (err instanceof WellnessApiError) return err.message;
  if (err instanceof Error && err.message.trim()) return err.message.trim();
  return 'Unexpected error communicating with wellness service.';
}

export async function getWellnessContext(): Promise<WellnessContext> {
  return requestJson<WellnessContext>('/wellness/context');
}

export interface ProfileUpdatePayload {
  age?: number | null;
  sex?: string | null;
  height_cm?: number | null;
  activity_level?: string | null;
  goal?: string | null;
  dietary_preferences?: string[];
  allergies?: string[];
  water_target_ml?: number | null;
  sleep_target_hrs?: number | null;
  weekly_workout_days?: number | null;
}

export async function updateWellnessProfile(
  payload: ProfileUpdatePayload
): Promise<WellnessProfile> {
  const data = await requestJson<{ profile: WellnessProfile }>('/wellness/profile', {
    method: 'PUT',
    ...jsonBody(payload),
  });
  return data.profile;
}

export async function listConditions(status?: string): Promise<UserCondition[]> {
  const qs = status ? `?status=${encodeURIComponent(status)}` : '';
  const data = await requestJson<{ conditions?: UserCondition[] }>(`/wellness/conditions${qs}`);
  return Array.isArray(data.conditions) ? data.conditions : [];
}

export async function updateCondition(
  conditionId: string,
  payload: { status?: 'active' | 'resolved'; severity?: string | null; notes?: string | null }
): Promise<UserCondition> {
  const data = await requestJson<{ condition: UserCondition }>(
    `/wellness/conditions/${encodeURIComponent(conditionId)}`,
    {
      method: 'PATCH',
      ...jsonBody(payload),
    }
  );
  return data.condition;
}

export async function deleteCondition(conditionId: string): Promise<void> {
  await requestJson(`/wellness/conditions/${encodeURIComponent(conditionId)}`, {
    method: 'DELETE',
  });
}

export async function listMetrics(days = 30, metricType?: string): Promise<HealthMetric[]> {
  const params = new URLSearchParams({ days: String(days) });
  if (metricType) params.set('metric_type', metricType);
  const data = await requestJson<{ metrics?: HealthMetric[] }>(
    `/wellness/metrics?${params.toString()}`
  );
  return Array.isArray(data.metrics) ? data.metrics : [];
}

export async function getMetricTrend(metricType = 'weight', days = 30): Promise<MetricTrend> {
  const params = new URLSearchParams({ metric_type: metricType, days: String(days) });
  return requestJson<MetricTrend>(`/wellness/metrics/trend?${params.toString()}`);
}

export async function updateMetric(
  metricId: string,
  payload: { value?: number; unit?: string; notes?: string }
): Promise<HealthMetric> {
  const data = await requestJson<{ metric: HealthMetric }>(
    `/wellness/metrics/${encodeURIComponent(metricId)}`,
    {
      method: 'PATCH',
      ...jsonBody(payload),
    }
  );
  return data.metric;
}

export async function deleteMetric(metricId: string): Promise<void> {
  await requestJson(`/wellness/metrics/${encodeURIComponent(metricId)}`, {
    method: 'DELETE',
  });
}

export async function getDietPlan(): Promise<DietPlanResponse> {
  const data = await requestJson<{ diet_plan?: DietPlan | null; history?: DietPlan[] }>(
    '/wellness/diet-plan'
  );
  return {
    diet_plan: data.diet_plan ?? null,
    history: Array.isArray(data.history) ? data.history : [],
  };
}

export async function updateDietPlan(
  planId: string,
  payload: { name?: string; is_active?: boolean }
): Promise<DietPlan> {
  const data = await requestJson<{ diet_plan: DietPlan }>(
    `/wellness/diet-plan/${encodeURIComponent(planId)}`,
    {
      method: 'PATCH',
      ...jsonBody(payload),
    }
  );
  return data.diet_plan;
}

export async function deleteDietPlan(planId: string): Promise<void> {
  await requestJson(`/wellness/diet-plan/${encodeURIComponent(planId)}`, {
    method: 'DELETE',
  });
}

export async function listMeals(days = 7): Promise<MealLog[]> {
  const params = new URLSearchParams({ days: String(days) });
  const data = await requestJson<{ meals?: MealLog[] }>(`/wellness/meals?${params.toString()}`);
  return Array.isArray(data.meals) ? data.meals : [];
}

export interface CreateMealPayload {
  meal_name: string;
  meal_type: string;
  ingredients?: string[];
  calories: number;
  protein_g: number;
  carbs_g: number;
  fat_g: number;
  fiber_g: number;
  calculation_id: string;
  source?: string;
}

export interface CreateMealResponse {
  meal: MealLog;
  allergen_warning: MealLog['allergen_warning'];
  deduplicated?: boolean;
}

export async function createMeal(payload: CreateMealPayload): Promise<CreateMealResponse> {
  return requestJson<CreateMealResponse>('/wellness/meals', {
    method: 'POST',
    ...jsonBody({ ...payload, source: payload.source ?? 'manual_ui' }),
  });
}

export async function updateMeal(
  mealId: string,
  payload: {
    meal_name?: string;
    meal_type?: string;
    calories?: number;
    protein_g?: number;
    carbs_g?: number;
    fat_g?: number;
    fiber_g?: number;
  }
): Promise<MealLog> {
  const data = await requestJson<{ meal: MealLog }>(
    `/wellness/meals/${encodeURIComponent(mealId)}`,
    {
      method: 'PATCH',
      ...jsonBody(payload),
    }
  );
  return data.meal;
}

export async function deleteMeal(mealId: string): Promise<void> {
  await requestJson(`/wellness/meals/${encodeURIComponent(mealId)}`, {
    method: 'DELETE',
  });
}

export async function getNutritionSummary(): Promise<NutritionSummary> {
  return requestJson<NutritionSummary>('/wellness/nutrition/summary');
}

export async function listWorkouts(days = 30): Promise<WorkoutSession[]> {
  const params = new URLSearchParams({ days: String(days) });
  const data = await requestJson<{ workouts?: WorkoutSession[] }>(
    `/wellness/workouts?${params.toString()}`
  );
  return Array.isArray(data.workouts) ? data.workouts : [];
}

export async function getWorkoutSummary(days = 30): Promise<WorkoutSummary> {
  const params = new URLSearchParams({ days: String(days) });
  return requestJson<WorkoutSummary>(`/wellness/workouts/summary?${params.toString()}`);
}

export async function updateWorkout(
  workoutId: string,
  payload: {
    activity_type?: string;
    duration_minutes?: number;
    calories_burned?: number;
    distance_km?: number;
    avg_heart_rate?: number;
    notes?: string;
  }
): Promise<WorkoutSession> {
  const data = await requestJson<{ workout: WorkoutSession }>(
    `/wellness/workouts/${encodeURIComponent(workoutId)}`,
    {
      method: 'PATCH',
      ...jsonBody(payload),
    }
  );
  return data.workout;
}

export async function deleteWorkout(workoutId: string): Promise<void> {
  await requestJson(`/wellness/workouts/${encodeURIComponent(workoutId)}`, {
    method: 'DELETE',
  });
}
