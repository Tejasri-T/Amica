# Implementation Plan: Load Thread by ID

## Architectural Principle & Scope Guardrails

This feature is a thin conversation recovery layer over Amica's existing checkpointer and history retrieval endpoint—not a conventional chat-history system.

* **In scope:** Loading an existing conversation thread by pasting its exact `thread_id` in Settings.
* **Out of scope:** Recent conversations list, conversation previews, thread naming/deletion, `GET /chat/threads` listing endpoints, additional `localStorage` tracking of past IDs, or new persistence layers beyond the active checkpointer (`AsyncPostgresSaver` / `InMemorySaver`).

---

## Thread Availability Semantics

| Thread Condition | Backend Response (`must_exist=true`) | Frontend Result |
| --- | --- | --- |
| Saved conversation messages exist (`len > 0`) | `200 OK` (`exists: true`) | Atomically switches to thread and navigates to Chat |
| Checkpoint has only vibe metadata (`messages: []`) | `404 Not Found` | Stays in Load ID mode; shows `"Thread not available."` |
| Thread ID does not exist | `404 Not Found` | Stays in Load ID mode; shows `"Thread not available."` |
| Thread lost after `InMemorySaver` restart | `404 Not Found` | Stays in Load ID mode; shows `"Thread not available."` |
| Thread belongs to another user | `403 Forbidden` | Stays in Load ID mode; shows `"Not authorized to access this conversation thread."` |
| Empty input or invalid characters (e.g., `/`) | Blocked client-side | Stays in Load ID mode; shows `"Invalid thread ID."` |

---

## 1. Backend: Single-Read History & Existence Check

**Files:** `backend/server/agent.py`, `backend/server/main.py`

* **`agent.py`:** Refactor `get_thread_history(thread_id)` (or introduce a single-read helper it delegates to) so `graph.aget_state({"configurable": {"thread_id": thread_id}})` is called **once** per request, returning:
  * Filtered/serialized conversation `messages`.
  * `exists: bool` derived directly from `bool(messages)` (vibe-only checkpoints with empty messages evaluate to `exists = False`).
  * Checkpoint metadata needed for ownership and vibe sync (`user_id`, `vibe_override`).
* **`main.py`:** Update `GET /chat/history/{thread_id}` to accept `must_exist: bool = False`:
  * **Ownership vs. missing check:** If no checkpoint exists, treat the thread as unavailable (`exists = False`) rather than failing ownership. If a checkpoint exists and belongs to a different user, raise `403 Forbidden` via `_assert_thread_ownership`.
  * **Default (`must_exist=False`):** Preserve existing `200 OK` behavior with `messages: []` and include `exists: bool` in the JSON response so initial app boot and existing tests (`test_phase_b.py`, `test_personality.py`) remain unaffected.
  * **Strict (`must_exist=True`):** If `not exists`, raise `HTTPException(status_code=404, detail="Thread not available")`.

---

## 2. Frontend: Atomic Thread Loader

**File:** `frontend/src/panels/chat.ts`

Add and export `loadThreadById(rawThreadId: string): Promise<void>` with an **atomic commit invariant**—none of `state.threadId`, `state.messages`, `state.threadVibeOverride`, `localStorage`, or the Chat DOM may change until the response is fetched and validated.

1. **Pre-flight guards:** Reject immediately if `state.isStreaming`, `state.historyLoading`, or `state.voiceState !== 'IDLE'`.
2. **Input validation:** Trim `rawThreadId`; reject if empty or containing `/` (prevents `%2F` router-level 404s).
3. **Same-thread short-circuit:** If `targetId === state.threadId`, return early without error.
4. **Fetch & validate (inside `try/finally`):**
   * Set `state.historyLoading = true`.
   * Request `GET ${API_BASE}/chat/history/${encodeURIComponent(targetId)}?must_exist=true`.
   * Handle non-OK and non-JSON responses cleanly:
     * `404` -> throw `"Thread not available."`
     * `403` -> throw `"Not authorized to access this conversation thread."`
     * Other -> throw `"Failed to load thread (server error)."`
   * Parse and filter messages using a shared helper extracted from `fetchChatHistory()` (no duplicated mapping logic). If the filtered list is empty, throw `"Thread not available."`.
   * Always reset `state.historyLoading = false` in `finally`.
