# Phase D — Frontend Refactor, Proactive Briefings & Polish

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: Phases A, B, and C complete  
> Vision Alignment: [`breif.txt`](../breif.txt) Sections 6 (Proactive Assistance), 2 (Primary Interface), and 8 (#7 Proactive, #8 User Control)

---

## 1. Goal

Make the frontend fast, safe, and free of dead controls; implement deterministic-first proactive assistance (morning briefings, deadline alerts, overloaded-day warnings) with clean lifecycle handling; protect chat mutations against streaming retries via atomic idempotency; and clean up stale files and documentation.

---

## 2. Problems Addressed

1. **Full-DOM re-render thrashing (`frontend/src/main.ts`):** `renderApp()` destroys and rebuilds `#app` `innerHTML` on every state change, steals focus to `#chat-input` across tabs, resets scroll state, and risks duplicating event listeners.
2. **Unsafe HTML interpolation (`frontend/src/main.ts`):** Task fields (`duration_minutes`, `priority`, `id`, titles) are interpolated into HTML strings without safe DOM APIs or validation.
3. **Unsafe streaming fallback (`frontend/src/main.ts`):** Mid-stream failures or pre-token connection drops blindly re-send the user prompt to `/chat`, risking duplicate messages or duplicate task creation when the backend already executed the request.
4. **Dead UI elements & unused starter assets:** Unwired `Settings` sidebar tab; unused Vite template files (`hero.png`, `typescript.svg`, `vite.svg`, `icons.svg`); hardcoded `API_BASE`; minor SVG/CSS bugs.
5. **No proactive assistance (`breif.txt` Sec. 6):** Amica never surfaces upcoming deadlines, overdue tasks, or overloaded schedule warnings proactively.

---

## 3. Scope Guardrails (Do Not Overengineer)

Phase D is the final implementation phase for Amica's current scope. Explicitly **avoid**:
- Introducing a separate proactive agent or orchestration framework.
- Building a background scheduler, cron worker, or push-notification microservice (on-demand `GET /briefing` is sufficient).
- Migrating the frontend to a new framework (React/Vue/Redux/Zustand) — use lean TypeScript modules and a small centralized state module.
- Adding new database tables for idempotency or briefing caching (use lightweight in-memory TTL caches).

---

## 4. Detailed Design

### 4.1 Backend: Deterministic Proactive Analyzer & `GET /briefing` (D1, D2, D3)

**Files:** `backend/server/database.py`, `backend/server/main.py`

1. **Deterministic Signal Detection (`get_proactive_signals()` in `database.py`):**
   - Pure SQL / Python logic (**0 LLM calls**). Returns a structured Pydantic model / dict — never natural-language prose.
   - **Timezone precision:** Store/read timestamps in UTC, but compute "today", "tomorrow", and "next 24 hours" using the user's configured local timezone (reusing Phase C's timezone convention). Never shift date-only deadlines to the previous day via naive UTC conversion.
   - **Field distinction:** Treat `due_date` (completion deadline) separately from `scheduled_start` / `scheduled_end` (planned work block).
   - **Exclusions:** Ignore `completed` (and cancelled/archived) tasks.
   - **Four deterministic checks:**
     1. `overdue_tasks`: Pending tasks with `due_date` before local today.
     2. `upcoming_deadlines`: Pending tasks due today or within the next 24 hours.
     3. `overlaps`: Pairs of pending scheduled tasks on today/tomorrow whose `[scheduled_start, scheduled_end)` intervals intersect.
     4. `today_workload` & `tomorrow_workload`: Total scheduled `duration_minutes` vs. configurable threshold (default `480` minutes), flagging `is_overloaded: true` if total exceeds threshold or overlaps exist.
   - **Content-aware `signal_fingerprint`:** Compute a SHA-256 hex digest over a canonical sorted JSON payload (`json.dumps(..., sort_keys=True)`) containing:
     - `local_date` (`YYYY-MM-DD`)
     - Each signal item's `(signal_type, task_id, due_date, scheduled_start, scheduled_end, status)`
     - Sorted overlap pairs `(task_a_id, task_b_id, start, end)`
     - `today_workload` and `tomorrow_workload` totals and `is_overloaded` flags
     - *Why:* Rescheduling or editing a task keeps the same `task_id`; hashing the signal content ensures meaningful schedule or deadline changes invalidate cached and dismissed briefings.

   ```json
   {
     "signal_fingerprint": "a1b2c3...",
     "local_date": "2026-12-04",
     "overdue_tasks": [...],
     "upcoming_deadlines": [...],
     "overlaps": [...],
     "today_workload": {
       "total_minutes": 540,
       "threshold_minutes": 480,
       "is_overloaded": true
     },
     "tomorrow_workload": {
       "total_minutes": 240,
       "threshold_minutes": 480,
       "is_overloaded": false
     }
   }
   ```

