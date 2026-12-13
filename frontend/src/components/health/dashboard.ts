import { clearChildren, createEmptyView, el, isSafeHttpUrl, isValidId, setStaticSvg } from '../../dom';
import { ICONS } from '../../icons';
import {
  deleteCondition,
  deleteMetric,
  normalizeWellnessError,
  updateCondition,
  updateMetric,
  updateWellnessProfile,
} from '../../services/wellness';
import {
  kgToLbs,
  state,
  type HealthMetric,
  type UserCondition,
  type WellnessProfile,
} from '../../state';
import {
  convertMetricValueForDisplay,
  renderMacroDoughnutChart,
  renderMetricTrendChart,
  renderWeeklyBurnChart,
  renderWorkoutHeatmap,
} from './charts';

export interface DashboardCallbacks {
  refreshContext: () => void;
  refreshConditions: () => void;
  refreshMetrics: () => void;
  refreshMetricTrend: () => void;
  refreshWorkoutsSummary: () => void;
}

interface DashboardSlots {
  root: HTMLElement;
  emptyBannerSlot: HTMLElement;
  overviewSlot: HTMLElement;
  trendChartBody: HTMLElement;
  burnChartBody: HTMLElement;
  macroChartBody: HTMLElement;
  heatmapBody: HTMLElement;
  profileSlot: HTMLElement;
  conditionsSlot: HTMLElement;
  metricsSlot: HTMLElement;
}

let slots: DashboardSlots | null = null;
let editingProfile = false;
let profileSaving = false;
let editingMetricId: string | null = null;
let metricSavingId: string | null = null;
let metricActionError: string | null = null;
let conditionBusyId: string | null = null;
let conditionActionError: string | null = null;

export function resetDashboardEdits(): void {
  slots = null;
  editingProfile = false;
  profileSaving = false;
  editingMetricId = null;
  metricSavingId = null;
  metricActionError = null;
  conditionBusyId = null;
  conditionActionError = null;
}

function setFormBusyState(
  form: HTMLFormElement,
  saveBtn: HTMLButtonElement,
  busy: boolean,
  idleLabel: string,
  busyLabel = 'SAVING...'
): void {
  for (const ctrl of form.querySelectorAll<HTMLInputElement | HTMLSelectElement | HTMLButtonElement>(
    'input, select, button'
  )) {
    ctrl.disabled = busy;
  }
  saveBtn.textContent = busy ? busyLabel : idleLabel;
}

