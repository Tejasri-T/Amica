import { clearChildren, createEmptyView, el, isValidId, setStaticSvg } from '../../dom';
import { ICONS } from '../../icons';
import {
  deleteWorkout,
  normalizeWellnessError,
  updateWorkout,
} from '../../services/wellness';
import {
  kmToMiles,
  milesToKm,
  state,
  type WorkoutSession,
} from '../../state';
import { destroyChart, renderWorkoutHeatmap } from './charts';

export interface WorkoutsCallbacks {
  refreshWorkoutSummary: () => void;
  refreshWorkouts: () => void;
  refreshAfterWorkoutMutation: () => void;
}

interface WorkoutsSlots {
  root: HTMLElement;
  emptyBannerSlot: HTMLElement;
  statsSlot: HTMLElement;
  heatmapCard: HTMLElement;
  heatmapBody: HTMLElement;
  historySlot: HTMLElement;
}

let slots: WorkoutsSlots | null = null;
let editingWorkoutId: string | null = null;
let workoutSavingId: string | null = null;
let workoutActionError: string | null = null;

export function resetWorkoutsEdits(): void {
  slots = null;
  editingWorkoutId = null;
  workoutSavingId = null;
  workoutActionError = null;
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

function ensureWorkoutsLayout(container: HTMLElement, cb: WorkoutsCallbacks): WorkoutsSlots {
  if (slots && slots.root.parentElement === container) {
    return slots;
  }
  clearChildren(container);

  const root = el('div', { className: 'health-workouts' });

  const topControls = el('div', { className: 'health-workouts-topbar' });
  topControls.appendChild(el('div', { className: 'health-card-title', text: 'Activity Window' }));
  const rangeGroup = el('div', { className: 'health-segmented' });
  for (const d of [7, 30] as const) {
    const btn = el('button', {
      className: `health-seg-btn${state.health.workoutDays === d ? ' active' : ''}`,
      text: `${d}d`,
      attrs: { type: 'button', 'data-wk-days': String(d) },
    });
    btn.addEventListener('click', () => {
      if (state.health.workoutDays === d) return;
      state.health.workoutDays = d;
      for (const b of rangeGroup.querySelectorAll<HTMLButtonElement>('[data-wk-days]')) {
        b.classList.toggle('active', b.dataset.wkDays === String(d));
      }
      cb.refreshWorkoutSummary();
      cb.refreshWorkouts();
    });
    rangeGroup.appendChild(btn);
  }
  topControls.appendChild(rangeGroup);

  const emptyBannerSlot = el('div', { className: 'health-empty-banner-slot' });
  const statsSlot = el('div', { className: 'health-overview-grid health-overview-grid--4' });

  const heatmapCard = el('div', { className: 'health-card' });
  const heatmapHeader = el('div', { className: 'health-card-header' });
  heatmapHeader.append(
    el('div', { className: 'health-card-title', text: 'Workout Volume Heatmap' }),
    el('span', { className: 'health-card-subtitle', text: 'INTENSITY BY DAILY MINUTES' })
  );
  const heatmapBody = el('div', { className: 'health-heatmap-wrap' });
  heatmapCard.append(heatmapHeader, heatmapBody);

  const historySlot = el('div', { className: 'health-card' });

  root.append(topControls, emptyBannerSlot, statsSlot, heatmapCard, historySlot);
  container.appendChild(root);

  slots = { root, emptyBannerSlot, statsSlot, heatmapCard, heatmapBody, historySlot };
  return slots;
}

function renderEmptyStateIfApplicable(slot: HTMLElement): void {
  clearChildren(slot);
  const sumRes = state.health.workoutSummary;
  const listRes = state.health.workouts;

  const allReady =
    !sumRes.loading &&
    !listRes.loading &&
    sumRes.error === null &&
    listRes.error === null;

  if (!allReady) return;

  const hasSessions =
    (sumRes.data?.session_count ?? 0) > 0 || (listRes.data?.length ?? 0) > 0;
  if (!hasSessions) {
    slot.appendChild(
      createEmptyView(ICONS.emptyHealth, 'No Workouts Logged Yet', [
        'Tell Amica about your runs, lifts, yoga, or walks in Chat.',
        'For example: "I ran 5 km in 30 minutes today" or "Logged 45 min strength training".',
      ])
    );
  }
}

function renderStatsAndHeatmap(
  statsSlot: HTMLElement,
  heatmapBody: HTMLElement,
  cb: WorkoutsCallbacks
): void {
  clearChildren(statsSlot);
  const res = state.health.workoutSummary;
  const days = state.health.workoutDays;

  if (res.loading && !res.data) {
    for (let i = 0; i < 4; i += 1) {
      const skel = el('div', { className: 'health-stat-card health-stat-card--loading' });
      skel.append(
        el('div', { className: 'health-stat-label', text: 'SYNCING...' }),
        el('div', { className: 'health-stat-value', text: '—' })
      );
      statsSlot.appendChild(skel);
    }
    destroyChart('workouts-workout-duration');
    clearChildren(heatmapBody);
    heatmapBody.appendChild(el('div', { className: 'health-muted-text', text: 'Loading heatmap...' }));
    return;
  }

  if (res.error && !res.data) {
    const errWrap = el('div', { className: 'health-card health-overview-error' });
    errWrap.appendChild(createInlineErrorBanner(res.error, cb.refreshWorkoutSummary));
    statsSlot.appendChild(errWrap);
    destroyChart('workouts-workout-duration');
    clearChildren(heatmapBody);
    heatmapBody.appendChild(createInlineErrorBanner(res.error, cb.refreshWorkoutSummary));
    return;
  }

  if (res.error) {
    const errWrap = el('div', { className: 'health-overview-error' });
    errWrap.appendChild(createInlineErrorBanner(res.error, cb.refreshWorkoutSummary));
    statsSlot.appendChild(errWrap);
  }

  const summary = res.data;
  if (!summary) return;

  const sessionsCard = el('div', { className: 'health-stat-card' });
  sessionsCard.append(
    el('div', { className: 'health-stat-label', text: `SESSIONS (${days}D)` }),
    el('div', { className: 'health-stat-value', text: String(summary.session_count) }),
    el('div', { className: 'health-stat-sub', text: `Last ${days} days` })
  );

  // Strictly show active_days in the selected window (7d or 30d).
  // Weekly target is only compared against weekly_active_days from /wellness/context.
  const activeCard = el('div', { className: 'health-stat-card' });
  const weeklyCtx = state.health.context.data?.workouts;
  const weeklyTarget =
    weeklyCtx?.weekly_workout_days_target ?? summary.weekly_workout_days_target;
  const activeSub =
    weeklyCtx && weeklyTarget !== null && weeklyTarget !== undefined
      ? `This week: ${weeklyCtx.weekly_active_days} / ${weeklyTarget} target days`
      : weeklyTarget !== null && weeklyTarget !== undefined
        ? `Weekly goal: ${weeklyTarget} days/wk`
        : `Active days in ${days}d window`;
  activeCard.append(
    el('div', { className: 'health-stat-label', text: `ACTIVE DAYS (${days}D)` }),
    el('div', { className: 'health-stat-value', text: `${summary.active_days} / ${days} days` }),
    el('div', { className: 'health-stat-sub', text: activeSub })
  );

  const durCard = el('div', { className: 'health-stat-card' });
  durCard.append(
    el('div', { className: 'health-stat-label', text: `TOTAL DURATION (${days}D)` }),
    el('div', { className: 'health-stat-value', text: `${summary.total_duration_minutes} min` }),
    el('div', {
      className: 'health-stat-sub',
      text: `Today: ${summary.today_duration_minutes} min`,
    })
  );

  const burnCard = el('div', { className: 'health-stat-card' });
  burnCard.append(
    el('div', { className: 'health-stat-label', text: `CALORIES BURNED (${days}D)` }),
    el('div', { className: 'health-stat-value', text: `${summary.total_calories_burned} kcal` }),
    el('div', {
      className: 'health-stat-sub',
      text: `Today: ${summary.today_calories_burned} kcal`,
    })
  );

  statsSlot.append(sessionsCard, activeCard, durCard, burnCard);

  const anchorDate = state.health.context.data?.date;
  renderWorkoutHeatmap(heatmapBody, summary, days, anchorDate, 'workouts-workout-duration');
}

function renderWorkoutHistory(slot: HTMLElement, cb: WorkoutsCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.append(
    el('div', {
      className: 'health-card-title',
      text: `Workout History (Last ${state.health.workoutDays} Days)`,
    }),
    el('span', {
      className: 'health-card-subtitle',
      text: `${state.health.workouts.data?.length ?? 0} SESSIONS`,
    })
  );
  slot.appendChild(header);

  if (workoutActionError) {
    slot.appendChild(createInlineErrorBanner(workoutActionError));
  }

  const res = state.health.workouts;
  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading workouts...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshWorkouts));
    return;
  }
  if (res.error) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshWorkouts));
  }

  const workouts = [...(res.data ?? [])].sort((a, b) =>
    (b.logged_at ?? '').localeCompare(a.logged_at ?? '')
  );

  if (workouts.length === 0) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: `No workouts recorded in the last ${state.health.workoutDays} days.`,
      })
    );
    return;
  }

  const list = el('div', { className: 'health-list' });
  for (const w of workouts) {
    list.appendChild(createWorkoutRow(w, slot, cb));
  }
  slot.appendChild(list);
}

