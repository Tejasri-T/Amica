import { createEmailApprovalCard } from '../components/emailApprovalCard';
import { clearChildren, createEmptyView, createLoadingView, createPanelHeader, el } from '../dom';
import { ICONS } from '../icons';
import {
  approveTaskProposal,
  clearAllEmailMemory,
  composeEmailDraft,
  deleteEmailKnowledgeRecord,
  deleteEmailThreadMemory,
  dismissTaskProposal,
  fetchEmailContacts,
  fetchEmailFollowUps,
  fetchEmailMemoryThreads,
  fetchEmailNotifications,
  fetchEmailStatus,
  fetchEmailThreadLinks,
  fetchGmailAuthUrl,
  fetchOriginalEmail,
  fetchPendingActions,
  fetchTaskProposals,
  markAllEmailNotificationsRead,
  markEmailNotificationRead,
  promoteEmailFollowUp,
  pruneEmailMemory,
  saveEmailDraft,
  searchEmails,
  stagePendingSend,
  triggerEmailSync,
  updateEmailFollowUp,
  updateEmailThreadLink,
  type EmailContactItem,
  type EmailFollowUpItem,
  type EmailNotificationItem,
  type EmailOriginalResponse,
  type EmailPendingActionItem,
  type EmailSearchResult,
  type EmailStatusResponse,
  type EmailTaskProposalItem,
  type EmailThreadLinkItem,
  type EmailThreadMemory,
} from '../services/email';
import { fetchTasks } from './tasks';

type EmailSubTab = 'inbox' | 'compose' | 'followups' | 'proposals' | 'memory';

let panelEl: HTMLElement | null = null;
let activeSubTab: EmailSubTab = 'inbox';
let loading = false;
let busy = false;
let feedback: string | null = null;
let errorMsg: string | null = null;

let statusData: EmailStatusResponse | null = null;
let notifications: EmailNotificationItem[] = [];
let searchResults: EmailSearchResult[] = [];
let searchQuery = '';
let searchIncludeSpamTrash = false;
let selectedOriginal: EmailOriginalResponse | null = null;

let followUps: EmailFollowUpItem[] = [];
let proposals: EmailTaskProposalItem[] = [];
let pendingActions: EmailPendingActionItem[] = [];
let memoryThreads: EmailThreadMemory[] = [];
let contacts: EmailContactItem[] = [];
let threadLinks: EmailThreadLinkItem[] = [];

// Compose state
let composeTo = '';
let composeSubject = '';
let composeBody = '';
let composeInstruction = '';
let composeTone = 'professional';
let composeAction: 'compose' | 'reply' | 'reply_all' | 'forward' | 'refine' = 'compose';
let composeThreadId = '';
let composeMissingDetails: string[] = [];

function setNotice(msg: string | null, isErr = false): void {
  if (isErr) {
    errorMsg = msg;
    feedback = null;
  } else {
    feedback = msg;
    errorMsg = null;
  }
}

export async function refreshEmailPanel(): Promise<void> {
  loading = true;
  renderEmailPanel();
  try {
    const [status, notifs, fus, props, pending, mem, conts, links] = await Promise.all([
      fetchEmailStatus(),
      fetchEmailNotifications(),
      fetchEmailFollowUps(),
      fetchTaskProposals(),
      fetchPendingActions(),
      fetchEmailMemoryThreads(),
      fetchEmailContacts(),
      fetchEmailThreadLinks(),
    ]);
    statusData = status;
    notifications = notifs.notifications;
    followUps = fus.follow_ups;
    proposals = props.proposals;
    pendingActions = pending.pending_actions;
    memoryThreads = mem.threads;
    contacts = conts.contacts;
    threadLinks = links.links;
  } catch (err) {
    setNotice(err instanceof Error ? err.message : 'Failed to load email data.', true);
  } finally {
    loading = false;
    renderEmailPanel();
  }
}

