import assert from 'node:assert/strict';
import test from 'node:test';

import type { EmailPendingActionItem } from '../services/email.ts';
import {
  buildConfirmSendPatch,
  mergePendingActionsWithReceipts,
  resolveStatusFromErrorCode,
  validateEmailAddresses,
} from './emailApprovalUtils.ts';

function makeAction(overrides: Partial<EmailPendingActionItem> = {}): EmailPendingActionItem {
  return {
    id: 'pa-1',
    chat_thread_id: 'thr-1',
    action_type: 'send',
    to: ['boss@acme.com'],
    cc: ['mgr@acme.com'],
    bcc: [],
    subject: 'Work Update',
    body: 'All done today.',
    external_thread_id: null,
    status: 'pending',
    expires_at: null,
    ...overrides,
  };
}

test('validateEmailAddresses checks required and syntax', () => {
  assert.equal(validateEmailAddresses('', true).valid, false);
  assert.equal(validateEmailAddresses('', false).valid, true);
  assert.equal(validateEmailAddresses('alice@acme.com, Bob <bob@acme.com>', true).valid, true);
  const bad = validateEmailAddresses('alice@acme.com, bad-email', true);
  assert.equal(bad.valid, false);
  assert.deepEqual(bad.invalid, ['bad-email']);
});

test('buildConfirmSendPatch distinguishes omitted, cleared, and modified fields', () => {
  const original = makeAction();

  // No edits -> empty patch (preserves server fields and provider_draft_id)
  assert.deepEqual(
    buildConfirmSendPatch(original, {
      to: 'boss@acme.com',
      cc: 'mgr@acme.com',
      bcc: '',
      subject: 'Work Update',
      body: 'All done today.',
    }),
    {},
  );

  // Explicit clear of CC + modified subject only
  assert.deepEqual(
    buildConfirmSendPatch(original, {
      to: 'boss@acme.com',
      cc: '   ',
      bcc: '',
      subject: 'Updated Subject',
      body: 'All done today.',
    }),
    {
      cc: [],
      subject: 'Updated Subject',
    },
  );
});

test('resolveStatusFromErrorCode maps structured backend codes', () => {
  assert.equal(resolveStatusFromErrorCode('action_already_resolved'), 'sent');
  assert.equal(resolveStatusFromErrorCode('action_already_cancelled'), 'cancelled');
  assert.equal(resolveStatusFromErrorCode('action_currently_sending'), 'sending');
  assert.equal(resolveStatusFromErrorCode('action_send_unknown'), 'send_unknown');
  assert.equal(resolveStatusFromErrorCode('action_expired'), 'expired');
  assert.equal(resolveStatusFromErrorCode('insufficient_gmail_scope'), null);
  assert.equal(resolveStatusFromErrorCode('unknown_code', 'failed'), 'failed');
});

test('mergePendingActionsWithReceipts retains terminal in-session receipts without resurrecting stale pending items', () => {
  const existing = [
    makeAction({ id: 'pa-sent', status: 'sent', body: '' }),
    makeAction({ id: 'pa-stale-pending', status: 'pending' }),
  ];
  const incoming = [makeAction({ id: 'pa-new', status: 'pending' })];
  const merged = mergePendingActionsWithReceipts(existing, incoming);
  assert.deepEqual(
    merged.map((m) => [m.id, m.status]),
    [
      ['pa-new', 'pending'],
      ['pa-sent', 'sent'],
    ],
  );
});
