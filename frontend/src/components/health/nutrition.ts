import { clearChildren, createEmptyView, el, isValidId, setStaticSvg } from '../../dom';
import { ICONS } from '../../icons';
import {
  createMeal,
  deleteDietPlan,
  deleteMeal,
  normalizeWellnessError,
  updateDietPlan,
  updateMeal,
} from '../../services/wellness';
import {
  generateRequestId,
  state,
  type AllergenConflict,
  type DietPlan,
  type MealLog,
} from '../../state';
import {
  getLocalDateKey,
  getLocalTodayDateKey,
  getLoggedPlanMealIndices,
  getTodayLoggedMeals,
  groupPlanMeals,
} from './nutritionUtils';

export interface NutritionCallbacks {
  refreshDietPlan: () => void;
  refreshNutritionSummary: () => void;
  refreshMeals: () => void;
  refreshAfterMealMutation: () => void;
  refreshAfterPlanMutation: () => void;
}

interface NutritionSlots {
  root: HTMLElement;
  allergenSlot: HTMLElement;
  emptyBannerSlot: HTMLElement;
  macroSlot: HTMLElement;
  planSlot: HTMLElement;
  mealsSlot: HTMLElement;
}

let slots: NutritionSlots | null = null;
let allergenBannerMessages: string[] = [];
let quickLogBusyKey: string | null = null;
let sessionQuickLoggedMealIds = new Map<string, string>();
let quickLogError: string | null = null;

let renamingPlanId: string | null = null;
let planActionBusyId: string | null = null;
let planActionError: string | null = null;
let historyCollapsed = true;

let editingMealId: string | null = null;
let mealSavingId: string | null = null;
let mealActionError: string | null = null;