2. **Briefing Endpoint (`GET /briefing` in `main.py`):**
   - Runs `get_proactive_signals(user_id)`.
   - **Quiet path (0 LLM calls):** If no actionable signals exist, immediately return:
     ```json
     { "has_briefing": false, "signal_fingerprint": null, "items": [], "summary": null, "suggestions": [] }
     ```
   - **Memory-aware cache hit (0 LLM calls):** Fetch `memory_summary = get_memory_summary(user_id)` and compute `memory_hash = sha256(memory_summary)`. Maintain an in-memory cache keyed by `(user_id, signal_fingerprint, memory_hash)`. If a cached briefing exists for that exact tuple, return it directly without calling the LLM. If the user's memory changes while task signals stay identical, the new `memory_hash` automatically invalidates the stale briefing.
   - **LLM generation (1 lightweight call, no tools bound):** Hydrate prompt with structured signals + `memory_summary`. Because **no tools are bound**, the LLM can only summarize and suggest (e.g., *"Your schedule looks overloaded today. Would you like me to move lower-priority tasks?"*) — it cannot mutate tasks. Any user-approved change goes through the normal Phase C chat workflow.
   - **Graceful LLM failure fallback:** If the LLM call times out or errors, do not fail the endpoint. Return `has_briefing: true` with the structured `items`, `signal_fingerprint`, and a deterministic fallback summary (e.g., *"You have 3 overdue tasks and 1 schedule overlap today."*).

---

### 4.2 Backend: Atomic Chat Request Idempotency (D5)

**File:** `backend/server/main.py`

- Accept an optional `request_id: str | None` (UUID generated by frontend per user turn) on both `POST /chat` and `POST /chat/stream`.
- Maintain a lightweight in-memory TTL cache (e.g., 10-minute TTL) mapping `request_id -> { status: "in_progress" | "completed", response: ... }`.
- **Atomic reservation (concurrency safety):** Guard the cache check-and-reserve step with an `asyncio.Lock`:
  1. Acquire lock.
  2. If `request_id` exists with `status == "completed"`: release lock and return the cached response immediately without re-executing the agent or mutating tasks.
  3. If `request_id` exists with `status == "in_progress"`: release lock and return HTTP `409 Conflict` (controlled duplicate-in-flight response) so concurrent identical requests cannot race.
  4. Otherwise, insert `request_id -> { status: "in_progress" }` atomically before releasing the lock.
- On completion, update the entry to `status: "completed"` with the final response.
- If execution fails **before** any state mutation, remove the entry so a legitimate retry can proceed.
- **Documented limitation:** Add a brief code comment (and note in `PROJECT_REPORT.txt`) stating that the in-memory TTL cache is designed for Amica's current single-worker architecture—it is not durable across server restarts and is not shared across multiple backend workers.

---

### 4.3 Frontend: Incremental DOM, Centralized State & Panel Modules (D4, D7)

**Files:** `frontend/src/state.ts`, `frontend/src/main.ts`, `frontend/src/panels/{chat,tasks,schedule,memory,settings,briefing}.ts`, `frontend/src/style.css`