function renderStatusBanner(): HTMLElement {
  const banner = el('div', { className: 'email-status-banner' });
  const left = el('div', { className: 'email-status-info' });

  const connected = Boolean(statusData?.connected);
  const badge = el('span', {
    className: `settings-health-badge ${connected ? 'health-online' : 'health-warn'}`,
    text: connected
      ? `CONNECTED · ${statusData?.account?.account_email || 'GMAIL'}`
      : statusData?.oauth_configured
        ? 'NOT CONNECTED'
        : 'OAUTH SETUP NEEDED',
  });

  const defaultsText = connected
    ? `Mode: ${statusData?.account?.monitoring_paused ? 'PAUSED' : 'PERIODIC'} (${statusData?.account?.check_interval_minutes ?? 180}m) · In-app alerts · Event-driven off · Last check: ${statusData?.account?.last_checked_at ? new Date(statusData.account.last_checked_at).toLocaleString() : 'Never'}`
    : statusData?.oauth_configured
      ? 'Defaults on connect: Periodic every 3h · In-app important-only · Event-driven off · 30d metadata window'
      : `Set ${statusData?.missing_env?.join(', ') || 'GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET'} in backend/.env to connect Gmail.`;

  left.append(badge, el('div', { className: 'email-status-meta', text: defaultsText }));

  const actions = el('div', { className: 'email-status-actions' });
  if (!connected && statusData?.oauth_configured) {
    const connectBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: 'CONNECT GMAIL',
      attrs: { type: 'button', 'data-action': 'email-connect' },
    });
    connectBtn.disabled = busy;
    actions.appendChild(connectBtn);
  } else if (connected) {
    const syncBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: busy ? 'CHECKING...' : 'CHECK NOW',
      attrs: { type: 'button', 'data-action': 'email-sync-now' },
    });
    syncBtn.disabled = busy;
    actions.appendChild(syncBtn);
  }
  const refreshBtn = el('button', {
    className: 'settings-btn',
    text: 'REFRESH',
    attrs: { type: 'button', 'data-action': 'email-refresh' },
  });
  refreshBtn.disabled = loading || busy;
  actions.appendChild(refreshBtn);

  banner.append(left, actions);
  return banner;
}

function renderSubTabs(): HTMLElement {
  const bar = el('div', { className: 'email-subtabs' });
  const tabs: { id: EmailSubTab; label: string; count?: number }[] = [
    { id: 'inbox', label: 'Inbox & Search', count: notifications.filter((n) => !n.is_read).length },
    { id: 'compose', label: 'Compose & Approvals', count: pendingActions.length },
    { id: 'followups', label: 'Follow-Ups', count: followUps.filter((f) => f.status === 'open').length },
    { id: 'proposals', label: 'Task Proposals', count: proposals.length },
    { id: 'memory', label: 'Email Memory', count: memoryThreads.length },
  ];
  for (const t of tabs) {
    const btn = el('button', {
      className: `email-subtab-btn${activeSubTab === t.id ? ' active' : ''}`,
      text: t.count ? `${t.label} (${t.count})` : t.label,
      attrs: { type: 'button', 'data-subtab': t.id },
    });
    bar.appendChild(btn);
  }
  return bar;
}

