import { ICONS } from './icons';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ALLOWED_PRIORITIES = new Set(['high', 'medium', 'low']);
const ALLOWED_STATUSES = new Set(['pending', 'in_progress', 'completed']);

let sidebarOpen = false;
let registeredSidebar: HTMLElement | null = null;
let registeredBackdrop: HTMLElement | null = null;

/** Register the sidebar and backdrop elements controlled by sidebar toggle buttons. */
export function registerSidebarShell(sidebar: HTMLElement, backdrop: HTMLElement): void {
  registeredSidebar = sidebar;
  registeredBackdrop = backdrop;
  setSidebarOpen(false);
}

export function isSidebarOpen(): boolean {
  return sidebarOpen;
}

/** Open or close the responsive navigation sidebar and sync all toggle buttons. */
export function setSidebarOpen(open: boolean): void {
  sidebarOpen = open;
  registeredSidebar?.classList.toggle('is-open', open);
  registeredBackdrop?.classList.toggle('is-open', open);
  document.querySelectorAll<HTMLButtonElement>('.sidebar-toggle-btn').forEach((btn) => {
    btn.classList.toggle('is-open', open);
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    btn.setAttribute('aria-label', open ? 'Close navigation sidebar' : 'Open navigation sidebar');
    btn.title = open ? 'Close sidebar' : 'Open sidebar';
    setStaticSvg(btn, open ? ICONS.sidebarClose : ICONS.sidebarOpen);
  });
}

/** Focus the currently visible sidebar toggle button (e.g. after pressing Escape). */
export function focusActiveSidebarToggle(): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>('.sidebar-toggle-btn');
  for (const btn of buttons) {
    if (!btn.closest('.hud-sidebar') && btn.offsetParent !== null) {
      btn.focus();
      return;
    }
  }
}

/** Create a HUD-themed sidebar toggle button synchronized with sidebar open state. */
export function createSidebarToggleButton(options?: { id?: string }): HTMLButtonElement {
  const btn = el('button', {
    className: `sidebar-toggle-btn${sidebarOpen ? ' is-open' : ''}`,
    id: options?.id,
    title: sidebarOpen ? 'Close sidebar' : 'Open sidebar',
    attrs: {
      type: 'button',
      'aria-label': sidebarOpen ? 'Close navigation sidebar' : 'Open navigation sidebar',
      'aria-expanded': sidebarOpen ? 'true' : 'false',
      'aria-controls': 'hud-sidebar',
    },
  });
  setStaticSvg(btn, sidebarOpen ? ICONS.sidebarClose : ICONS.sidebarOpen);
  btn.addEventListener('click', () => {
    setSidebarOpen(!sidebarOpen);
  });
  return btn;
}

/** Create an HTML element with optional className and textContent. */
export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  options?: {
    className?: string;
    text?: string;
    id?: string;
    title?: string;
    attrs?: Record<string, string>;
  }
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (options?.className) node.className = options.className;
  if (options?.text !== undefined) node.textContent = options.text;
  if (options?.id) node.id = options.id;
  if (options?.title) node.title = options.title;
  if (options?.attrs) {
    for (const [k, v] of Object.entries(options.attrs)) {
      node.setAttribute(k, v);
    }
  }
  return node;
}

/** Remove all child nodes safely without touching innerHTML. */
export function clearChildren(container: Element): void {
  container.replaceChildren();
}

/** Set a static SVG icon string into an element (only for trusted static ICONS). */
export function setStaticSvg(container: Element, svgMarkup: string): void {
  const normalized = /^\s*<svg\b(?![^>]*\bxmlns=)/i.test(svgMarkup)
    ? svgMarkup.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"')
    : svgMarkup;
  const parser = new DOMParser();
  const doc = parser.parseFromString(normalized, 'image/svg+xml');
  const svgEl = doc.documentElement;
  if (
    svgEl &&
    svgEl.nodeName.toLowerCase() === 'svg' &&
    svgEl.namespaceURI === 'http://www.w3.org/2000/svg'
  ) {
    container.replaceChildren(document.importNode(svgEl, true));
  }
}