export function resetNutritionState(): void {
  slots = null;
  quickLogBusyKey = null;
  sessionQuickLoggedMealIds.clear();
  quickLogError = null;
  renamingPlanId = null;
  planActionBusyId = null;
  planActionError = null;
  editingMealId = null;
  mealSavingId = null;
  mealActionError = null;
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

function formatAllergenConflicts(conflicts: AllergenConflict[] | null | undefined): string[] {
  if (!Array.isArray(conflicts) || conflicts.length === 0) return [];
  return conflicts.map((c) => {
    const ing = typeof c.ingredient === 'string' ? c.ingredient : 'ingredient';
    const alg = typeof c.allergen === 'string' ? c.allergen : 'saved allergen';
    const reason = typeof c.reason === 'string' && c.reason ? ` (${c.reason})` : '';
    return `${ing} conflicts with ${alg}${reason}`;
  });
}

function formatTimeOnly(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' });
}

function formatGroupDateLabel(dateKey: string, todayKey?: string): string {
  const localToday = getLocalTodayDateKey();
  if (dateKey === (todayKey || localToday)) {
    return `Today (${dateKey})`;
  }
  const d = new Date(`${dateKey}T00:00:00`);
  if (Number.isNaN(d.getTime())) return dateKey;
  return d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
}

function ensureNutritionLayout(container: HTMLElement): NutritionSlots {
  if (slots && slots.root.parentElement === container) {
    return slots;
  }
  clearChildren(container);
  const root = el('div', { className: 'health-nutrition' });
  const allergenSlot = el('div', { className: 'health-allergen-slot' });
  const emptyBannerSlot = el('div', { className: 'health-empty-banner-slot' });
  const macroSlot = el('div', { className: 'health-card' });
  const planSlot = el('div', { className: 'health-card' });
  const mealsSlot = el('div', { className: 'health-card' });

  root.append(allergenSlot, emptyBannerSlot, macroSlot, planSlot, mealsSlot);
  container.appendChild(root);

  slots = { root, allergenSlot, emptyBannerSlot, macroSlot, planSlot, mealsSlot };
  return slots;
}

function renderAllergenBanner(slot: HTMLElement): void {
  clearChildren(slot);
  if (allergenBannerMessages.length === 0) return;

  const banner = el('div', {
    className: 'health-allergen-banner',
    attrs: { role: 'alert' },
  });
  const icon = el('span', { className: 'health-allergen-icon' });
  setStaticSvg(icon, ICONS.alert);
  const textWrap = el('div', { className: 'health-allergen-text' });
  textWrap.append(
    el('strong', { text: 'Allergen Warning: ' }),
    document.createTextNode(allergenBannerMessages.join('; '))
  );
  const dismissBtn = el('button', {
    className: 'health-inline-btn',
    text: 'DISMISS',
    attrs: { type: 'button' },
  });
  dismissBtn.addEventListener('click', () => {
    allergenBannerMessages = [];
    renderAllergenBanner(slot);
  });
  banner.append(icon, textWrap, dismissBtn);
  slot.appendChild(banner);
}

function renderEmptyStateIfApplicable(slot: HTMLElement): void {
  clearChildren(slot);
  const planRes = state.health.dietPlan;
  const sumRes = state.health.nutritionSummary;
  const mealsRes = state.health.meals;

  const allReady =
    !planRes.loading &&
    !sumRes.loading &&
    !mealsRes.loading &&
    planRes.error === null &&
    sumRes.error === null &&
    mealsRes.error === null;

  if (!allReady) return;

  const hasPlan = Boolean(planRes.data?.diet_plan) || (planRes.data?.history.length ?? 0) > 0;
  const hasMeals = (mealsRes.data?.length ?? 0) > 0 || (sumRes.data?.meal_count ?? 0) > 0;

  if (!hasPlan && !hasMeals) {
    slot.appendChild(
      createEmptyView(ICONS.emptyHealth, 'No Meals or Diet Plan Yet', [
        'Tell Amica what you ate or ask her to build a region-aware diet plan in Chat.',
        'For example: "Create a 2000 kcal high-protein diet plan" or "I had 2 idlis and sambar for breakfast".',
      ])
    );
  }
}

function renderMacroProgressCard(slot: HTMLElement, cb: NutritionCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.append(
    el('div', { className: 'health-card-title', text: "Today's Macro Progress" }),
    el('span', {
      className: 'health-card-subtitle',
      text: state.health.nutritionSummary.data
        ? `${state.health.nutritionSummary.data.meal_count} MEAL(S) LOGGED`
        : 'TODAY',
    })
  );
  slot.appendChild(header);

  const res = state.health.nutritionSummary;
  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading nutrition summary...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshNutritionSummary));
    return;
  }
  if (res.error) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshNutritionSummary));
  }

  const summary = res.data;
  if (!summary) return;

  const { totals, targets, remaining } = summary;
  const rows: Array<{
    label: string;
    current: number;
    target: number | null;
    rem: number | null;
    unit: string;
    barClass: string;
  }> = [
    {
      label: 'Calories',
      current: totals.calories,
      target: targets?.calories ?? null,
      rem: remaining?.calories ?? null,
      unit: 'kcal',
      barClass: 'calories',
    },
    {
      label: 'Protein',
      current: totals.protein_g,
      target: targets?.protein_g ?? null,
      rem: remaining?.protein_g ?? null,
      unit: 'g',
      barClass: 'protein',
    },
    {
      label: 'Carbs',
      current: totals.carbs_g,
      target: targets?.carbs_g ?? null,
      rem: remaining?.carbs_g ?? null,
      unit: 'g',
      barClass: 'carbs',
    },
    {
      label: 'Fat',
      current: totals.fat_g,
      target: targets?.fat_g ?? null,
      rem: remaining?.fat_g ?? null,
      unit: 'g',
      barClass: 'fat',
    },
  ];

  const barsWrap = el('div', { className: 'health-macro-bars' });
  for (const r of rows) {
    const item = el('div', { className: 'health-macro-row' });
    const top = el('div', { className: 'health-macro-row-top' });
    top.appendChild(el('span', { className: 'health-macro-name', text: r.label }));

    let numText = `${r.current} ${r.unit}`;
    let pct = 0;
    let isOver = false;
    if (r.target !== null && r.target > 0) {
      pct = Math.min(100, Math.round((r.current / r.target) * 100));
      isOver = r.current > r.target;
      const remStr =
        r.rem !== null
          ? r.rem >= 0
            ? ` · ${r.rem} ${r.unit} left`
            : ` · ${Math.abs(r.rem)} ${r.unit} over`
          : '';
      numText = `${r.current} / ${r.target} ${r.unit} (${pct}%)${remStr}`;
    } else {
      numText = `${r.current} ${r.unit} (no target)`;
    }

    top.appendChild(el('span', { className: 'health-macro-nums', text: numText }));

    const track = el('div', {
      className: 'health-progress-track',
      attrs: {
        role: 'progressbar',
        'aria-label': `${r.label}: ${numText}`,
        'aria-valuenow': String(r.current),
        'aria-valuemin': '0',
        ...(r.target !== null ? { 'aria-valuemax': String(r.target) } : {}),
      },
    });
    const fill = el('div', {
      className: `health-progress-fill health-progress-fill--${r.barClass}${isOver ? ' is-over' : ''}`,
    });
    fill.style.width = `${r.target ? pct : r.current > 0 ? 100 : 0}%`;
    track.appendChild(fill);

    item.append(top, track);
    barsWrap.appendChild(item);
  }

  // Fiber shown separately as specified
  const fiberRow = el('div', { className: 'health-fiber-stat' });
  fiberRow.append(
    el('span', { className: 'health-macro-name', text: 'Fiber (tracked separately)' }),
    el('span', { className: 'health-macro-nums', text: `${totals.fiber_g} g` })
  );

  slot.append(barsWrap, fiberRow);
}

