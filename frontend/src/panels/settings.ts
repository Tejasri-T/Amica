import { clearChildren, createPanelHeader, el } from '../dom';
import { API_BASE, state } from '../state';
import { clearCurrentThreadContext, startNewConversation } from './chat';

let panelEl: HTMLElement | null = null;
let onNavigateToChat: (() => void) | null = null;

interface HealthCheckState {
  status: 'idle' | 'checking' | 'online' | 'error';
  message: string;
  latencyMs: number | null;
}

const healthState: HealthCheckState = {
  status: 'idle',
  message: 'Click Check Health to verify backend connectivity.',
  latencyMs: null,
};

let threadFeedback: string | null = null;
let copyFeedback = false;

export function renderSettingsPanel(): void {
  if (!panelEl) return;
  clearChildren(panelEl);

  panelEl.appendChild(createPanelHeader('System Settings', 'THREAD & DIAGNOSTICS'));
  const content = el('div', { className: 'panel-content' });

  const grid = el('div', { className: 'settings-grid' });

  // 1 & 2: Thread Controls Card
  const threadCard = el('div', { className: 'settings-card' });
  threadCard.append(
    el('div', { className: 'settings-card-title', text: 'Conversation Thread' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Start a fresh conversation thread (keeps previous threads intact) or explicitly wipe the active thread context on the server.',
    })
  );

  // Control 3: Current Thread ID (read-only + copy)
  const idRow = el('div', { className: 'settings-thread-row' });
  const idInput = el('input', {
    className: 'settings-thread-input',
    id: 'settings-thread-id',
    attrs: {
      type: 'text',
      readonly: 'true',
      'aria-label': 'Current Thread ID',
    },
  });
  idInput.value = state.threadId;

  const copyBtn = el('button', {
    className: 'settings-btn',
    text: copyFeedback ? 'COPIED' : 'COPY ID',
    attrs: { type: 'button', 'data-action': 'copy-thread-id' },
  });
  idRow.append(idInput, copyBtn);
  threadCard.appendChild(idRow);

  const actions = el('div', { className: 'settings-actions' });
  const newConvBtn = el('button', {
    className: 'settings-btn settings-btn-primary',
    text: 'NEW CONVERSATION',
    title: 'Select a new thread ID and clear the local chat view without deleting old history',
    attrs: { type: 'button', 'data-action': 'new-conversation' },
  });
  if (state.isStreaming) newConvBtn.disabled = true;

  const clearCtxBtn = el('button', {
    className: 'settings-btn settings-btn-danger',
    text: 'CLEAR THREAD CONTEXT',
    title: 'Delete saved conversation history for the current thread ID on the server',
    attrs: { type: 'button', 'data-action': 'clear-thread-context' },
  });
  if (state.isStreaming) clearCtxBtn.disabled = true;

  actions.append(newConvBtn, clearCtxBtn);
  threadCard.appendChild(actions);

  if (threadFeedback) {
    threadCard.appendChild(el('div', { className: 'settings-feedback', text: threadFeedback }));
  }

  // Control 4: Backend Health Check Card
  const healthCard = el('div', { className: 'settings-card' });
  healthCard.append(
    el('div', { className: 'settings-card-title', text: 'Backend Health Check' }),
    el('div', {
      className: 'settings-card-desc',
      text: `Endpoint: ${API_BASE}/health`,
    })
  );

  const healthRow = el('div', { className: 'settings-health-row' });
  const badgeClass =
    healthState.status === 'online'
      ? 'settings-health-badge health-online'
      : healthState.status === 'error'
        ? 'settings-health-badge health-error'
        : 'settings-health-badge';
  const badgeLabel =
    healthState.status === 'online'
      ? `ONLINE${healthState.latencyMs !== null ? ` · ${healthState.latencyMs} MS` : ''}`
      : healthState.status === 'checking'
        ? 'CHECKING...'
        : healthState.status === 'error'
          ? 'UNREACHABLE'
          : 'IDLE';

  healthRow.append(
    el('span', { className: badgeClass, text: badgeLabel }),
    el('button', {
      className: 'settings-btn',
      text: healthState.status === 'checking' ? 'PINGING...' : 'CHECK HEALTH',
      attrs: { type: 'button', 'data-action': 'check-health' },
    })
  );
  healthCard.append(
    healthRow,
    el('div', { className: 'settings-feedback', text: healthState.message })
  );

  grid.append(threadCard, healthCard);
  content.appendChild(grid);
  panelEl.appendChild(content);
}

export async function runBackendHealthCheck(): Promise<void> {
  healthState.status = 'checking';
  healthState.message = 'Pinging backend health endpoint...';
  renderSettingsPanel();

  const started = performance.now();
  try {
    const res = await fetch(`${API_BASE}/health`);
    const elapsed = Math.round(performance.now() - started);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = (await res.json()) as { status?: string; timestamp?: string };
    healthState.status = 'online';
    healthState.latencyMs = elapsed;
    healthState.message = `Status: ${data.status || 'healthy'} (${elapsed} ms)`;
  } catch (err) {
    const elapsed = Math.round(performance.now() - started);
    healthState.status = 'error';
    healthState.latencyMs = elapsed;
    healthState.message =
      err instanceof Error ? `Check failed: ${err.message}` : 'Backend unreachable.';
  }
  renderSettingsPanel();
}

async function copyThreadId(): Promise<void> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(state.threadId);
    } else {
      const input = panelEl?.querySelector<HTMLInputElement>('#settings-thread-id');
      input?.select();
      document.execCommand('copy');
    }
    copyFeedback = true;
    renderSettingsPanel();
    window.setTimeout(() => {
      copyFeedback = false;
      if (state.activeTab === 'settings') renderSettingsPanel();
    }, 1500);
  } catch {
    threadFeedback = 'Unable to copy automatically; select the Thread ID field manually.';
    renderSettingsPanel();
  }
}

export function initSettingsPanel(
  container: HTMLElement,
  switchToChatCallback: () => void
): void {
  panelEl = container;
  onNavigateToChat = switchToChatCallback;

  panelEl.addEventListener('click', (event) => {
    const btn = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;

    if (action === 'new-conversation') {
      threadFeedback = null;
      startNewConversation(() => {
        onNavigateToChat?.();
      });
      renderSettingsPanel();
    } else if (action === 'clear-thread-context') {
      if (state.isStreaming) return;
      void clearCurrentThreadContext()
        .then(() => {
          threadFeedback = `Cleared server context for thread '${state.threadId}'.`;
          renderSettingsPanel();
        })
        .catch((err) => {
          threadFeedback =
            err instanceof Error ? `Failed to clear context: ${err.message}` : 'Failed to clear context.';
          renderSettingsPanel();
        });
    } else if (action === 'copy-thread-id') {
      void copyThreadId();
    } else if (action === 'check-health') {
      void runBackendHealthCheck();
    }
  });

  renderSettingsPanel();
}
