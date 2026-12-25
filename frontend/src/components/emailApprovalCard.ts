import { el } from '../dom';
import {
  EmailApiError,
  cancelPendingSend,
  confirmPendingSend,
  markPendingSendAsSent,
  type EmailPendingActionItem,
} from '../services/email';
import {
  buildConfirmSendPatch,
  resolveStatusFromErrorCode,
  validateEmailAddresses,
  type ApprovalDraftValues,
} from './emailApprovalUtils';

export interface ApprovalCardCallbacks {
  onActionUpdated: (updated: EmailPendingActionItem) => void;
  onOpenEmailSettings?: () => void;
}

const draftCache = new Map<string, ApprovalDraftValues>();
const ccExpandedIds = new Set<string>();
const inlineErrors = new Map<string, { message: string; showOpenEmail?: boolean }>();
const busyActionIds = new Set<string>();

export function clearApprovalDraftCache(): void {
  draftCache.clear();
  ccExpandedIds.clear();
  inlineErrors.clear();
  busyActionIds.clear();
}

function getDraftValues(action: EmailPendingActionItem): ApprovalDraftValues {
  const cached = draftCache.get(action.id);
  if (cached) return cached;
  return {
    to: (action.to || []).join(', '),
    cc: (action.cc || []).join(', '),
    bcc: (action.bcc || []).join(', '),
    subject: action.subject || '',
    body: action.body || '',
  };
}