1. **Centralized State (`frontend/src/state.ts`):**
   - Single lightweight state module holding: `activeTab`, `threadId`, `messages`, `isStreaming`, `briefing`, and `dismissedBriefingFingerprint`.
   - Use `const API_BASE = import.meta.env.VITE_API_BASE || 'http://localhost:8000';`.

2. **App Shell & Panel Ownership:**
   - Mount header, sidebar, decorative overlays, and panel containers (`#panel-chat`, `#panel-tasks`, `#panel-schedule`, `#panel-memory`, `#panel-settings`) **once** on boot.
   - Switch panels via CSS class / `display` toggle without destroying `#chat-messages` or `#chat-input`.
   - Each panel module owns its own inner container rendering and attaches event listeners **once** on its root container using event delegation (preventing duplicate listeners across re-renders).

3. **Safe DOM Manipulation (D7):**
   - Prefer `document.createElement()` + `textContent` for all dynamic text (task titles, memory values, chat bubbles, error notices).
   - Use `setAttribute()` / `dataset` (`data-id`, `data-action`) instead of inline `onclick="..."` string interpolation.
   - Validate task IDs, numeric fields (`duration_minutes`, `priority`), URLs (allow only `http:` / `https:`), and dates (`!Number.isNaN(Date.parse(...))` with graceful fallback) before rendering or interpolating into API paths.
   - Reserve `escapeHtml()` strictly for cases where HTML string generation is unavoidable.

4. **Streaming & Safe Retry (D5):**
   - Generate `request_id = crypto.randomUUID()` when the user submits a message.
   - Stream tokens by appending to a `Text` node (`textContent`) inside `#streaming-bubble` — never rebuild `innerHTML` per token.
   - **Failure handling:**
     - Failure **before** dispatch (e.g., offline / network error before request reaches server): safe to retry with the same `request_id`.
     - Failure **after** dispatch or mid-stream: **do not** auto-fallback to `/chat`. Preserve any partial tokens received and render a non-intrusive error banner with a **Retry** button that reuses the original `request_id`.

---

### 4.4 Frontend: Proactive Briefing Lifecycle & UI (D6)

**File:** `frontend/src/panels/briefing.ts`

- On app boot (or explicit refresh), fetch `GET /briefing`.
- Compare returned `signal_fingerprint` against `localStorage.getItem('amica_dismissed_briefing')`:
  - If `has_briefing === true` and `signal_fingerprint !== dismissedFingerprint`, render a dismissible briefing card in the Chat welcome area with quick-action chips (e.g., *"Help me reschedule today"*), which submit a standard user prompt into the Chat panel.
  - Clicking **Dismiss** stores `signal_fingerprint` in `localStorage` and hides the card. Dismissing the card does **not** modify or complete any underlying tasks.
  - Navigating between tabs or reloading the page keeps the briefing dismissed until the underlying signals change (producing a new `signal_fingerprint`) or the user clicks **Refresh Briefing**.
  - When all underlying signals are resolved (`has_briefing === false`), hide the card automatically.

---

### 4.5 Frontend: Minimal Settings Panel

**File:** `frontend/src/panels/settings.ts`

Wire the `Settings` sidebar tab to four focused controls:
1. **New Conversation:** Generates/selects a fresh backend `thread_id`, updates `localStorage`, and clears the local chat view (does **not** delete previous thread history).
2. **Clear Thread Context:** Explicitly clears/resets the current thread's conversation context (clearly distinguished from New Conversation).
3. **Current Thread ID:** Read-only display with copy button.
4. **Backend Health Check:** Pings the backend health endpoint and displays status + latency.

---

### 4.6 Cleanup & Documentation

- **Verify references first** (`grep` across `frontend/` and `backend/`) before deleting unused Vite template assets:
  - `frontend/src/assets/hero.png`
  - `frontend/src/assets/typescript.svg`
  - `frontend/src/assets/vite.svg`
  - `frontend/public/icons.svg`
