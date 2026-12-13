# Implementation Plan: Persistent Tab Navigation (URL Hash + Health Sub-Tab Storage)

## Overview & Design Goals

Currently, `state.activeTab` in `frontend/src/state.ts` defaults to `'chat'`, `state.health.activeSubTab` defaults to `'dashboard'`, and `mountAppShell()` in `frontend/src/main.ts` unconditionally calls `switchTab('chat')` on boot. As a result, reloading the page always resets the UI to the Chat panel.

This plan implements persistent navigation using a hybrid model:

* **6 Main Tabs (`chat`, `tasks`, `calendar`, `health`, `memory`, `settings`)**: Synced with the URL hash (`#chat`, `#tasks`, etc.) so page reloads preserve the active tab, URLs are directly linkable, and browser Back/Forward navigation works natively without requiring server-side SPA rewrite rules.
* **Health Sub-Tabs (`dashboard`, `nutrition`, `workouts`)**: Persisted in `localStorage` so `#health` restores the user's last active sub-tab cleanly without complicating hash parsing.

> **Pre-implementation check:** Inspect the existing `switchTab()`, `mountAppShell()`, and `readStorage()` implementations before editing to confirm whether `switchTab()` has an early-return guard and whether `readStorage()` safely handles unavailable or malformed `localStorage` data.

---

## 1. Centralize Tab Validation & Initial State (`frontend/src/state.ts`)

### Changes

1. **Tab constants and types:**
* Define:
```ts
export const VALID_TABS = ['chat', 'tasks', 'calendar', 'health', 'memory', 'settings'] as const;
export type AppTab = (typeof VALID_TABS)[number];
export type TabId = AppTab;

```


*(Keeping `TabId` aliased to `AppTab` preserves compatibility with existing imports while adopting `AppTab`.)*
* Define `VALID_HEALTH_SUBTABS = ['dashboard', 'nutrition', 'workouts'] as const` and `export type HealthSubTab = (typeof VALID_HEALTH_SUBTABS)[number]`.
* Add `export const HEALTH_SUBTAB_STORAGE_KEY = 'amica_health_subtab';`.


2. **Single type guard & hash parsing helpers:**
* Add a reusable type guard:
```ts
export function isAppTab(value: string): value is AppTab {
  return (VALID_TABS as readonly string[]).includes(value);
}

```


* Add `export function parseTabHash(rawHash: string): AppTab | null`:
```ts
export function parseTabHash(rawHash: string): AppTab | null {
  const normalized = rawHash.replace(/^#/, '').trim().toLowerCase();
  return isAppTab(normalized) ? normalized : null;
}

```


* Add `export function readTabFromHash(): AppTab`:
* Guard against non-DOM environments (`if (typeof window === 'undefined') return 'chat';`) so existing Node unit tests (`frontend/src/services/transcription.test.ts`, which imports `../state.ts`) continue to run without `ReferenceError: window is not defined`.
* Return `parseTabHash(window.location.hash) ?? 'chat'`.




3. **Testable Health sub-tab storage reader:**
* Export `export function readHealthSubTab(): HealthSubTab` so it can be unit-tested directly:
* Read `readStorage(HEALTH_SUBTAB_STORAGE_KEY)` (verify `readStorage()` safely handles unavailable or malformed `localStorage` without throwing).
* Return the value if included in `VALID_HEALTH_SUBTABS`; otherwise fall back to `'dashboard'`.




4. **State initialization:**
* Update `state.activeTab` from `'chat'` to `readTabFromHash()`.
* Update `state.health.activeSubTab` from `'dashboard'` to `readHealthSubTab()`.



---

## 2. Hash Sync, Normalization & Listener Lifecycle (`frontend/src/main.ts`)

### Changes

1. **Update `switchTab` signature, initial-mount activation & hash sync guard:**
* Change signature to:
```ts
export function switchTab(
  tab: AppTab,
  options?: { syncHash?: boolean; force?: boolean },
): void

```


with `const syncHash = options?.syncHash ?? true;` and `const force = options?.force ?? false;`.
* **Initial-mount guard check:** Because `state.activeTab` is now initialized from the hash *before* `mountAppShell()` runs, ensure any early-return check (e.g., `if (!force && state.activeTab === tab) return;`) does **not** skip panel activation on initial mount.
* **Hash sync guard:** Only set `window.location.hash = tab` when `syncHash` is `true` and `parseTabHash(window.location.hash) !== tab`. Skipping redundant assignments prevents `hashchange` from firing a duplicate tab switch and double-fetching panel data.
* Keep existing panel cleanup/activation behavior:
* Close mobile sidebar drawer if open.
* Call `leaveHealthPanel()` when leaving `'health'`.
* Update `.active` class on `navItems` and `display` (`'flex'` / `'none'`) on `panelContainers`.
* Trigger panel-specific data fetches (`briefingDirty` check for `'chat'`, `fetchTasks()`, `fetchSchedule()`, `openHealthPanel()`, `fetchMemories()`, or `settings` renders/fetches).




2. **Reuse `isAppTab()` for sidebar click/keyboard delegation:**
* Replace the inline 6-way `panel === ...` condition in the sidebar click handler with `isAppTab(panel)` (consistent with keyboard activation).


