# Phase B — Personal Understanding & Long-Term Memory Layer

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: Phase A complete ([`phase_a_core_stabilization.md`](./phase_a_core_stabilization.md))  
> Vision Alignment: [`breif.txt`](../breif.txt) Sections 3 (Personal Understanding & Memory), 5 (Unified Context), and 8 (#1 Personalization, #6 Continuous Understanding, #8 Privacy & User Control)

## 1. Goal

Give Amica persistent, inspectable, user-controlled long-term memory across conversations—distinguishing durable personal context (preferences, routines, wardrobe/food facts, health info, goals) from temporary chat messages—and fix thread persistence in the frontend.

This phase uses a **hybrid architecture**: **LangMem Core API** (`create_memory_manager`) handles structured memory extraction and conflict consolidation without side effects, while a custom **PostgreSQL `user_memories` table** serves as the single source of truth for validation, privacy guardrails, prompt hydration, and the editable Memory UI.

---

## 2. Problems & Gaps Addressed

1. **No long-term user memory:** Only thread-local LangGraph checkpoints exist; nothing remembers user preferences, allergies, favorite colors, routines, or goals across threads/sessions.
2. **Ephemeral `THREAD_ID` in `frontend/src/main.ts`:** Generating `session-${Date.now()}-...` on every page load orphans past conversations in PostgreSQL.
3. **Dead `Memory` tab in UI (`frontend/src/main.ts`):** Sidebar has a `Memory` button that does nothing when clicked; users have no visibility or control over stored personal information (`breif.txt` Sec. 8 #8).

---

## 3. Architecture Overview

- **Short-term / conversational memory (LangGraph Checkpointer):** Recent messages, active conversation state, and ongoing task discussions.
- **Long-term / personal memory (PostgreSQL `user_memories`):** Durable user facts scoped by `user_id` (resolved server-side via FastAPI dependency injection), hydrated into system context via a character-budgeted summary.
- **Post-turn extraction pipeline (Decoupled):**
  1. **Deterministic filter:** Skips greetings, trivial messages, and pure task commands.
  2. **LangMem Core API (`create_memory_manager`):** Extracts and consolidates candidate facts against existing memories using a Pydantic schema—**strictly from `user_message`** (never from unconfirmed assistant suggestions)—and unwraps the returned `ExtractedMemory` objects.
  3. **Validation & persistence layer:** Enforces allowed categories, normalizes keys, blocks silent auto-extraction of sensitive `health` facts, and upserts valid records into PostgreSQL.

---

## 4. Detailed Changes

### File 0: Backend Dependencies (`requirements.txt` / `pyproject.toml`)
- Add `langmem` to backend dependencies.

### File 1: `backend/server/database.py`
- **Define `ALLOWED_MEMORY_CATEGORIES`:**
  `{"preference", "lifestyle", "wardrobe", "health", "nutrition", "routine", "goal", "fact"}`
- **Add `UserMemory` SQLAlchemy model (`user_memories` table):**
  - `id`: `UUID(as_uuid=True)`, PK
  - `user_id`: `String(120)`, nullable=False, default=`"default_user"`, indexed
  - `category`: `String(50)`, nullable=False (validated against `ALLOWED_MEMORY_CATEGORIES`)
  - `key`: `String(120)`, nullable=False (normalized `snake_case` identifier, e.g., `diet_allergy_peanuts`, `style_favorite_color`)
  - `content`: `Text`, nullable=False (natural-language fact, e.g., `"Allergic to peanuts and shellfish"`)
  - `source`: `String(30)`, nullable=False, default=`"explicit"` (`"explicit"` | `"auto_extracted"`)
  - `created_at` / `updated_at`: `DateTime` (UTC)
  - **Table Constraint:** `UniqueConstraint("user_id", "key", name="uq_user_memory_user_key")`
- **Add plain-Python helper functions (all scoped by `user_id`):**
  - `normalize_memory_key(key: str) -> str`: Lowercases, replaces non-alphanumeric runs with `_`, strips leading/trailing `_`, truncates to 120 chars.
  - `upsert_memory(category, key, content, source="explicit", user_id="default_user") -> dict`: Validates `category`, normalizes `key`, updates existing `(user_id, key)` row or inserts a new one.
  - `update_memory(memory_id, content=None, category=None, user_id="default_user") -> dict | None`: Updates an existing memory by UUID (for UI inline editing).
  - `list_memories(category=None, query=None, limit=100, offset=0, user_id="default_user") -> list[dict]`
  - `delete_memory(memory_id_or_key, user_id="default_user") -> bool`: Accepts either a UUID or a normalized `key`.
  - `get_memory_summary(user_id="default_user", max_chars=1500) -> str`: Orders memories by `updated_at DESC`, groups compactly by category, and stops appending once `max_chars` would be exceeded so prompt context stays bounded.

### File 2: New `backend/server/memory_tools.py`
- **Foreground LangChain `@tool` functions (explicit user-driven actions):**
  - `save_memory(category, key, content)`: Explicitly saves or updates a durable user fact (`source="explicit"`). Permitted to save `health` category items when the user explicitly provides or confirms them.
  - `recall_memories(query=None, category=None)`: Searches stored memories when the agent needs older or less-common facts beyond the hydrated summary.
  - `forget_memory(memory_id_or_key)`: Deletes a memory by UUID or normalized `key` when the user corrects or asks Amica to forget something.
- **Pydantic Schema for LangMem Core API:**
  ```python
  class UserFact(BaseModel):
      category: Literal[
          "preference", "lifestyle", "wardrobe", "health",
          "nutrition", "routine", "goal", "fact"
      ]
      key: str  # concise snake_case identifier
      content: str  # concise first-person or factual statement
      confidence: Literal["high", "medium", "low"]
  ```
- **Decoupled Post-Turn Background Pipeline:**
  1. `should_extract_memories(user_message: str) -> bool`:
     - Deterministic gate: skips trivial short messages, pure greetings (`hi`, `thanks`, `ok`), or pure task commands without personal context.
  2. `extract_memories_with_langmem(user_message: str, existing_memories: list[dict], prev_assistant_question: str | None = None) -> list[UserFact]`:
     - Uses `langmem.create_memory_manager(model, schemas=[UserFact], instructions=..., enable_inserts=True, enable_updates=True, enable_deletes=False)`.
     - **Input formatting:** Invokes the manager with `{"messages": [...], "existing": [...]}`:
       - `messages`: Contains `{"role": "user", "content": user_message}` (and optionally `{"role": "assistant", "content": prev_assistant_question}` *only* if `user_message` is a short confirmation like `"yes"`/`"that one"`).
       - `existing`: Converts `existing_memories` into `(str(mem["id"]), UserFact(category=mem["category"], key=mem["key"], content=mem["content"], confidence="high"))` tuples so LangMem consolidates updates instead of duplicating keys.
     - **Output unwrapping:** `create_memory_manager` returns a list of `ExtractedMemory` wrapper objects (not raw `UserFact` instances). Explicitly unwrap each item's `.content`, verify `isinstance(item.content, UserFact)`, and return the unwrapped `list[UserFact]`.
     - **Strict extraction instructions:**
       - Extract *only* durable, first-person facts about the user (ignore facts about friends/family).
       - Ignore hypotheticals, intentions, or temporary states (`"thinking of"`, `"might"`, `"what if"`).
       - Do *not* extract facts from unconfirmed assistant suggestions.
  3. `validate_and_persist_memories(candidates: list[UserFact], user_id: str) -> int`:
     - Drops any candidate with `confidence != "high"`.
     - **Privacy guardrail:** Drops any candidate with `category == "health"` during automatic background extraction (health data must only be saved via explicit foreground `save_memory`).
     - Validates category, normalizes key, and persists via `upsert_memory(..., source="auto_extracted", user_id=user_id)`.
  4. `run_background_memory_extraction(user_message: str, user_id: str, prev_assistant_question: str | None = None)`:
     - Orchestrates steps 1–3 inside a `try/except` block with structured error logging so background failures never crash or delay the chat response.

### File 3: `backend/server/agent.py`
- Bind `memory_tools` (`save_memory`, `recall_memories`, `forget_memory`) alongside `task_tools`.
- Update `prepare_context` / `task_agent_node` to inject `get_memory_summary(user_id=user_id, max_chars=1500)` into the system prompt so Amica personalizes every conversation without extra tool round-trips.
- Update system prompt instructions to explicitly distinguish:
  - **New explicit info** → call `save_memory`.
  - **Updated/contradictory info** → call `save_memory` with the existing key to overwrite cleanly.
  - **Sensitive/health info or uncertain preferences** → ask for confirmation before calling `save_memory`.
  - **Forget request** → call `forget_memory`.

### File 4: `backend/server/main.py`
- **Auth Dependency Stub:**
  - Add a FastAPI dependency function `get_current_user_id() -> str` (returning `"default_user"` for now).
  - Inject `user_id: str = Depends(get_current_user_id)` into all `/memories` and `/chat` endpoints so no endpoint ever trusts a `user_id` supplied by the frontend, and real JWT/session auth can be swapped in later in one place.
- **New REST endpoints (all scoped via `Depends(get_current_user_id)`):**
  - `GET /memories` (optional `?category=` and `?limit=&offset=`) → `{ memories: [...], count: N }`
  - `PATCH /memories/{memory_id}` (body: `{ content?: str, category?: str }`) → `{ memory: {...} }` (UUID validation → 400, invalid category → 400, missing → 404)
  - `DELETE /memories/{memory_id}` → `{ message: "..." }` (supports UUID or key; missing → 404)
  - `GET /chat/history/{thread_id}` → reads checkpoint state messages (`graph.aget_state`), preserves message order, filters out internal `ToolMessage` and tool-call-only `AIMessage` entries, and returns `{ messages: [{ role, content }] }`.
- Trigger `run_background_memory_extraction(user_message, user_id=user_id, ...)` via FastAPI `BackgroundTasks` (with structured error logging) after `/chat` and `/chat/stream` complete.

### File 5: `frontend/src/main.ts` & `frontend/src/style.css`
- **Thread persistence:**
  - Store active `thread_id` in `localStorage` (`amica_thread_id`).
  - On app boot, fetch `GET /chat/history/{thread_id}` and render existing messages.
  - Add a **"New Chat"** button that rotates `amica_thread_id` and clears the chat viewport without deleting previous threads in PostgreSQL.
- **Wire the `Memory` sidebar item (`activePanel = 'memory'`):**
  - Fetches `GET /memories` and groups facts by category (`preference`, `health`, `nutrition`, `wardrobe`, `routine`, `goal`, `fact`).
  - Displays a subtle source badge (`explicit` vs `auto`) for transparency.
  - Supports **inline editing** (`PATCH /memories/{id}`) and **deletion** (`DELETE /memories/{id}`) directly in the panel.

---

## 5. Potential Breaking Changes & Trade-offs

- **New DB table:** `Base.metadata.create_all` creates `user_memories` automatically on startup; zero impact on existing `tasks` rows.
- **Why LangMem Core API + SQLAlchemy instead of LangGraph Store:** Keeps full control over schema (`user_id`, `source`, `category`), privacy guardrails (blocking silent `health` extraction), and clean REST CRUD for the Memory UI—while still leveraging LangMem's battle-tested extraction and consolidation logic.
- **Extra background LLM call:** Only fires conditionally after turns passing the deterministic gate, asynchronously after response delivery—zero impact on perceived chat latency.
- **Deferred intentionally:** Full user authentication UI, memory expiration/review lifecycles, durable job queues (Celery/Dramatiq), multi-thread history sidebars, and semantic vector search (`pgvector`) are deferred until usage justifies them.

---

## 6. Tests Needed for Phase B

1. **DB & Deduplication:** `upsert_memory` normalizes keys, enforces `ALLOWED_MEMORY_CATEGORIES`, and updates `content` on `(user_id, key)` collision rather than creating duplicates.
2. **Summary Budget:** `get_memory_summary(max_chars=...)` respects the character cap and prioritizes most recently updated memories.
3. **REST Endpoints & Scoping:** `GET /memories`, `PATCH /memories/{id}`, and `DELETE /memories/{id}` use `get_current_user_id` and handle valid requests, invalid UUID/category (400), and missing records (404).
4. **Chat History Filtering:** `GET /chat/history/{thread_id}` preserves order and excludes `ToolMessage` and tool-call-only `AIMessage` entries.
5. **Extraction & Guardrails:**
   - Deterministic gate skips greetings without calling LangMem.
   - `extract_memories_with_langmem` passes `{"messages": ..., "existing": ...}` and properly unwraps mocked `ExtractedMemory` objects.
   - Mocked LangMem output returning `health` or `low`-confidence candidates is filtered out by `validate_and_persist_memories`.
   - Valid `high`-confidence non-health candidates are persisted with `source="auto_extracted"`.
6. **Frontend Build:** `npm run build` passes with zero TypeScript errors.