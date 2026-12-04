import {
  clearChildren,
  createEmptyView,
  createLoadingView,
  createPanelHeader,
  el,
  isValidId,
  setStaticSvg,
} from '../dom';
import { ICONS } from '../icons';
import { API_BASE, MEMORY_CATEGORIES, state, type MemoryItem } from '../state';
import { fetchBriefing } from './briefing';

let panelEl: HTMLElement | null = null;

function createMemoryCard(mem: MemoryItem): HTMLElement {
  const isEditing = state.editingMemoryId === mem.id;
  const isSaving = state.memorySavingId === mem.id;
  const sourceLabel = mem.source === 'auto_extracted' ? 'AUTO' : 'EXPLICIT';
  const sourceClass =
    mem.source === 'auto_extracted' ? 'memory-source-auto' : 'memory-source-explicit';

  if (isEditing) {
    const card = el('div', {
      className: 'memory-card memory-card-editing',
      attrs: { 'data-memory-id': mem.id },
    });

    const top = el('div', { className: 'memory-card-top' });
    top.append(
      el('span', { className: 'memory-key', text: mem.key }),
      el('span', { className: `memory-source-badge ${sourceClass}`, text: sourceLabel })
    );

    const form = el('div', { className: 'memory-edit-form' });
    const selectEl = el('select', {
      className: 'memory-edit-select',
      id: `memory-edit-category-${mem.id}`,
      attrs: { 'data-role': 'memory-edit-category' },
    });
    if (isSaving) selectEl.disabled = true;

    for (const cat of MEMORY_CATEGORIES) {
      const opt = el('option', {
        text: cat.toUpperCase(),
        attrs: { value: cat },
      });
      if (cat === state.editingMemoryCategory) {
        opt.selected = true;
      }
      selectEl.appendChild(opt);
    }

    const inputEl = el('input', {
      className: 'memory-edit-input',
      id: `memory-edit-input-${mem.id}`,
      attrs: {
        type: 'text',
        'data-role': 'memory-edit-input',
      },
    });
    inputEl.value = state.editingMemoryContent;
    if (isSaving) inputEl.disabled = true;

    const actions = el('div', { className: 'memory-edit-actions' });
    const saveBtn = el('button', {
      className: 'memory-btn memory-save-btn',
      text: isSaving ? 'SAVING...' : 'SAVE',
      attrs: { type: 'button', 'data-action': 'save-memory', 'data-id': mem.id },
    });
    if (isSaving) saveBtn.disabled = true;

    const cancelBtn = el('button', {
      className: 'memory-btn memory-cancel-btn',
      text: 'CANCEL',
      attrs: { type: 'button', 'data-action': 'cancel-memory', 'data-id': mem.id },
    });
    if (isSaving) cancelBtn.disabled = true;

    actions.append(saveBtn, cancelBtn);
    form.append(selectEl, inputEl, actions);
    card.append(top, form);
    return card;
  }

  const card = el('div', {
    className: 'memory-card',
    attrs: { 'data-memory-id': mem.id },
  });

  const body = el('div', { className: 'memory-card-body' });
  const top = el('div', { className: 'memory-card-top' });
  top.append(
    el('span', { className: 'memory-key', text: mem.key }),
    el('span', { className: `memory-source-badge ${sourceClass}`, text: sourceLabel })
  );
  body.append(top, el('div', { className: 'memory-content', text: mem.content }));

  const actions = el('div', { className: 'memory-card-actions' });
  if (isValidId(mem.id)) {
    const editBtn = el('button', {
      className: 'task-action-btn memory-edit-btn',
      title: 'Edit memory',
      attrs: { type: 'button', 'data-action': 'edit-memory', 'data-id': mem.id },
    });
    setStaticSvg(editBtn, ICONS.edit);

    const deleteBtn = el('button', {
      className: 'task-action-btn task-delete-btn memory-delete-btn',
      title: 'Delete memory',
      attrs: { type: 'button', 'data-action': 'delete-memory', 'data-id': mem.id },
    });
    setStaticSvg(deleteBtn, ICONS.trash);

    actions.append(editBtn, deleteBtn);
  }

  card.append(body, actions);
  return card;
}

export function renderMemoryPanel(): void {
  if (!panelEl) return;
  clearChildren(panelEl);

  if (state.memoriesLoading) {
    panelEl.appendChild(createPanelHeader('Personal Memory', 'LOADING...'));
    const content = el('div', { className: 'panel-content' });
    content.appendChild(createLoadingView('Fetching stored memories...'));
    panelEl.appendChild(content);
    return;
  }

  const meta =
    state.memoriesList.length === 0 ? '0 FACTS' : `${state.memoriesList.length} STORED`;
  panelEl.appendChild(createPanelHeader('Personal Memory', meta));

  const content = el('div', { className: 'panel-content' });

  if (state.memoryError) {
    content.appendChild(el('div', { className: 'memory-error-banner', text: state.memoryError }));
  }

  if (state.memoriesList.length === 0) {
    content.appendChild(
      createEmptyView(ICONS.emptyMemory, 'No Memories Stored', [
        'Share preferences, routines, dietary notes, or goals in chat.',
        'Amica will remember them here for you to inspect, edit, or remove.',
      ])
    );
    panelEl.appendChild(content);
    return;
  }

  const grouped: Record<string, MemoryItem[]> = {};
  for (const mem of state.memoriesList) {
    const cat = mem.category || 'fact';
    if (!grouped[cat]) grouped[cat] = [];
    grouped[cat].push(mem);
  }

  const orderedCategories = [
    ...MEMORY_CATEGORIES.filter((c) => grouped[c]?.length),
    ...Object.keys(grouped).filter(
      (c) => !MEMORY_CATEGORIES.includes(c as (typeof MEMORY_CATEGORIES)[number])
    ),
  ];

  for (const category of orderedCategories) {
    const items = grouped[category] || [];
    const groupEl = el('div', { className: 'memory-category-group' });
    groupEl.appendChild(
      el('div', {
        className: 'task-section-label',
        text: `${category.toUpperCase()} (${items.length})`,
      })
    );
    const list = el('div', { className: 'memory-list' });
    for (const mem of items) {
      list.appendChild(createMemoryCard(mem));
    }
    groupEl.appendChild(list);
    content.appendChild(groupEl);
  }

  panelEl.appendChild(content);

  if (state.editingMemoryId) {
    const activeInput = panelEl.querySelector<HTMLInputElement>(
      `#memory-edit-input-${CSS.escape(state.editingMemoryId)}`
    );
    activeInput?.focus();
  }
}

