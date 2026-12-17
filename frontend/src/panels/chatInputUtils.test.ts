import assert from 'node:assert/strict';
import test from 'node:test';

import {
  MAX_CHAT_INPUT_HEIGHT_PX,
  computeTextareaLayout,
  getChatInputKeyAction,
} from './chatInputUtils.ts';

const idleFlags = {
  isStreaming: false,
  isVoiceBusy: false,
  isHistoryLoading: false,
};

test('plain Enter submits only when chat input is idle', () => {
  assert.equal(getChatInputKeyAction({ key: 'Enter', shiftKey: false }, idleFlags), 'submit');

  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: false }, { ...idleFlags, isStreaming: true }),
    'ignore'
  );
  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: false }, { ...idleFlags, isVoiceBusy: true }),
    'ignore'
  );
  assert.equal(
    getChatInputKeyAction(
      { key: 'Enter', shiftKey: false },
      { ...idleFlags, isHistoryLoading: true }
    ),
    'ignore'
  );
});

test('Shift+Enter inserts a newline', () => {
  assert.equal(getChatInputKeyAction({ key: 'Enter', shiftKey: true }, idleFlags), 'newline');
  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: true }, { ...idleFlags, isStreaming: true }),
    'newline'
  );
});

test('IME composition and non-Enter keys are ignored', () => {
  assert.equal(getChatInputKeyAction({ key: 'a', shiftKey: false }, idleFlags), 'ignore');
  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: false, isComposing: true }, idleFlags),
    'ignore'
  );
  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: true, isComposing: true }, idleFlags),
    'ignore'
  );
  assert.equal(
    getChatInputKeyAction({ key: 'Enter', shiftKey: false, keyCode: 229 }, idleFlags),
    'ignore'
  );
});

test('computeTextareaLayout clamps height and toggles overflowY past maxHeightPx', () => {
  assert.deepEqual(computeTextareaLayout(40), {
    heightPx: 40,
    overflowY: 'hidden',
  });
  assert.deepEqual(computeTextareaLayout(MAX_CHAT_INPUT_HEIGHT_PX), {
    heightPx: MAX_CHAT_INPUT_HEIGHT_PX,
    overflowY: 'hidden',
  });
  assert.deepEqual(computeTextareaLayout(MAX_CHAT_INPUT_HEIGHT_PX + 1), {
    heightPx: MAX_CHAT_INPUT_HEIGHT_PX,
    overflowY: 'auto',
  });
  assert.deepEqual(computeTextareaLayout(-10), {
    heightPx: 0,
    overflowY: 'hidden',
  });
  assert.deepEqual(computeTextareaLayout(Number.NaN), {
    heightPx: 0,
    overflowY: 'hidden',
  });
});
