import type { EmailPendingActionItem } from './services/email';

export const API_BASE = import.meta.env?.VITE_API_BASE || 'http://localhost:8000';
export const THREAD_STORAGE_KEY = 'amica_thread_id';
export const DISMISSED_BRIEFING_KEY = 'amica_dismissed_briefing';
export const WEIGHT_UNIT_STORAGE_KEY = 'amica_weight_unit';
export const DISTANCE_UNIT_STORAGE_KEY = 'amica_distance_unit';
export const VOICE_AUTO_SEND_STORAGE_KEY = 'amica_voice_auto_send';
export const HEALTH_SUBTAB_STORAGE_KEY = 'amica_health_subtab';

export const MEMORY_CATEGORIES = [
  'preference',
  'lifestyle',
  'wardrobe',
  'health',
  'nutrition',
  'routine',
  'goal',
  'fact',
] as const;

export const VALID_TABS = ['chat', 'tasks', 'calendar', 'email', 'health', 'memory', 'settings'] as const;
export type AppTab = (typeof VALID_TABS)[number];
export type TabId = AppTab;

export const VALID_HEALTH_SUBTABS = ['dashboard', 'nutrition', 'workouts'] as const;
export type HealthSubTab = (typeof VALID_HEALTH_SUBTABS)[number];
export type WeightUnit = 'kg' | 'lbs';
export type DistanceUnit = 'km' | 'mi';
export type VibeId =
  | 'warm'
  | 'tactical'
  | 'calm'
  | 'playful'
  | 'professional'
  | 'analytical';

export const ALLOWED_VIBES: readonly VibeId[] = [
  'warm',
  'tactical',
  'calm',
  'playful',
  'professional',
  'analytical',
];

export interface PersonalityPreset {
  id: VibeId;
  label: string;
  tagline: string;
  description: string;
  sample_response: string;
  icon_key: string;
  is_default: boolean;
}

export interface PersonalityState {
  vibe: VibeId;
  previewScenario: string;
  presets: PersonalityPreset[];
  loading: boolean;
  saving: boolean;
  error: string | null;
  feedback: string | null;
}
export type VoiceRecordingState =
  | 'IDLE'
  | 'REQUESTING_PERMISSION'
  | 'RECORDING'
  | 'FINALIZING'
  | 'TRANSCRIBING'
  | 'ERROR';

export interface ResourceState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  lastFetchedAt: number | null;
}

