import { destroyAllCharts } from '../components/health/charts';
import { renderDashboardSubTab, resetDashboardEdits } from '../components/health/dashboard';
import { renderNutritionSubTab, resetNutritionState } from '../components/health/nutrition';
import { renderWorkoutsSubTab, resetWorkoutsEdits } from '../components/health/workouts';
import { clearChildren, createPanelHeader, el } from '../dom';
import {
  getDietPlan,
  getMetricTrend,
  getNutritionSummary,
  getWellnessContext,
  getWorkoutSummary,
  listConditions,
  listMeals,
  listMetrics,
  listWorkouts,
  normalizeWellnessError,
} from '../services/wellness';
import {
  HEALTH_SUBTAB_STORAGE_KEY,
  setDistanceUnit,
  setWeightUnit,
  state,
  writeStorage,
  type HealthSubTab,
  type ResourceState,
} from '../state';

let panelEl: HTMLElement | null = null;
let subTabNavEl: HTMLElement | null = null;
let subTabContentEl: HTMLElement | null = null;
let headerMetaEl: HTMLElement | null = null;
let unitToggleWrapEl: HTMLElement | null = null;

type HealthResourceKey =
  | 'context'
  | 'conditions'
  | 'metrics'
  | 'metricTrend'
  | 'dietPlan'
  | 'meals'
  | 'nutritionSummary'
  | 'workouts'
  | 'workoutSummary';

const requestSeq = new Map<string, number>();
const inFlightRequests = new Map<string, Promise<void>>();

function runGuardedFetch<T>(
  resourceKey: HealthResourceKey,
  coalesceKey: string,
  resource: ResourceState<T>,
  fetcher: () => Promise<T>,
  onSettled: () => void
): Promise<void> {
  const existing = inFlightRequests.get(coalesceKey);
  if (existing) {
    return existing;
  }

  const nextSeq = (requestSeq.get(resourceKey) ?? 0) + 1;
  requestSeq.set(resourceKey, nextSeq);

  resource.loading = true;
  resource.error = null;

  const task = (async () => {
    try {
      const data = await fetcher();
      if (requestSeq.get(resourceKey) !== nextSeq) return;
      resource.data = data;
      resource.error = null;
      resource.lastFetchedAt = Date.now();
    } catch (err) {
      if (requestSeq.get(resourceKey) !== nextSeq) return;
      resource.error = normalizeWellnessError(err);
    } finally {
      if (requestSeq.get(resourceKey) === nextSeq) {
        resource.loading = false;
        inFlightRequests.delete(coalesceKey);
        onSettled();
      } else {
        inFlightRequests.delete(coalesceKey);
      }
    }
  })();

  inFlightRequests.set(coalesceKey, task);
  return task;
}

export function markHealthCacheDirty(): void {
  state.health.cacheDirty = true;
}

export function fetchContext(onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'context',
    'context',
    state.health.context,
    getWellnessContext,
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'dashboard') {
        renderActiveSubTab('context');
      }
    }
  );
}

export function fetchConditions(onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'conditions',
    'conditions',
    state.health.conditions,
    () => listConditions(),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'dashboard') {
        renderActiveSubTab('conditions');
      }
    }
  );
}

export function fetchMetrics(onSettled?: () => void): Promise<void> {
  const days = state.health.metricHistoryDays;
  return runGuardedFetch(
    'metrics',
    `metrics:${days}`,
    state.health.metrics,
    () => listMetrics(days),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'dashboard') {
        renderActiveSubTab('metrics');
      }
    }
  );
}

export function fetchMetricTrend(onSettled?: () => void): Promise<void> {
  const metricType = state.health.metricTrendType;
  const days = state.health.metricTrendDays;
  return runGuardedFetch(
    'metricTrend',
    `metricTrend:${metricType}:${days}`,
    state.health.metricTrend,
    () => getMetricTrend(metricType, days),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'dashboard') {
        renderActiveSubTab('metricTrend');
      }
    }
  );
}

export function fetchDashboardWorkoutSummary(onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'workoutSummary',
    'workoutSummary:7',
    state.health.workoutSummary,
    () => getWorkoutSummary(7),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'dashboard') {
        renderActiveSubTab('workoutSummary');
      }
    }
  );
}

export function fetchDietPlan(onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'dietPlan',
    'dietPlan',
    state.health.dietPlan,
    getDietPlan,
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'nutrition') {
        renderActiveSubTab('dietPlan');
      }
    }
  );
}