function renderDietPlanCard(slot: HTMLElement, cb: NutritionCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.append(
    el('div', { className: 'health-card-title', text: 'Active Diet Plan' }),
    el('span', { className: 'health-card-subtitle', text: 'QUICK-LOG & PLAN MANAGEMENT' })
  );
  slot.appendChild(header);

  if (quickLogError) {
    slot.appendChild(createInlineErrorBanner(quickLogError));
  }
  if (planActionError) {
    slot.appendChild(createInlineErrorBanner(planActionError));
  }

  const res = state.health.dietPlan;
  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading diet plan...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshDietPlan));
    return;
  }
  if (res.error) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshDietPlan));
  }

  const data = res.data;
  const activePlan = data?.diet_plan ?? null;
  const history = (data?.history ?? []).filter((p) => !activePlan || p.id !== activePlan.id);

  if (!activePlan) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: 'No active diet plan. Ask Amica in Chat to generate a personalized meal plan.',
      })
    );
  } else {
    renderActivePlanBlock(slot, activePlan, cb);
  }

  if (history.length > 0) {
    const histSection = el('div', { className: 'health-plan-history' });
    const toggleBtn = el('button', {
      className: 'health-inline-btn',
      text: historyCollapsed ? `SHOW PLAN HISTORY (${history.length})` : `HIDE PLAN HISTORY (${history.length})`,
      attrs: { type: 'button' },
    });
    toggleBtn.addEventListener('click', () => {
      historyCollapsed = !historyCollapsed;
      renderDietPlanCard(slot, cb);
    });
    histSection.appendChild(toggleBtn);

    if (!historyCollapsed) {
      const list = el('div', { className: 'health-list health-list--spaced' });
      for (const p of history) {
        const busy = planActionBusyId === p.id;
        const row = el('div', { className: 'health-row-card health-row-card--muted' });
        const info = el('div', { className: 'health-row-info' });
        info.append(
          el('div', { className: 'health-row-title', text: p.name }),
          el('div', {
            className: 'health-row-sub',
            text: `${p.target_calories ? `${p.target_calories} kcal` : 'No kcal target'}${p.goal ? ` · Goal: ${p.goal}` : ''}${p.active_from ? ` · From ${p.active_from}` : ''}`,
          })
        );
        const actions = el('div', { className: 'health-row-actions' });
        if (isValidId(p.id)) {
          const delBtn = el('button', {
            className: 'task-action-btn task-delete-btn',
            title: 'Delete plan',
            attrs: { type: 'button', 'aria-label': `Delete ${p.name}` },
          });
          setStaticSvg(delBtn, ICONS.trash);
          delBtn.disabled = busy;
          delBtn.addEventListener('click', () => {
            planActionBusyId = p.id;
            planActionError = null;
            renderDietPlanCard(slot, cb);
            void (async () => {
              try {
                await deleteDietPlan(p.id);
                cb.refreshAfterPlanMutation();
              } catch (err) {
                planActionError = normalizeWellnessError(err);
              } finally {
                planActionBusyId = null;
                renderDietPlanCard(slot, cb);
              }
            })();
          });
          actions.appendChild(delBtn);
        }
        row.append(info, actions);
        list.appendChild(row);
      }
      histSection.appendChild(list);
    }

    slot.appendChild(histSection);
  }
}

