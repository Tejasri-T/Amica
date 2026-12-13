import assert from 'node:assert/strict';
import test from 'node:test';

import {
  HEALTH_SUBTAB_STORAGE_KEY,
  VALID_TABS,
  isAppTab,
  parseTabHash,
  readHealthSubTab,
  readTabFromHash,
} from './state.ts';

test('isAppTab accepts all valid tabs and rejects invalid values', () => {
  for (const tab of VALID_TABS) {
    assert.equal(isAppTab(tab), true);
  }
  assert.equal(isAppTab(''), false);
  assert.equal(isAppTab('unknown'), false);
  assert.equal(isAppTab('Chat'), false);
});

test('parseTabHash normalizes valid hashes and returns null for empty or invalid hashes', () => {
  assert.equal(parseTabHash('#chat'), 'chat');
  assert.equal(parseTabHash('#tasks'), 'tasks');
  assert.equal(parseTabHash('#calendar'), 'calendar');
  assert.equal(parseTabHash('#health'), 'health');
  assert.equal(parseTabHash('#memory'), 'memory');
  assert.equal(parseTabHash('#settings'), 'settings');

  // Case-insensitive and whitespace-trimmed
  assert.equal(parseTabHash('#Health'), 'health');
  assert.equal(parseTabHash('  #TASKS  '), 'tasks');
  assert.equal(parseTabHash('settings'), 'settings');

  // Invalid / empty
  assert.equal(parseTabHash(''), null);
  assert.equal(parseTabHash('#'), null);
  assert.equal(parseTabHash('#   '), null);
  assert.equal(parseTabHash('#invalid'), null);
  assert.equal(parseTabHash('#health/nutrition'), null);
});

test('readTabFromHash guards missing window and reads window.location.hash safely', () => {
  const prevWindow = (globalThis as { window?: unknown }).window;
  try {
    delete (globalThis as { window?: unknown }).window;
    assert.equal(readTabFromHash(), 'chat');

    (globalThis as { window: { location: { hash: string } } }).window = {
      location: { hash: '#memory' },
    };
    assert.equal(readTabFromHash(), 'memory');

    (globalThis as { window: { location: { hash: string } } }).window = {
      location: { hash: '#invalid' },
    };
    assert.equal(readTabFromHash(), 'chat');
  } finally {
    if (prevWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      (globalThis as { window?: unknown }).window = prevWindow;
    }
  }
});

test('readHealthSubTab restores valid stored sub-tabs and falls back to dashboard', () => {
  const prevStorage = (globalThis as { localStorage?: Storage }).localStorage;
  try {
    delete (globalThis as { localStorage?: Storage }).localStorage;
    assert.equal(readHealthSubTab(), 'dashboard');

    const store = new Map<string, string>();
    (globalThis as { localStorage: Partial<Storage> }).localStorage = {
      getItem: (key: string) => store.get(key) ?? null,
    };

    assert.equal(readHealthSubTab(), 'dashboard');

    store.set(HEALTH_SUBTAB_STORAGE_KEY, 'nutrition');
    assert.equal(readHealthSubTab(), 'nutrition');

    store.set(HEALTH_SUBTAB_STORAGE_KEY, 'workouts');
    assert.equal(readHealthSubTab(), 'workouts');

    store.set(HEALTH_SUBTAB_STORAGE_KEY, 'dashboard');
    assert.equal(readHealthSubTab(), 'dashboard');

    store.set(HEALTH_SUBTAB_STORAGE_KEY, 'invalid-subtab');
    assert.equal(readHealthSubTab(), 'dashboard');

    store.set(HEALTH_SUBTAB_STORAGE_KEY, '   ');
    assert.equal(readHealthSubTab(), 'dashboard');

    (globalThis as { localStorage: Partial<Storage> }).localStorage = {
      getItem: () => {
        throw new Error('storage blocked');
      },
    };
    assert.equal(readHealthSubTab(), 'dashboard');
  } finally {
    if (prevStorage === undefined) {
      delete (globalThis as { localStorage?: Storage }).localStorage;
    } else {
      (globalThis as { localStorage?: Storage }).localStorage = prevStorage;
    }
  }
});