export interface WellnessProfile {
  id: string;
  user_id: string;
  age: number | null;
  sex: string | null;
  height_cm: number | null;
  activity_level: string | null;
  goal: string | null;
  dietary_preferences: string[];
  allergies: string[];
  water_target_ml: number | null;
  sleep_target_hrs: number | null;
  weekly_workout_days: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ConditionConstraintTags {
  nutrition_flags?: string[];
  fitness_flags?: string[];
  aqi_sensitivity?: string;
  high_risk_clinical?: boolean;
  rules_version?: string | null;
}

export interface UserCondition {
  id: string;
  user_id: string;
  canonical_name: string;
  condition_key: string | null;
  icd10_code: string | null;
  status: 'active' | 'resolved' | string;
  severity: string | null;
  notes: string | null;
  constraint_tags: ConditionConstraintTags;
  medlineplus_summary: string | null;
  medlineplus_url: string | null;
  cached_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface HealthMetric {
  id: string;
  user_id: string;
  metric_type: string;
  value: number;
  unit: string;
  measurement_type: string;
  sleep_start: string | null;
  sleep_end: string | null;
  wake_date: string | null;
  notes: string | null;
  source: string;
  logged_at: string | null;
}

export interface MetricTrendPoint {
  date: string;
  value: number;
  unit: string;
}

export interface MetricTrend {
  metric_type: string;
  timezone: string;
  days: number;
  points: MetricTrendPoint[];
}

export interface DietPlanMeal {
  meal_type?: string;
  meal_name?: string;
  ingredients?: string[];
  calories?: number;
  protein_g?: number;
  carbs_g?: number;
  fat_g?: number;
  fiber_g?: number;
  swaps?: unknown[];
  notes?: string;
}

export interface DietPlan {
  id: string;
  user_id: string;
  name: string;
  goal: string | null;
  target_calories: number | null;
  target_protein_g: number | null;
  target_carbs_g: number | null;
  target_fat_g: number | null;
  meals: DietPlanMeal[];
  is_active: boolean;
  active_from: string | null;
  active_until: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface DietPlanResponse {
  diet_plan: DietPlan | null;
  history: DietPlan[];
}

export interface AllergenConflict {
  ingredient?: string;
  allergen?: string;
  reason?: string;
  [key: string]: unknown;
}

export interface MealLog {
  id: string;
  user_id: string;
  meal_name: string;
  meal_type: string;
  ingredients: string[];
  calories: number;
  protein_g: number;
  carbs_g: number;
  fat_g: number;
  fiber_g: number;
  allergen_warning: AllergenConflict[] | null;
  calculation_id: string | null;
  source: string;
  logged_at: string | null;
}

export interface MacroTotals {
  calories: number;
  protein_g: number;
  carbs_g: number;
  fat_g: number;
  fiber_g: number;
}

export interface MacroTargets {
  plan_id: string;
  plan_name: string;
  calories: number | null;
  protein_g: number | null;
  carbs_g: number | null;
  fat_g: number | null;
}

export interface MacroRemaining {
  calories: number | null;
  protein_g: number | null;
  carbs_g: number | null;
  fat_g: number | null;
}

export interface NutritionSummary {
  date: string;
  timezone: string;
  meal_count: number;
  totals: MacroTotals;
  targets: MacroTargets | null;
  remaining: MacroRemaining | null;
  meals: MealLog[];
}

export interface WorkoutSession {
  id: string;
  user_id: string;
  activity_type: string;
  duration_minutes: number;
  calories_burned: number | null;
  estimated_with_default_weight: boolean;
  avg_heart_rate: number | null;
  max_heart_rate: number | null;
  distance_km: number | null;
  notes: string | null;
  source: string;
  logged_at: string | null;
  ended_at: string | null;
}

export interface WorkoutDailyBucket {
  date: string;
  sessions: number;
  duration_minutes: number;
  calories_burned: number;
}

export interface WorkoutSummary {
  days: number;
  timezone: string;
  session_count: number;
  active_days: number;
  weekly_workout_days_target: number | null;
  total_duration_minutes: number;
  total_calories_burned: number;
  today_duration_minutes: number;
  today_calories_burned: number;
  daily_breakdown: WorkoutDailyBucket[];
  sessions: WorkoutSession[];
}

export interface ContextMetricAgg {
  aggregation: string;
  value?: number;
  today_value?: number;
  unit: string;
  logged_at?: string;
  date?: string;
  wake_date?: string;
  count?: number;
  count_today?: number;
}

export interface WellnessContext {
  date: string;
  timezone: string;
  region: {
    city: string | null;
    country_code: string | null;
    country_name: string | null;
    timezone: string;
    cuisine_region: string;
    unit_system: string;
    location_confidence: string;
  };
  profile: WellnessProfile | null;
  metrics: Record<string, ContextMetricAgg>;
  hydration: {
    today_ml: number;
    target_ml: number;
    target_note: string | null;
  };
  sleep: {
    today_hours: number | null;
    target_hours: number | null;
    latest_quality: number | null;
  };
  nutrition: {
    totals: MacroTotals;
    targets: MacroTargets | null;
    remaining: MacroRemaining | null;
    meal_count: number;
  };
  workouts: {
    today_duration_minutes: number;
    today_calories_burned: number;
    weekly_sessions: number;
    weekly_active_days: number;
    weekly_workout_days_target: number | null;
    weekly_duration_minutes: number;
    weekly_calories_burned: number;
  };
  conditions: {
    active_conditions: UserCondition[];
    condition_names: string[];
    nutrition_flags: string[];
    fitness_flags: string[];
    aqi_sensitivity: string;
    high_risk_clinical: boolean;
    high_risk_conditions: string[];
  };
}

export interface HealthState {
  activeSubTab: HealthSubTab;
  metricTrendType: string;
  metricTrendDays: number;
  metricHistoryDays: number;
  mealHistoryDays: number;
  workoutDays: number;
  weightUnit: WeightUnit;
  distanceUnit: DistanceUnit;
  cacheDirty: boolean;
  context: ResourceState<WellnessContext>;
  conditions: ResourceState<UserCondition[]>;
  metrics: ResourceState<HealthMetric[]>;
  metricTrend: ResourceState<MetricTrend>;
  dietPlan: ResourceState<DietPlanResponse>;
  meals: ResourceState<MealLog[]>;
  nutritionSummary: ResourceState<NutritionSummary>;
  workouts: ResourceState<WorkoutSession[]>;
  workoutSummary: ResourceState<WorkoutSummary>;
}

export interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
}

export interface TaskItem {
  id: string;
  title: string;
  description: string | null;
  due_date: string | null;
  due_time: string | null;
  duration_minutes: string | number | null;
  priority: string | null;
  status: string | null;
  recurrence?: string | null;
  depends_on_ids?: string[];
  tags?: string[];
  source_type?: string | null;
  source_provider?: string | null;
  source_account_id?: string | null;
  source_thread_id?: string | null;
  source_message_id?: string | null;
  source_status?: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface MemoryItem {
  id: string;
  user_id: string;
  category: string;
  key: string;
  content: string;
  source: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface BriefingItem {
  type: 'overdue' | 'upcoming_deadline' | 'overlap' | 'overloaded_day' | string;
  task_id?: string;
  task_ids?: string[];
  title?: string;
  titles?: string[];
  due_date?: string | null;
  due_time?: string | null;
  date?: string | null;
  priority?: string | null;
  status?: string | null;
  day?: string;
  total_minutes?: number;
  threshold_minutes?: number;
  message: string;
}

export interface BriefingData {
  has_briefing: boolean;
  signal_fingerprint: string | null;
  items: BriefingItem[];
  summary: string | null;
  suggestions: string[];
}

export interface StreamErrorState {
  message: string;
  prompt: string;
  requestId: string;
  assistantMsgIndex: number | null;
}

export interface AppState {
  activeTab: TabId;
  threadId: string;
  messages: ChatMessage[];
  isStreaming: boolean;
  historyLoading: boolean;
  streamError: StreamErrorState | null;
  briefing: BriefingData | null;
  briefingLoading: boolean;
  briefingError: string | null;
  briefingEmptyNotice: boolean;
  dismissedBriefingFingerprint: string | null;
  tasksList: TaskItem[];
  tasksLoading: boolean;
  tasksError: string | null;
  scheduleList: TaskItem[];
  scheduleLoading: boolean;
  scheduleError: string | null;
  memoriesList: MemoryItem[];
  memoriesLoading: boolean;
  memoryError: string | null;
  editingMemoryId: string | null;
  editingMemoryContent: string;
  editingMemoryCategory: string;
  memorySavingId: string | null;
  voiceAutoSend: boolean;
  voiceState: VoiceRecordingState;
  voiceError: string | null;
  voiceElapsedSeconds: number;
  personality: PersonalityState;
  threadVibeOverride: VibeId | null;
  briefingDirty: boolean;
  pendingEmailActions: EmailPendingActionItem[];
  health: HealthState;
}

export function generateThreadId(): string {
  return `session-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

export function generateRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function readStorage(key: string): string | null {
  try {
    const val = localStorage.getItem(key);
    return typeof val === 'string' && val.trim() ? val.trim() : null;
  } catch {
    return null;
  }
}

export function isAppTab(value: string): value is AppTab {
  return (VALID_TABS as readonly string[]).includes(value);
}

export function parseTabHash(rawHash: string): AppTab | null {
  const normalized = rawHash.trim().replace(/^#/, '').trim().toLowerCase();
  return isAppTab(normalized) ? normalized : null;
}

export function readTabFromHash(): AppTab {
  if (typeof window === 'undefined') return 'chat';
  return parseTabHash(window.location.hash) ?? 'chat';
}

export function readHealthSubTab(): HealthSubTab {
  const stored = readStorage(HEALTH_SUBTAB_STORAGE_KEY);
  if (stored && (VALID_HEALTH_SUBTABS as readonly string[]).includes(stored)) {
    return stored as HealthSubTab;
  }
  return 'dashboard';
}

export function writeStorage(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage failures in restricted contexts
  }
}

function getOrCreateThreadId(): string {
  const existing = readStorage(THREAD_STORAGE_KEY);
  if (existing) return existing;
  const created = generateThreadId();
  writeStorage(THREAD_STORAGE_KEY, created);
  return created;
}

function createResourceState<T>(): ResourceState<T> {
  return {
    data: null,
    loading: false,
    error: null,
    lastFetchedAt: null,
  };
}

function readWeightUnit(): WeightUnit {
  return readStorage(WEIGHT_UNIT_STORAGE_KEY) === 'lbs' ? 'lbs' : 'kg';
}

function readDistanceUnit(): DistanceUnit {
  return readStorage(DISTANCE_UNIT_STORAGE_KEY) === 'mi' ? 'mi' : 'km';
}

export function setWeightUnit(unit: WeightUnit): void {
  state.health.weightUnit = unit;
  writeStorage(WEIGHT_UNIT_STORAGE_KEY, unit);
}

export function setDistanceUnit(unit: DistanceUnit): void {
  state.health.distanceUnit = unit;
  writeStorage(DISTANCE_UNIT_STORAGE_KEY, unit);
}

function readVoiceAutoSend(): boolean {
  return readStorage(VOICE_AUTO_SEND_STORAGE_KEY) === 'true';
}

export function setVoiceAutoSend(enabled: boolean): void {
  state.voiceAutoSend = enabled;
  writeStorage(VOICE_AUTO_SEND_STORAGE_KEY, enabled ? 'true' : 'false');
}

export function kgToLbs(kg: number): number {
  return Math.round(kg * 2.20462262 * 10) / 10;
}

export function lbsToKg(lbs: number): number {
  return Math.round(lbs * 0.45359237 * 100) / 100;
}

export function kmToMiles(km: number): number {
  return Math.round(km * 0.62137119 * 100) / 100;
}

export function milesToKm(mi: number): number {
  return Math.round(mi * 1.609344 * 1000) / 1000;
}

export const state: AppState = {
  activeTab: readTabFromHash(),
  threadId: getOrCreateThreadId(),
  messages: [],
  isStreaming: false,
  historyLoading: true,
  streamError: null,
  briefing: null,
  briefingLoading: false,
  briefingError: null,
  briefingEmptyNotice: false,
  dismissedBriefingFingerprint: readStorage(DISMISSED_BRIEFING_KEY),
  tasksList: [],
  tasksLoading: false,
  tasksError: null,
  scheduleList: [],
  scheduleLoading: false,
  scheduleError: null,
  memoriesList: [],
  memoriesLoading: false,
  memoryError: null,
  editingMemoryId: null,
  editingMemoryContent: '',
  editingMemoryCategory: 'preference',
  memorySavingId: null,
  voiceAutoSend: readVoiceAutoSend(),
  voiceState: 'IDLE',
  voiceError: null,
  voiceElapsedSeconds: 0,
  personality: {
    vibe: 'warm',
    previewScenario: '',
    presets: [],
    loading: false,
    saving: false,
    error: null,
    feedback: null,
  },
  threadVibeOverride: null,
  briefingDirty: false,
  pendingEmailActions: [],
  health: {
    activeSubTab: readHealthSubTab(),
    metricTrendType: 'weight',
    metricTrendDays: 30,
    metricHistoryDays: 7,
    mealHistoryDays: 7,
    workoutDays: 30,
    weightUnit: readWeightUnit(),
    distanceUnit: readDistanceUnit(),
    cacheDirty: false,
    context: createResourceState<WellnessContext>(),
    conditions: createResourceState<UserCondition[]>(),
    metrics: createResourceState<HealthMetric[]>(),
    metricTrend: createResourceState<MetricTrend>(),
    dietPlan: createResourceState<DietPlanResponse>(),
    meals: createResourceState<MealLog[]>(),
    nutritionSummary: createResourceState<NutritionSummary>(),
    workouts: createResourceState<WorkoutSession[]>(),
    workoutSummary: createResourceState<WorkoutSummary>(),
  },
};

export function isVibeId(value: unknown): value is VibeId {
  return typeof value === 'string' && (ALLOWED_VIBES as readonly string[]).includes(value);
}

export function getEffectiveVibe(): VibeId {
  return state.threadVibeOverride ?? state.personality.vibe;
}

export function getVibeLabel(vibe: VibeId): string {
  const matched = state.personality.presets.find((p) => p.id === vibe);
  if (matched) return matched.label;
  return vibe.charAt(0).toUpperCase() + vibe.slice(1);
}

export function getTimeString(): string {
  return new Date().toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

export function getDateString(): string {
  return new Date().toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
  });
}
