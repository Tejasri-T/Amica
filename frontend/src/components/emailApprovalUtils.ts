import type { ConfirmPendingSendPatch, EmailPendingActionItem } from '../services/email';

const EMAIL_ADDR_RE = /^[^@\s<>\r\n]+@[^@\s<>\r\n]+\.[^@\s<>\r\n]+$/;

export interface ApprovalDraftValues {
  to: string;
  cc: string;
  bcc: string;
  subject: string;
  body: string;
}

export function parseAddressList(raw: string): string[] {
  return raw
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

function extractAddressPart(entry: string): string {
  const angleMatch = /<([^<>]+)>\s*$/.exec(entry);
  return (angleMatch ? angleMatch[1] : entry).trim();
}

export function validateEmailAddresses(
  raw: string,
  required = false,
): { valid: boolean; addresses: string[]; invalid: string[] } {
  const addresses = parseAddressList(raw);
  const invalid: string[] = [];
  for (const entry of addresses) {
    const addr = extractAddressPart(entry);
    if (!addr || !EMAIL_ADDR_RE.test(addr)) {
      invalid.push(entry);
    }
  }
  const missingRequired = required && addresses.length === 0;
  return {
    valid: !missingRequired && invalid.length === 0,
    addresses,
    invalid,
  };
}

function arraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  return a.every((val, idx) => val === b[idx]);
}

/**
 * Build a partial confirm payload preserving explicit clearing semantics:
 * - Unchanged field -> omitted (backend preserves stored value & provider_draft_id).
 * - Cleared field -> explicit `[]` or `""` (backend clears stored value).
 * - Modified field -> new value.
 */
export function buildConfirmSendPatch(
  original: EmailPendingActionItem,
  draft: ApprovalDraftValues,
): ConfirmPendingSendPatch {
  const patch: ConfirmPendingSendPatch = {};
  const nextTo = parseAddressList(draft.to);
  const nextCc = parseAddressList(draft.cc);
  const nextBcc = parseAddressList(draft.bcc);
  const nextSubject = draft.subject;
  const nextBody = draft.body;

  if (!arraysEqual(nextTo, original.to || [])) {
    patch.to = nextTo;
  }
  if (!arraysEqual(nextCc, original.cc || [])) {
    patch.cc = nextCc;
  }
  if (!arraysEqual(nextBcc, original.bcc || [])) {
    patch.bcc = nextBcc;
  }
  if (nextSubject !== (original.subject || '')) {
    patch.subject = nextSubject;
  }
  if (nextBody !== (original.body || '')) {
    patch.body = nextBody;
  }
  return patch;
}

/** Map backend structured error codes to authoritative pending-action states. */
export function resolveStatusFromErrorCode(
  code?: string,
  actionStatus?: string,
): string | null {
  if (code === 'action_already_resolved') return 'sent';
  if (code === 'action_already_cancelled') return 'cancelled';
  if (code === 'action_currently_sending') return 'sending';
  if (code === 'action_send_unknown') return 'send_unknown';
  if (code === 'action_expired') return 'expired';
  if (
    actionStatus &&
    ['sent', 'cancelled', 'sending', 'send_unknown', 'expired', 'failed'].includes(actionStatus)
  ) {
    return actionStatus;
  }
  return null;
}

/**
 * Merge live server actions for a chat thread while preserving in-session terminal
 * receipts (sent/cancelled/expired) that were resolved in the current view.
 */
export function mergePendingActionsWithReceipts(
  existing: EmailPendingActionItem[],
  incoming: EmailPendingActionItem[],
): EmailPendingActionItem[] {
  const byId = new Map<string, EmailPendingActionItem>();
  for (const item of incoming) {
    byId.set(item.id, item);
  }
  for (const prev of existing) {
    if (
      !byId.has(prev.id) &&
      (prev.status === 'sent' || prev.status === 'cancelled' || prev.status === 'expired')
    ) {
      byId.set(prev.id, prev);
    }
  }
  return Array.from(byId.values());
}