function setFormError(errorSlot: HTMLElement, message: string | null): void {
  clearChildren(errorSlot);
  if (message) {
    errorSlot.appendChild(createInlineErrorBanner(message));
  }
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function createInlineErrorBanner(message: string, onRetry?: () => void): HTMLElement {
  const banner = el('div', { className: 'health-inline-error' });
  banner.appendChild(el('span', { text: message }));
  if (onRetry) {
    const btn = el('button', {
      className: 'health-inline-btn',
      text: 'RETRY',
      attrs: { type: 'button' },
    });
    btn.addEventListener('click', onRetry);
    banner.appendChild(btn);
  }
  return banner;
}

function ensureDashboardLayout(container: HTMLElement, cb: DashboardCallbacks): DashboardSlots {
  if (slots && slots.root.parentElement === container) {
    return slots;
  }

  clearChildren(container);
  const root = el('div', { className: 'health-dashboard' });
  const emptyBannerSlot = el('div', { className: 'health-empty-banner-slot' });
  const overviewSlot = el('div', { className: 'health-overview-grid' });

  // Charts section
  const chartsGrid = el('div', { className: 'health-charts-grid' });

  // 1. Metric Trend card
  const trendCard = el('div', { className: 'health-card' });
  const trendHeader = el('div', { className: 'health-card-header' });
  trendHeader.appendChild(el('div', { className: 'health-card-title', text: 'Metric Trend' }));
  const trendControls = el('div', { className: 'health-card-controls' });

  const typeSelect = el('select', {
    className: 'health-select',
    attrs: { 'aria-label': 'Metric type for trend chart' },
  });
  const metricOptions = [
    { value: 'weight', label: 'Weight' },
    { value: 'water_ml', label: 'Hydration' },
    { value: 'sleep_hours', label: 'Sleep' },
    { value: 'steps', label: 'Steps' },
    { value: 'hr_resting', label: 'Resting HR' },
    { value: 'body_fat', label: 'Body Fat' },
    { value: 'energy_score', label: 'Energy' },
  ];
  for (const optDef of metricOptions) {
    const opt = el('option', { text: optDef.label, attrs: { value: optDef.value } });
    if (optDef.value === state.health.metricTrendType) opt.selected = true;
    typeSelect.appendChild(opt);
  }
  typeSelect.addEventListener('change', () => {
    state.health.metricTrendType = typeSelect.value;
    cb.refreshMetricTrend();
  });

  const rangeGroup = el('div', { className: 'health-segmented' });
  for (const d of [30, 90] as const) {
    const btn = el('button', {
      className: `health-seg-btn${state.health.metricTrendDays === d ? ' active' : ''}`,
      text: `${d}d`,
      attrs: { type: 'button', 'data-trend-days': String(d) },
    });
    btn.addEventListener('click', () => {
      if (state.health.metricTrendDays === d) return;
      state.health.metricTrendDays = d;
      for (const b of rangeGroup.querySelectorAll<HTMLButtonElement>('[data-trend-days]')) {
        b.classList.toggle('active', b.dataset.trendDays === String(d));
      }
      cb.refreshMetricTrend();
    });
    rangeGroup.appendChild(btn);
  }

  trendControls.append(typeSelect, rangeGroup);
  trendHeader.appendChild(trendControls);
  const trendChartBody = el('div', { className: 'health-chart-body' });
  trendCard.append(trendHeader, trendChartBody);

  // 2. Weekly Burn Bar Chart card
  const burnCard = el('div', { className: 'health-card' });
  const burnHeader = el('div', { className: 'health-card-header' });
  burnHeader.append(
    el('div', { className: 'health-card-title', text: 'Weekly Calories Burned' }),
    el('span', { className: 'health-card-subtitle', text: 'LAST 7 DAYS' })
  );
  const burnChartBody = el('div', { className: 'health-chart-body' });
  burnCard.append(burnHeader, burnChartBody);

  // 3. Macro Doughnut card
  const macroCard = el('div', { className: 'health-card' });
  const macroHeader = el('div', { className: 'health-card-header' });
  macroHeader.append(
    el('div', { className: 'health-card-title', text: "Today's Macro Share" }),
    el('span', { className: 'health-card-subtitle', text: '4 / 4 / 9 KCAL' })
  );
  const macroChartBody = el('div', { className: 'health-chart-body' });
  macroCard.append(macroHeader, macroChartBody);

  // 4. Workout Duration Heatmap card
  const heatmapCard = el('div', { className: 'health-card' });
  const heatmapHeader = el('div', { className: 'health-card-header' });
  heatmapHeader.append(
    el('div', { className: 'health-card-title', text: '7-Day Workout Duration' }),
    el('span', { className: 'health-card-subtitle', text: 'MINUTES / DAY' })
  );
  const heatmapBody = el('div', { className: 'health-heatmap-wrap' });
  heatmapCard.append(heatmapHeader, heatmapBody);

  chartsGrid.append(trendCard, burnCard, macroCard, heatmapCard);

  // Profile & Conditions row
  const twoCol = el('div', { className: 'health-two-col' });
  const profileSlot = el('div', { className: 'health-card' });
  const conditionsSlot = el('div', { className: 'health-card' });
  twoCol.append(profileSlot, conditionsSlot);

  // Recent Metrics card
  const metricsSlot = el('div', { className: 'health-card' });

  root.append(emptyBannerSlot, overviewSlot, chartsGrid, twoCol, metricsSlot);
  container.appendChild(root);

  slots = {
    root,
    emptyBannerSlot,
    overviewSlot,
    trendChartBody,
    burnChartBody,
    macroChartBody,
    heatmapBody,
    profileSlot,
    conditionsSlot,
    metricsSlot,
  };
  return slots;
}

function renderEmptyBannerIfAllEmpty(slot: HTMLElement): void {
  clearChildren(slot);
  const ctxRes = state.health.context;
  const condRes = state.health.conditions;
  const metricsRes = state.health.metrics;
  const wkRes = state.health.workoutSummary;

  const allSettledNoError =
    !ctxRes.loading &&
    !condRes.loading &&
    !metricsRes.loading &&
    !wkRes.loading &&
    ctxRes.error === null &&
    condRes.error === null &&
    metricsRes.error === null &&
    wkRes.error === null;

  if (!allSettledNoError || !ctxRes.data) return;

  const ctx = ctxRes.data;
  const hasProfile = ctx.profile !== null;
  const hasConditions = (condRes.data?.length ?? 0) > 0;
  const hasMetrics = (metricsRes.data?.length ?? 0) > 0;
  const hasWorkouts = (wkRes.data?.session_count ?? 0) > 0;
  const hasMeals = (ctx.nutrition.meal_count ?? 0) > 0;

  if (!hasProfile && !hasConditions && !hasMetrics && !hasWorkouts && !hasMeals) {
    slot.appendChild(
      createEmptyView(ICONS.emptyHealth, 'Your Health HUD is Ready', [
        'Start by sharing your weight, meals, sleep, hydration, or workouts in Chat.',
        'For example: "Log my weight 70 kg" or "I slept 7.5 hours last night".',
      ])
    );
  }
}

function renderOverviewCards(slot: HTMLElement, cb: DashboardCallbacks): void {
  clearChildren(slot);
  const res = state.health.context;

  if (res.loading && !res.data) {
    for (let i = 0; i < 5; i += 1) {
      const skel = el('div', { className: 'health-stat-card health-stat-card--loading' });
      skel.appendChild(el('div', { className: 'health-stat-label', text: 'SYNCING...' }));
      skel.appendChild(el('div', { className: 'health-stat-value', text: '—' }));
      slot.appendChild(skel);
    }
    return;
  }

  if (res.error && !res.data) {
    const errWrap = el('div', { className: 'health-card health-overview-error' });
    errWrap.appendChild(createInlineErrorBanner(res.error, cb.refreshContext));
    slot.appendChild(errWrap);
    return;
  }

  if (res.error && res.data) {
    const errWrap = el('div', { className: 'health-overview-error' });
    errWrap.appendChild(createInlineErrorBanner(res.error, cb.refreshContext));
    slot.appendChild(errWrap);
  }

  const ctx = res.data;
  if (!ctx) return;

  // 1. Latest Weight
  const weightCard = el('div', { className: 'health-stat-card' });
  const weightMetric = ctx.metrics.weight;
  const rawWeightKg = typeof weightMetric?.value === 'number' ? weightMetric.value : null;
  const displayWeight =
    rawWeightKg !== null
      ? state.health.weightUnit === 'lbs'
        ? `${kgToLbs(rawWeightKg)} lbs`
        : `${rawWeightKg} kg`
      : 'Not logged';
  weightCard.append(
    el('div', { className: 'health-stat-label', text: 'LATEST WEIGHT' }),
    el('div', { className: 'health-stat-value', text: displayWeight }),
    el('div', {
      className: 'health-stat-sub',
      text: weightMetric?.logged_at
        ? `Updated ${formatDateTime(weightMetric.logged_at)}`
        : 'Needed for workout burn estimates',
    })
  );

  // 2. Today's Calorie Balance (Intake vs Target; Workout burn shown separately)
  const calCard = el('div', { className: 'health-stat-card' });
  const intake = ctx.nutrition.totals.calories ?? 0;
  const target = ctx.nutrition.targets?.calories ?? null;
  const remaining = ctx.nutrition.remaining?.calories ?? null;
  const workoutBurn = ctx.workouts.today_calories_burned ?? 0;
  const calValue =
    target !== null && remaining !== null
      ? `${remaining >= 0 ? remaining : `+${Math.abs(remaining)}`} kcal ${remaining >= 0 ? 'left' : 'over'}`
      : `${intake} kcal`;
  const calSub =
    target !== null
      ? `Intake ${intake} / ${target} kcal · Burn ${workoutBurn} kcal`
      : `Intake ${intake} kcal (no plan target) · Burn ${workoutBurn} kcal`;
  calCard.append(
    el('div', { className: 'health-stat-label', text: "TODAY'S CALORIE BALANCE" }),
    el('div', { className: 'health-stat-value', text: calValue }),
    el('div', { className: 'health-stat-sub', text: calSub })
  );

  // 3. Hydration Progress
  const hydroCard = el('div', { className: 'health-stat-card' });
  const hToday = Math.round(ctx.hydration.today_ml ?? 0);
  const hTarget = Math.max(1, ctx.hydration.target_ml ?? 2500);
  const hPct = Math.min(100, Math.round((hToday / hTarget) * 100));
  hydroCard.append(
    el('div', { className: 'health-stat-label', text: 'HYDRATION' }),
    el('div', { className: 'health-stat-value', text: `${hToday} / ${hTarget} ml` })
  );
  const hTrack = el('div', { className: 'health-mini-bar' });
  const hFill = el('div', { className: 'health-mini-bar-fill' });
  hFill.style.width = `${hPct}%`;
  hTrack.appendChild(hFill);
  hydroCard.append(
    hTrack,
    el('div', {
      className: 'health-stat-sub',
      text: ctx.hydration.target_note ?? 'Personalized profile target',
    })
  );

  // 4. Sleep & Recovery (wake_date attributed)
  const sleepCard = el('div', { className: 'health-stat-card' });
  const sleepHrs = ctx.sleep.today_hours;
  const sleepVal = sleepHrs !== null && sleepHrs !== undefined ? `${sleepHrs} hrs` : 'Not logged';
  const recoveryBits: string[] = [];
  if (ctx.sleep.target_hours !== null && ctx.sleep.target_hours !== undefined) {
    recoveryBits.push(`Target ${ctx.sleep.target_hours}h`);
  }
  if (ctx.sleep.latest_quality !== null && ctx.sleep.latest_quality !== undefined) {
    recoveryBits.push(`Quality ${ctx.sleep.latest_quality}/10`);
  }
  const rhr = ctx.metrics.hr_resting?.value;
  if (typeof rhr === 'number') recoveryBits.push(`RHR ${rhr} bpm`);
  const energy = ctx.metrics.energy_score?.value;
  if (typeof energy === 'number') recoveryBits.push(`Energy ${energy}/10`);
  const fatigue = ctx.metrics.fatigue_score?.value;
  if (typeof fatigue === 'number') recoveryBits.push(`Fatigue ${fatigue}/10`);
  const soreness = ctx.metrics.soreness_score?.value;
  if (typeof soreness === 'number') recoveryBits.push(`Soreness ${soreness}/10`);
  sleepCard.append(
    el('div', { className: 'health-stat-label', text: 'SLEEP & RECOVERY (WAKE DATE)' }),
    el('div', { className: 'health-stat-value', text: sleepVal }),
    el('div', {
      className: 'health-stat-sub',
      text: recoveryBits.length > 0 ? recoveryBits.join(' · ') : 'Attributed to wake date',
    })
  );

  // 5. Weekly Active Days
  const wkCard = el('div', { className: 'health-stat-card' });
  const activeDays = ctx.workouts.weekly_active_days ?? 0;
  const targetDays = ctx.workouts.weekly_workout_days_target;
  wkCard.append(
    el('div', { className: 'health-stat-label', text: 'WEEKLY ACTIVE DAYS' }),
    el('div', {
      className: 'health-stat-value',
      text: targetDays !== null && targetDays !== undefined ? `${activeDays} / ${targetDays} days` : `${activeDays} days`,
    }),
    el('div', {
      className: 'health-stat-sub',
      text: `${ctx.workouts.weekly_sessions ?? 0} sessions · ${ctx.workouts.weekly_duration_minutes ?? 0} min (7d)`,
    })
  );

  slot.append(weightCard, calCard, hydroCard, sleepCard, wkCard);
}

function renderProfileCard(slot: HTMLElement, cb: DashboardCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.appendChild(el('div', { className: 'health-card-title', text: 'Health Profile' }));
  if (!editingProfile && !state.health.context.loading) {
    const editBtn = el('button', {
      className: 'health-inline-btn',
      text: state.health.context.data?.profile ? 'EDIT' : 'SET UP',
      attrs: { type: 'button' },
    });
    editBtn.addEventListener('click', () => {
      editingProfile = true;
      renderProfileCard(slot, cb);
    });
    header.appendChild(editBtn);
  }
  slot.appendChild(header);

  const res = state.health.context;
  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading profile...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshContext));
    return;
  }

  const ctx = res.data;
  const profile: WellnessProfile | null = ctx?.profile ?? null;

  if (editingProfile) {
    renderProfileForm(slot, profile, cb);
    return;
  }

  if (ctx && typeof ctx.metrics.weight?.value !== 'number') {
    slot.appendChild(
      el('div', {
        className: 'health-hint-banner',
        text: 'Tip: Log your weight via Chat so workout calorie burn can be estimated accurately.',
      })
    );
  }

  if (!profile) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: 'No health profile saved yet. Click SET UP or tell Amica your age, height, goal, allergies, and targets in Chat.',
      })
    );
    return;
  }

  const grid = el('div', { className: 'health-kv-grid' });
  const fields: Array<[string, string | null]> = [
    ['Age', profile.age !== null ? `${profile.age} yrs` : null],
    ['Sex', profile.sex],
    ['Height', profile.height_cm !== null ? `${profile.height_cm} cm` : null],
    ['Activity', profile.activity_level],
    ['Goal', profile.goal],
    ['Water Target', profile.water_target_ml !== null ? `${profile.water_target_ml} ml` : null],
    ['Sleep Target', profile.sleep_target_hrs !== null ? `${profile.sleep_target_hrs} hrs` : null],
    [
      'Workout Goal',
      profile.weekly_workout_days !== null ? `${profile.weekly_workout_days} days/wk` : null,
    ],
  ];

  let shownCount = 0;
  for (const [label, value] of fields) {
    if (!value) continue;
    shownCount += 1;
    const item = el('div', { className: 'health-kv-item' });
    item.append(
      el('span', { className: 'health-kv-label', text: label }),
      el('span', { className: 'health-kv-val', text: value })
    );
    grid.appendChild(item);
  }

  if (shownCount > 0) {
    slot.appendChild(grid);
  }

  const tagsSection = el('div', { className: 'health-profile-tags' });
  if (profile.dietary_preferences.length > 0) {
    const row = el('div', { className: 'health-tag-row' });
    row.appendChild(el('span', { className: 'health-kv-label', text: 'Preferences:' }));
    for (const p of profile.dietary_preferences) {
      row.appendChild(el('span', { className: 'health-pill', text: p }));
    }
    tagsSection.appendChild(row);
  }
  if (profile.allergies.length > 0) {
    const row = el('div', { className: 'health-tag-row' });
    row.appendChild(el('span', { className: 'health-kv-label', text: 'Allergies:' }));
    for (const a of profile.allergies) {
      row.appendChild(el('span', { className: 'health-pill health-pill--danger', text: a }));
    }
    tagsSection.appendChild(row);
  }
  if (tagsSection.childElementCount > 0) {
    slot.appendChild(tagsSection);
  }

  if (shownCount === 0 && tagsSection.childElementCount === 0) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: 'Profile initialized with no fields yet. Click EDIT to fill in what you want tracked.',
      })
    );
  }
}