function createWorkoutRow(
  w: WorkoutSession,
  slot: HTMLElement,
  cb: WorkoutsCallbacks
): HTMLElement {
  const isEditing = editingWorkoutId === w.id;
  const isSaving = workoutSavingId === w.id;
  const distUnit = state.health.distanceUnit;
  const displayDist =
    w.distance_km !== null && w.distance_km !== undefined
      ? distUnit === 'mi'
        ? kmToMiles(w.distance_km)
        : w.distance_km
      : null;

  if (isEditing) {
    const form = el('form', { className: 'health-row-card health-row-card--editing' });
    const formErrorSlot = el('div');
    const fields = el('div', { className: 'health-inline-edit-fields' });

    const makeField = (
      label: string,
      type: string,
      value: string,
      step?: string,
      grow = false
    ) => {
      const wrap = el('label', { className: 'health-compact-field' });
      wrap.appendChild(el('span', { className: 'health-field-label', text: label }));
      const input = el('input', {
        className: `health-input${grow ? ' health-input--grow' : ' health-input--compact'}`,
        attrs: { type, ...(step ? { step } : {}) },
      });
      input.value = value;
      input.disabled = isSaving;
      wrap.appendChild(input);
      return { wrap, input };
    };

    const actIn = makeField('Activity', 'text', w.activity_type, undefined, true);
    const durIn = makeField('Min', 'number', String(w.duration_minutes), '1');
    const calIn = makeField(
      'kcal',
      'number',
      w.calories_burned !== null && w.calories_burned !== undefined ? String(w.calories_burned) : '',
      '1'
    );
    const distIn = makeField(
      `Dist (${distUnit})`,
      'number',
      displayDist !== null ? String(displayDist) : '',
      '0.01'
    );
    const hrIn = makeField(
      'Avg HR',
      'number',
      w.avg_heart_rate !== null && w.avg_heart_rate !== undefined ? String(w.avg_heart_rate) : '',
      '1'
    );
    const notesIn = makeField('Notes', 'text', w.notes ?? '', undefined, true);

    fields.append(actIn.wrap, durIn.wrap, calIn.wrap, distIn.wrap, hrIn.wrap, notesIn.wrap);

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
      editingWorkoutId = null;
      workoutActionError = null;
      renderWorkoutHistory(slot, cb);
    });

    actions.append(saveBtn, cancelBtn);
    form.append(formErrorSlot, fields, actions);

    form.addEventListener('submit', (e) => {
      e.preventDefault();
      if (workoutSavingId === w.id || !isValidId(w.id)) return;

      const activity = actIn.input.value.trim();
      const dur = Number(durIn.input.value);
      if (!activity || !Number.isFinite(dur) || dur < 1) {
        setFormError(formErrorSlot, 'Activity type is required and duration must be >= 1 minute.');
        return;
      }

      const payload: {
        activity_type: string;
        duration_minutes: number;
        calories_burned?: number;
        distance_km?: number;
        avg_heart_rate?: number;
        notes?: string;
      } = {
        activity_type: activity,
        duration_minutes: Math.round(dur),
        notes: notesIn.input.value.trim(),
      };

      if (calIn.input.value.trim()) {
        const cal = Number(calIn.input.value);
        if (!Number.isFinite(cal) || cal < 0) {
          setFormError(formErrorSlot, 'Calories burned must be >= 0.');
          return;
        }
        payload.calories_burned = Math.round(cal);
      }

      if (distIn.input.value.trim()) {
        const dist = Number(distIn.input.value);
        if (!Number.isFinite(dist) || dist < 0) {
          setFormError(formErrorSlot, 'Distance must be >= 0.');
          return;
        }
        payload.distance_km = distUnit === 'mi' ? milesToKm(dist) : Math.round(dist * 1000) / 1000;
      }

      if (hrIn.input.value.trim()) {
        const hr = Number(hrIn.input.value);
        if (!Number.isFinite(hr) || hr < 30 || hr > 240) {
          setFormError(formErrorSlot, 'Average heart rate must be between 30 and 240 bpm.');
          return;
        }
        payload.avg_heart_rate = Math.round(hr);
      }

      workoutSavingId = w.id;
      setFormError(formErrorSlot, null);
      setFormBusyState(form, saveBtn, true, 'SAVE');

      void (async () => {
        try {
          const updated = await updateWorkout(w.id, payload);
          if (state.health.workouts.data) {
            state.health.workouts.data = state.health.workouts.data.map((x) =>
              x.id === w.id ? updated : x
            );
          }
          editingWorkoutId = null;
          cb.refreshAfterWorkoutMutation();
          renderWorkoutHistory(slot, cb);
        } catch (err) {
          setFormError(formErrorSlot, normalizeWellnessError(err));
          setFormBusyState(form, saveBtn, false, 'SAVE');
        } finally {
          workoutSavingId = null;
        }
      })();
    });

    return form;
  }

  const row = el('div', { className: 'health-row-card' });
  const info = el('div', { className: 'health-row-info' });
  const top = el('div', { className: 'health-row-top' });
  top.append(
    el('span', {
      className: 'health-row-title',
      text: w.activity_type.replace(/_/g, ' '),
    }),
    el('span', { className: 'health-pill', text: `${w.duration_minutes} min` })
  );

  if (w.calories_burned !== null && w.calories_burned !== undefined) {
    top.appendChild(el('span', { className: 'health-pill', text: `${w.calories_burned} kcal` }));
  } else {
    top.appendChild(
      el('span', {
        className: 'health-pill health-pill--warn',
        text: 'No weight recorded',
        title: 'Log your weight in Profile/Metrics so calorie burn can be estimated.',
      })
    );
  }

  if (displayDist !== null) {
    top.appendChild(el('span', { className: 'health-pill', text: `${displayDist} ${distUnit}` }));
  }
  if (w.avg_heart_rate !== null && w.avg_heart_rate !== undefined) {
    top.appendChild(el('span', { className: 'health-pill', text: `${w.avg_heart_rate} bpm` }));
  }
  top.appendChild(el('span', { className: 'health-row-time', text: formatDateTime(w.logged_at) }));
  info.appendChild(top);

  if (w.notes) {
    info.appendChild(el('div', { className: 'health-row-sub', text: w.notes }));
  }

  const actions = el('div', { className: 'health-row-actions' });
  if (isValidId(w.id)) {
    const editBtn = el('button', {
      className: 'task-action-btn memory-edit-btn',
      title: 'Edit workout',
      attrs: { type: 'button', 'aria-label': `Edit ${w.activity_type}` },
    });
    setStaticSvg(editBtn, ICONS.edit);
    editBtn.disabled = isSaving;
    editBtn.addEventListener('click', () => {
      editingWorkoutId = w.id;
      workoutActionError = null;
      renderWorkoutHistory(slot, cb);
    });

    const delBtn = el('button', {
      className: 'task-action-btn task-delete-btn',
      title: 'Delete workout',
      attrs: { type: 'button', 'aria-label': `Delete ${w.activity_type}` },
    });
    setStaticSvg(delBtn, ICONS.trash);
    delBtn.disabled = isSaving;
    delBtn.addEventListener('click', () => {
      workoutSavingId = w.id;
      workoutActionError = null;
      renderWorkoutHistory(slot, cb);
      void (async () => {
        try {
          await deleteWorkout(w.id);
          if (state.health.workouts.data) {
            state.health.workouts.data = state.health.workouts.data.filter((x) => x.id !== w.id);
          }
          cb.refreshAfterWorkoutMutation();
        } catch (err) {
          workoutActionError = normalizeWellnessError(err);
        } finally {
          workoutSavingId = null;
          renderWorkoutHistory(slot, cb);
        }
      })();
    });

    actions.append(editBtn, delBtn);
  }

  row.append(info, actions);
  return row;
}

export function renderWorkoutsSubTab(
  container: HTMLElement,
  changedSection: string | undefined,
  cb: WorkoutsCallbacks
): void {
  const s = ensureWorkoutsLayout(container, cb);
  const renderAll = !changedSection;

  if (renderAll || changedSection === 'workoutSummary') {
    renderStatsAndHeatmap(s.statsSlot, s.heatmapBody, cb);
  }

  if (renderAll || changedSection === 'workouts') {
    if (!editingWorkoutId || renderAll) {
      renderWorkoutHistory(s.historySlot, cb);
    }
  }

  renderEmptyStateIfApplicable(s.emptyBannerSlot);
}
