import { API_BASE } from '../state';

export interface EmailAccount {
  id: string;
  user_id: string;
  provider: string;
  account_email: string;
  display_name: string | null;
  scopes: string[];
  can_send: boolean;
  status: string;
  has_cursor: boolean;
  last_checked_at: string | null;
  next_check_at: string | null;
  last_error: string | null;
  monitoring_mode: string;
  check_interval_minutes: number;
  monitoring_paused: boolean;
  event_driven_enabled: boolean;
  in_app_alerts_enabled: boolean;
  alert_threshold: 'urgent_important' | 'important' | 'none' | string;
  history_window_days: number;
}

export interface EmailStatusResponse {
  provider: string;
  oauth_configured: boolean;
  missing_env: string[];
  connected: boolean;
  syncing: boolean;
  account: EmailAccount | null;
  defaults: {
    monitoring_mode: string;
    check_interval_minutes: number;
    in_app_alerts_only: boolean;
    event_driven_enabled: boolean;
    history_window_days: number;
  };
  counts: {
    unread_notifications: number;
    pending_task_proposals: number;
    open_waiting_for_user: number;
    messages: {
      total: number;
      processed: number;
      skipped_noise: number;
      failed: number;
    };
  };
  ephemeral_cache_entries: number;
}

export interface EmailSearchResult {
  external_message_id: string;
  external_thread_id: string;
  folder_role: string;
  sender: string;
  recipients: string[];
  subject: string;
  sent_at: string | null;
  has_attachments: boolean;
  attachment_names: string[];
  labels: string[];
}

export interface EmailOriginalResponse {
  available: boolean;
  source_status: 'available' | 'unavailable' | 'access_revoked' | 'unknown' | string;
  external_message_id: string;
  external_thread_id?: string;
  folder_role?: string;
  sender?: string;
  recipients?: string[];
  cc?: string[];
  subject?: string;
  sent_at?: string | null;
  body_text?: string;
  body_source?: string;
  attachments?: { filename: string; mime_type: string; size_bytes: number; inspected: boolean }[];
  disclosure?: string;
}

export interface EmailKnowledgeRecord {
  id: string;
  thread_memory_id: string;
  provider: string;
  source_account_id: string;
  external_thread_id: string;
  external_message_ids: string[];
  record_type: string;
  topic_key: string;
  summary: string;
  owner: string;
  due_date_text: string | null;
  due_at_iso: string | null;
  timezone_ambiguous: boolean;
  record_status: 'current' | 'superseded' | 'resolved' | 'dismissed' | string;
  superseded_by_id: string | null;
  source_status: 'available' | 'unavailable' | 'access_revoked' | 'unknown' | string;
  certainty: 'suggested' | 'requested' | 'promised' | 'confirmed' | 'inferred' | string;
  extraction_timestamp: string | null;
}

export interface EmailThreadMemory {
  id: string;
  provider: string;
  source_account_id: string;
  external_thread_id: string;
  subject: string;
  message_ids: string[];
  summary: string;
  purpose: string | null;
  thread_status: string;
  expected_responder: string | null;
  categories: string[];
  source_status: string;
  last_message_at: string | null;
  knowledge_records: EmailKnowledgeRecord[];
}

export interface EmailNotificationItem {
  id: string;
  external_thread_id: string;
  external_message_id: string;
  level: 'important' | 'urgent' | 'immediate_alert' | string;
  title: string;
  summary: string;
  is_read: boolean;
  created_at: string | null;
}

export interface EmailFollowUpItem {
  id: string;
  external_thread_id: string;
  source_message_ids: string[];
  topic_key: string;
  direction: 'waiting_for_user' | 'waiting_for_other' | string;
  counterparty: string | null;
  expected_responder: string | null;
  reason: string;
  follow_up_date: string | null;
  date_certainty: string;
  status: 'open' | 'resolved' | 'dismissed' | string;
  source_status: string;
  resolution_note: string | null;
  promoted_task_id: string | null;
}

export interface EmailTaskProposalItem {
  id: string;
  external_thread_id: string;
  source_message_ids: string[];
  target_task_id: string | null;
  proposal_kind: 'create' | 'update_deadline' | 'cancel_or_complete' | string;
  topic_key: string;
  title: string;
  description: string | null;
  proposed_due_date: string | null;
  proposed_due_time: string | null;
  proposed_timezone: string | null;
  due_date_text: string | null;
  timezone_ambiguous: boolean;
  priority: 'low' | 'medium' | 'high' | string;
  certainty: string;
  owner: string;
  status: string;
}

