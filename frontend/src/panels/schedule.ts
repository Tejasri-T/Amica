import {
  clearChildren,
  createEmptyView,
  createLoadingView,
  createPanelHeader,
  el,
  isValidId,
  normalizePriority,
  parseDurationMinutes,
  parseLocalDate,
  setStaticSvg,
} from '../dom';
import { ICONS } from '../icons';
import { API_BASE, state, type TaskItem } from '../state';
import { fetchBriefing } from './briefing';

let panelEl: HTMLElement | null = null;

function formatScheduleGroupHeader(dateKey: string): { label: string; isPast: boolean } {
  if (dateKey === 'Unscheduled') {
    return { label: 'Unscheduled', isPast: false };
  }
  const parsed = parseLocalDate(dateKey);
  if (!parsed) {
    return { label: 'Unscheduled / Date Unavailable', isPast: false };
  }

  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const tomorrow = new Date(today);
  tomorrow.setDate(tomorrow.getDate() + 1);

  const normalized = new Date(parsed);
  normalized.setHours(0, 0, 0, 0);

  let label = parsed.toLocaleDateString('en-US', {
    weekday: 'long',
    month: 'long',
    day: 'numeric',
    year: 'numeric',
  });
  if (normalized.getTime() === today.getTime()) label = `Today — ${label}`;
  else if (normalized.getTime() === tomorrow.getTime()) label = `Tomorrow — ${label}`;

  return { label, isPast: normalized < today };
}

function createScheduleItem(task: TaskItem): HTMLElement {
  const timeStr =
    task.due_time && /^\d{2}:\d{2}/.test(task.due_time.trim())
      ? task.due_time.trim().substring(0, 5)
      : '--:--';
  const priorityClass = normalizePriority(task.priority);
  const durationMins = parseDurationMinutes(task.duration_minutes);

  const item = el('div', { className: `schedule-item priority-${priorityClass}` });
  item.appendChild(el('div', { className: 'schedule-time', text: timeStr }));

  const line = el('div', { className: 'schedule-line' });
  line.appendChild(el('div', { className: `schedule-dot priority-dot-${priorityClass}` }));
  item.appendChild(line);

  const info = el('div', { className: 'schedule-info' });
  info.appendChild(el('div', { className: 'schedule-title', text: task.title || 'Untitled Task' }));
  if (task.description) {
    info.appendChild(el('div', { className: 'schedule-desc', text: task.description }));
  }

  const meta = el('div', { className: 'schedule-meta' });
  meta.appendChild(
    el('span', { className: `task-badge task-badge-${priorityClass}`, text: priorityClass.toUpperCase() })
  );
  if (durationMins !== null) {
    meta.appendChild(el('span', { className: 'task-card-duration', text: `${durationMins} min` }));
  }
  info.appendChild(meta);
  item.appendChild(info);

  const actions = el('div', { className: 'task-card-actions' });
  if (isValidId(task.id)) {
    const completeBtn = el('button', {
      className: 'task-action-btn task-complete-btn',
      title: 'Mark complete',
      attrs: { type: 'button', 'data-action': 'complete-task', 'data-id': task.id },
    });
    setStaticSvg(completeBtn, ICONS.check);

    const deleteBtn = el('button', {
      className: 'task-action-btn task-delete-btn',
      title: 'Delete',
      attrs: { type: 'button', 'data-action': 'delete-task', 'data-id': task.id },
    });
    setStaticSvg(deleteBtn, ICONS.trash);

    actions.append(completeBtn, deleteBtn);
  }
  item.appendChild(actions);

  return item;
}

export function renderSchedulePanel(): void {
  if (!panelEl) return;
  clearChildren(panelEl);

  if (state.scheduleLoading) {
    panelEl.appendChild(createPanelHeader('Schedule', 'LOADING...'));
    const content = el('div', { className: 'panel-content' });
    content.appendChild(createLoadingView('Fetching schedule...'));
    panelEl.appendChild(content);
    return;
  }

  const meta = state.scheduleList.length === 0 ? 'NO EVENTS' : `${state.scheduleList.length} SCHEDULED`;
  panelEl.appendChild(createPanelHeader('Schedule', meta));

  const content = el('div', { className: 'panel-content' });

  if (state.scheduleError) {
    content.appendChild(el('div', { className: 'memory-error-banner', text: state.scheduleError }));
  }

  if (state.scheduleList.length === 0) {
    content.appendChild(
      createEmptyView(ICONS.emptySchedule, 'Schedule is Clear', [
        'Tasks with due dates will appear here.',
        'Try "Schedule a meeting for tomorrow at 2pm"',
      ])
    );
    panelEl.appendChild(content);
    return;
  }

  const grouped: Record<string, TaskItem[]> = {};
  for (const task of state.scheduleList) {
    const key = task.due_date || 'Unscheduled';
    if (!grouped[key]) grouped[key] = [];
    grouped[key].push(task);
  }

  for (const [dateKey, tasks] of Object.entries(grouped)) {
    const { label, isPast } = formatScheduleGroupHeader(dateKey);
    const groupEl = el('div', {
      className: `schedule-date-group${isPast ? ' schedule-past' : ''}`,
    });
    groupEl.appendChild(el('div', { className: 'schedule-date-header', text: label }));

    const timeline = el('div', { className: 'schedule-timeline' });
    for (const task of tasks) {
      timeline.appendChild(createScheduleItem(task));
    }
    groupEl.appendChild(timeline);
    content.appendChild(groupEl);
  }

  panelEl.appendChild(content);
}

export async function fetchSchedule(): Promise<void> {
  state.scheduleLoading = true;
  state.scheduleError = null;
  renderSchedulePanel();

  try {
    const res = await fetch(`${API_BASE}/schedule`);
    if (!res.ok) throw new Error(`Server error: ${res.status}`);
    const data = (await res.json()) as { tasks?: TaskItem[] };
    state.scheduleList = Array.isArray(data.tasks) ? data.tasks : [];
  } catch (err) {
    console.error('Failed to fetch schedule:', err);
    state.scheduleError = 'Unable to load schedule from the server.';
    state.scheduleList = [];
  } finally {
    state.scheduleLoading = false;
    renderSchedulePanel();
  }
}

async function completeScheduledTask(taskId: string): Promise<void> {
  if (!isValidId(taskId)) return;
  state.scheduleError = null;
  try {
    const res = await fetch(`${API_BASE}/tasks/${encodeURIComponent(taskId)}/complete`, {
      method: 'PATCH',
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    await fetchSchedule();
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to complete task:', err);
    state.scheduleError = err instanceof Error ? err.message : 'Failed to complete task.';
    renderSchedulePanel();
  }
}

async function deleteScheduledTask(taskId: string): Promise<void> {
  if (!isValidId(taskId)) return;
  state.scheduleError = null;
  try {
    const res = await fetch(`${API_BASE}/tasks/${encodeURIComponent(taskId)}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    await fetchSchedule();
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to delete task:', err);
    state.scheduleError = err instanceof Error ? err.message : 'Failed to delete task.';
    renderSchedulePanel();
  }
}

export function initSchedulePanel(container: HTMLElement): void {
  panelEl = container;
  panelEl.addEventListener('click', (event) => {
    const btn = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!btn) return;
    event.stopPropagation();
    const action = btn.dataset.action;
    const taskId = btn.dataset.id;
    if (!taskId || !isValidId(taskId)) return;

    if (action === 'complete-task') {
      void completeScheduledTask(taskId);
    } else if (action === 'delete-task') {
      void deleteScheduledTask(taskId);
    }
  });

  renderSchedulePanel();
}
