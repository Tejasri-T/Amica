import './style.css';
import {
  clearChildren,
  createSidebarToggleButton,
  el,
  focusActiveSidebarToggle,
  isSidebarOpen,
  registerSidebarShell,
  setSidebarOpen,
  setStaticSvg,
} from './dom';
import { ICONS } from './icons';
import { fetchBriefing } from './panels/briefing';
import { fetchChatHistory, initChatPanel, updateChatVibePill } from './panels/chat';
import { initEmailPanel, refreshEmailPanel } from './panels/email';
import { initHealthPanel, leaveHealthPanel, openHealthPanel } from './panels/health';
import { fetchMemories, initMemoryPanel } from './panels/memory';
import { fetchSchedule, initSchedulePanel } from './panels/schedule';
import {
  fetchLlmStatus,
  fetchPersonalityPreferences,
  fetchTranscriptionStatus,
  initSettingsPanel,
  renderSettingsPanel,
  runBackendHealthCheck,
} from './panels/settings';
import { fetchTasks, initTasksPanel } from './panels/tasks';
import { getDateString, getTimeString, isAppTab, parseTabHash, state, type AppTab } from './state';

const panelContainers: Partial<Record<AppTab, HTMLElement>> = {};
const navItems: Partial<Record<AppTab, HTMLElement>> = {};

function createSidebarItem(tab: AppTab, iconSvg: string, label: string, id: string): HTMLElement {
  const item = el('div', {
    className: `sidebar-item${state.activeTab === tab ? ' active' : ''}`,
    id,
    attrs: { 'data-panel': tab, role: 'button', tabindex: '0' },
  });
  const iconWrap = el('span', { className: 'sidebar-icon-wrap' });
  setStaticSvg(iconWrap, iconSvg);
  item.append(iconWrap, el('span', { text: label }));
  navItems[tab] = item;
  return item;
}

let shellListenersBound = false;
let keydownHandler: ((event: KeyboardEvent) => void) | null = null;
let mobileMediaQuery: MediaQueryList | null = null;
let mobileMediaHandler: ((event: MediaQueryListEvent) => void) | null = null;
let hashChangeHandler: (() => void) | null = null;

export function teardownShellListeners(): void {
  if (keydownHandler) {
    document.removeEventListener('keydown', keydownHandler);
    keydownHandler = null;
  }
  if (mobileMediaQuery && mobileMediaHandler) {
    mobileMediaQuery.removeEventListener('change', mobileMediaHandler);
    mobileMediaQuery = null;
    mobileMediaHandler = null;
  }
  if (hashChangeHandler) {
    window.removeEventListener('hashchange', hashChangeHandler);
    hashChangeHandler = null;
  }
  shellListenersBound = false;
}

export function switchTab(
  tab: AppTab,
  options?: { syncHash?: boolean; force?: boolean },
): void {
  const syncHash = options?.syncHash ?? true;
  const force = options?.force ?? false;

  if (isSidebarOpen()) {
    setSidebarOpen(false);
  }

  if (!force && state.activeTab === tab) {
    if (syncHash && parseTabHash(window.location.hash) !== tab) {
      window.location.hash = tab;
    }
    return;
  }

  const prevTab = state.activeTab;
  state.activeTab = tab;

  if (syncHash && parseTabHash(window.location.hash) !== tab) {
    window.location.hash = tab;
  }

  if (prevTab === 'health' && tab !== 'health') {
    leaveHealthPanel();
  }

  for (const [key, navEl] of Object.entries(navItems)) {
    if (!navEl) continue;
    navEl.classList.toggle('active', key === tab);
  }

  for (const [key, panelEl] of Object.entries(panelContainers)) {
    if (!panelEl) continue;
    panelEl.style.display = key === tab ? 'flex' : 'none';
  }

  if (tab === 'chat') {
    updateChatVibePill();
    if (state.briefingDirty) {
      state.briefingDirty = false;
      void fetchBriefing(false);
    }
  } else if (tab === 'tasks') {
    void fetchTasks();
  } else if (tab === 'calendar') {
    void fetchSchedule();
  } else if (tab === 'email') {
    void refreshEmailPanel();
  } else if (tab === 'health') {
    openHealthPanel();
  } else if (tab === 'memory') {
    void fetchMemories();
  } else if (tab === 'settings') {
    renderSettingsPanel();
    void fetchPersonalityPreferences();
    void runBackendHealthCheck();
    void fetchTranscriptionStatus();
    void fetchLlmStatus();
  }
}