function renderInboxView(): HTMLElement {
  const wrap = el('div', { className: 'email-section-stack' });

  // Search Card (reaches older & skipped emails directly on provider)
  const searchCard = el('div', { className: 'settings-card' });
  searchCard.append(
    el('div', { className: 'settings-card-title', text: 'Provider Search (All Mail & Older History)' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Searches Gmail directly — includes Archived and proactively skipped mail. Spam/Trash excluded unless toggled.',
    }),
  );

  const searchForm = el('form', { className: 'email-search-form', id: 'email-search-form' });
  const qInput = el('input', {
    className: 'settings-thread-input',
    id: 'email-search-input',
    attrs: { type: 'text', placeholder: 'Search keywords, sender, receipt, interview...' },
  });
  qInput.value = searchQuery;
  const spamLabel = el('label', { className: 'email-inline-check' });
  const spamCb = el('input', { id: 'email-include-spam', attrs: { type: 'checkbox' } });
  spamCb.checked = searchIncludeSpamTrash;
  spamLabel.append(spamCb, el('span', { text: 'Include Spam/Trash' }));

  const searchBtn = el('button', {
    className: 'settings-btn settings-btn-primary',
    text: 'SEARCH',
    attrs: { type: 'submit' },
  });
  searchBtn.disabled = busy || !statusData?.connected;
  searchForm.append(qInput, spamLabel, searchBtn);
  searchCard.appendChild(searchForm);

  if (searchResults.length > 0) {
    const list = el('div', { className: 'email-item-list' });
    for (const r of searchResults) {
      const row = el('div', { className: 'email-row-card' });
      const info = el('div', { className: 'email-row-main' });
      info.append(
        el('div', { className: 'email-row-title', text: r.subject || '(No subject)' }),
        el('div', {
          className: 'email-row-sub',
          text: `${r.sender} · ${r.folder_role.toUpperCase()}${r.sent_at ? ` · ${new Date(r.sent_at).toLocaleString()}` : ''}${r.has_attachments ? ` · 📎 ${r.attachment_names.length} attachment(s) (not inspected)` : ''}`,
        }),
      );
      const btns = el('div', { className: 'email-row-actions' });
      btns.append(
        el('button', {
          className: 'settings-btn',
          text: 'VIEW ORIGINAL',
          attrs: { type: 'button', 'data-action': 'email-view-original', 'data-id': r.external_message_id },
        }),
        el('button', {
          className: 'settings-btn',
          text: 'REPLY',
          attrs: {
            type: 'button',
            'data-action': 'email-start-reply',
            'data-to': r.sender,
            'data-subject': r.subject,
            'data-thread-id': r.external_thread_id,
          },
        }),
      );
      row.append(info, btns);
      list.appendChild(row);
    }
    searchCard.appendChild(list);
  }
  wrap.appendChild(searchCard);

  // Selected Original Message Viewer (source_status disclosure + attachment warning)
  if (selectedOriginal) {
    const origCard = el('div', { className: 'settings-card email-original-card' });
    const head = el('div', { className: 'llm-card-header' });
    head.append(
      el('div', {
        className: 'settings-card-title',
        text: selectedOriginal.available ? selectedOriginal.subject || 'Original Email' : 'Original Unavailable',
      }),
      el('span', {
        className: `settings-health-badge ${selectedOriginal.available ? 'health-online' : 'health-error'}`,
        text: `SOURCE: ${selectedOriginal.source_status.toUpperCase()}`,
      }),
    );
    origCard.appendChild(head);
    if (!selectedOriginal.available) {
      origCard.appendChild(
        el('div', {
          className: 'memory-error-banner',
          text: selectedOriginal.disclosure || 'Original message cannot be verified.',
        }),
      );
    } else {
      origCard.appendChild(
        el('div', {
          className: 'email-row-sub',
          text: `From: ${selectedOriginal.sender} · To: ${(selectedOriginal.recipients || []).join(', ')}`,
        }),
      );
      if (selectedOriginal.attachments && selectedOriginal.attachments.length > 0) {
        origCard.appendChild(
          el('div', {
            className: 'email-note-banner',
            text: `Attachments present (contents NOT inspected): ${selectedOriginal.attachments.map((a) => a.filename).join(', ')}`,
          }),
        );
      }
      origCard.appendChild(
        el('pre', { className: 'email-original-body', text: selectedOriginal.body_text || '(Empty body)' }),
      );
    }
    wrap.appendChild(origCard);
  }

  // Missed-Important Review & In-App Alerts
  const alertCard = el('div', { className: 'settings-card' });
  const aHead = el('div', { className: 'llm-card-header' });
  aHead.append(el('div', { className: 'settings-card-title', text: 'Missed-Important Review & Alerts' }));
  if (notifications.some((n) => !n.is_read)) {
    aHead.append(
      el('button', {
        className: 'settings-btn',
        text: 'MARK ALL READ',
        attrs: { type: 'button', 'data-action': 'email-mark-all-read' },
      }),
    );
  }
  alertCard.appendChild(aHead);

  if (notifications.length === 0) {
    alertCard.appendChild(
      createEmptyView(ICONS.mail, 'No Alerts Yet', ['Important or urgent emails appear here during periodic checks.']),
    );
  } else {
    const list = el('div', { className: 'email-item-list' });
    for (const n of notifications) {
      const row = el('div', { className: `email-row-card${n.is_read ? ' is-muted' : ''}` });
      const info = el('div', { className: 'email-row-main' });
      info.append(
        el('div', { className: 'email-row-title', text: n.title }),
        el('div', { className: 'email-row-sub', text: `[${n.level.toUpperCase()}] ${n.summary}` }),
      );
      const btns = el('div', { className: 'email-row-actions' });
      btns.append(
        el('button', {
          className: 'settings-btn',
          text: 'READ',
          attrs: { type: 'button', 'data-action': 'email-view-original', 'data-id': n.external_message_id },
        }),
      );
      if (!n.is_read) {
        btns.append(
          el('button', {
            className: 'settings-btn',
            text: 'DISMISS',
            attrs: { type: 'button', 'data-action': 'email-notif-read', 'data-id': n.id },
          }),
        );
      }
      row.append(info, btns);
      list.appendChild(row);
    }
    alertCard.appendChild(list);
  }
  wrap.appendChild(alertCard);
  return wrap;
}