/** Validate a UUID string before interpolating into API paths or dataset attributes. */
export function isValidId(value: unknown): value is string {
  return typeof value === 'string' && UUID_RE.test(value.trim());
}

/** Allow only http: and https: URLs. */
export function isSafeHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

/** Normalize task priority against the allowed palette classes. */
export function normalizePriority(value: unknown): 'high' | 'medium' | 'low' {
  if (typeof value === 'string') {
    const lower = value.trim().toLowerCase();
    if (ALLOWED_PRIORITIES.has(lower)) {
      return lower as 'high' | 'medium' | 'low';
    }
  }
  return 'medium';
}

/** Normalize task status against allowed values. */
export function normalizeStatus(value: unknown): 'pending' | 'in_progress' | 'completed' {
  if (typeof value === 'string') {
    const lower = value.trim().toLowerCase();
    if (ALLOWED_STATUSES.has(lower)) {
      return lower as 'pending' | 'in_progress' | 'completed';
    }
  }
  return 'pending';
}

/** Parse positive duration_minutes safely; return null if invalid or absent. */
export function parseDurationMinutes(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const num = typeof value === 'number' ? value : Number.parseInt(String(value), 10);
  if (!Number.isFinite(num) || num <= 0) return null;
  return num;
}

/** Parse YYYY-MM-DD (or ISO timestamp) into a local Date without Invalid Date crashes. */
export function parseLocalDate(dateStr: string | null | undefined): Date | null {
  if (!dateStr || typeof dateStr !== 'string') return null;
  const trimmed = dateStr.trim();
  if (!trimmed) return null;
  const isoCandidate = /^\d{4}-\d{2}-\d{2}$/.test(trimmed) ? `${trimmed}T00:00:00` : trimmed;
  const ts = Date.parse(isoCandidate);
  if (Number.isNaN(ts)) return null;
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** Format a task's due date & time safely with a graceful fallback label. */
export function formatTaskDueDate(
  dueDate: string | null | undefined,
  dueTime?: string | null | undefined
): string {
  if (!dueDate) return '';
  const parsed = parseLocalDate(dueDate);
  if (!parsed) return 'Invalid date';

  let label = parsed.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
  if (dueTime && typeof dueTime === 'string' && /^\d{2}:\d{2}/.test(dueTime.trim())) {
    label += ` at ${dueTime.trim().substring(0, 5)}`;
  }
  return label;
}

/** Build a centered loading indicator node. */
export function createLoadingView(message: string): HTMLElement {
  const wrap = el('div', { className: 'panel-loading' });
  const indicator = el('div', { className: 'typing-indicator' });
  indicator.append(
    el('div', { className: 'typing-dot' }),
    el('div', { className: 'typing-dot' }),
    el('div', { className: 'typing-dot' })
  );
  wrap.append(indicator, el('span', { text: message }));
  return wrap;
}

/** Build a centered empty-state node using safe DOM APIs. */
export function createEmptyView(svgMarkup: string, title: string, lines: string[]): HTMLElement {
  const wrap = el('div', { className: 'panel-empty' });
  const iconWrap = el('div', { className: 'panel-empty-icon' });
  setStaticSvg(iconWrap, svgMarkup);

  const sub = el('div', { className: 'panel-empty-sub' });
  lines.forEach((line, idx) => {
    if (idx > 0) sub.appendChild(document.createElement('br'));
    sub.appendChild(document.createTextNode(line));
  });

  wrap.append(iconWrap, el('div', { className: 'panel-empty-title', text: title }), sub);
  return wrap;
}

/** Build a panel header element with sidebar toggle, title, and metadata badge. */
export function createPanelHeader(title: string, meta: string): HTMLElement {
  const header = el('div', { className: 'panel-header' });
  const left = el('div', { className: 'panel-header-left' });
  left.append(
    createSidebarToggleButton(),
    el('span', { className: 'panel-header-title', text: title })
  );
  header.append(left, el('span', { className: 'panel-header-meta', text: meta }));
  return header;
}
