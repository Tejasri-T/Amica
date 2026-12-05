import { clearChildren, el, setStaticSvg } from '../dom';
import { ICONS } from '../icons';
import { renderMarkdownInto } from '../markdown';
import {
  API_BASE,
  DISMISSED_BRIEFING_KEY,
  state,
  type BriefingData,
} from '../state';

let slotContainer: HTMLElement | null = null;
let onPromptSelect: ((prompt: string) => void) | null = null;
let onVisibilityChange: (() => void) | null = null;

function clearDismissedStorage(): void {
  state.dismissedBriefingFingerprint = null;
  try {
    localStorage.removeItem(DISMISSED_BRIEFING_KEY);
  } catch {
    // Ignore storage errors
  }
}

function persistDismissedFingerprint(fingerprint: string): void {
  state.dismissedBriefingFingerprint = fingerprint;
  try {
    localStorage.setItem(DISMISSED_BRIEFING_KEY, fingerprint);
  } catch {
    // Ignore storage errors
  }
}

export function isBriefingVisible(): boolean {
  const b = state.briefing;
  if (!b || !b.has_briefing || !b.signal_fingerprint) return false;
  return b.signal_fingerprint !== state.dismissedBriefingFingerprint;
}

export function renderBriefingCard(): void {
  if (!slotContainer) return;
  clearChildren(slotContainer);

  if (state.briefingLoading && !state.briefing) {
    slotContainer.style.display = 'none';
    onVisibilityChange?.();
    return;
  }

  if (state.briefingError) {
    const errCard = el('div', { className: 'briefing-card briefing-card-error' });
    const row = el('div', { className: 'briefing-header' });
    row.append(
      el('span', { className: 'briefing-badge', text: 'PROACTIVE BRIEFING' }),
      el('button', {
        className: 'briefing-btn',
        text: 'RETRY',
        attrs: { type: 'button', 'data-action': 'refresh-briefing' },
      })
    );
    errCard.append(row, el('div', { className: 'briefing-summary', text: state.briefingError }));
    slotContainer.appendChild(errCard);
    slotContainer.style.display = 'block';
    onVisibilityChange?.();
    return;
  }

  if (!isBriefingVisible() || !state.briefing) {
    slotContainer.style.display = 'none';
    onVisibilityChange?.();
    return;
  }

  const briefing = state.briefing;
  const card = el('div', { className: 'briefing-card', id: 'briefing-card' });

  const header = el('div', { className: 'briefing-header' });
  const titleGroup = el('div', { className: 'briefing-title-group' });
  titleGroup.append(
    el('span', { className: 'briefing-dot' }),
    el('span', { className: 'briefing-badge', text: 'PROACTIVE BRIEFING' })
  );

  const actions = el('div', { className: 'briefing-actions' });
  const refreshBtn = el('button', {
    className: 'briefing-btn',
    title: 'Refresh proactive briefing',
    attrs: {
      type: 'button',
      'data-action': 'refresh-briefing',
    },
  });
  if (state.briefingLoading) {
    refreshBtn.setAttribute('disabled', 'true');
  }
  const refreshIcon = el('span', { className: 'briefing-btn-icon' });
  setStaticSvg(refreshIcon, ICONS.refresh);
  refreshBtn.append(refreshIcon, el('span', { text: state.briefingLoading ? 'CHECKING...' : 'REFRESH' }));

  const dismissBtn = el('button', {
    className: 'briefing-btn briefing-dismiss-btn',
    text: 'DISMISS',
    title: 'Dismiss until schedule signals change',
    attrs: {
      type: 'button',
      'data-action': 'dismiss-briefing',
    },
  });

  actions.append(refreshBtn, dismissBtn);
  header.append(titleGroup, actions);
  card.appendChild(header);

  if (briefing.summary) {
    const summaryEl = el('div', { className: 'briefing-summary markdown-body' });
    renderMarkdownInto(summaryEl, briefing.summary);
    card.appendChild(summaryEl);
  }

  if (Array.isArray(briefing.items) && briefing.items.length > 0) {
    const list = el('ul', { className: 'briefing-items' });
    const visibleItems = briefing.items.slice(0, 5);
    for (const item of visibleItems) {
      const li = el('li', { className: 'briefing-item' });
      const tagLabel =
        item.type === 'overdue'
          ? 'OVERDUE'
          : item.type === 'overlap'
            ? 'OVERLAP'
            : item.type === 'overloaded_day'
              ? 'WORKLOAD'
              : 'DEADLINE';
      li.append(
        el('span', { className: `briefing-item-tag briefing-tag-${tagLabel.toLowerCase()}`, text: tagLabel }),
        el('span', { className: 'briefing-item-text', text: item.message })
      );
      list.appendChild(li);
    }
    if (briefing.items.length > 5) {
      list.appendChild(
        el('li', {
          className: 'briefing-item briefing-item-more',
          text: `+${briefing.items.length - 5} more signal(s)`,
        })
      );
    }
    card.appendChild(list);
  }

  if (Array.isArray(briefing.suggestions) && briefing.suggestions.length > 0) {
    const chips = el('div', { className: 'briefing-chips' });
    for (const suggestion of briefing.suggestions) {
      const chip = el('button', {
        className: 'briefing-chip',
        text: suggestion,
        attrs: {
          type: 'button',
          'data-action': 'briefing-chip',
          'data-prompt': suggestion,
        },
      });
      chips.appendChild(chip);
    }
    card.appendChild(chips);
  }

  slotContainer.appendChild(card);
  slotContainer.style.display = 'block';
  onVisibilityChange?.();
}

export async function fetchBriefing(explicitRefresh = false): Promise<void> {
  if (explicitRefresh) {
    clearDismissedStorage();
  }
  state.briefingLoading = true;
  state.briefingError = null;
  renderBriefingCard();

  try {
    const res = await fetch(`${API_BASE}/briefing`);
    if (!res.ok) {
      throw new Error(`Server error: ${res.status}`);
    }
    const data = (await res.json()) as BriefingData;
    state.briefing = data;
    if (!data.has_briefing) {
      // Signals are resolved; ensure card hides automatically
      state.briefing = {
        has_briefing: false,
        signal_fingerprint: null,
        items: [],
        summary: null,
        suggestions: [],
      };
    }
  } catch (err) {
    console.warn('Failed to fetch proactive briefing:', err);
    if (explicitRefresh) {
      state.briefingError = 'Unable to refresh proactive briefing right now.';
    }
  } finally {
    state.briefingLoading = false;
    renderBriefingCard();
  }
}

export function initBriefingSlot(
  slot: HTMLElement,
  promptCallback: (prompt: string) => void,
  visibilityCallback?: () => void
): void {
  slotContainer = slot;
  onPromptSelect = promptCallback;
  onVisibilityChange = visibilityCallback ?? null;

  slotContainer.addEventListener('click', (event) => {
    const target = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!target) return;
    const action = target.dataset.action;

    if (action === 'dismiss-briefing') {
      const fp = state.briefing?.signal_fingerprint;
      if (fp) {
        persistDismissedFingerprint(fp);
      }
      renderBriefingCard();
    } else if (action === 'refresh-briefing') {
      void fetchBriefing(true);
    } else if (action === 'briefing-chip') {
      const prompt = target.dataset.prompt;
      if (prompt && onPromptSelect) {
        onPromptSelect(prompt);
      }
    }
  });
}