export function fetchNutritionSummary(onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'nutritionSummary',
    'nutritionSummary',
    state.health.nutritionSummary,
    getNutritionSummary,
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'nutrition') {
        renderActiveSubTab('nutritionSummary');
      }
    }
  );
}

export function fetchMeals(onSettled?: () => void): Promise<void> {
  const days = state.health.mealHistoryDays;
  return runGuardedFetch(
    'meals',
    `meals:${days}`,
    state.health.meals,
    () => listMeals(days),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'nutrition') {
        renderActiveSubTab('meals');
      }
    }
  );
}

export function fetchWorkoutSummary(days = state.health.workoutDays, onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'workoutSummary',
    `workoutSummary:${days}`,
    state.health.workoutSummary,
    () => getWorkoutSummary(days),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'workouts') {
        renderActiveSubTab('workoutSummary');
      }
    }
  );
}

export function fetchWorkouts(days = state.health.workoutDays, onSettled?: () => void): Promise<void> {
  return runGuardedFetch(
    'workouts',
    `workouts:${days}`,
    state.health.workouts,
    () => listWorkouts(days),
    () => {
      onSettled?.();
      if (!onSettled && state.health.activeSubTab === 'workouts') {
        renderActiveSubTab('workouts');
      }
    }
  );
}

function updateHeaderControls(): void {
  if (headerMetaEl) {
    const labelMap: Record<HealthSubTab, string> = {
      dashboard: 'OVERVIEW',
      nutrition: 'NUTRITION',
      workouts: 'WORKOUTS',
    };
    const dateStr = state.health.context.data?.date;
    headerMetaEl.textContent = dateStr
      ? `${labelMap[state.health.activeSubTab]} · ${dateStr}`
      : labelMap[state.health.activeSubTab];
  }

  if (subTabNavEl) {
    for (const btn of subTabNavEl.querySelectorAll<HTMLButtonElement>('[data-subtab]')) {
      const isCurrent = btn.dataset.subtab === state.health.activeSubTab;
      btn.classList.toggle('active', isCurrent);
      btn.setAttribute('aria-selected', String(isCurrent));
    }
  }

  if (unitToggleWrapEl) {
    const wBtns = unitToggleWrapEl.querySelectorAll<HTMLButtonElement>('[data-weight-unit]');
    wBtns.forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.weightUnit === state.health.weightUnit);
    });
    const dBtns = unitToggleWrapEl.querySelectorAll<HTMLButtonElement>('[data-distance-unit]');
    dBtns.forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.distanceUnit === state.health.distanceUnit);
    });
  }
}

export function renderActiveSubTab(changedSection?: HealthResourceKey): void {
  if (!subTabContentEl) return;
  updateHeaderControls();

  const tab = state.health.activeSubTab;
  if (tab === 'dashboard') {
    renderDashboardSubTab(subTabContentEl, changedSection, {
      refreshContext: () => void fetchContext(),
      refreshConditions: () => void fetchConditions(),
      refreshMetrics: () => void fetchMetrics(),
      refreshMetricTrend: () => void fetchMetricTrend(),
      refreshWorkoutsSummary: () => void fetchDashboardWorkoutSummary(),
    });
  } else if (tab === 'nutrition') {
    renderNutritionSubTab(subTabContentEl, changedSection, {
      refreshDietPlan: () => void fetchDietPlan(),
      refreshNutritionSummary: () => void fetchNutritionSummary(),
      refreshMeals: () => void fetchMeals(),
      refreshAfterMealMutation: () => {
        void Promise.allSettled([
          fetchNutritionSummary(),
          fetchMeals(),
          fetchContext(() => {}),
        ]);
      },
      refreshAfterPlanMutation: () => {
        void Promise.allSettled([fetchDietPlan(), fetchNutritionSummary()]);
      },
    });
  } else {
    renderWorkoutsSubTab(subTabContentEl, changedSection, {
      refreshWorkoutSummary: () => void fetchWorkoutSummary(state.health.workoutDays),
      refreshWorkouts: () => void fetchWorkouts(state.health.workoutDays),
      refreshAfterWorkoutMutation: () => {
        void Promise.allSettled([
          fetchWorkouts(state.health.workoutDays),
          fetchWorkoutSummary(state.health.workoutDays),
          fetchContext(() => {}),
        ]);
      },
    });
  }
}