5. **Atomic commit (only after validation succeeds):**
   * `state.threadId = targetId`
   * `writeStorage(THREAD_STORAGE_KEY, targetId)`
   * `state.messages = loadedMessages`
   * `state.streamError = null`
   * `syncVibeMetadata(data.saved_vibe, data.vibe_override ?? null)`
   * `renderChatMessages()`
6. **Reset hook:** Clear Load ID UI state cleanly when `startNewConversation()` is triggered from Chat's `NEW CHAT` button.

---

## 3. Settings UI: Separate Load ID Mode

**Files:** `frontend/src/panels/settings.ts`, `frontend/src/style.css`

Add module-level state in `settings.ts` so background `renderSettingsPanel()` calls (`fetchLlmStatus()`, health checks, timers) never wipe user input:

* `loadThreadMode = false`
* `loadThreadDraft = ''`
* `loadThreadPending = false`
* `threadFeedbackIsError = false` (uses existing `.settings-feedback-error` class in `style.css`)

Define a shared busy-state helper:

```ts
const isThreadSwitchBlocked = () =>
  loadThreadPending ||
  state.isStreaming ||
  state.historyLoading ||
  state.voiceState !== 'IDLE';
```

* **Default mode (`!loadThreadMode`):**
  * Read-only `#settings-thread-id` displaying `state.threadId` + `COPY ID`.
  * Action row: `NEW CONVERSATION`, `LOAD THREAD`, `CLEAR THREAD CONTEXT` (all disabled when `isThreadSwitchBlocked()`).
* **Load ID mode (`loadThreadMode`):**
  * Focused card layout prompting to paste a previous thread ID.
  * Editable `#settings-load-thread-input` bound to `loadThreadDraft` via `input` event (restored on re-render).
  * `LOAD` + `CANCEL` buttons only (`COPY ID`, `NEW CONVERSATION`, and `CLEAR THREAD CONTEXT` hidden).
  * Keyboard support: `Enter` submits, `Escape` cancels (unless `loadThreadPending`).
  * `LOAD` button disabled when `isThreadSwitchBlocked()` or `!loadThreadDraft.trim()`; shows an inline loading state (e.g., `LOADING...`) while `loadThreadPending` is `true` without replacing the card.
  * **On success:** Reset `loadThreadMode = false`, `loadThreadDraft = ''`, clear error feedback, and call `onNavigateToChat?.()`.
  * **On failure:** Stay in `loadThreadMode`, preserve `loadThreadDraft`, and display the error message in `.settings-feedback.settings-feedback-error`.

---

## 4. Verification & Tests

### Backend (`pytest`)
* `GET /chat/history/{unknown_id}?must_exist=true` returns `404`.
* `GET /chat/history/{vibe_only_id}?must_exist=true` returns `404`.
* `GET /chat/history/{other_users_id}?must_exist=true` returns `403`.
* `GET /chat/history/{existing_id}?must_exist=true` returns `200` with `exists: true` and messages.
* `GET /chat/history/{unknown_id}` (default) returns `200` with `exists: false` and `messages: []`.

### Frontend
* Run `tsc --noEmit` and `npm run build` in `frontend/`.
* Manual checks:
  * Pasting a valid saved ID switches `state.threadId` and navigates to Chat.
  * Pasting an unknown/cleared ID shows `"Thread not available."` while leaving the active conversation untouched.
  * Background Settings re-renders preserve `loadThreadDraft`.
  * `LOAD` stays disabled during streaming or active voice recording.