export interface EmailPendingActionItem {
  id: string;
  chat_thread_id?: string | null;
  action_type: 'send' | 'reply' | 'reply_all' | 'forward' | string;
  to: string[];
  cc: string[];
  bcc: string[];
  subject: string;
  body: string;
  external_thread_id: string | null;
  status:
    | 'pending'
    | 'sending'
    | 'sent'
    | 'cancelled'
    | 'expired'
    | 'failed'
    | 'send_unknown'
    | string;
  claimed_at?: string | null;
  last_error?: string | null;
  expires_at: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ConfirmPendingSendPatch {
  to?: string[];
  cc?: string[];
  bcc?: string[];
  subject?: string;
  body?: string;
}

export class EmailApiError extends Error {
  status: number;
  code?: string;
  actionStatus?: string;

  constructor(message: string, status: number, code?: string, actionStatus?: string) {
    super(message);
    this.name = 'EmailApiError';
    this.status = status;
    this.code = code;
    this.actionStatus = actionStatus;
  }
}

export interface EmailDraftResult {
  subject: string;
  body: string;
  tone_used: string;
  missing_details: string[];
  notes: string | null;
}

export interface EmailContactItem {
  id: string;
  email_address: string;
  display_name: string | null;
  organization: string | null;
  role: string | null;
  context_summary: string | null;
  interaction_count: number;
  user_corrected: boolean;
}

export interface EmailThreadLinkItem {
  id: string;
  thread_id_a: string;
  thread_id_b: string;
  topic_label: string;
  rationale: string | null;
  is_inferred: boolean;
  status: string;
}

async function reqJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    cache: 'no-store',
    ...init,
    headers: {
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init?.headers ?? {}),
    },
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    let code: string | undefined;
    let actionStatus: string | undefined;
    try {
      const errBody = (await res.json()) as {
        detail?: string;
        code?: string;
        status?: string;
      };
      if (errBody?.detail) detail = errBody.detail;
      if (typeof errBody?.code === 'string') code = errBody.code;
      if (typeof errBody?.status === 'string') actionStatus = errBody.status;
    } catch {
      // ignore json parse failure
    }
    throw new EmailApiError(detail, res.status, code, actionStatus);
  }
  return (await res.json()) as T;
}

export const fetchEmailStatus = () => reqJson<EmailStatusResponse>(`${API_BASE}/email/status`);

export const fetchGmailAuthUrl = (includeCompose = true) =>
  reqJson<{ auth_url: string }>(`${API_BASE}/email/oauth/url?include_compose=${includeCompose}`);

export const updateEmailSettings = (payload: {
  check_interval_minutes?: number;
  monitoring_paused?: boolean;
  in_app_alerts_enabled?: boolean;
  alert_threshold?: 'urgent_important' | 'important' | 'none';
  history_window_days?: number;
}) =>
  reqJson<{ account: EmailAccount }>(`${API_BASE}/email/settings`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });

export const disconnectEmail = (retainMemory: boolean) =>
  reqJson<{ disconnected: boolean; memory_action: string; preserved_tasks: number }>(
    `${API_BASE}/email/disconnect`,
    { method: 'POST', body: JSON.stringify({ retain_memory: retainMemory }) },
  );

export const triggerEmailSync = (metadataOnly = false) =>
  reqJson<Record<string, unknown>>(`${API_BASE}/email/sync?metadata_only=${metadataOnly}`, {
    method: 'POST',
  });

export const searchEmails = (payload: {
  query?: string;
  sender?: string;
  date_from?: string;
  date_to?: string;
  include_sent?: boolean;
  include_spam_trash?: boolean;
  limit?: number;
}) =>
  reqJson<{ results: EmailSearchResult[]; count: number }>(`${API_BASE}/email/search`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });

export const fetchOriginalEmail = (messageId: string) =>
  reqJson<EmailOriginalResponse>(`${API_BASE}/email/messages/${encodeURIComponent(messageId)}`);

export const composeEmailDraft = (payload: {
  instruction: string;
  action_type: 'compose' | 'reply' | 'reply_all' | 'forward' | 'refine';
  tone: string;
  current_draft?: string;
  current_subject?: string;
  external_thread_id?: string;
  external_message_id?: string;
  refinement_mode?: string;
}) =>
  reqJson<{ draft: EmailDraftResult }>(`${API_BASE}/email/drafts/compose`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });

export const saveEmailDraft = (payload: {
  to: string[];
  subject: string;
  body: string;
  external_thread_id?: string;
}) =>
  reqJson<{ saved: boolean; provider_draft_id: string }>(`${API_BASE}/email/drafts/save`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });

export const stagePendingSend = (payload: {
  action_type: 'send' | 'reply' | 'reply_all' | 'forward';
  to: string[];
  cc?: string[];
  subject: string;
  body: string;
  external_thread_id?: string;
}) =>
  reqJson<{ pending_action: EmailPendingActionItem; sent: boolean }>(
    `${API_BASE}/email/pending-actions`,
    { method: 'POST', body: JSON.stringify(payload) },
  );