function formatCreatedTime(iso?: string | null): string {
  if (!iso) return '';
  try {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return '';
    return dt.toLocaleTimeString('en-US', {
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  } catch {
    return '';
  }
}

function formatExpiryHint(iso?: string | null): string {
  if (!iso) return '';
  try {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return '';
    const diffMs = dt.getTime() - Date.now();
    if (diffMs <= 0) return 'EXPIRED';
    const hrs = Math.floor(diffMs / 3_600_000);
    if (hrs >= 1) return `EXPIRES IN ${hrs}H`;
    const mins = Math.max(1, Math.floor(diffMs / 60_000));
    return `EXPIRES IN ${mins}M`;
  } catch {
    return '';
  }
}

function renderReceipt(action: EmailPendingActionItem, variant: 'chat' | 'panel'): HTMLElement {
  const recipients = (action.to || []).join(', ') || 'recipient';
  const subj = action.subject ? ` — "${action.subject}"` : '';
  let text = '';
  let tone = 'is-cancelled';
  if (action.status === 'sent') {
    text = `✓ Sent to ${recipients}${subj}`;
    tone = 'is-sent';
  } else if (action.status === 'expired') {
    text = `Expired — draft to ${recipients} was not sent`;
    tone = 'is-expired';
  } else {
    text = `✕ Cancelled — email to ${recipients} was not sent`;
    tone = 'is-cancelled';
  }
  return el('div', {
    className: `email-approval-receipt ${tone} variant-${variant}`,
    text,
    attrs: { 'data-action-id': action.id, 'data-status': action.status },
  });
}

function updateValidationUi(
  card: HTMLElement,
  draft: ApprovalDraftValues,
  sendBtn: HTMLButtonElement | null,
  valEl: HTMLElement | null,
  isBusy: boolean,
): boolean {
  const toCheck = validateEmailAddresses(draft.to, true);
  const ccCheck = validateEmailAddresses(draft.cc, false);
  const bccCheck = validateEmailAddresses(draft.bcc, false);

  let errorText = '';
  if (draft.to.trim().length === 0) {
    errorText = 'At least one recipient email is required.';
  } else if (!toCheck.valid) {
    errorText = `Invalid recipient address: ${toCheck.invalid[0]}`;
  } else if (!ccCheck.valid) {
    errorText = `Invalid CC address: ${ccCheck.invalid[0]}`;
  } else if (!bccCheck.valid) {
    errorText = `Invalid BCC address: ${bccCheck.invalid[0]}`;
  }

  if (valEl) {
    valEl.textContent = errorText;
    valEl.style.display = errorText ? 'block' : 'none';
  }
  if (sendBtn) {
    sendBtn.disabled = isBusy || Boolean(errorText);
  }
  card.dataset.valid = errorText ? 'false' : 'true';
  return !errorText;
}

export function createEmailApprovalCard(
  action: EmailPendingActionItem,
  callbacks: ApprovalCardCallbacks,
  options?: { variant?: 'chat' | 'panel' },
): HTMLElement {
  const variant = options?.variant ?? 'chat';

  if (action.status === 'sent' || action.status === 'cancelled' || action.status === 'expired') {
    draftCache.delete(action.id);
    inlineErrors.delete(action.id);
    busyActionIds.delete(action.id);
    return renderReceipt(action, variant);
  }

  const card = el('div', {
    className: `email-approval-box email-approval-card variant-${variant} status-${action.status}`,
    attrs: { 'data-action-id': action.id, 'data-status': action.status },
  });

  // Header
  const head = el('div', { className: 'email-approval-header' });
  const badgeText =
    action.status === 'sending'
      ? 'SENDING EMAIL...'
      : action.status === 'send_unknown'
        ? 'DELIVERY UNCONFIRMED'
        : action.status === 'failed'
          ? `SEND FAILED · ${action.action_type.toUpperCase()}`
          : `EMAIL APPROVAL REQUIRED · ${action.action_type.toUpperCase()}`;
  const badgeClass =
    action.status === 'send_unknown' || action.status === 'failed'
      ? 'email-approval-badge is-warn'
      : action.status === 'sending'
        ? 'email-approval-badge is-sending'
        : 'email-approval-badge';

  const metaParts: string[] = [];
  const created = formatCreatedTime(action.created_at);
  if (created) metaParts.push(created);
  if (action.status === 'pending' || action.status === 'failed') {
    const exp = formatExpiryHint(action.expires_at);
    if (exp) metaParts.push(exp);
  }

  head.append(
    el('span', { className: badgeClass, text: badgeText }),
    el('span', { className: 'email-approval-meta', text: metaParts.join(' · ') }),
  );
  card.appendChild(head);

  // In-flight `sending` state (safe on page reload — NO confirm button)
  if (action.status === 'sending') {
    const summary = el('div', {
      className: 'email-row-sub',
      text: `To: ${(action.to || []).join(', ')} · Subject: ${action.subject || '(No subject)'}`,
    });
    const note = el('div', {
      className: 'email-note-banner',
      text: 'This email is currently being sent. Please wait before refreshing or taking further action.',
    });
    card.append(summary, note);
    return card;
  }

  // Ambiguous `send_unknown` recovery state (NO blind resend button)
  if (action.status === 'send_unknown') {
    const isBusy = busyActionIds.has(action.id);
    const summary = el('div', {
      className: 'email-row-sub',
      text: `To: ${(action.to || []).join(', ')} · Subject: ${action.subject || '(No subject)'}`,
    });
    const warn = el('div', {
      className: 'memory-error-banner',
      text:
        'Delivery could not be confirmed due to a network or server error. ' +
        'Check your Gmail Sent folder before sending another email.' +
        (action.last_error ? ` (${action.last_error})` : ''),
    });
    card.append(summary, warn);

    const err = inlineErrors.get(action.id);
    if (err) {
      card.appendChild(el('div', { className: 'memory-error-banner', text: err.message }));
    }

    const row = el('div', { className: 'email-row-actions' });
    const markSentBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: isBusy ? 'UPDATING...' : 'MARK AS SENT',
      attrs: { type: 'button', 'data-approval-btn': 'mark-sent' },
    });
    markSentBtn.disabled = isBusy;
    const dismissBtn = el('button', {
      className: 'settings-btn settings-btn-danger',
      text: 'DISMISS',
      attrs: { type: 'button', 'data-approval-btn': 'cancel' },
    });
    dismissBtn.disabled = isBusy;

    markSentBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (busyActionIds.has(action.id)) return;
      busyActionIds.add(action.id);
      inlineErrors.delete(action.id);
      callbacks.onActionUpdated({ ...action });
      void (async () => {
        try {
          const res = await markPendingSendAsSent(action.id);
          busyActionIds.delete(action.id);
          callbacks.onActionUpdated(res.pending_action ?? { ...action, status: 'sent', body: '' });
        } catch (errObj) {
          busyActionIds.delete(action.id);
          handleActionError(action, errObj, callbacks);
        }
      })();
    });

    dismissBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      void runCancel(action, callbacks);
    });

    row.append(markSentBtn, dismissBtn);
    card.appendChild(row);
    return card;
  }

  // Editable `pending` / `failed` state
  const draft = getDraftValues(action);
  draftCache.set(action.id, draft);
  const isBusy = busyActionIds.has(action.id);
  const hasCcOrBcc = Boolean(draft.cc.trim() || draft.bcc.trim());
  const showCcBcc = hasCcOrBcc || ccExpandedIds.has(action.id);

  if (action.status === 'failed' && action.last_error) {
    card.appendChild(
      el('div', {
        className: 'memory-error-banner',
        text: `Previous send attempt was rejected: ${action.last_error}`,
      }),
    );
  }

  const errInfo = inlineErrors.get(action.id);
  if (errInfo) {
    const errBox = el('div', { className: 'memory-error-banner email-approval-error-row' });
    errBox.appendChild(el('span', { text: errInfo.message }));
    if (errInfo.showOpenEmail && callbacks.onOpenEmailSettings) {
      const openBtn = el('button', {
        className: 'settings-btn llm-mini-btn',
        text: 'OPEN EMAIL',
        attrs: { type: 'button' },
      });
      openBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        callbacks.onOpenEmailSettings?.();
      });
      errBox.appendChild(openBtn);
    }
    card.appendChild(errBox);
  }

  const toRow = el('div', { className: 'email-approval-field-row' });
  const toLabel = el('label', { className: 'email-approval-label', text: 'TO' });
  const toInput = el('input', {
    className: 'settings-thread-input',
    attrs: {
      type: 'text',
      placeholder: 'recipient@example.com',
      'data-pa-field': 'to',
      'data-pa-id': action.id,
    },
  });
  toInput.value = draft.to;
  toInput.disabled = isBusy;
  toRow.append(toLabel, toInput);
  if (!showCcBcc) {
    const toggleCcBtn = el('button', {
      className: 'settings-btn llm-mini-btn email-cc-toggle',
      text: '+ CC/BCC',
      attrs: { type: 'button' },
    });
    toggleCcBtn.disabled = isBusy;
    toggleCcBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      ccExpandedIds.add(action.id);
      callbacks.onActionUpdated({ ...action });
    });
    toRow.appendChild(toggleCcBtn);
  }
  card.appendChild(toRow);

  let ccInput: HTMLInputElement | null = null;
  let bccInput: HTMLInputElement | null = null;
  if (showCcBcc) {
    const ccRow = el('div', { className: 'email-approval-field-row' });
    ccRow.appendChild(el('label', { className: 'email-approval-label', text: 'CC' }));
    ccInput = el('input', {
      className: 'settings-thread-input',
      attrs: {
        type: 'text',
        placeholder: 'Optional CC, comma-separated',
        'data-pa-field': 'cc',
        'data-pa-id': action.id,
      },
    });
    ccInput.value = draft.cc;
    ccInput.disabled = isBusy;
    ccRow.appendChild(ccInput);
    card.appendChild(ccRow);

    const bccRow = el('div', { className: 'email-approval-field-row' });
    bccRow.appendChild(el('label', { className: 'email-approval-label', text: 'BCC' }));
    bccInput = el('input', {
      className: 'settings-thread-input',
      attrs: {
        type: 'text',
        placeholder: 'Optional BCC, comma-separated',
        'data-pa-field': 'bcc',
        'data-pa-id': action.id,
      },
    });
    bccInput.value = draft.bcc;
    bccInput.disabled = isBusy;
    bccRow.appendChild(bccInput);
    card.appendChild(bccRow);
  }

  const subjRow = el('div', { className: 'email-approval-field-row' });
  subjRow.appendChild(el('label', { className: 'email-approval-label', text: 'SUBJECT' }));
  const subjInput = el('input', {
    className: 'settings-thread-input',
    attrs: {
      type: 'text',
      placeholder: 'Subject',
      'data-pa-field': 'subject',
      'data-pa-id': action.id,
    },
  });
  subjInput.value = draft.subject;
  subjInput.disabled = isBusy;
  subjRow.appendChild(subjInput);
  card.appendChild(subjRow);

  const bodyArea = el('textarea', {
    className: 'email-textarea email-approval-body',
    attrs: {
      rows: variant === 'chat' ? '5' : '6',
      placeholder: 'Email body...',
      'data-pa-field': 'body',
      'data-pa-id': action.id,
    },
  });
  bodyArea.value = draft.body;
  bodyArea.disabled = isBusy;
  card.appendChild(bodyArea);

  const validationEl = el('div', { className: 'email-approval-validation' });
  card.appendChild(validationEl);

  const actionsRow = el('div', { className: 'email-row-actions' });
  const sendBtn = el('button', {
    className: 'settings-btn settings-btn-primary',
    text: isBusy ? 'SENDING...' : 'CONFIRM & SEND',
    attrs: { type: 'button', 'data-approval-btn': 'confirm' },
  });
  const cancelBtn = el('button', {
    className: 'settings-btn settings-btn-danger',
    text: 'CANCEL',
    attrs: { type: 'button', 'data-approval-btn': 'cancel' },
  });
  cancelBtn.disabled = isBusy;
  actionsRow.append(sendBtn, cancelBtn);
  card.appendChild(actionsRow);

  const syncValidation = () => updateValidationUi(card, draft, sendBtn, validationEl, isBusy);
  syncValidation();

  const onEdit = () => {
    draft.to = toInput.value;
    draft.cc = ccInput ? ccInput.value : draft.cc;
    draft.bcc = bccInput ? bccInput.value : draft.bcc;
    draft.subject = subjInput.value;
    draft.body = bodyArea.value;
    draftCache.set(action.id, draft);
    syncValidation();
  };

  toInput.addEventListener('input', onEdit);
  ccInput?.addEventListener('input', onEdit);
  bccInput?.addEventListener('input', onEdit);
  subjInput.addEventListener('input', onEdit);
  bodyArea.addEventListener('input', onEdit);

  sendBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    onEdit();
    if (busyActionIds.has(action.id) || !syncValidation()) return;

    const patch = buildConfirmSendPatch(action, draft);
    busyActionIds.add(action.id);
    inlineErrors.delete(action.id);
    callbacks.onActionUpdated({ ...action, status: 'sending' });

    void (async () => {
      try {
        const res = await confirmPendingSend(action.id, patch);
        busyActionIds.delete(action.id);
        draftCache.delete(action.id);
        const updated: EmailPendingActionItem = res.pending_action ?? {
          ...action,
          to: patch.to ?? action.to,
          cc: patch.cc ?? action.cc,
          bcc: patch.bcc ?? action.bcc,
          subject: patch.subject ?? action.subject,
          body: '',
          status: 'sent',
        };
        callbacks.onActionUpdated(updated);
      } catch (errObj) {
        busyActionIds.delete(action.id);
        handleActionError(action, errObj, callbacks);
      }
    })();
  });

  cancelBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    void runCancel(action, callbacks);
  });

  return card;
}