function renderComposeView(): HTMLElement {
  const wrap = el('div', { className: 'email-section-stack' });

  // Pending Send Approval Gate (Mandatory Application-Level Confirmation)
  if (pendingActions.length > 0) {
    const gateCard = el('div', { className: 'settings-card email-gate-card' });
    gateCard.append(
      el('div', { className: 'settings-card-title', text: `Pending Send Approvals (${pendingActions.length})` }),
      el('div', {
        className: 'settings-card-desc',
        text: 'Nothing is sent autonomously. Review, edit if needed, and explicitly confirm below. Also confirmable directly in chat.',
      }),
    );
    for (const pa of pendingActions) {
      gateCard.appendChild(
        createEmailApprovalCard(
          pa,
          {
            onActionUpdated: (updated) => {
              const idx = pendingActions.findIndex((item) => item.id === updated.id);
              if (idx >= 0) {
                pendingActions[idx] = updated;
              }
              if (updated.status === 'sent') {
                setNotice('Email sent after your explicit confirmation.');
              } else if (updated.status === 'cancelled') {
                setNotice('Pending send cancelled.');
              } else if (updated.status === 'expired') {
                setNotice('Pending send expired.', true);
              }
              renderEmailPanel();
            },
          },
          { variant: 'panel' },
        ),
      );
    }
    wrap.appendChild(gateCard);
  }

  // Compose & Refine Card
  const card = el('div', { className: 'settings-card' });
  card.append(
    el('div', { className: 'settings-card-title', text: 'Grounded Compose & Draft Refinement' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Amica drafts strictly from provided context and flags missing details instead of guessing. Always reviewed before sending.',
    }),
  );

  const row1 = el('div', { className: 'email-form-grid' });
  const toEl = el('input', {
    className: 'settings-thread-input',
    id: 'email-compose-to',
    attrs: { type: 'text', placeholder: 'Recipient email(s), comma-separated' },
  });
  toEl.value = composeTo;
  const subjEl = el('input', {
    className: 'settings-thread-input',
    id: 'email-compose-subject',
    attrs: { type: 'text', placeholder: 'Subject' },
  });
  subjEl.value = composeSubject;
  const toneEl = el('select', { className: 'llm-select', id: 'email-compose-tone' });
  for (const t of ['professional', 'friendly', 'neutral', 'concise']) {
    const opt = el('option', { text: t, attrs: { value: t } });
    if (composeTone === t) opt.selected = true;
    toneEl.appendChild(opt);
  }
  row1.append(toEl, subjEl, toneEl);

  const instrEl = el('input', {
    className: 'settings-thread-input',
    id: 'email-compose-instruction',
    attrs: { type: 'text', placeholder: 'Instruction for Amica (e.g., politely ask to reschedule interview to next week)...' },
  });
  instrEl.value = composeInstruction;

  const bodyEl = el('textarea', {
    className: 'email-textarea',
    id: 'email-compose-body',
    attrs: { rows: '7', placeholder: 'Draft email body...' },
  });
  bodyEl.value = composeBody;

  if (composeMissingDetails.length > 0) {
    card.appendChild(
      el('div', {
        className: 'email-note-banner',
        text: `Missing details (fill in before sending): ${composeMissingDetails.join(' · ')}`,
      }),
    );
  }

  const actions = el('div', { className: 'email-row-actions' });
  actions.append(
    el('button', {
      className: 'settings-btn',
      text: 'GENERATE / REFINE DRAFT',
      attrs: { type: 'button', 'data-action': 'email-generate-draft' },
    }),
    el('button', {
      className: 'settings-btn',
      text: 'SAVE DRAFT IN GMAIL',
      attrs: { type: 'button', 'data-action': 'email-save-draft' },
    }),
    el('button', {
      className: 'settings-btn settings-btn-primary',
      text: 'STAGE FOR SEND APPROVAL',
      attrs: { type: 'button', 'data-action': 'email-stage-send' },
    }),
  );

  card.append(row1, instrEl, bodyEl, actions);
  wrap.appendChild(card);
  return wrap;
}