function renderProfileForm(
  slot: HTMLElement,
  profile: WellnessProfile | null,
  cb: DashboardCallbacks
): void {
  const form = el('form', { className: 'health-form-grid' });
  const formErrorSlot = el('div', { className: 'health-field--wide' });
  form.appendChild(formErrorSlot);

  const makeInput = (
    label: string,
    name: string,
    type: string,
    value: string,
    placeholder = '',
    step?: string
  ) => {
    const wrap = el('label', { className: 'health-field' });
    wrap.appendChild(el('span', { className: 'health-field-label', text: label }));
    const input = el('input', {
      className: 'health-input',
      attrs: {
        type,
        name,
        placeholder,
        ...(step ? { step } : {}),
      },
    });
    input.value = value;
    input.disabled = profileSaving;
    wrap.appendChild(input);
    return { wrap, input };
  };

  const makeSelect = (
    label: string,
    name: string,
    options: Array<{ value: string; label: string }>,
    current: string
  ) => {
    const wrap = el('label', { className: 'health-field' });
    wrap.appendChild(el('span', { className: 'health-field-label', text: label }));
    const select = el('select', { className: 'health-input', attrs: { name } });
    for (const o of options) {
      const opt = el('option', { text: o.label, attrs: { value: o.value } });
      if (o.value === current) opt.selected = true;
      select.appendChild(opt);
    }
    select.disabled = profileSaving;
    wrap.appendChild(select);
    return { wrap, select };
  };

  const ageF = makeInput('Age (yrs)', 'age', 'number', profile?.age != null ? String(profile.age) : '', '10-120');
  const sexF = makeSelect(
    'Sex',
    'sex',
    [
      { value: '', label: '—' },
      { value: 'female', label: 'Female' },
      { value: 'male', label: 'Male' },
      { value: 'other', label: 'Other' },
    ],
    profile?.sex ?? ''
  );
  const heightF = makeInput(
    'Height (cm)',
    'height_cm',
    'number',
    profile?.height_cm != null ? String(profile.height_cm) : '',
    '50-260',
    '0.1'
  );
  const actF = makeSelect(
    'Activity Level',
    'activity_level',
    [
      { value: '', label: '—' },
      { value: 'sedentary', label: 'Sedentary' },
      { value: 'light', label: 'Light' },
      { value: 'moderate', label: 'Moderate' },
      { value: 'active', label: 'Active' },
      { value: 'very_active', label: 'Very Active' },
    ],
    profile?.activity_level ?? ''
  );
  const goalF = makeSelect(
    'Goal',
    'goal',
    [
      { value: '', label: '—' },
      { value: 'lose', label: 'Lose' },
      { value: 'maintain', label: 'Maintain' },
      { value: 'gain', label: 'Gain' },
    ],
    profile?.goal ?? ''
  );
  const waterF = makeInput(
    'Water Target (ml)',
    'water_target_ml',
    'number',
    profile?.water_target_ml != null ? String(profile.water_target_ml) : '',
    'e.g. 2500'
  );
  const sleepF = makeInput(
    'Sleep Target (hrs)',
    'sleep_target_hrs',
    'number',
    profile?.sleep_target_hrs != null ? String(profile.sleep_target_hrs) : '',
    '3-16',
    '0.5'
  );
  const workoutF = makeInput(
    'Workout Days / Wk',
    'weekly_workout_days',
    'number',
    profile?.weekly_workout_days != null ? String(profile.weekly_workout_days) : '',
    '0-7'
  );
  const prefsF = makeInput(
    'Dietary Preferences (comma-separated)',
    'dietary_preferences',
    'text',
    (profile?.dietary_preferences ?? []).join(', '),
    'vegetarian, high-protein'
  );
  prefsF.wrap.classList.add('health-field--wide');

  const allergyF = makeInput(
    'Allergies (comma-separated)',
    'allergies',
    'text',
    (profile?.allergies ?? []).join(', '),
    'peanuts, shellfish'
  );
  allergyF.wrap.classList.add('health-field--wide');

  form.append(
    ageF.wrap,
    sexF.wrap,
    heightF.wrap,
    actF.wrap,
    goalF.wrap,
    waterF.wrap,
    sleepF.wrap,
    workoutF.wrap,
    prefsF.wrap,
    allergyF.wrap
  );

  const actions = el('div', { className: 'health-form-actions' });
  const saveBtn = el('button', {
    className: 'memory-btn memory-save-btn',
    text: profileSaving ? 'SAVING...' : 'SAVE PROFILE',
    attrs: { type: 'submit' },
  });
  saveBtn.disabled = profileSaving;

  const cancelBtn = el('button', {
    className: 'memory-btn memory-cancel-btn',
    text: 'CANCEL',
    attrs: { type: 'button' },
  });
  cancelBtn.disabled = profileSaving;
  cancelBtn.addEventListener('click', () => {
    editingProfile = false;
    renderProfileCard(slot, cb);
  });

  actions.append(saveBtn, cancelBtn);
  form.appendChild(actions);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (profileSaving) return;

    const parseOptNum = (raw: string, label: string, min: number, max: number, intOnly: boolean): number | undefined => {
      const t = raw.trim();
      if (!t) return undefined;
      const n = Number(t);
      if (!Number.isFinite(n) || n < min || n > max) {
        throw new Error(`${label} must be between ${min} and ${max}.`);
      }
      return intOnly ? Math.round(n) : Math.round(n * 10) / 10;
    };

    let payload;
    try {
      const age = parseOptNum(ageF.input.value, 'Age', 10, 120, true);
      const height_cm = parseOptNum(heightF.input.value, 'Height', 50, 260, false);
      const water_target_ml = parseOptNum(waterF.input.value, 'Water target', 250, 10000, true);
      const sleep_target_hrs = parseOptNum(sleepF.input.value, 'Sleep target', 3, 16, false);
      const weekly_workout_days = parseOptNum(workoutF.input.value, 'Workout days/week', 0, 7, true);
      const dietary_preferences = prefsF.input.value
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      const allergies = allergyF.input.value
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);

      payload = {
        ...(age !== undefined ? { age } : {}),
        ...(sexF.select.value ? { sex: sexF.select.value } : {}),
        ...(height_cm !== undefined ? { height_cm } : {}),
        ...(actF.select.value ? { activity_level: actF.select.value } : {}),
        ...(goalF.select.value ? { goal: goalF.select.value } : {}),
        dietary_preferences,
        allergies,
        ...(water_target_ml !== undefined ? { water_target_ml } : {}),
        ...(sleep_target_hrs !== undefined ? { sleep_target_hrs } : {}),
        ...(weekly_workout_days !== undefined ? { weekly_workout_days } : {}),
      };
    } catch (err) {
      setFormError(formErrorSlot, err instanceof Error ? err.message : 'Invalid profile input.');
      return;
    }

    profileSaving = true;
    setFormError(formErrorSlot, null);
    setFormBusyState(form, saveBtn, true, 'SAVE PROFILE');

    void (async () => {
      try {
        const updated = await updateWellnessProfile(payload);
        if (state.health.context.data) {
          state.health.context.data.profile = updated;
        }
        editingProfile = false;
        cb.refreshContext();
        cb.refreshWorkoutsSummary();
        renderProfileCard(slot, cb);
      } catch (err) {
        setFormError(formErrorSlot, normalizeWellnessError(err));
        setFormBusyState(form, saveBtn, false, 'SAVE PROFILE');
      } finally {
        profileSaving = false;
      }
    })();
  });

  slot.appendChild(form);
}

