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
- **Long-term / personal memory (PostgreSQL `user_memories`):** Durable user facts scoped by `user_id`, hydrated into system context via a character-budgeted summary.
- **Post-turn extraction pipeline (Decoupled):**
  1. **Deterministic filter:** Skips greetings, trivial messages, and pure task commands.
  2. **LangMem Core API (`create_memory_manager`):** Extracts and consolidates candidate facts against existing memories using a Pydantic schema—**strictly from `user_message`** (never from unconfirmed assistant suggestions).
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
- **Add plain-Python helper functions (all scoped by `user_id="default_user"`):**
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