# Phase A — Core Stabilization & Backend Simplification

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: None (first phase)

## 1. Goal

Eliminate critical bugs, dead code, and sync/async duplication in the existing backend so Amica has a clean, reliable, async-first foundation before adding memory (Phase B) or dynamic workflows (Phase C).

---

## 2. Problems Addressed

1. **`update_task` commits conflicting edits (`backend/server/task_tools.py`):** Mutates `task` inside `get_db_session()`, opens a second session in `_check_time_conflict()`, and returns a conflict warning string without raising or rolling back—causing `get_db_session()` to commit the conflicting change anyway.
2. **Dual sync/async LangGraph & broken fallback (`backend/server/agent.py`, `main.py`):**
   - Maintains two `psycopg_pool` pools (40 connections total), two checkpointers (`PostgresSaver` + `AsyncPostgresSaver`), and two graphs (`graph` + `graph_async`).
   - `graph_async` falls back to sync `_checkpointer` (`PostgresSaver`), which raises `NotImplementedError` under `astream_events`.
   - `AsyncConnectionPool` is never cleanly opened/closed in FastAPI `lifespan`.
   - `POST /chat` is an `async def` route calling blocking sync `run_agent()`.
   - `stream_agent()` fallback (`token_count == 0`) calls sync `run_agent()`, duplicating turns and blocking the event loop.
3. **Missing date/time grounding (`backend/server/agent.py`):** System prompt tells the LLM to infer today's date from context, but no date/time is ever provided.
4. **Type & validation bugs (`backend/server/database.py`, `task_tools.py`, `main.py`):**
   - `Task.duration_minutes` is `String(50)` instead of `Integer`.
   - Unvalidated `task_id` strings trigger Postgres `DataError` (HTTP 500 / opaque tool errors) on invalid UUIDs.
   - Deprecated `datetime.utcnow` mixed with `datetime.now()`.
5. **Duplicated DB logic & dead code:**
   - ~95 lines of commented-out `router_node`/`chat_node` dead code in `agent.py`.
   - Repeated inline `from database import ...` and duplicated query/complete/delete/error handling across 5 routes in `main.py` vs. `task_tools.py`.
   - System prompt Rule #1 forces an unnecessary `check_conflicts` LLM round-trip before `add_task`, even though `add_task` checks conflicts itself.
   - Duplicate `DATABASE_URL_RAW` env loading in `agent.py` and missing `psycopg-pool` in `requirements.txt`.

---

## 3. Detailed Changes

### File 1: `backend/server/database.py`
- **Simplify / Refactor:**
  - Centralize env config (`DATABASE_URL`, `DATABASE_URL_RAW`, `GEMINI_MODEL`, `ALLOWED_ORIGINS`) in `database.py` (or a small config block at top) so `agent.py` and `main.py` don't duplicate `load_dotenv()` / env parsing.
  - Remove unused `Optional` import.
  - Standardize timestamps to `utcnow()` helper using `datetime.now(timezone.utc)` (stored cleanly in Postgres `DateTime(timezone=True)` or UTC naive consistently—keep `DateTime` compatibility while avoiding deprecated `datetime.utcnow()`).
  - Change `Task.duration_minutes` to `Column(Integer, nullable=True, default=60)`. Keep `to_dict()` returning `str(self.duration_minutes) if self.duration_minutes is not None else None` (or int—wait: keeping `str(...)` preserves exact existing JSON contract for `frontend/src/main.ts`!).
  - In `init_db()`, after `Base.metadata.create_all(bind=engine)`, run a safe idempotent PostgreSQL check/migration for `tasks.duration_minutes` (if column exists as `character varying`, alter to `INTEGER USING COALESCE(NULLIF(regexp_replace(duration_minutes, '[^0-9]', '', 'g'), ''), '60')::integer`) so existing local Docker volumes upgrade cleanly without manual DB drops.
  - Add a small shared UUID parser (`parse_uuid(value: str) -> Optional[uuid.UUID]`) and shared plain-Python task data helpers (`list_tasks`, `create_task`, `update_task`, `complete_task`, `delete_task`, `check_time_conflict`) used by both `main.py` and `task_tools.py`.
    - `check_time_conflict(session, check_date, check_time, duration_minutes, exclude_id=None)` uses the **caller's `session`** (no nested session).
    - `update_task` validates `task_id`, computes candidate `(due_date, due_time, duration_minutes)` **before** applying mutations (or rejects before commit), and returns `(updated_task, conflict_message)`.