function renderFollowUpsView(): HTMLElement {
  const wrap = el('div', { className: 'email-section-stack' });
  const waitingUser = followUps.filter((f) => f.direction === 'waiting_for_user' && f.status === 'open');
  const waitingOther = followUps.filter((f) => f.direction === 'waiting_for_other' && f.status === 'open');

  const renderBucket = (title: string, items: EmailFollowUpItem[], emptyText: string): HTMLElement => {
    const card = el('div', { className: 'settings-card' });
    card.appendChild(el('div', { className: 'settings-card-title', text: `${title} (${items.length})` }));
    if (items.length === 0) {
      card.appendChild(createEmptyView(ICONS.mail, 'All Clear', [emptyText]));
      return card;
    }
    const list = el('div', { className: 'email-item-list' });
    for (const f of items) {
      const row = el('div', { className: 'email-row-card' });
      const info = el('div', { className: 'email-row-main' });
      info.append(
        el('div', { className: 'email-row-title', text: f.reason }),
        el('div', {
          className: 'email-row-sub',
          text: `${f.counterparty || 'Unknown'} · Topic: ${f.topic_key} · Source: ${f.source_status.toUpperCase()}${f.follow_up_date ? ` · Due: ${f.follow_up_date} (${f.date_certainty})` : ''}`,
        }),
      );
      const btns = el('div', { className: 'email-row-actions' });
      btns.append(
        el('button', {
          className: 'settings-btn',
          text: 'MARK RESOLVED',
          attrs: { type: 'button', 'data-action': 'email-fu-status', 'data-id': f.id, 'data-status': 'resolved' },
        }),
        el('button', {
          className: 'settings-btn',
          text: 'PROMOTE TO TASK',
          attrs: { type: 'button', 'data-action': 'email-fu-promote', 'data-id': f.id },
        }),
        el('button', {
          className: 'settings-btn',
          text: 'DISMISS',
          attrs: { type: 'button', 'data-action': 'email-fu-status', 'data-id': f.id, 'data-status': 'dismissed' },
        }),
      );
      row.append(info, btns);
      list.appendChild(row);
    }
    card.appendChild(list);
    return card;
  };

  wrap.append(
    renderBucket('Waiting for You', waitingUser, 'No pending replies or actions expected from you.'),
    renderBucket('Waiting for Another Person', waitingOther, 'No outgoing requests awaiting a response.'),
  );
  return wrap;
}

function renderProposalsView(): HTMLElement {
  const card = el('div', { className: 'settings-card' });
  card.append(
    el('div', { className: 'settings-card-title', text: `Extracted Task Proposals (${proposals.length})` }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Approved items become standard #tasks items tagged `email` with source references. Nothing is created automatically.',
    }),
  );
  if (proposals.length === 0) {
    card.appendChild(
      createEmptyView(ICONS.mail, 'No Pending Proposals', [
        'Actionable items extracted from important emails appear here for review.',
      ]),
    );
    return card;
  }
  const list = el('div', { className: 'email-item-list' });
  for (const p of proposals) {
    const row = el('div', { className: 'email-row-card email-proposal-card' });
    const main = el('div', { className: 'email-row-main' });
    const titleInput = el('input', {
      className: 'settings-thread-input',
      attrs: { type: 'text', 'data-prop-field': 'title', 'data-prop-id': p.id },
    });
    titleInput.value = p.title;
    const dueInput = el('input', {
      className: 'settings-thread-input',
      attrs: { type: 'text', placeholder: 'YYYY-MM-DD', 'data-prop-field': 'due_date', 'data-prop-id': p.id },
    });
    dueInput.value = p.proposed_due_date || '';

    main.append(
      el('div', {
        className: 'email-row-sub',
        text: `${p.proposal_kind.toUpperCase()} · Certainty: ${p.certainty} · Priority: ${p.priority}${p.timezone_ambiguous ? ' · ⚠ Confirm time zone' : ''}`,
      }),
      titleInput,
      dueInput,
    );
    const btns = el('div', { className: 'email-row-actions' });
    btns.append(
      el('button', {
        className: 'settings-btn settings-btn-primary',
        text: 'APPROVE → #TASKS',
        attrs: { type: 'button', 'data-action': 'email-prop-approve', 'data-id': p.id },
      }),
      el('button', {
        className: 'settings-btn',
        text: 'DISMISS',
        attrs: { type: 'button', 'data-action': 'email-prop-dismiss', 'data-id': p.id },
      }),
    );
    row.append(main, btns);
    list.appendChild(row);
  }
  card.appendChild(list);
  return card;
}

