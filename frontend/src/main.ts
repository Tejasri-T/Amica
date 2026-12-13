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
import { getDateString, getTimeString, state, type TabId } from './state';

const panelContainers: Partial<Record<TabId, HTMLElement>> = {};
const navItems: Partial<Record<TabId, HTMLElement>> = {};

function createSidebarItem(tab: TabId, iconSvg: string, label: string, id: string): HTMLElement {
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

export function switchTab(tab: TabId): void {
  const prevTab = state.activeTab;
  state.activeTab = tab;
  if (isSidebarOpen()) {
    setSidebarOpen(false);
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
    document.addEventListener('keydown', (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isSidebarOpen()) {
        setSidebarOpen(false);
        focusActiveSidebarToggle();
      }
    });
    const mq = window.matchMedia('(max-width: 768px)');
    mq.addEventListener('change', (e) => {
      if (!e.matches && isSidebarOpen()) {
        setSidebarOpen(false);
      }
    });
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
    const panel = item?.dataset.panel as TabId | undefined;
    if (
      panel === 'chat' ||
      panel === 'tasks' ||
      panel === 'calendar' ||
      panel === 'health' ||
      panel === 'memory' ||
      panel === 'settings'
    ) {
      switchTab(panel);
    }
  });

  sidebar.addEventListener('keydown', (event: KeyboardEvent) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const item = (event.target as HTMLElement | null)?.closest<HTMLElement>('.sidebar-item');
    const panel = item?.dataset.panel as TabId | undefined;
    if (panel) {
      event.preventDefault();
      switchTab(panel);
    }
  });

  // Panel containers (mounted ONCE)
  const chatPanel = el('section', { className: 'hud-chat', id: 'panel-chat' });
  const tasksPanel = el('section', { className: 'hud-panel', id: 'panel-tasks' });
  const schedulePanel = el('section', { className: 'hud-panel', id: 'panel-schedule' });
  const healthPanel = el('section', { className: 'hud-panel', id: 'panel-health' });
  const memoryPanel = el('section', { className: 'hud-panel', id: 'panel-memory' });
  const settingsPanel = el('section', { className: 'hud-panel', id: 'panel-settings' });

  panelContainers.chat = chatPanel;
  panelContainers.tasks = tasksPanel;
  panelContainers.calendar = schedulePanel;
  panelContainers.health = healthPanel;
  panelContainers.memory = memoryPanel;
  panelContainers.settings = settingsPanel;

  initChatPanel(chatPanel);
  initTasksPanel(tasksPanel);
  initSchedulePanel(schedulePanel);
  initHealthPanel(healthPanel);
  initMemoryPanel(memoryPanel);
  initSettingsPanel(settingsPanel, () => switchTab('chat'));

  main.append(
    sidebarBackdrop,
    sidebar,
    chatPanel,
    tasksPanel,
    schedulePanel,
    healthPanel,
    memoryPanel,
    settingsPanel
  );
  app.append(header, main);

  switchTab('chat');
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