function renderConditionsCard(slot: HTMLElement, cb: DashboardCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.appendChild(el('div', { className: 'health-card-title', text: 'Health Conditions' }));
  slot.appendChild(header);

  if (conditionActionError) {
    slot.appendChild(createInlineErrorBanner(conditionActionError));
  }

  const condRes = state.health.conditions;
  const ctxActive = state.health.context.data?.conditions?.active_conditions ?? null;

  if (condRes.loading && !condRes.data && !ctxActive) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading conditions...' }));
    return;
  }

  if (condRes.error && !condRes.data && !ctxActive) {
    slot.appendChild(createInlineErrorBanner(condRes.error, cb.refreshConditions));
    return;
  }

  if (condRes.error) {
    slot.appendChild(createInlineErrorBanner(condRes.error, cb.refreshConditions));
  }

  const list: UserCondition[] = condRes.data ?? ctxActive ?? [];
  const active = list.filter((c) => c.status !== 'resolved');
  const resolved = list.filter((c) => c.status === 'resolved');

  if (list.length === 0) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: 'No health conditions recorded. Mention any conditions in Chat so Amica can tailor nutrition & exercise safely.',
      })
    );
    return;
  }

  const renderGroup = (title: string, items: UserCondition[], isResolvedGroup: boolean) => {
    if (items.length === 0) return;
    slot.appendChild(el('div', { className: 'health-sub-label', text: `${title} (${items.length})` }));
    const groupEl = el('div', { className: 'health-list' });
    for (const cond of items) {
      const busy = conditionBusyId === cond.id;
      const item = el('div', {
        className: `health-row-card${isResolvedGroup ? ' health-row-card--muted' : ''}`,
      });
      const info = el('div', { className: 'health-row-info' });

      const top = el('div', { className: 'health-row-top' });
      top.appendChild(el('span', { className: 'health-row-title', text: cond.canonical_name }));
      if (cond.icd10_code) {
        top.appendChild(el('span', { className: 'health-pill', text: cond.icd10_code }));
      }
      if (cond.severity) {
        top.appendChild(el('span', { className: 'health-pill', text: cond.severity }));
      }
      if (cond.constraint_tags?.high_risk_clinical) {
        top.appendChild(
          el('span', { className: 'health-pill health-pill--danger', text: 'HIGH RISK CLINICAL' })
        );
      }
      info.appendChild(top);

      if (cond.notes) {
        info.appendChild(el('div', { className: 'health-row-sub', text: cond.notes }));
      }

      if (cond.medlineplus_url && isSafeHttpUrl(cond.medlineplus_url)) {
        const link = el('a', {
          className: 'health-link',
          text: 'MedlinePlus Reference ↗',
          attrs: {
            href: cond.medlineplus_url,
            target: '_blank',
            rel: 'noopener noreferrer',
          },
        });
        info.appendChild(link);
      }

      const actions = el('div', { className: 'health-row-actions' });
      if (isValidId(cond.id)) {
        const toggleBtn = el('button', {
          className: 'health-inline-btn',
          text: busy ? '...' : isResolvedGroup ? 'REOPEN' : 'RESOLVE',
          attrs: { type: 'button' },
        });
        toggleBtn.disabled = busy;
        toggleBtn.addEventListener('click', () => {
          conditionBusyId = cond.id;
          conditionActionError = null;
          renderConditionsCard(slot, cb);
          void (async () => {
            try {
              const nextStatus = isResolvedGroup ? 'active' : 'resolved';
              const updated = await updateCondition(cond.id, { status: nextStatus });
              if (state.health.conditions.data) {
                state.health.conditions.data = state.health.conditions.data.map((c) =>
                  c.id === cond.id ? updated : c
                );
              }
              cb.refreshConditions();
              cb.refreshContext();
            } catch (err) {
              conditionActionError = normalizeWellnessError(err);
            } finally {
              conditionBusyId = null;
              renderConditionsCard(slot, cb);
            }
          })();
        });

        const delBtn = el('button', {
          className: 'task-action-btn task-delete-btn',
          title: 'Delete condition',
          attrs: { type: 'button', 'aria-label': `Delete ${cond.canonical_name}` },
        });
        setStaticSvg(delBtn, ICONS.trash);
        delBtn.disabled = busy;
        delBtn.addEventListener('click', () => {
          conditionBusyId = cond.id;
          conditionActionError = null;
          renderConditionsCard(slot, cb);
          void (async () => {
            try {
              await deleteCondition(cond.id);
              if (state.health.conditions.data) {
                state.health.conditions.data = state.health.conditions.data.filter(
                  (c) => c.id !== cond.id
                );
              }
              cb.refreshConditions();
              cb.refreshContext();
            } catch (err) {
              conditionActionError = normalizeWellnessError(err);
            } finally {
              conditionBusyId = null;
              renderConditionsCard(slot, cb);
            }
          })();
        });

        actions.append(toggleBtn, delBtn);
      }

      item.append(info, actions);
      groupEl.appendChild(item);
    }
    slot.appendChild(groupEl);
  };

  renderGroup('Active', active, false);
  renderGroup('Resolved', resolved, true);
}