function renderMemoryView(): HTMLElement {
  const wrap = el('div', { className: 'email-section-stack' });
  const card = el('div', { className: 'settings-card' });
  const head = el('div', { className: 'llm-card-header' });
  const titleWrap = el('div');
  titleWrap.append(
    el('div', { className: 'settings-card-title', text: 'Email Memory (Strictly Isolated from Personal Memory)' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Compact Level A thread summaries & Level B facts/commitments. Deleting Email Memory never deletes approved Amica tasks.',
    }),
  );
  const ctrl = el('div', { className: 'email-row-actions' });
  ctrl.append(
    el('button', {
      className: 'settings-btn',
      text: 'PRUNE >90D',
      attrs: { type: 'button', 'data-action': 'email-mem-prune' },
    }),
    el('button', {
      className: 'settings-btn settings-btn-danger',
      text: 'CLEAR ALL EMAIL MEMORY',
      attrs: { type: 'button', 'data-action': 'email-mem-clear' },
    }),
  );
  head.append(titleWrap, ctrl);
  card.appendChild(head);

  if (memoryThreads.length === 0) {
    card.appendChild(
      createEmptyView(ICONS.mail, 'Email Memory Empty', [
        'Structured Level A & Level B knowledge records appear here after screening relevant mail.',
      ]),
    );
  } else {
    for (const t of memoryThreads) {
      const tBox = el('div', { className: 'email-thread-card' });
      const tHead = el('div', { className: 'llm-card-header' });
      tHead.append(
        el('div', { className: 'email-row-title', text: t.subject || '(No subject)' }),
        el('div', { className: 'email-row-actions' }),
      );
      const tActions = tHead.lastElementChild as HTMLElement;
      tActions.append(
        el('span', { className: 'llm-metric-pill', text: `SOURCE: ${t.source_status.toUpperCase()}` }),
        el('button', {
          className: 'settings-btn settings-btn-danger llm-mini-btn',
          text: 'DELETE THREAD',
          attrs: { type: 'button', 'data-action': 'email-mem-del-thread', 'data-id': t.id },
        }),
      );
      tBox.append(tHead, el('div', { className: 'email-row-sub', text: t.summary }));
      if (t.knowledge_records.length > 0) {
        const recList = el('div', { className: 'email-knowledge-list' });
        for (const r of t.knowledge_records) {
          const rRow = el('div', { className: `email-knowledge-row${r.record_status === 'superseded' ? ' is-muted' : ''}` });
          rRow.append(
            el('div', {
              className: 'email-row-sub',
              text: `[${r.record_type}] ${r.topic_key}: ${r.summary} · record=${r.record_status} · source=${r.source_status} · certainty=${r.certainty}`,
            }),
            el('button', {
              className: 'settings-btn llm-mini-btn',
              text: 'REMOVE',
              attrs: { type: 'button', 'data-action': 'email-mem-del-rec', 'data-id': r.id },
            }),
          );
          recList.appendChild(rRow);
        }
        tBox.appendChild(recList);
      }
      card.appendChild(tBox);
    }
  }
  wrap.appendChild(card);

  // Phase 4B: Recurring Contacts & Inferred Cross-Thread Links
  if (contacts.length > 0 || threadLinks.length > 0) {
    const ctxCard = el('div', { className: 'settings-card' });
    ctxCard.appendChild(el('div', { className: 'settings-card-title', text: 'Contacts & Inferred Cross-Thread Links (Phase 4B)' }));
    if (contacts.length > 0) {
      for (const c of contacts.slice(0, 10)) {
        ctxCard.appendChild(
          el('div', {
            className: 'email-row-sub',
            text: `${c.display_name || c.email_address} <${c.email_address}>${c.organization ? ` · ${c.organization}` : ''}${c.role ? ` (${c.role})` : ''} · ${c.interaction_count} msg(s)`,
          }),
        );
      }
    }
    if (threadLinks.length > 0) {
      for (const ln of threadLinks) {
        const lRow = el('div', { className: 'email-knowledge-row' });
        lRow.append(
          el('div', {
            className: 'email-row-sub',
            text: `${ln.is_inferred ? '[INFERRED] ' : '[CONFIRMED] '}${ln.topic_label} (${ln.thread_id_a.slice(0, 8)} ↔ ${ln.thread_id_b.slice(0, 8)})`,
          }),
          el('div', { className: 'email-row-actions' }),
        );
        const lBtns = lRow.lastElementChild as HTMLElement;
        if (ln.is_inferred) {
          lBtns.append(
            el('button', {
              className: 'settings-btn llm-mini-btn',
              text: 'CONFIRM',
              attrs: { type: 'button', 'data-action': 'email-link-update', 'data-id': ln.id, 'data-status': 'confirmed' },
            }),
          );
        }
        lBtns.append(
          el('button', {
            className: 'settings-btn llm-mini-btn',
            text: 'DISMISS',
            attrs: { type: 'button', 'data-action': 'email-link-update', 'data-id': ln.id, 'data-status': 'dismissed' },
          }),
        );
        ctxCard.appendChild(lRow);
      }
    }
    wrap.appendChild(ctxCard);
  }
  return wrap;
}