export async function fetchMemories(): Promise<void> {
  state.memoriesLoading = true;
  state.memoryError = null;
  renderMemoryPanel();

  try {
    const res = await fetch(`${API_BASE}/memories`);
    if (!res.ok) throw new Error(`Server error: ${res.status}`);
    const data = (await res.json()) as { memories?: MemoryItem[] };
    state.memoriesList = Array.isArray(data.memories) ? data.memories : [];
  } catch (err) {
    console.error('Failed to fetch memories:', err);
    state.memoryError = 'Unable to load memories from the server.';
    state.memoriesList = [];
  } finally {
    state.memoriesLoading = false;
    renderMemoryPanel();
  }
}

async function updateMemory(memoryId: string, content: string, category: string): Promise<void> {
  if (!isValidId(memoryId)) return;
  const trimmed = content.trim();
  if (!trimmed) {
    state.memoryError = 'Memory content cannot be empty.';
    renderMemoryPanel();
    return;
  }

  state.memorySavingId = memoryId;
  state.memoryError = null;
  renderMemoryPanel();

  try {
    const res = await fetch(`${API_BASE}/memories/${encodeURIComponent(memoryId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: trimmed, category }),
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    const data = (await res.json()) as { memory?: MemoryItem };
    if (data.memory) {
      state.memoriesList = state.memoriesList.map((m) => (m.id === memoryId ? data.memory! : m));
    } else {
      await fetchMemories();
    }
    state.editingMemoryId = null;
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to update memory:', err);
    state.memoryError = err instanceof Error ? err.message : 'Failed to update memory.';
  } finally {
    state.memorySavingId = null;
    renderMemoryPanel();
  }
}

async function deleteMemory(memoryId: string): Promise<void> {
  if (!isValidId(memoryId)) return;
  state.memoryError = null;
  try {
    const res = await fetch(`${API_BASE}/memories/${encodeURIComponent(memoryId)}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const errData = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(errData.detail || `Server error: ${res.status}`);
    }
    state.memoriesList = state.memoriesList.filter((m) => m.id !== memoryId);
    if (state.editingMemoryId === memoryId) {
      state.editingMemoryId = null;
    }
    void fetchBriefing(false);
  } catch (err) {
    console.error('Failed to delete memory:', err);
    state.memoryError = err instanceof Error ? err.message : 'Failed to delete memory.';
  }
  renderMemoryPanel();
}

export function initMemoryPanel(container: HTMLElement): void {
  panelEl = container;

  panelEl.addEventListener('click', (event) => {
    const btn = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!btn) return;
    event.stopPropagation();

    const action = btn.dataset.action;
    const memId = btn.dataset.id;

    if (action === 'edit-memory' && memId) {
      const target = state.memoriesList.find((m) => m.id === memId);
      if (target) {
        state.editingMemoryId = target.id;
        state.editingMemoryContent = target.content;
        state.editingMemoryCategory = target.category;
        state.memoryError = null;
        renderMemoryPanel();
      }
    } else if (action === 'delete-memory' && memId) {
      void deleteMemory(memId);
    } else if (action === 'save-memory' && memId) {
      void updateMemory(memId, state.editingMemoryContent, state.editingMemoryCategory);
    } else if (action === 'cancel-memory') {
      state.editingMemoryId = null;
      state.memoryError = null;
      renderMemoryPanel();
    }
  });

  panelEl.addEventListener('input', (event) => {
    const target = event.target as HTMLElement | null;
    if (target instanceof HTMLInputElement && target.dataset.role === 'memory-edit-input') {
      state.editingMemoryContent = target.value;
    }
  });

  panelEl.addEventListener('change', (event) => {
    const target = event.target as HTMLElement | null;
    if (target instanceof HTMLSelectElement && target.dataset.role === 'memory-edit-category') {
      state.editingMemoryCategory = target.value;
    }
  });

  panelEl.addEventListener('keydown', (event: KeyboardEvent) => {
    const target = event.target as HTMLElement | null;
    if (!(target instanceof HTMLInputElement) || target.dataset.role !== 'memory-edit-input') {
      return;
    }
    if (event.key === 'Enter' && state.editingMemoryId) {
      event.preventDefault();
      void updateMemory(
        state.editingMemoryId,
        target.value,
        state.editingMemoryCategory
      );
    } else if (event.key === 'Escape') {
      state.editingMemoryId = null;
      state.memoryError = null;
      renderMemoryPanel();
    }
  });

  renderMemoryPanel();
}