### File 2: `backend/server/task_tools.py`
- **Simplify / Refactor:**
  - Delegate database operations to the shared helpers in `database.py`.
  - Eliminate the nested `get_db_session()` inside `_check_time_conflict`.
  - Keep all 6 `@tool` signatures (`add_task`, `get_tasks`, `update_task`, `complete_task`, `delete_task`, `check_conflicts`) and human-readable string outputs intact.
  - Remove direct `datetime.utcnow()` calls.

### File 3: `backend/server/agent.py`
- **Remove:**
  - All commented-out router/chat code (lines 50–67, 108–160, 186–196, 218–238).
  - Sync `_pool`, `_checkpointer`, sync `graph`, and blocking sync `run_agent`.
  - Invalid `_async_checkpointer or _checkpointer` fallback.
  - Duplicate `DATABASE_URL` env loading (import `DATABASE_URL_RAW` and `GEMINI_MODEL` from `database.py`).
- **Simplify & Fix:**
  - Make `initialize_graph()` and `shutdown_graph()` async: create `AsyncConnectionPool(conninfo=DATABASE_URL_RAW, max_size=10, open=False, kwargs=...)`, `await _async_pool.open()`, `await _async_checkpointer.setup()`, and compile a **single** async graph. Fall back to `checkpointer=None` (MemorySaver or stateless) cleanly if Postgres is unavailable, never a sync `PostgresSaver`.
  - Update `task_agent_node` to `async def task_agent_node(state: AgentState) -> dict`:
    - Build dynamic `SystemMessage` injecting current local date, weekday, and 24h time (`datetime.now().astimezone()`).
    - Build `[system_msg, *state["messages"]]` directly without redundant type-filtering loops.
    - `response = await task_llm.ainvoke(task_messages)`.
  - Update `AMICA_SYSTEM_PROMPT` Rule #1: call `add_task` directly (since `add_task` checks conflicts automatically) and reserve `check_conflicts` for explicit availability queries.
  - Make `run_agent(user_message, thread_id)` `async` (`await graph.ainvoke(...)`).
  - Keep `stream_agent` async using `graph.astream_events(..., version="v2")`; if `token_count == 0`, return the final `AIMessage` from `astream_events` or `await graph.aget_state(config)` rather than re-running the graph and duplicating user turns!

### File 4: `backend/server/main.py`
- **Modify:**
  - Move `database` imports to top of file.
  - Update `lifespan` to `await initialize_graph()` on startup and `await shutdown_graph()` on shutdown.
  - Update `POST /chat` to `await run_agent(...)`.
  - Replace duplicated inline DB queries/error handling in `/tasks`, `/tasks/all`, `/schedule`, `/tasks/{task_id}/complete`, `/tasks/{task_id}` with calls to the shared helpers from `database.py` (raising `400` on invalid UUID, `404` when missing, logging unexpected errors server-side instead of exposing raw DB exceptions in 500 responses).
  - Fix CORS config: read `ALLOWED_ORIGINS` from env (defaulting to `http://localhost:5173,http://127.0.0.1:5173`), avoid `allow_origins=["*"]` with `allow_credentials=True`.

### File 5: `backend/requirements.txt` & Tests (`backend/tests/`)
- Add `psycopg-pool>=3.1.0` to `requirements.txt` (and `pytest` / `httpx` for dev/tests or check installed packages).
- Create `backend/tests/test_tasks_and_api.py` covering:
  - Task creation & conflict rejection (`add_task`).
  - `update_task` conflict rejection **does not** persist changes to DB.
  - Invalid UUID handling in both tools and FastAPI endpoints (`400`).
  - System prompt live date/time injection.
  - FastAPI `/health`, `/tasks`, `/tasks/all`, `/schedule`, `/tasks/{id}/complete`, `/tasks/{id}`, `/chat`, `/chat/stream` (with SQLite in-memory test DB + mocked LLM).

---

## 4. Verification Criteria for Phase A

- `pytest` passes all unit and API tests after final edits.
- `agent.py` has zero dead commented code, a single async graph, and clean pool open/close lifecycle.
- `python -c "import main, agent, task_tools, database"` succeeds from `backend/server`.
- Existing API routes preserve response schemas (`{tasks, count}`, `ChatResponse`, SSE `{token}`/`{done}`).
