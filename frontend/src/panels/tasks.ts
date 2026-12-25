import {
  clearChildren,
  createEmptyView,
  createLoadingView,
  createPanelHeader,
  el,
  formatTaskDueDate,
  isValidId,
  normalizePriority,
  normalizeStatus,
  parseDurationMinutes,
  setStaticSvg,
} from '../dom';
import { ICONS } from '../icons';
import { API_BASE, state, type TaskItem } from '../state';
import { fetchBriefing } from './briefing';

let panelEl: HTMLElement | null = null;

function createTaskCard(task: TaskItem, isCompleted = false): HTMLElement {
  const priorityClass = normalizePriority(task.priority);
  const priorityLabel = priorityClass.toUpperCase();
  const statusLabel = normalizeStatus(task.status).replace('_', ' ').toUpperCase();
  const durationMins = parseDurationMinutes(task.duration_minutes);
  const dateStr = formatTaskDueDate(task.due_date, task.due_time);

  const card = el('div', {
    className: `task-card ${isCompleted ? 'task-completed' : ''} priority-${priorityClass}`,
  });

  const left = el('div', { className: 'task-card-left' });
  left.appendChild(el('div', { className: `task-priority-dot priority-dot-${priorityClass}` }));

  const info = el('div', { className: 'task-card-info' });
  info.appendChild(
    el('div', {
      className: `task-card-title${isCompleted ? ' task-title-done' : ''}`,
      text: task.title || 'Untitled Task',
    })
  );

  if (task.description) {
    info.appendChild(el('div', { className: 'task-card-desc', text: task.description }));
  }

  const meta = el('div', { className: 'task-card-meta' });
  meta.append(
    el('span', { className: `task-badge task-badge-${priorityClass}`, text: priorityLabel }),
    el('span', { className: 'task-badge task-badge-status', text: statusLabel })
  );

  if (task.tags?.includes('email') || task.source_type === 'email') {
    meta.appendChild(el('span', { className: 'task-badge task-badge-email', text: 'EMAIL' }));
    if (task.source_status && task.source_status !== 'available') {
      meta.appendChild(
        el('span', {
          className: 'task-badge task-badge-source-warn',
          text: `SOURCE: ${task.source_status.replace('_', ' ').toUpperCase()}`,
          title: 'The original email is unavailable or access was revoked. Your task remains intact.',
        })
      );
    }
  }

  if (dateStr) {
    const dateEl = el('span', { className: 'task-card-date' });
    const clockIcon = el('span');
    setStaticSvg(clockIcon, ICONS.clock);
    dateEl.append(clockIcon, document.createTextNode(` ${dateStr}`));
    meta.appendChild(dateEl);
  }

  if (durationMins !== null) {
    meta.appendChild(el('span', { className: 'task-card-duration', text: `${durationMins} min` }));
  }

  info.appendChild(meta);
  left.appendChild(info);

  const actions = el('div', { className: 'task-card-actions' });
  if (isValidId(task.id)) {
    if (!isCompleted) {
      const completeBtn = el('button', {
        className: 'task-action-btn task-complete-btn',
        title: 'Mark complete',
        attrs: { type: 'button', 'data-action': 'complete-task', 'data-id': task.id },
      });
      setStaticSvg(completeBtn, ICONS.check);
      actions.appendChild(completeBtn);
    }

    const deleteBtn = el('button', {
      className: 'task-action-btn task-delete-btn',
      title: 'Delete',
      attrs: { type: 'button', 'data-action': 'delete-task', 'data-id': task.id },
    });
    setStaticSvg(deleteBtn, ICONS.trash);
    actions.appendChild(deleteBtn);
  }

  card.append(left, actions);
  return card;
}