function renderActivePlanBlock(
  slot: HTMLElement,
  plan: DietPlan,
  cb: NutritionCallbacks
): void {
  const busy = planActionBusyId === plan.id;

  const planTop = el('div', { className: 'health-plan-top' });
  if (renamingPlanId === plan.id) {
    const form = el('form', { className: 'health-row-card--editing health-inline-edit-fields' });
    const formErrorSlot = el('div', { className: 'health-field--wide' });
    const nameInput = el('input', {
      className: 'health-input health-input--grow',
      attrs: { type: 'text', 'aria-label': 'Diet plan name' },
    });
    nameInput.value = plan.name;
    nameInput.disabled = busy;

    const saveBtn = el('button', {
      className: 'memory-btn memory-save-btn',
      text: busy ? 'SAVING...' : 'SAVE',
      attrs: { type: 'submit' },
    });
    saveBtn.disabled = busy;

    const cancelBtn = el('button', {
      className: 'memory-btn memory-cancel-btn',
      text: 'CANCEL',
      attrs: { type: 'button' },
    });
    cancelBtn.disabled = busy;
    cancelBtn.addEventListener('click', () => {
      renamingPlanId = null;
      renderDietPlanCard(slot, cb);
    });

    form.append(formErrorSlot, nameInput, saveBtn, cancelBtn);
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      if (planActionBusyId === plan.id) return;
      const trimmed = nameInput.value.trim();
      if (!trimmed || !isValidId(plan.id)) {
        setFormError(formErrorSlot, 'Plan name cannot be empty.');
        return;
      }
      planActionBusyId = plan.id;
      setFormError(formErrorSlot, null);
      setFormBusyState(form, saveBtn, true, 'SAVE');
      void (async () => {
        try {
          await updateDietPlan(plan.id, { name: trimmed });
          renamingPlanId = null;
          cb.refreshAfterPlanMutation();
          renderDietPlanCard(slot, cb);
        } catch (err) {
          setFormError(formErrorSlot, normalizeWellnessError(err));
          setFormBusyState(form, saveBtn, false, 'SAVE');
        } finally {
          planActionBusyId = null;
        }
      })();
    });
    planTop.appendChild(form);
  } else {
    const info = el('div', { className: 'health-plan-meta' });
    info.appendChild(el('div', { className: 'health-plan-name', text: plan.name }));
    const targetParts: string[] = [];
    if (plan.goal) targetParts.push(`Goal: ${plan.goal}`);
    if (plan.target_calories !== null) targetParts.push(`${plan.target_calories} kcal`);
    if (plan.target_protein_g !== null) targetParts.push(`P ${plan.target_protein_g}g`);
    if (plan.target_carbs_g !== null) targetParts.push(`C ${plan.target_carbs_g}g`);
    if (plan.target_fat_g !== null) targetParts.push(`F ${plan.target_fat_g}g`);
    info.appendChild(
      el('div', {
        className: 'health-row-sub',
        text: targetParts.length > 0 ? targetParts.join(' · ') : 'Custom targets',
      })
    );

    const actions = el('div', { className: 'health-row-actions' });
    if (isValidId(plan.id)) {
      const renameBtn = el('button', {
        className: 'health-inline-btn',
        text: 'RENAME',
        attrs: { type: 'button' },
      });
      renameBtn.disabled = busy;
      renameBtn.addEventListener('click', () => {
        renamingPlanId = plan.id;
        planActionError = null;
        renderDietPlanCard(slot, cb);
      });

      const deactBtn = el('button', {
        className: 'health-inline-btn',
        text: 'DEACTIVATE',
        attrs: { type: 'button' },
      });
      deactBtn.disabled = busy;
      deactBtn.addEventListener('click', () => {
        planActionBusyId = plan.id;
        planActionError = null;
        renderDietPlanCard(slot, cb);
        void (async () => {
          try {
            await updateDietPlan(plan.id, { is_active: false });
            cb.refreshAfterPlanMutation();
          } catch (err) {
            planActionError = normalizeWellnessError(err);
          } finally {
            planActionBusyId = null;
            renderDietPlanCard(slot, cb);
          }
        })();
      });

      const delBtn = el('button', {
        className: 'task-action-btn task-delete-btn',
        title: 'Delete plan',
        attrs: { type: 'button', 'aria-label': 'Delete active diet plan' },
      });
      setStaticSvg(delBtn, ICONS.trash);
      delBtn.disabled = busy;
      delBtn.addEventListener('click', () => {
        planActionBusyId = plan.id;
        planActionError = null;
        renderDietPlanCard(slot, cb);
        void (async () => {
          try {
            await deleteDietPlan(plan.id);
            cb.refreshAfterPlanMutation();
          } catch (err) {
            planActionError = normalizeWellnessError(err);
          } finally {
            planActionBusyId = null;
            renderDietPlanCard(slot, cb);
          }
        })();
      });

      actions.append(renameBtn, deactBtn, delBtn);
    }
    planTop.append(info, actions);
  }
  slot.appendChild(planTop);

  const grouped = groupPlanMeals(plan.meals ?? []);
  const todayMeals = getTodayLoggedMeals(
    state.health.nutritionSummary.data,
    state.health.meals.data
  );
  const fallbackLoggedKeys =
    state.health.nutritionSummary.data || state.health.meals.data
      ? undefined
      : new Set(sessionQuickLoggedMealIds.keys());
  const loggedIndices = getLoggedPlanMealIndices(
    grouped,
    plan.id,
    todayMeals,
    fallbackLoggedKeys
  );
  const isCheckingLoggedMeals =
    state.health.nutritionSummary.loading &&
    !state.health.nutritionSummary.data &&
    state.health.meals.loading &&
    !state.health.meals.data;
  const slotsWrap = el('div', { className: 'health-plan-meals' });

  for (const group of grouped) {
    slotsWrap.appendChild(el('div', { className: 'health-sub-label', text: group.slotLabel }));
    for (const { meal, index } of group.items) {
      const mealKey = `${plan.id}:${index}`;
      const isLogging = quickLogBusyKey === mealKey;
      const isDone = loggedIndices.has(index);

      const card = el('div', { className: 'health-row-card' });
      const info = el('div', { className: 'health-row-info' });
      const title = meal.meal_name || `${group.slotLabel} Meal`;
      info.appendChild(el('div', { className: 'health-row-title', text: title }));

      const macroLine = `${Math.round(meal.calories ?? 0)} kcal · P ${meal.protein_g ?? 0}g · C ${meal.carbs_g ?? 0}g · F ${meal.fat_g ?? 0}g${meal.fiber_g ? ` · Fiber ${meal.fiber_g}g` : ''}`;
      info.appendChild(el('div', { className: 'health-row-sub', text: macroLine }));

      if (Array.isArray(meal.ingredients) && meal.ingredients.length > 0) {
        info.appendChild(
          el('div', {
            className: 'health-row-ingredients',
            text: `Ingredients: ${meal.ingredients.join(', ')}`,
          })
        );
      }

      const actions = el('div', { className: 'health-row-actions' });
      const logBtn = el('button', {
        className: `health-quicklog-btn${isDone ? ' is-logged' : ''}`,
        text: isLogging ? 'LOGGING...' : isDone ? 'Logged ✓' : 'Log / Ate this',
        attrs: {
          type: 'button',
          ...(isDone
            ? {
                'aria-disabled': 'true',
                title: 'Already logged today. Delete from Meal History to re-log.',
              }
            : {}),
        },
      });
      logBtn.disabled = isLogging || isDone || isCheckingLoggedMeals;
      logBtn.addEventListener('click', () => {
        if (quickLogBusyKey !== null || isDone || isCheckingLoggedMeals) return;
        const idempotencyKey = `quicklog:${generateRequestId()}`;
        quickLogBusyKey = mealKey;
        quickLogError = null;
        renderDietPlanCard(slot, cb);

        void (async () => {
          try {
            const resp = await createMeal({
              meal_name: title,
              meal_type: (meal.meal_type || 'snack').trim().toLowerCase(),
              ingredients: Array.isArray(meal.ingredients) ? meal.ingredients : [],
              calories: Math.max(0, Math.round(meal.calories ?? 0)),
              protein_g: Math.max(0, Number(meal.protein_g ?? 0)),
              carbs_g: Math.max(0, Number(meal.carbs_g ?? 0)),
              fat_g: Math.max(0, Number(meal.fat_g ?? 0)),
              fiber_g: Math.max(0, Number(meal.fiber_g ?? 0)),
              calculation_id: idempotencyKey,
              source: 'manual_ui',
            });

            const warnings = formatAllergenConflicts(resp.allergen_warning);
            if (warnings.length > 0) {
              allergenBannerMessages = warnings;
              if (slots) renderAllergenBanner(slots.allergenSlot);
            }

            if (state.health.nutritionSummary.data) {
              const existingMeals = state.health.nutritionSummary.data.meals;
              if (!existingMeals.some((x) => x.id === resp.meal.id)) {
                state.health.nutritionSummary.data.meals = [...existingMeals, resp.meal];
              }
            }
            if (state.health.meals.data) {
              if (!state.health.meals.data.some((x) => x.id === resp.meal.id)) {
                state.health.meals.data = [resp.meal, ...state.health.meals.data];
              }
            }
            sessionQuickLoggedMealIds.set(mealKey, resp.meal.id);

            cb.refreshAfterMealMutation();
          } catch (err) {
            quickLogError = normalizeWellnessError(err);
          } finally {
            quickLogBusyKey = null;
            renderDietPlanCard(slot, cb);
          }
        })();
      });

      actions.appendChild(logBtn);
      card.append(info, actions);
      slotsWrap.appendChild(card);
    }
  }

  slot.appendChild(slotsWrap);
  slot.appendChild(
    el('div', {
      className: 'health-hint-banner',
      text: 'Want to change meals or macro targets? Ask Amica in Chat to restructure your plan safely.',
    })
  );
}