export const fetchPendingActions = (chatThreadId?: string) => {
  const qs = chatThreadId
    ? `?status=active&chat_thread_id=${encodeURIComponent(chatThreadId)}`
    : '';
  return reqJson<{ pending_actions: EmailPendingActionItem[] }>(
    `${API_BASE}/email/pending-actions${qs}`,
  );
};

export const confirmPendingSend = (actionId: string, patch: ConfirmPendingSendPatch = {}) =>
  reqJson<{ sent: boolean; pending_action?: EmailPendingActionItem }>(
    `${API_BASE}/email/pending-actions/${encodeURIComponent(actionId)}/confirm`,
    {
      method: 'POST',
      body: JSON.stringify({ ...patch, confirmed: true }),
    },
  );

export const cancelPendingSend = (actionId: string) =>
  reqJson<{ cancelled: boolean; id: string; pending_action?: EmailPendingActionItem }>(
    `${API_BASE}/email/pending-actions/${encodeURIComponent(actionId)}/cancel`,
    {
      method: 'POST',
    },
  );

export const markPendingSendAsSent = (actionId: string) =>
  reqJson<{ sent: boolean; pending_action?: EmailPendingActionItem }>(
    `${API_BASE}/email/pending-actions/${encodeURIComponent(actionId)}/mark-sent`,
    {
      method: 'POST',
    },
  );

export const fetchEmailNotifications = () =>
  reqJson<{ notifications: EmailNotificationItem[]; count: number }>(
    `${API_BASE}/email/notifications?unread_only=false`,
  );

export const markEmailNotificationRead = (id: string) =>
  reqJson<{ notification: EmailNotificationItem }>(
    `${API_BASE}/email/notifications/${encodeURIComponent(id)}/read`,
    { method: 'PATCH' },
  );

export const markAllEmailNotificationsRead = () =>
  reqJson<{ marked_read: number }>(`${API_BASE}/email/notifications/mark-all-read`, {
    method: 'POST',
  });

export const fetchEmailFollowUps = () =>
  reqJson<{ follow_ups: EmailFollowUpItem[]; count: number }>(`${API_BASE}/email/follow-ups`);

export const updateEmailFollowUp = (id: string, status: 'open' | 'resolved' | 'dismissed') =>
  reqJson<{ follow_up: EmailFollowUpItem }>(`${API_BASE}/email/follow-ups/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ status }),
  });

export const promoteEmailFollowUp = (id: string) =>
  reqJson<{ task: Record<string, unknown> }>(
    `${API_BASE}/email/follow-ups/${encodeURIComponent(id)}/promote`,
    { method: 'POST', body: JSON.stringify({ priority: 'medium' }) },
  );

export const fetchTaskProposals = () =>
  reqJson<{ proposals: EmailTaskProposalItem[]; count: number }>(
    `${API_BASE}/email/task-proposals?status=pending`,
  );

export const approveTaskProposal = (
  id: string,
  edits: { title?: string; due_date?: string; due_time?: string; priority?: 'low' | 'medium' | 'high' },
) =>
  reqJson<{ task: Record<string, unknown> }>(
    `${API_BASE}/email/task-proposals/${encodeURIComponent(id)}/approve`,
    { method: 'POST', body: JSON.stringify(edits) },
  );

export const dismissTaskProposal = (id: string) =>
  reqJson<{ proposal: EmailTaskProposalItem }>(
    `${API_BASE}/email/task-proposals/${encodeURIComponent(id)}/dismiss`,
    { method: 'POST' },
  );

export const fetchEmailMemoryThreads = (q = '') =>
  reqJson<{ threads: EmailThreadMemory[]; count: number }>(
    `${API_BASE}/email/memory/threads${q ? `?q=${encodeURIComponent(q)}` : ''}`,
  );

export const deleteEmailKnowledgeRecord = (id: string) =>
  reqJson<{ deleted: boolean }>(`${API_BASE}/email/memory/records/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });

export const deleteEmailThreadMemory = (id: string) =>
  reqJson<{ deleted: boolean }>(`${API_BASE}/email/memory/threads/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });

export const clearAllEmailMemory = () =>
  reqJson<{ cleared: boolean }>(`${API_BASE}/email/memory`, { method: 'DELETE' });

export const pruneEmailMemory = (olderThanDays = 90) =>
  reqJson<{ pruned_threads: number }>(`${API_BASE}/email/memory/prune`, {
    method: 'POST',
    body: JSON.stringify({ older_than_days: olderThanDays }),
  });

export const fetchEmailContacts = () =>
  reqJson<{ contacts: EmailContactItem[] }>(`${API_BASE}/email/contacts`);

export const fetchEmailThreadLinks = () =>
  reqJson<{ links: EmailThreadLinkItem[] }>(`${API_BASE}/email/thread-links`);

export const updateEmailThreadLink = (id: string, status: 'confirmed' | 'dismissed') =>
  reqJson<{ link: EmailThreadLinkItem }>(`${API_BASE}/email/thread-links/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify({ status }),
  });