function mountAppShell(): void {
  const app = document.getElementById('app');
  if (!app) return;
  clearChildren(app);

  // Decorative HUD overlays
  app.append(
    el('div', { className: 'scanline-overlay' }),
    el('div', { className: 'grid-bg' }),
    el('div', { className: 'vignette' }),
    el('div', { className: 'hud-corner hud-corner--tl' }),
    el('div', { className: 'hud-corner hud-corner--tr' }),
    el('div', { className: 'hud-corner hud-corner--bl' }),
    el('div', { className: 'hud-corner hud-corner--br' })
  );

  // Header
  const header = el('header', { className: 'hud-header', id: 'hud-header' });
  const logo = el('div', { className: 'hud-logo' });
  const logoIcon = el('div', { className: 'hud-logo-icon' });
  setStaticSvg(logoIcon, ICONS.logo);
  const logoTextWrap = el('div');
  logoTextWrap.append(
    el('div', { className: 'hud-logo-text', text: 'AMICA' }),
    el('div', { className: 'hud-logo-sub', text: 'Personal Life Assistant' })
  );
  logo.append(logoIcon, logoTextWrap);

  const statusWrap = el('div', { className: 'hud-status' });
  const onlineItem = el('div', { className: 'hud-status-item' });
  onlineItem.append(el('div', { className: 'status-dot' }), el('span', { text: 'SYSTEM ONLINE' }));

  const clockItem = el('div', { className: 'hud-status-item' });
  const clockSpan = el('span', { id: 'clock', text: getTimeString() });
  clockItem.appendChild(clockSpan);

  const dateItem = el('div', { className: 'hud-status-item' });
  const dateSpan = el('span', { id: 'hud-date', text: getDateString() });
  dateItem.appendChild(dateSpan);

  statusWrap.append(onlineItem, clockItem, dateItem);
  header.append(logo, statusWrap);

  // Main layout
  const main = el('main', { className: 'hud-main' });

  // Sidebar backdrop (mobile drawer overlay)
  const sidebarBackdrop = el('div', {
    className: 'sidebar-backdrop',
    id: 'sidebar-backdrop',
    attrs: { 'aria-hidden': 'true' },
  });

  // Sidebar
  const sidebar = el('aside', { className: 'hud-sidebar', id: 'hud-sidebar' });
  registerSidebarShell(sidebar, sidebarBackdrop);

  sidebarBackdrop.addEventListener('click', () => {
    setSidebarOpen(false);
  });

  if (!shellListenersBound) {
    shellListenersBound = true;
    keydownHandler = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isSidebarOpen()) {
        setSidebarOpen(false);
        focusActiveSidebarToggle();
      }
    };
    document.addEventListener('keydown', keydownHandler);

    mobileMediaQuery = window.matchMedia('(max-width: 768px)');
    mobileMediaHandler = (e: MediaQueryListEvent) => {
      if (!e.matches && isSidebarOpen()) {
        setSidebarOpen(false);
      }
    };
    mobileMediaQuery.addEventListener('change', mobileMediaHandler);

    hashChangeHandler = () => {
      const parsed = parseTabHash(window.location.hash);
      const nextTab: AppTab = parsed ?? 'chat';
      if (parsed === null || window.location.hash !== `#${nextTab}`) {
        window.history.replaceState(window.history.state, '', `#${nextTab}`);
      }
      if (nextTab !== state.activeTab) {
        switchTab(nextTab, { syncHash: false });
      }
    };
    window.addEventListener('hashchange', hashChangeHandler);
  }

  const drawerBar = el('div', { className: 'sidebar-drawer-bar' });
  drawerBar.append(
    el('span', { className: 'sidebar-drawer-title', text: 'System Menu' }),
    createSidebarToggleButton({ id: 'sidebar-drawer-close-btn' })
  );

  const navSection = el('div', { className: 'sidebar-section' });
  navSection.append(
    el('div', { className: 'sidebar-label', text: 'Navigation' }),
    createSidebarItem('chat', ICONS.chat, 'Chat', 'nav-chat'),
    createSidebarItem('tasks', ICONS.tasks, 'Tasks', 'nav-tasks'),
    createSidebarItem('calendar', ICONS.calendar, 'Schedule', 'nav-calendar'),
    createSidebarItem('email', ICONS.mail, 'Email', 'nav-email'),
    createSidebarItem('health', ICONS.health, 'Health', 'nav-health')
  );

  const sysSection = el('div', { className: 'sidebar-section' });
  sysSection.append(
    el('div', { className: 'sidebar-label', text: 'System' }),
    createSidebarItem('memory', ICONS.memory, 'Memory', 'nav-memory'),
    createSidebarItem('settings', ICONS.settings, 'Settings', 'nav-settings')
  );

  sidebar.append(drawerBar, navSection, sysSection);

  // Delegated sidebar navigation listener (bound ONCE)
  sidebar.addEventListener('click', (event) => {
    const item = (event.target as HTMLElement | null)?.closest<HTMLElement>('.sidebar-item');
    const panel = item?.dataset.panel;
    if (panel && isAppTab(panel)) {
      switchTab(panel);
    }
  });

  sidebar.addEventListener('keydown', (event: KeyboardEvent) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const item = (event.target as HTMLElement | null)?.closest<HTMLElement>('.sidebar-item');
    const panel = item?.dataset.panel;
    if (panel && isAppTab(panel)) {
      event.preventDefault();
      switchTab(panel);
    }
  });

  // Panel containers (mounted ONCE)
  const chatPanel = el('section', { className: 'hud-chat', id: 'panel-chat' });
  const tasksPanel = el('section', { className: 'hud-panel', id: 'panel-tasks' });
  const schedulePanel = el('section', { className: 'hud-panel', id: 'panel-schedule' });
  const emailPanel = el('section', { className: 'hud-panel', id: 'panel-email' });
  const healthPanel = el('section', { className: 'hud-panel', id: 'panel-health' });
  const memoryPanel = el('section', { className: 'hud-panel', id: 'panel-memory' });
  const settingsPanel = el('section', { className: 'hud-panel', id: 'panel-settings' });

  panelContainers.chat = chatPanel;
  panelContainers.tasks = tasksPanel;
  panelContainers.calendar = schedulePanel;
  panelContainers.email = emailPanel;
  panelContainers.health = healthPanel;
  panelContainers.memory = memoryPanel;
  panelContainers.settings = settingsPanel;

  initChatPanel(chatPanel, () => switchTab('email'));
  initTasksPanel(tasksPanel);
  initSchedulePanel(schedulePanel);
  initEmailPanel(emailPanel);
  initHealthPanel(healthPanel);
  initMemoryPanel(memoryPanel);
  initSettingsPanel(settingsPanel, () => switchTab('chat'));

  main.append(
    sidebarBackdrop,
    sidebar,
    chatPanel,
    tasksPanel,
    schedulePanel,
    emailPanel,
    healthPanel,
    memoryPanel,
    settingsPanel
  );
  app.append(header, main);

  switchTab(state.activeTab, { syncHash: false, force: true });
  if (
    parseTabHash(window.location.hash) !== state.activeTab ||
    window.location.hash !== `#${state.activeTab}`
  ) {
    window.history.replaceState(window.history.state, '', `#${state.activeTab}`);
  }
}

// Clock
window.setInterval(() => {
  const clock = document.getElementById('clock');
  if (clock) clock.textContent = getTimeString();
  const dateEl = document.getElementById('hud-date');
  if (dateEl) dateEl.textContent = getDateString();
}, 1000);

// Boot
mountAppShell();
void fetchPersonalityPreferences();
void fetchChatHistory();
void fetchBriefing(false);