function renderRecentMetricsCard(slot: HTMLElement, cb: DashboardCallbacks): void {
  clearChildren(slot);

  const days = state.health.metricHistoryDays;
  const res = state.health.metrics;
  const header = el('div', { className: 'health-card-header' });
  header.appendChild(
    el('div', { className: 'health-card-title', text: `Recent Metrics (Last ${days} Days)` })
  );

  const controls = el('div', { className: 'health-card-controls' });
  controls.appendChild(
    el('span', {
      className: 'health-card-subtitle',
      text: res.loading && res.data ? 'SYNCING...' : `${res.data?.length ?? 0} ENTRIES`,
    })
  );

  const rangeGroup = el('div', { className: 'health-segmented' });
  for (const d of [7, 30] as const) {
    const btn = el('button', {
      className: `health-seg-btn${days === d ? ' active' : ''}`,
      text: `${d}d`,
      attrs: { type: 'button', 'data-metric-history-days': String(d) },
    });
    btn.addEventListener('click', () => {
      if (state.health.metricHistoryDays === d) return;
      state.health.metricHistoryDays = d;
      editingMetricId = null;
      metricActionError = null;
      cb.refreshMetrics();
      renderRecentMetricsCard(slot, cb);
    });
    rangeGroup.appendChild(btn);
  }
  controls.appendChild(rangeGroup);
  header.appendChild(controls);
  slot.appendChild(header);

  if (metricActionError) {
    slot.appendChild(createInlineErrorBanner(metricActionError));
  }

  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading recent metrics...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshMetrics));
    return;
  }
  if (res.error) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshMetrics));
  }

  const metrics = [...(res.data ?? [])].sort((a, b) =>
    (b.logged_at ?? '').localeCompare(a.logged_at ?? '')
  );

  if (metrics.length === 0) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: `No health metrics logged in the last ${days} days. Tell Amica in Chat to log weight, water, sleep, or steps.`,
      })
    );
    return;
  }

  const list = el('div', { className: 'health-list' });
  for (const m of metrics.slice(0, 30)) {
    list.appendChild(createMetricRow(m, slot, cb));
  }
  slot.appendChild(list);
}

