export const API_BASE = import.meta.env.VITE_API_BASE || 'http://localhost:8000';
export const THREAD_STORAGE_KEY = 'amica_thread_id';
export const DISMISSED_BRIEFING_KEY = 'amica_dismissed_briefing';

export const MEMORY_CATEGORIES = [
  'preference',
  'lifestyle',
  'wardrobe',
  'health',
  'nutrition',
  'routine',
  'goal',
  'fact',
] as const;

export type TabId = 'chat' | 'tasks' | 'calendar' | 'memory' | 'settings';

export interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
}

export interface TaskItem {
  id: string;
  title: string;
  description: string | null;
  due_date: string | null;
  due_time: string | null;
  duration_minutes: string | number | null;
  priority: string | null;
  status: string | null;
  recurrence?: string | null;
  depends_on_ids?: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface MemoryItem {
  id: string;
  user_id: string;
  category: string;
  key: string;
  content: string;
  source: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface BriefingItem {
  type: 'overdue' | 'upcoming_deadline' | 'overlap' | 'overloaded_day' | string;
  task_id?: string;
  task_ids?: string[];
  title?: string;
  titles?: string[];
  due_date?: string | null;
  due_time?: string | null;
  date?: string | null;
  priority?: string | null;
  status?: string | null;
  day?: string;
  total_minutes?: number;
  threshold_minutes?: number;
  message: string;
}

export interface BriefingData {
  has_briefing: boolean;
  signal_fingerprint: string | null;
  items: BriefingItem[];
  summary: string | null;
  suggestions: string[];
}

export interface StreamErrorState {
  message: string;
  prompt: string;
  requestId: string;
  assistantMsgIndex: number | null;
}

export interface AppState {
  activeTab: TabId;
  threadId: string;
  messages: ChatMessage[];
  isStreaming: boolean;
  historyLoading: boolean;
  streamError: StreamErrorState | null;
  briefing: BriefingData | null;
  briefingLoading: boolean;
  briefingError: string | null;
  dismissedBriefingFingerprint: string | null;
  tasksList: TaskItem[];
  tasksLoading: boolean;
  tasksError: string | null;
  scheduleList: TaskItem[];
  scheduleLoading: boolean;
  scheduleError: string | null;
  memoriesList: MemoryItem[];
  memoriesLoading: boolean;
  memoryError: string | null;
  editingMemoryId: string | null;
  editingMemoryContent: string;
  editingMemoryCategory: string;
  memorySavingId: string | null;
}

export function generateThreadId(): string {
  return `session-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

export function generateRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function readStorage(key: string): string | null {
  try {
    const val = localStorage.getItem(key);
    return val && val.trim() ? val.trim() : null;
  } catch {
    return null;
  }
}

export function writeStorage(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage failures in restricted contexts
  }
}

function getOrCreateThreadId(): string {
  const existing = readStorage(THREAD_STORAGE_KEY);
  if (existing) return existing;
  const created = generateThreadId();
  writeStorage(THREAD_STORAGE_KEY, created);
  return created;
}

export const state: AppState = {
  activeTab: 'chat',
  threadId: getOrCreateThreadId(),
  messages: [],
  isStreaming: false,
  historyLoading: true,
  streamError: null,
  briefing: null,
  briefingLoading: false,
  briefingError: null,
  dismissedBriefingFingerprint: readStorage(DISMISSED_BRIEFING_KEY),
  tasksList: [],
  tasksLoading: false,
  tasksError: null,
  scheduleList: [],
  scheduleLoading: false,
  scheduleError: null,
  memoriesList: [],
  memoriesLoading: false,
  memoryError: null,
  editingMemoryId: null,
  editingMemoryContent: '',
  editingMemoryCategory: 'preference',
  memorySavingId: null,
};

export function getTimeString(): string {
  return new Date().toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

export function getDateString(): string {
  return new Date().toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
  });
}