function renderMealHistoryCard(slot: HTMLElement, cb: NutritionCallbacks): void {
  clearChildren(slot);

  const header = el('div', { className: 'health-card-header' });
  header.appendChild(el('div', { className: 'health-card-title', text: 'Meal History' }));

  const controls = el('div', { className: 'health-card-controls' });
  const rangeGroup = el('div', { className: 'health-segmented' });
  for (const d of [7, 14, 30] as const) {
    const btn = el('button', {
      className: `health-seg-btn${state.health.mealHistoryDays === d ? ' active' : ''}`,
      text: `${d}d`,
      attrs: { type: 'button' },
    });
    btn.addEventListener('click', () => {
      if (state.health.mealHistoryDays === d) return;
      state.health.mealHistoryDays = d;
      cb.refreshMeals();
    });
    rangeGroup.appendChild(btn);
  }
  controls.appendChild(rangeGroup);
  header.appendChild(controls);
  slot.appendChild(header);

  if (mealActionError) {
    slot.appendChild(createInlineErrorBanner(mealActionError));
  }

  const res = state.health.meals;
  if (res.loading && !res.data) {
    slot.appendChild(el('div', { className: 'health-muted-text', text: 'Loading meal history...' }));
    return;
  }
  if (res.error && !res.data) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshMeals));
    return;
  }
  if (res.error) {
    slot.appendChild(createInlineErrorBanner(res.error, cb.refreshMeals));
  }

  const meals = [...(res.data ?? [])].sort((a, b) =>
    (b.logged_at ?? '').localeCompare(a.logged_at ?? '')
  );

  if (meals.length === 0) {
    slot.appendChild(
      el('div', {
        className: 'health-muted-text',
        text: `No meals logged in the last ${state.health.mealHistoryDays} days.`,
      })
    );
    return;
  }

  const todayKey = state.health.nutritionSummary.data?.date;
  const groups = new Map<string, MealLog[]>();
  for (const m of meals) {
    const k = getLocalDateKey(m.logged_at);
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k)!.push(m);
  }

  const orderedKeys = [...groups.keys()].sort((a, b) => {
    if (todayKey && a === todayKey) return -1;
    if (todayKey && b === todayKey) return 1;
    return b.localeCompare(a);
  });

  for (const dateKey of orderedKeys) {
    slot.appendChild(
      el('div', {
        className: 'health-sub-label',
        text: formatGroupDateLabel(dateKey, todayKey),
      })
    );
    const list = el('div', { className: 'health-list' });
    for (const m of groups.get(dateKey)!) {
      list.appendChild(createMealRow(m, slot, cb));
    }
    slot.appendChild(list);
  }
}