function createMetricRow(
  m: HealthMetric,
  slot: HTMLElement,
  cb: DashboardCallbacks
): HTMLElement {
  const isEditing = editingMetricId === m.id;
  const isSaving = metricSavingId === m.id;
  const conv = convertMetricValueForDisplay(m.metric_type, m.value, m.unit);

  if (isEditing) {
    const row = el('form', { className: 'health-row-card health-row-card--editing' });
    const formErrorSlot = el('div');
    const fields = el('div', { className: 'health-inline-edit-fields' });

    fields.appendChild(
      el('span', { className: 'health-pill', text: m.metric_type.replace(/_/g, ' ') })
    );

    const valInput = el('input', {
      className: 'health-input health-input--compact',
      attrs: { type: 'number', step: '0.01', 'aria-label': `Value in ${conv.unit}` },
    });
    valInput.value = String(conv.value);
    valInput.disabled = isSaving;

    const unitBadge = el('span', { className: 'health-unit-label', text: conv.unit });

    const notesInput = el('input', {
      className: 'health-input health-input--grow',
      attrs: { type: 'text', placeholder: 'Notes (optional)', 'aria-label': 'Metric notes' },
    });
    notesInput.value = m.notes ?? '';
    notesInput.disabled = isSaving;

    fields.append(valInput, unitBadge, notesInput);

    const actions = el('div', { className: 'health-row-actions' });
    const saveBtn = el('button', {
      className: 'memory-btn memory-save-btn',
      text: isSaving ? 'SAVING...' : 'SAVE',
      attrs: { type: 'submit' },
    });
    saveBtn.disabled = isSaving;

    const cancelBtn = el('button', {
      className: 'memory-btn memory-cancel-btn',
      text: 'CANCEL',
      attrs: { type: 'button' },
    });
    cancelBtn.disabled = isSaving;
    cancelBtn.addEventListener('click', () => {
      editingMetricId = null;
      metricActionError = null;
      renderRecentMetricsCard(slot, cb);
    });

    actions.append(saveBtn, cancelBtn);
    row.append(formErrorSlot, fields, actions);

    row.addEventListener('submit', (e) => {
      e.preventDefault();
      if (metricSavingId === m.id || !isValidId(m.id)) return;
      const numVal = Number(valInput.value);
      if (!Number.isFinite(numVal) || numVal <= 0) {
        setFormError(formErrorSlot, 'Metric value must be a positive number.');
        return;
      }

      metricSavingId = m.id;
      setFormError(formErrorSlot, null);
      setFormBusyState(row, saveBtn, true, 'SAVE');

      void (async () => {
        try {
          const updated = await updateMetric(m.id, {
            value: numVal,
            unit: conv.unit,
            notes: notesInput.value.trim(),
          });
          if (state.health.metrics.data) {
            state.health.metrics.data = state.health.metrics.data.map((x) =>
              x.id === m.id ? updated : x
            );
          }
          editingMetricId = null;
          cb.refreshMetrics();
          cb.refreshMetricTrend();
          cb.refreshContext();
          renderRecentMetricsCard(slot, cb);
        } catch (err) {
          setFormError(formErrorSlot, normalizeWellnessError(err));
          setFormBusyState(row, saveBtn, false, 'SAVE');
        } finally {
          metricSavingId = null;
        }
      })();
    });

    return row;
  }

  const row = el('div', { className: 'health-row-card' });
  const info = el('div', { className: 'health-row-info' });
  const top = el('div', { className: 'health-row-top' });
  top.append(
    el('span', { className: 'health-row-title', text: `${conv.value} ${conv.unit}` }),
    el('span', { className: 'health-pill', text: m.metric_type.replace(/_/g, ' ') }),
    el('span', { className: 'health-row-time', text: formatDateTime(m.logged_at) })
  );
  if (m.wake_date) {
    top.appendChild(el('span', { className: 'health-pill', text: `wake ${m.wake_date}` }));
  }
  info.appendChild(top);
  if (m.notes) {
    info.appendChild(el('div', { className: 'health-row-sub', text: m.notes }));
  }

  const actions = el('div', { className: 'health-row-actions' });
  if (isValidId(m.id)) {
    const editBtn = el('button', {
      className: 'task-action-btn memory-edit-btn',
      title: 'Edit metric',
      attrs: { type: 'button', 'aria-label': 'Edit metric' },
    });
    setStaticSvg(editBtn, ICONS.edit);
    editBtn.disabled = isSaving;
    editBtn.addEventListener('click', () => {
      editingMetricId = m.id;
      metricActionError = null;
      renderRecentMetricsCard(slot, cb);
    });

    const delBtn = el('button', {
      className: 'task-action-btn task-delete-btn',
      title: 'Delete metric',
      attrs: { type: 'button', 'aria-label': 'Delete metric' },
    });
    setStaticSvg(delBtn, ICONS.trash);
    delBtn.disabled = isSaving;
    delBtn.addEventListener('click', () => {
      metricSavingId = m.id;
      metricActionError = null;
      renderRecentMetricsCard(slot, cb);
      void (async () => {
        try {
          await deleteMetric(m.id);
          if (state.health.metrics.data) {
            state.health.metrics.data = state.health.metrics.data.filter((x) => x.id !== m.id);
          }
          cb.refreshMetrics();
          cb.refreshMetricTrend();
          cb.refreshContext();
        } catch (err) {
          metricActionError = normalizeWellnessError(err);
        } finally {
          metricSavingId = null;
          renderRecentMetricsCard(slot, cb);
        }
      })();
    });

    actions.append(editBtn, delBtn);
  }

  row.append(info, actions);
  return row;
}