function runCancel(action: EmailPendingActionItem, callbacks: ApprovalCardCallbacks): Promise<void> {
  if (busyActionIds.has(action.id)) return Promise.resolve();
  busyActionIds.add(action.id);
  inlineErrors.delete(action.id);
  callbacks.onActionUpdated({ ...action });

  return (async () => {
    try {
      const res = await cancelPendingSend(action.id);
      busyActionIds.delete(action.id);
      draftCache.delete(action.id);
      callbacks.onActionUpdated(res.pending_action ?? { ...action, status: 'cancelled', body: '' });
    } catch (errObj) {
      busyActionIds.delete(action.id);
      handleActionError(action, errObj, callbacks);
    }
  })();
}

function handleActionError(
  action: EmailPendingActionItem,
  errObj: unknown,
  callbacks: ApprovalCardCallbacks,
): void {
  if (errObj instanceof EmailApiError) {
    const nextStatus = resolveStatusFromErrorCode(errObj.code, errObj.actionStatus);
    if (nextStatus === 'sent' || nextStatus === 'cancelled' || nextStatus === 'expired') {
      draftCache.delete(action.id);
      inlineErrors.delete(action.id);
      callbacks.onActionUpdated({ ...action, status: nextStatus, body: '' });
      return;
    }
    if (nextStatus === 'sending' || nextStatus === 'send_unknown' || nextStatus === 'failed') {
      inlineErrors.set(action.id, { message: errObj.message });
      callbacks.onActionUpdated({
        ...action,
        status: nextStatus,
        last_error: nextStatus === 'failed' || nextStatus === 'send_unknown' ? errObj.message : action.last_error,
      });
      return;
    }
    inlineErrors.set(action.id, {
      message: errObj.message,
      showOpenEmail: errObj.code === 'insufficient_gmail_scope',
    });
    callbacks.onActionUpdated({ ...action, status: action.status });
    return;
  }

  inlineErrors.set(action.id, {
    message: errObj instanceof Error ? errObj.message : 'Request failed. Please try again.',
  });
  callbacks.onActionUpdated({ ...action, status: action.status });
}
