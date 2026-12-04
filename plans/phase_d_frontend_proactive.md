# Phase D — Frontend Refactor, Proactive Briefings & Polish

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: Phases A, B, and C complete  
> Vision Alignment: [`breif.txt`](../breif.txt) Sections 6 (Proactive Assistance), 2 (Primary Interface), and 8 (#7 Proactive, #8 User Control)

## 1. Goal

Make the frontend fast, safe, and free of dead controls; implement deterministic-first proactive assistance (morning briefings, deadline alerts, overloaded-day warnings); and clean up stale files and documentation.

---

## 2. Problems Addressed

1. **Full-DOM re-render thrashing (`frontend/src/main.ts`):** `renderApp()` destroys and rebuilds `#app` `innerHTML` on every state change, steals focus to `#chat-input` across tabs, and resets scroll state.
2. **Unsafe HTML interpolation & streaming fallback bug (`frontend/src/main.ts`):** Several task attributes/fields (`duration_minutes`, `priority`, `id`) are interpolated without `escapeHtml`; mid-stream failures re-send the user prompt to `/chat`, causing duplicate messages or duplicate task creation.
3. **Dead UI elements & unused starter assets:** Unwired `Settings` sidebar tab (assuming `Memory` was wired in Phase B); unused Vite template files (`hero.png`, `typescript.svg`, `vite.svg`, `icons.svg`); hardcoded `API_BASE`.
4. **No proactive assistance (`breif.txt` Sec. 6):** Amica never surfaces upcoming deadlines, overdue tasks, or overloaded schedule warnings proactively.

---

## 3. Detailed Changes

### File 1: `backend/server/database.py` & `backend/server/main.py`
- **Add deterministic proactive analyzer (`get_proactive_signals()` in `database.py`):**
  - Pure SQL / Python checks (0 LLM calls):
    - Overdue pending tasks (`due_date < today`).
    - Tasks due today or within next 24 hours.
    - Overloaded day detection (e.g., total scheduled `duration_minutes` on today/tomorrow exceeds configurable threshold such as 480 minutes, or overlapping/back-to-back blocks).
- **Add `GET /briefing` endpoint in `main.py`:**
  - Runs `get_proactive_signals()`.
  - If no actionable signals exist, returns `{ has_briefing: false, items: [], summary: null }` with **zero LLM calls** (`breif.txt` Sec. 6: *"avoid generating unnecessary notifications"*).
  - If actionable signals exist, uses a single lightweight LLM call (hydrated with `get_memory_summary()`) to produce a concise, helpful briefing + concrete suggestions (e.g., rescheduling overloaded tasks).

### File 2: `frontend/src/main.ts` & `frontend/src/style.css`
- **Incremental DOM Architecture:**
  - Mount header, sidebar, decorative overlays, and panel containers **once** on boot.
  - Switch panels via CSS class / `display` toggle without destroying `#chat-messages` or `#chat-input`.
  - Update only the active panel's inner container (`#chat-messages`, `#tasks-content`, `#schedule-content`, `#memory-content`).
  - Escape all dynamic values uniformly through `escapeHtml()`; validate dates before `new Date(...)` formatting.
  - Stream tokens by appending to a `Text` node (`textContent`) inside `#streaming-bubble` instead of rebuilding `innerHTML` on every token.
- **Safe streaming fallback:**
  - Only fall back to `/chat` if `/chat/stream` failed **before** any token arrived and before server connection succeeded; if partial tokens already arrived, preserve partial content and show a non-intrusive retry/error notice without duplicating turns.
- **Proactive Briefing Banner / Card:**
  - On app boot (or when chat is empty), fetch `GET /briefing` once; if `has_briefing === true`, display a dismissible briefing banner/card in the Chat welcome area with quick-action chips (e.g., *"Help me reschedule today"*).
- **Wire or remove `Settings` tab & cleanup:**
  - Either wire `Settings` to real controls (New Conversation / Clear Thread ID, Backend Health Check, Current Thread ID display) or remove dead button; use `import.meta.env.VITE_API_BASE || 'http://localhost:8000'`.
  - Fix duplicate `opacity` attribute in `emptySchedule` SVG (`main.ts:58-59`).
  - Remove unused CSS token `--hud-danger` (or use it for error banners) and consolidate duplicate scrollbar rules in `style.css`.

### File 3: Cleanup & Documentation
- Delete unused Vite template assets:
  - `frontend/src/assets/hero.png`
  - `frontend/src/assets/typescript.svg`
  - `frontend/src/assets/vite.svg`
  - `frontend/public/icons.svg`
- Update `PROJECT_REPORT.txt` and `extra_files/` (or remove obsolete pre-Phase-A drafts like `amica_summary.md` / `project_deep_dive.md` if superseded) so documentation accurately matches the final simplified architecture.

---

## 4. Verification Criteria for Phase D

1. Backend `pytest` passes all unit + integration tests including `GET /briefing` (0 LLM calls when quiet; personalized briefing when overdue/overloaded).
2. `cd frontend && npm run build` (`tsc && vite build`) passes with zero errors and no unused locals/parameters.
3. Manual end-to-end UI check:
   - Chat streaming works without cursor/focus stealing or duplicate retries.
   - Refreshing browser preserves active thread history.
   - Tasks, Schedule, and Memory tabs render cleanly, escape special characters, and update in-place without flashing the whole page.
   - Proactive briefing appears only when tasks/deadlines/overload warrant it.