export function renderEmailPanel(): void {
  if (!panelEl) return;
  clearChildren(panelEl);
  panelEl.appendChild(createPanelHeader('Email Assistant', 'GMAIL-FIRST · TWO-LEVEL EMAIL MEMORY'));
  const content = el('div', { className: 'panel-content' });

  content.appendChild(renderStatusBanner());
  if (errorMsg) content.appendChild(el('div', { className: 'memory-error-banner', text: errorMsg }));
  if (feedback) content.appendChild(el('div', { className: 'email-note-banner', text: feedback }));
  content.appendChild(renderSubTabs());

  if (loading && !statusData) {
    content.appendChild(createLoadingView('Loading email assistant...'));
  } else if (activeSubTab === 'inbox') {
    content.appendChild(renderInboxView());
  } else if (activeSubTab === 'compose') {
    content.appendChild(renderComposeView());
  } else if (activeSubTab === 'followups') {
    content.appendChild(renderFollowUpsView());
  } else if (activeSubTab === 'proposals') {
    content.appendChild(renderProposalsView());
  } else {
    content.appendChild(renderMemoryView());
  }

  panelEl.appendChild(content);
}

function syncComposeInputsFromDom(): void {
  if (!panelEl) return;
  const toEl = panelEl.querySelector<HTMLInputElement>('#email-compose-to');
  const subjEl = panelEl.querySelector<HTMLInputElement>('#email-compose-subject');
  const toneEl = panelEl.querySelector<HTMLSelectElement>('#email-compose-tone');
  const instrEl = panelEl.querySelector<HTMLInputElement>('#email-compose-instruction');
  const bodyEl = panelEl.querySelector<HTMLTextAreaElement>('#email-compose-body');
  if (toEl) composeTo = toEl.value;
  if (subjEl) composeSubject = subjEl.value;
  if (toneEl) composeTone = toneEl.value;
  if (instrEl) composeInstruction = instrEl.value;
  if (bodyEl) composeBody = bodyEl.value;
}