function createMealRow(m: MealLog, slot: HTMLElement, cb: NutritionCallbacks): HTMLElement {
  const isEditing = editingMealId === m.id;
  const isSaving = mealSavingId === m.id;

  if (isEditing) {
    const form = el('form', { className: 'health-row-card health-row-card--editing' });
    const formErrorSlot = el('div');
    const grid = el('div', { className: 'health-inline-edit-fields' });

    const nameIn = el('input', {
      className: 'health-input health-input--grow',
      attrs: { type: 'text', 'aria-label': 'Meal name' },
    });
    nameIn.value = m.meal_name;
    nameIn.disabled = isSaving;

    const typeSel = el('select', { className: 'health-input', attrs: { 'aria-label': 'Meal type' } });
    for (const t of ['breakfast', 'lunch', 'dinner', 'snack']) {
      const opt = el('option', { text: t, attrs: { value: t } });
      if (t === (m.meal_type || 'snack').toLowerCase()) opt.selected = true;
      typeSel.appendChild(opt);
    }
    typeSel.disabled = isSaving;

    const makeNum = (label: string, val: number, step = '0.1') => {
      const wrap = el('label', { className: 'health-compact-field' });
      wrap.appendChild(el('span', { className: 'health-field-label', text: label }));
      const input = el('input', {
        className: 'health-input health-input--compact',
        attrs: { type: 'number', step, min: '0' },
      });
      input.value = String(val);
      input.disabled = isSaving;
      wrap.appendChild(input);
      return { wrap, input };
    };

    const calIn = makeNum('kcal', m.calories, '1');
    const proIn = makeNum('P(g)', m.protein_g);
    const carbIn = makeNum('C(g)', m.carbs_g);
    const fatIn = makeNum('F(g)', m.fat_g);
    const fibIn = makeNum('Fiber(g)', m.fiber_g);

    grid.append(nameIn, typeSel, calIn.wrap, proIn.wrap, carbIn.wrap, fatIn.wrap, fibIn.wrap);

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
      editingMealId = null;
      mealActionError = null;
      renderMealHistoryCard(slot, cb);
    });

    actions.append(saveBtn, cancelBtn);
    form.append(formErrorSlot, grid, actions);

    form.addEventListener('submit', (e) => {
      e.preventDefault();
      if (mealSavingId === m.id || !isValidId(m.id)) return;
      const mealName = nameIn.value.trim();
      const calories = Number(calIn.input.value);
      const protein_g = Number(proIn.input.value);
      const carbs_g = Number(carbIn.input.value);
      const fat_g = Number(fatIn.input.value);
      const fiber_g = Number(fibIn.input.value);

      if (
        !mealName ||
        [calories, protein_g, carbs_g, fat_g, fiber_g].some((n) => !Number.isFinite(n) || n < 0)
      ) {
        setFormError(formErrorSlot, 'Meal name is required and nutrition fields must be >= 0.');
        return;
      }

      mealSavingId = m.id;
      setFormError(formErrorSlot, null);
      setFormBusyState(form, saveBtn, true, 'SAVE');

      void (async () => {
        try {
          const updated = await updateMeal(m.id, {
            meal_name: mealName,
            meal_type: typeSel.value,
            calories: Math.round(calories),
            protein_g,
            carbs_g,
            fat_g,
            fiber_g,
          });
          if (state.health.meals.data) {
            state.health.meals.data = state.health.meals.data.map((x) =>
              x.id === m.id ? updated : x
            );
          }
          if (state.health.nutritionSummary.data) {
            state.health.nutritionSummary.data.meals =
              state.health.nutritionSummary.data.meals.map((x) =>
                x.id === m.id ? updated : x
              );
          }
          editingMealId = null;
          cb.refreshAfterMealMutation();
          renderMealHistoryCard(slot, cb);
          if (slots && !renamingPlanId) {
            renderDietPlanCard(slots.planSlot, cb);
          }
        } catch (err) {
          setFormError(formErrorSlot, normalizeWellnessError(err));
          setFormBusyState(form, saveBtn, false, 'SAVE');
        } finally {
          mealSavingId = null;
        }
      })();
    });

    return form;
  }

  const row = el('div', { className: 'health-row-card' });
  const info = el('div', { className: 'health-row-info' });
  const top = el('div', { className: 'health-row-top' });
  top.append(
    el('span', { className: 'health-row-title', text: m.meal_name }),
    el('span', { className: 'health-pill', text: m.meal_type }),
    el('span', { className: 'health-row-time', text: formatTimeOnly(m.logged_at) })
  );

  const conflicts = formatAllergenConflicts(m.allergen_warning);
  if (conflicts.length > 0) {
    top.appendChild(
      el('span', {
        className: 'health-pill health-pill--danger',
        text: `ALLERGEN: ${conflicts[0]}`,
        title: conflicts.join('; '),
      })
    );
  }
  info.appendChild(top);

  info.appendChild(
    el('div', {
      className: 'health-row-sub',
      text: `${m.calories} kcal · P ${m.protein_g}g · C ${m.carbs_g}g · F ${m.fat_g}g · Fiber ${m.fiber_g}g`,
    })
  );

  const actions = el('div', { className: 'health-row-actions' });
  if (isValidId(m.id)) {
    const editBtn = el('button', {
      className: 'task-action-btn memory-edit-btn',
      title: 'Edit meal',
      attrs: { type: 'button', 'aria-label': `Edit ${m.meal_name}` },
    });
    setStaticSvg(editBtn, ICONS.edit);
    editBtn.disabled = isSaving;
    editBtn.addEventListener('click', () => {
      editingMealId = m.id;
      mealActionError = null;
      renderMealHistoryCard(slot, cb);
    });

    const delBtn = el('button', {
      className: 'task-action-btn task-delete-btn',
      title: 'Delete meal',
      attrs: { type: 'button', 'aria-label': `Delete ${m.meal_name}` },
    });
    setStaticSvg(delBtn, ICONS.trash);
    delBtn.disabled = isSaving;
    delBtn.addEventListener('click', () => {
      mealSavingId = m.id;
      mealActionError = null;
      renderMealHistoryCard(slot, cb);
      void (async () => {
        try {
          await deleteMeal(m.id);
          if (state.health.meals.data) {
            state.health.meals.data = state.health.meals.data.filter((x) => x.id !== m.id);
          }
          if (state.health.nutritionSummary.data) {
            state.health.nutritionSummary.data.meals =
              state.health.nutritionSummary.data.meals.filter((x) => x.id !== m.id);
          }
          for (const [k, mealId] of sessionQuickLoggedMealIds.entries()) {
            if (mealId === m.id) sessionQuickLoggedMealIds.delete(k);
          }
          cb.refreshAfterMealMutation();
          if (slots && !renamingPlanId) {
            renderDietPlanCard(slots.planSlot, cb);
          }
        } catch (err) {
          mealActionError = normalizeWellnessError(err);
        } finally {
          mealSavingId = null;
          renderMealHistoryCard(slot, cb);
        }
      })();
    });

    actions.append(editBtn, delBtn);
  }

  row.append(info, actions);
  return row;
}

export function renderNutritionSubTab(
  container: HTMLElement,
  changedSection: string | undefined,
  cb: NutritionCallbacks
): void {
  const s = ensureNutritionLayout(container);
  const renderAll = !changedSection;

  renderAllergenBanner(s.allergenSlot);

  if (
    changedSection === 'nutritionSummary' &&
    state.health.nutritionSummary.data &&
    !state.health.nutritionSummary.error
  ) {
    sessionQuickLoggedMealIds.clear();
  }

  if (renderAll || changedSection === 'nutritionSummary') {
    renderMacroProgressCard(s.macroSlot, cb);
  }
  if (
    renderAll ||
    changedSection === 'dietPlan' ||
    ((changedSection === 'nutritionSummary' || changedSection === 'meals') && !renamingPlanId)
  ) {
    renderDietPlanCard(s.planSlot, cb);
  }
  if (renderAll || changedSection === 'meals') {
    if (!editingMealId || renderAll) {
      renderMealHistoryCard(s.mealsSlot, cb);
    }
  }

  renderEmptyStateIfApplicable(s.emptyBannerSlot);
}