3. **Initial mount & URL normalization in `mountAppShell()`:**
* Replace the hardcoded `switchTab('chat')` with:
```ts
switchTab(state.activeTab, { syncHash: false, force: true });

```


* Normalize empty or invalid initial hashes (e.g., `/`, `/#unknown`, or `/#HEALTH`) while preserving `window.history.state` and any existing query string:
```ts
if (parseTabHash(window.location.hash) !== state.activeTab || window.location.hash !== `#${state.activeTab}`) {
  window.history.replaceState(window.history.state, '', `#${state.activeTab}`);
}

```


Using `history.replaceState` instead of assigning `window.location.hash` avoids pushing an extra history entry on initial load, ensuring the browser Back button is never trapped in a redirect loop.


4. **`hashchange` listener registration & teardown:**
* Register the `hashchange` listener exactly once inside `mountAppShell()` (e.g., tracked via a module-level `hashChangeHandler: (() => void) | null = null` inside the `if (!shellListenersBound)` guard, removing any previous listener before attaching).
* Provide a `teardownShellListeners()` helper that removes the `hashchange` listener (alongside other shell listeners) so remounting in tests or future logout/unmount flows never leaks or duplicates listeners.
* Handler logic:
```ts
const parsed = parseTabHash(window.location.hash);
const nextTab: AppTab = parsed ?? 'chat';
if (parsed === null || window.location.hash !== `#${nextTab}`) {
  window.history.replaceState(window.history.state, '', `#${nextTab}`);
}
if (nextTab !== state.activeTab) {
  switchTab(nextTab, { syncHash: false });
}

```


* Note: `initSettingsPanel(settingsPanel, () => switchTab('chat'))` keeps the default `syncHash: true`, so completing "Load Thread by ID" or "New Conversation" from Settings still navigates to `#chat` and updates the URL hash.


5. **Boot sequence interaction:**
* Keep global boot fetches (`fetchPersonalityPreferences()`, `fetchChatHistory()`, `fetchBriefing(false)`) separate from active-panel activation so chat state and the active vibe pill stay populated regardless of the landing tab, while `switchTab(state.activeTab, { syncHash: false, force: true })` loads the restored tab's own data exactly once.



---

## 3. Health Sub-Tab Persistence (`frontend/src/panels/health.ts`)

### Changes

1. **Import storage helpers:**
* Import `HEALTH_SUBTAB_STORAGE_KEY` and `writeStorage` from `../state`.


2. **Persist on sub-tab switch:**
* In `switchHealthSubTab(subTab: HealthSubTab)`, after setting `state.health.activeSubTab = subTab`, call:
```ts
writeStorage(HEALTH_SUBTAB_STORAGE_KEY, subTab);

```




3. **Ensure restored sub-tab activates on Health panel open:**
* `initHealthPanel()` already sets `.active` and `aria-selected` on the sub-tab buttons from `state.health.activeSubTab`, and `openHealthPanel()` calls `renderActiveSubTab()` + `refreshActiveSubTab()`, both of which read `state.health.activeSubTab`.
* Verify no cached DOM short-circuit skips rendering on initial open and that `headerMetaEl` (`OVERVIEW` / `NUTRITION` / `WORKOUTS`) reflects the restored sub-tab immediately.



---

## 4. Verification Plan

1. **Automated checks (`frontend/`):**
* Run `npm test` to verify existing Node unit tests (including `transcription.test.ts` importing `state.ts`) pass with `typeof window === 'undefined'` guards in place.
* Add unit tests covering `isAppTab`, `parseTabHash` (valid lowercase/uppercase/whitespace hashes, empty string, invalid hashes), and exported `readHealthSubTab` fallback behavior.
* Run `npm run build` (`tsc && vite build`) to verify TypeScript compilation and bundling pass cleanly.


2. **Manual browser verification:**
* **Reload persistence (main tabs):** Visit each tab (`#chat`, `#tasks`, `#calendar`, `#health`, `#memory`, `#settings`), reload the browser, and confirm the same tab remains active and its panel data loads once.
* **Reload persistence (Health sub-tabs):** Reload while on `#health` with `Nutrition` and with `Workouts` selected; confirm `#health` opens directly on that sub-tab with active button highlight, header meta label, and a single fetch.
* **Back/Forward navigation + sub-tab retention:** Navigate `Health (Nutrition) -> Tasks -> Health` using browser Back and Forward; confirm panels switch cleanly with no duplicate fetches in the Network tab and the Health sub-tab remains `Nutrition`.
* **Rapid tab switching:** Switch tabs rapidly and verify the final URL hash and active panel always agree.
* **Empty / invalid hash & query string preservation:** Open `/`, `/#invalid`, and `/?foo=bar#invalid` directly; confirm the hash normalizes to `#chat` via `replaceState`, the query string (`?foo=bar`) is preserved, and pressing Back exits to the previous browser page instead of looping.
* **Programmatic Settings -> Chat transitions:** From `#settings`, trigger "New Conversation" or "Load Thread by ID"; confirm the app navigates to `#chat`, updates the hash, and browser Back returns to `#settings`.
* **Multiple mounts:** Mount the application more than once in a test environment and verify `hashchange` listeners and panel fetches are not duplicated.