export function renderDashboardSubTab(
  container: HTMLElement,
  changedSection: string | undefined,
  cb: DashboardCallbacks
): void {
  const s = ensureDashboardLayout(container, cb);

  const renderAll = !changedSection;
  const anchorDate = state.health.context.data?.date;

  if (renderAll || changedSection === 'context') {
    renderOverviewCards(s.overviewSlot, cb);
    renderMacroDoughnutChart(
      s.macroChartBody,
      state.health.context.data?.nutrition.totals,
      state.health.context.loading,
      state.health.context.error,
      cb.refreshContext
    );
    if (!editingProfile || renderAll) {
      renderProfileCard(s.profileSlot, cb);
    }
    if (!state.health.conditions.data) {
      renderConditionsCard(s.conditionsSlot, cb);
    }
  }

  if (renderAll || changedSection === 'conditions') {
    renderConditionsCard(s.conditionsSlot, cb);
  }

  if (renderAll || changedSection === 'metricTrend') {
    renderMetricTrendChart(s.trendChartBody, state.health.metricTrend, cb.refreshMetricTrend);
  }

  if (renderAll || changedSection === 'workoutSummary') {
    renderWeeklyBurnChart(
      s.burnChartBody,
      state.health.workoutSummary,
      anchorDate,
      cb.refreshWorkoutsSummary
    );
    renderWorkoutHeatmap(
      s.heatmapBody,
      state.health.workoutSummary.data,
      7,
      anchorDate,
      'dashboard-workout-duration'
    );
  }

  if (renderAll || changedSection === 'metrics') {
    if (!editingMetricId || renderAll) {
      renderRecentMetricsCard(s.metricsSlot, cb);
    }
  }

  renderEmptyBannerIfAllEmpty(s.emptyBannerSlot);
}