export function initEmailPanel(container: HTMLElement): void {
  panelEl = container;

  panelEl.addEventListener('click', (event) => {
    const target = (event.target as HTMLElement | null)?.closest<HTMLElement>('button');
    if (!target) return;

    const subtab = target.dataset.subtab as EmailSubTab | undefined;
    if (subtab) {
      activeSubTab = subtab;
      renderEmailPanel();
      return;
    }

    const action = target.dataset.action;
    const id = target.dataset.id || '';
    if (!action) return;

    void (async () => {
      try {
        if (action === 'email-refresh') {
          await refreshEmailPanel();
        } else if (action === 'email-connect') {
          const { auth_url } = await fetchGmailAuthUrl(true);
          window.open(auth_url, '_blank', 'noopener,noreferrer');
          setNotice('OAuth consent tab opened. Return here and click Refresh after authorizing.');
          renderEmailPanel();
        } else if (action === 'email-sync-now') {
          busy = true;
          renderEmailPanel();
          const res = await triggerEmailSync(false);
          setNotice(
            res.ok === false
              ? `Sync skipped/error: ${String(res.skipped_reason || res.error || 'unknown')}`
              : `Sync done · Processed: ${String(res.processed ?? 0)} · Skipped noise: ${String(res.screened_skipped ?? 0)} · Failed: ${String(res.failed ?? 0)}`,
            res.ok === false,
          );
          await refreshEmailPanel();
        } else if (action === 'email-view-original') {
          selectedOriginal = await fetchOriginalEmail(id);
          activeSubTab = 'inbox';
          renderEmailPanel();
        } else if (action === 'email-start-reply') {
          composeTo = target.dataset.to || '';
          const baseSubj = target.dataset.subject || '';
          composeSubject = baseSubj.toLowerCase().startsWith('re:') ? baseSubj : `Re: ${baseSubj}`;
          composeThreadId = target.dataset.threadId || '';
          composeAction = 'reply';
          activeSubTab = 'compose';
          renderEmailPanel();
        } else if (action === 'email-notif-read') {
          await markEmailNotificationRead(id);
          await refreshEmailPanel();
        } else if (action === 'email-mark-all-read') {
          await markAllEmailNotificationsRead();
          await refreshEmailPanel();
        } else if (action === 'email-generate-draft') {
          syncComposeInputsFromDom();
          busy = true;
          renderEmailPanel();
          const { draft } = await composeEmailDraft({
            instruction: composeInstruction || 'Draft a clear response.',
            action_type: composeAction,
            tone: composeTone,
            current_draft: composeBody || undefined,
            current_subject: composeSubject || undefined,
            external_thread_id: composeThreadId || undefined,
          });
          composeSubject = draft.subject || composeSubject;
          composeBody = draft.body;
          composeMissingDetails = draft.missing_details || [];
          setNotice('Draft updated. Review carefully before saving or staging for send.');
        } else if (action === 'email-save-draft') {
          syncComposeInputsFromDom();
          const recipients = composeTo.split(',').map((s) => s.trim()).filter(Boolean);
          await saveEmailDraft({
            to: recipients,
            subject: composeSubject,
            body: composeBody,
            external_thread_id: composeThreadId || undefined,
          });
          setNotice('Draft saved in Gmail.');
        } else if (action === 'email-stage-send') {
          syncComposeInputsFromDom();
          const recipients = composeTo.split(',').map((s) => s.trim()).filter(Boolean);
          await stagePendingSend({
            action_type: composeAction === 'compose' || composeAction === 'refine' ? 'send' : composeAction,
            to: recipients,
            subject: composeSubject,
            body: composeBody,
            external_thread_id: composeThreadId || undefined,
          });
          setNotice('Email staged for explicit confirmation below (NOT sent yet).');
          await refreshEmailPanel();
        } else if (action === 'email-fu-status') {
          const st = (target.dataset.status || 'resolved') as 'open' | 'resolved' | 'dismissed';
          await updateEmailFollowUp(id, st);
          await refreshEmailPanel();
        } else if (action === 'email-fu-promote') {
          await promoteEmailFollowUp(id);
          setNotice('Follow-up promoted to an `email`-tagged task in #tasks.');
          await fetchTasks();
          await refreshEmailPanel();
        } else if (action === 'email-prop-approve') {
          const tVal = panelEl?.querySelector<HTMLInputElement>(`[data-prop-field="title"][data-prop-id="${id}"]`)?.value;
          const dVal = panelEl?.querySelector<HTMLInputElement>(`[data-prop-field="due_date"][data-prop-id="${id}"]`)?.value;
          await approveTaskProposal(id, {
            title: tVal?.trim() || undefined,
            due_date: dVal?.trim() || undefined,
          });
          setNotice('Proposal approved and saved to #tasks with `email` tag.');
          await fetchTasks();
          await refreshEmailPanel();
        } else if (action === 'email-prop-dismiss') {
          await dismissTaskProposal(id);
          await refreshEmailPanel();
        } else if (action === 'email-mem-del-rec') {
          await deleteEmailKnowledgeRecord(id);
          setNotice('Knowledge record deleted (approved tasks untouched).');
          await refreshEmailPanel();
        } else if (action === 'email-mem-del-thread') {
          await deleteEmailThreadMemory(id);
          setNotice('Thread memory deleted (approved tasks untouched).');
          await refreshEmailPanel();
        } else if (action === 'email-mem-clear') {
          if (window.confirm('Clear all Email Memory? Approved Amica tasks and Personal Memory will NOT be deleted.')) {
            await clearAllEmailMemory();
            setNotice('All Email Memory cleared.');
            await refreshEmailPanel();
          }
        } else if (action === 'email-mem-prune') {
          const res = await pruneEmailMemory(90);
          setNotice(`Pruned ${res.pruned_threads} stale Email Memory thread(s) older than 90 days.`);
          await refreshEmailPanel();
        } else if (action === 'email-link-update') {
          const st = (target.dataset.status || 'dismissed') as 'confirmed' | 'dismissed';
          await updateEmailThreadLink(id, st);
          await refreshEmailPanel();
        }
      } catch (err) {
        setNotice(err instanceof Error ? err.message : 'Action failed.', true);
      } finally {
        busy = false;
        renderEmailPanel();
      }
    })();
  });

  panelEl.addEventListener('submit', (event) => {
    const form = event.target as HTMLElement | null;
    if (form?.id !== 'email-search-form') return;
    event.preventDefault();
    const qInput = panelEl?.querySelector<HTMLInputElement>('#email-search-input');
    const spamCb = panelEl?.querySelector<HTMLInputElement>('#email-include-spam');
    searchQuery = qInput?.value.trim() || '';
    searchIncludeSpamTrash = Boolean(spamCb?.checked);
    void (async () => {
      try {
        busy = true;
        renderEmailPanel();
        const res = await searchEmails({
          query: searchQuery || undefined,
          include_sent: true,
          include_spam_trash: searchIncludeSpamTrash,
          limit: 20,
        });
        searchResults = res.results;
        setNotice(`Found ${res.count} message(s) on provider.`);
      } catch (err) {
        setNotice(err instanceof Error ? err.message : 'Search failed.', true);
      } finally {
        busy = false;
        renderEmailPanel();
      }
    })();
  });

  renderEmailPanel();
}