export function renderTasksPanel(): void {
  if (!panelEl) return;
  clearChildren(panelEl);

  if (state.tasksLoading) {
    panelEl.appendChild(createPanelHeader('Task Manager', 'LOADING...'));
    const content = el('div', { className: 'panel-content' });
    content.appendChild(createLoadingView('Fetching tasks...'));
    panelEl.appendChild(content);
    return;
  }

  const pendingTasks = state.tasksList.filter((t) => normalizeStatus(t.status) !== 'completed');
  const completedTasks = state.tasksList.filter((t) => normalizeStatus(t.status) === 'completed');

  const meta =
    state.tasksList.length === 0
      ? '0 TASKS'
      : `${pendingTasks.length} ACTIVE · ${completedTasks.length} DONE`;
  panelEl.appendChild(createPanelHeader('Task Manager', meta));

  const content = el('div', { className: 'panel-content' });

  if (state.tasksError) {
    content.appendChild(el('div', { className: 'memory-error-banner', text: state.tasksError }));
  }

  if (state.tasksList.length === 0) {
    content.appendChild(
      createEmptyView(ICONS.emptyTasks, 'No Tasks Yet', [
        'Use the chat to add tasks. Say something like',
        '"Add a task to review the project proposal"',
      ])
    );
    panelEl.appendChild(content);
    return;
  }

  if (pendingTasks.length > 0) {
    content.appendChild(el('div', { className: 'task-section-label', text: 'Active Tasks' }));
    const list = el('div', { className: 'task-list' });
    for (const task of pendingTasks) {
      list.appendChild(createTaskCard(task, false));
    }
    content.appendChild(list);
  }

  if (completedTasks.length > 0) {
    content.appendChild(
      el('div', { className: 'task-section-label completed-label', text: 'Completed' })
    );
    const list = el('div', { className: 'task-list' });
    for (const task of completedTasks) {
      list.appendChild(createTaskCard(task, true));
    }
    content.appendChild(list);
  }

  panelEl.appendChild(content);
}

export async function fetchTasks(): Promise<void> {
  state.tasksLoading = true;
  state.tasksError = null;
  renderTasksPanel();

  try {
    const res = await fetch(`${API_BASE}/tasks/all`);
    if (!res.ok) throw new Error(`Server error: ${res.status}`);
    const data = (await res.json()) as { tasks?: TaskItem[] };
    state.tasksList = Array.isArray(data.tasks) ? data.tasks : [];
  } catch (err) {
    console.error('Failed to fetch tasks:', err);
    state.tasksError = 'Unable to load tasks from the server.';
    state.tasksList = [];
  } finally {
    state.tasksLoading = false;
    renderTasksPanel();
  }
}

async function completeTask(taskId: string): Promise<void> {
  if (!isValidId(taskId)) return;
  state.tasksError = null;
  try {
    const res = await fetch(`${API_BASE}/tasks/${encodeURIComponent(taskId)}/complete`, {
      method: 'PATCH',
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    await fetchTasks();
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to complete task:', err);
    state.tasksError = err instanceof Error ? err.message : 'Failed to complete task.';
    renderTasksPanel();
  }
}

async function deleteTask(taskId: string): Promise<void> {
  if (!isValidId(taskId)) return;
  state.tasksError = null;
  try {
    const res = await fetch(`${API_BASE}/tasks/${encodeURIComponent(taskId)}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    await fetchTasks();
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to delete task:', err);
    state.tasksError = err instanceof Error ? err.message : 'Failed to delete task.';
    renderTasksPanel();
  }
}

export function initTasksPanel(container: HTMLElement): void {
  panelEl = container;
  panelEl.addEventListener('click', (event) => {
    const btn = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!btn) return;
    event.stopPropagation();
    const action = btn.dataset.action;
    const taskId = btn.dataset.id;
    if (!taskId || !isValidId(taskId)) return;

    if (action === 'complete-task') {
      void completeTask(taskId);
    } else if (action === 'delete-task') {
      void deleteTask(taskId);
    }
  });

  renderTasksPanel();
}