- Fix duplicate `opacity` attribute in `emptySchedule` SVG (`frontend/src/main.ts`).
- Consolidate duplicate scrollbar rules in `frontend/src/style.css`; use `--hud-danger` for error banners (or remove if unused).
- Update `PROJECT_REPORT.txt` to reflect the final Phases A–D architecture:
  1. Conversational architecture
  2. Task-management architecture
  3. Memory architecture
  4. Dynamic workflow execution
  5. Proactive assistance
  6. Frontend architecture
  7. API boundaries, data flow, and known single-worker in-memory cache limitations
- Clean up or archive superseded pre-Phase-A drafts in `extra_files/` (`amica_summary.md`, `project_deep_dive.md`) only after verifying no unique architectural decisions are lost.

---

## 5. Implementation Milestones

Execute incrementally in Antigravity rather than rewriting frontend and backend wholesale:

- **Milestone D1 — Backend Proactive Signals & `/briefing`:** Implement `get_proactive_signals()`, content-aware `signal_fingerprint`, `GET /briefing` with `(user_id, signal_fingerprint, memory_hash)` cache, no-tool LLM call, deterministic fallback on LLM error, and backend `pytest` coverage.
- **Milestone D2 — Backend Atomic Chat Idempotency:** Add `request_id` support + `asyncio.Lock`-guarded in-memory TTL cache to `/chat` and `/chat/stream` (with single-worker limitation comment), plus duplicate & concurrent request `pytest` tests.
- **Milestone D3 — Frontend Incremental DOM, Modules & Briefing UI:** Extract `state.ts` and panel modules with delegated listeners, `textContent` rendering, safe streaming retry with `request_id`, briefing lifecycle with `localStorage` fingerprint dismissal, and minimal `Settings` panel.
- **Milestone D4 — Asset Cleanup, CSS Fixes & Docs:** Verify and delete unused Vite assets, fix SVG/CSS issues, and update `PROJECT_REPORT.txt`.

---

## 6. Verification Criteria (D8)

### Backend (`pytest`)

| Test Case | Expected Result |
| :--- | :--- |
| No actionable signals | `has_briefing: false`, **0 LLM calls** |
| One overdue pending task | Included in `overdue_tasks`, triggers briefing |
| Completed overdue task | Excluded from signals |
| Overlapping scheduled tasks | Detected in `overlaps` |
| Scheduled duration exceeds threshold (480 min) | `is_overloaded: true` |
| Local timezone day boundary | Date-only deadlines and "today/24h" evaluated in user's local timezone |
| Task rescheduled (same `task_id`, new time) | Produces a new `signal_fingerprint` and invalidates cached briefing |
| Repeated `GET /briefing` with unchanged signals & memory | Served from cache, **0 additional LLM calls** |
| Memory updated while task signals unchanged | `memory_hash` changes, invalidates cached briefing |
| LLM failure / timeout during `GET /briefing` | Returns `has_briefing: true` with structured items + deterministic fallback summary |
| Duplicate `request_id` after completion | Returns cached response; no duplicate execution or task creation |
| Two concurrent requests with same `request_id` | `asyncio.Lock` prevents race; second returns `409 Conflict` |

### Frontend (`cd frontend && npm run build` + Manual E2E)

| Test Case | Expected Result |
| :--- | :--- |
| TypeScript & Vite build | `tsc && vite build` passes with 0 errors and no unused locals/parameters |
| Switch tabs during active stream | Stream continues intact; returning to Chat shows full streamed output |
| Switch tabs repeatedly | No duplicate DOM event listeners; input focus not stolen |
| Stream fails after partial output | Partial text preserved; Retry button shown; no auto-replay to `/chat` |
| Stream fails after backend execution | Retry reuses `request_id`; no duplicate message or task |
| Special characters (`<script>`, quotes) in task title | Rendered safely as plain text via `textContent` |
| Invalid or missing task date | Graceful fallback label, no `Invalid Date` crash |
| Dismiss briefing, switch tabs, reload page | Briefing stays dismissed while `signal_fingerprint` is unchanged |
| Resolve overdue task & refresh briefing | Resolved signal disappears; new fingerprint evaluated |
| Click `New Conversation` in Settings | New backend `thread_id` selected and persisted; old thread history untouched |