export function refreshActiveSubTab(): Promise<void> {
  const tab = state.health.activeSubTab;
  state.health.cacheDirty = false;

  if (tab === 'dashboard') {
    return Promise.allSettled([
      fetchContext(),
      fetchConditions(),
      fetchMetricTrend(),
      fetchMetrics(),
      fetchDashboardWorkoutSummary(),
    ]).then(() => undefined);
  }

  if (tab === 'nutrition') {
    return Promise.allSettled([
      fetchDietPlan(),
      fetchNutritionSummary(),
      fetchMeals(),
    ]).then(() => undefined);
  }

  return Promise.allSettled([
    fetchWorkoutSummary(state.health.workoutDays),
    fetchWorkouts(state.health.workoutDays),
  ]).then(() => undefined);
}

export function switchHealthSubTab(subTab: HealthSubTab): void {
  if (state.health.activeSubTab === subTab && subTabContentEl?.childElementCount) {
    return;
  }
  destroyAllCharts();
  resetDashboardEdits();
  resetNutritionState();
  resetWorkoutsEdits();
  state.health.activeSubTab = subTab;
  writeStorage(HEALTH_SUBTAB_STORAGE_KEY, subTab);
  if (subTabContentEl) {
    clearChildren(subTabContentEl);
  }
  renderActiveSubTab();
  void refreshActiveSubTab();
}

export function openHealthPanel(): void {
  if (!panelEl) return;
  if (state.health.cacheDirty) {
    state.health.cacheDirty = false;
  }
  renderActiveSubTab();
  void refreshActiveSubTab();
}

export function leaveHealthPanel(): void {
  destroyAllCharts();
}

export function initHealthPanel(container: HTMLElement): void {
  panelEl = container;
  clearChildren(panelEl);

  const header = createPanelHeader('Health & Fitness', 'OVERVIEW');
  headerMetaEl = header.querySelector('.panel-header-meta');

  const toolbar = el('div', { className: 'health-toolbar' });

  subTabNavEl = el('div', {
    className: 'health-subtabs',
    attrs: { role: 'tablist', 'aria-label': 'Health & Fitness Sections' },
  });
  const tabs: Array<{ id: HealthSubTab; label: string }> = [
    { id: 'dashboard', label: 'Dashboard' },
    { id: 'nutrition', label: 'Nutrition' },
    { id: 'workouts', label: 'Workouts' },
  ];
  for (const t of tabs) {
    const btn = el('button', {
      className: `health-subtab-btn${state.health.activeSubTab === t.id ? ' active' : ''}`,
      text: t.label,
      attrs: {
        type: 'button',
        role: 'tab',
        'data-subtab': t.id,
        'aria-selected': String(state.health.activeSubTab === t.id),
      },
    });
    btn.addEventListener('click', () => switchHealthSubTab(t.id));
    subTabNavEl.appendChild(btn);
  }

  unitToggleWrapEl = el('div', { className: 'health-unit-toggles' });

  const weightGroup = el('div', { className: 'health-segmented', attrs: { 'aria-label': 'Weight unit' } });
  for (const u of ['kg', 'lbs'] as const) {
    const btn = el('button', {
      className: `health-seg-btn${state.health.weightUnit === u ? ' active' : ''}`,
      text: u,
      attrs: { type: 'button', 'data-weight-unit': u },
    });
    btn.addEventListener('click', () => {
      if (state.health.weightUnit === u) return;
      setWeightUnit(u);
      renderActiveSubTab();
    });
    weightGroup.appendChild(btn);
  }

  const distGroup = el('div', { className: 'health-segmented', attrs: { 'aria-label': 'Distance unit' } });
  for (const u of ['km', 'mi'] as const) {
    const btn = el('button', {
      className: `health-seg-btn${state.health.distanceUnit === u ? ' active' : ''}`,
      text: u,
      attrs: { type: 'button', 'data-distance-unit': u },
    });
    btn.addEventListener('click', () => {
      if (state.health.distanceUnit === u) return;
      setDistanceUnit(u);
      renderActiveSubTab();
    });
    distGroup.appendChild(btn);
  }

  const refreshBtn = el('button', {
    className: 'health-inline-btn',
    text: 'REFRESH',
    attrs: { type: 'button', title: 'Refresh active section' },
  });
  refreshBtn.addEventListener('click', () => {
    void refreshActiveSubTab();
  });

  unitToggleWrapEl.append(weightGroup, distGroup, refreshBtn);
  toolbar.append(subTabNavEl, unitToggleWrapEl);

  subTabContentEl = el('div', { className: 'panel-content health-panel-content' });
  panelEl.append(header, toolbar, subTabContentEl);
}
