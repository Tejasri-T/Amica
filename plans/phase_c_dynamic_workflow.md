# Phase C — Dynamic Workflow, Domain Skills & Deterministic Verification

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: Phase A + Phase B complete  
> Vision Alignment: [`breif.txt`](../breif.txt) Sections 4A (Lifestyle), 4B (Dependencies & Recurrence), 4C (Health & Nutrition), 4D (Daily Planning), and 5 (Unified Experience)

---

## 1. Goal

Implement a **workflow-dynamic** unified LangGraph agent where domain instructions, optional tools, execution strategy (`direct` vs. `planned`), and deterministic verification adapt automatically to the user's request—without rigid multi-agent routers, prompt bloat, or leaked execution state across turns.

### Core Architectural Principles
1. **Separate skills from tools:** Skills provide domain guidance, context hints, and validation hooks; tools perform operations.
2. **Per-turn execution state:** `active_skills`, `workflow_mode`, `plan_steps`, `mutated_state`, and `verify_attempts` are strictly per-turn and explicitly reset in `prepare_context`, while `messages` persist across turns on `thread_id`.
3. **Progressive exposure, stable core:** Core tools are always bound; domain tools are added dynamically when their skill is activated and remain available for the rest of the turn.
4. **Layered deterministic guardrails:** Hard invariants (dependency cycles, blocked completions, recurrence idempotency) are enforced inside database transactions; cross-step consistency (overlaps, dependency schedule ordering, allergen checks) runs in `verify_plan` (0 LLM calls).
5. **Bounded self-correction:** `verify_plan` routes back to `agent_node` with structured errors, capped at **2 retries**, and routes directly to `END` if an issue requires user confirmation.

---

## 2. Architecture Overview

```
                     ┌──────────────────────────────────────────────┐
                     │ prepare_context (Deterministic, 0 LLM)       │
                     │ • Explicitly resets per-turn execution state │
                     │ • Local date/time/weekday (from user TZ)     │
                     │ • Compact memory snapshot (char-budgeted)    │
                     │ • Today's + overdue tasks + workload summary │
                     └──────────────────────┬───────────────────────┘
                                            ▼
                     ┌──────────────────────────────────────────────┐
                     │ agent_node (Unified Async LLM)               │
                     │ • Core tools (always bound):                 │
                     │   tasks, memory, activate_skill,             │
                     │   set_execution_plan                         │
                     │ • Active skill guidance + skill tools bound  │
                     └──────────┬───────────────────────┬───────────┘
                                │ Tool calls            │ No tool calls
                                ▼                       ▼
                     ┌───────────────────────┐  ┌──────────────────────────────┐
                     │ tool_executor         │  │ Route on state:              │
                     │ • Applies Command()   │  │ • If (planned OR             │
                     │   state updates       │  │   mutated_state) AND         │
                     │ • Loops to agent_node │  │   verify_attempts < 2        │
                     └───────────────────────┘  │   → verify_plan (0 LLM)      │
                                                │ • Else → END                 │
                                                └──────────────┬───────────────┘
                                                               ▼
                                                ┌──────────────────────────────┐
                                                │ verify_plan (0 LLM)          │
                                                │ • Structured issue report    │
                                                │ • Valid → END                │
                                                │ • requires_user_input → END  │
                                                │ • Invalid & attempts < 2     │
                                                │   → agent_node (attempts+=1) │
                                                │ • Attempts >= 2 → END        │
                                                └──────────────────────────────┘
```

---

## 3. State, Timezone & Recurrence Semantics

### Per-Turn vs. Persistent State

| State Field | Scope | Lifetime |
| :--- | :--- | :--- |
| `messages` | Conversation | Persisted via LangGraph checkpointer (`thread_id`) using `add_messages` reducer |
| `context_summary` | Turn | Recomputed fresh in `prepare_context` each turn |
| `active_skills` | Turn | Explicitly replaced with `[]` in `prepare_context`; updated via `activate_skill` |
| `workflow_mode` | Turn | Explicitly replaced with `"direct"` in `prepare_context`; `"planned"` via `set_execution_plan` |
| `plan_steps` | Turn | Explicitly replaced with `[]` in `prepare_context`; updated via `set_execution_plan` |
| `mutated_state` | Turn | Explicitly replaced with `False` in `prepare_context`; set `True` on task/plan writes |
| `verify_attempts` | Turn | Explicitly replaced with `0` in `prepare_context`; incremented in `verify_plan` (cap: `2`) |
| `user_memories` / `tasks` | User | Persisted in PostgreSQL |

### Timezone & Anchored Recurrence Rules
- **Storage:** Store all task timestamps in **UTC** (`DateTime(timezone=True)`) in PostgreSQL.
- **Local Calculation:** Read user timezone from `user_memories` (fallback: `Asia/Kolkata` or app config `DEFAULT_TIMEZONE`). Compute "today", overdue status, daily workload, and next recurrence in local time.
- **Anchored Recurrence:**
  - `recurrence` values: `none`, `daily`, `weekly`, `monthly`.
  - Anchor the next occurrence to the **original local schedule**: advance `due_date_local` by `+1 day`, `+1 week`, or `+1 month` in a loop until the resulting timestamp is strictly in the future relative to `now_local`. (A Monday 7 AM weekly task completed on Wednesday spawns next Monday at 7 AM—never Wednesday.)
  - Handle month-end clamping cleanly for `monthly` recurrence (e.g., Jan 31 → Feb 28/29).
- **Idempotent Completion:**
  - `complete_task` short-circuits immediately if `task.status == "completed"`.
  - The next occurrence is created in the **same database transaction** with `spawned_from_task_id = task.id`. A `UNIQUE` constraint on `spawned_from_task_id` guarantees that retries or duplicate tool calls can never create duplicate next occurrences.
  - Updating or deleting a task only affects that instance (separate recurrence template tables are deferred).

---

## 4. Detailed File Changes

### File 1: `backend/server/database.py`
- **Extend `Task` model:**
  - `recurrence`: `Column(String(50), nullable=False, server_default="none")`
  - `spawned_from_task_id`: `Column(UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, unique=True)`
- **Add `TaskDependency` join table (`task_dependencies`):**
  - `task_id`: `Column(UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)`
  - `depends_on_task_id`: `Column(UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)`
  - Check constraint: `task_id != depends_on_task_id` (prevents self-dependency).
- **Idempotent migration in `init_db()`:**
  - `ALTER TABLE tasks ADD COLUMN IF NOT EXISTS recurrence VARCHAR(50) NOT NULL DEFAULT 'none'`
  - `ALTER TABLE tasks ADD COLUMN IF NOT EXISTS spawned_from_task_id UUID UNIQUE REFERENCES tasks(id) ON DELETE SET NULL`
  - Create `task_dependencies` if it does not exist.

### File 2: `backend/server/task_tools.py`
- **Hard invariants inside DB transactions:**
  - **DFS Cycle Detection:** Support `depends_on_ids: list[str] | None` in `add_task` and `update_task`. Before committing `task_dependencies`, run a DFS cycle check and reject circular chains (`A -> B -> C -> A`).
  - **Blocked Completion:** In `complete_task`, reject completion if any `depends_on_task_id` is incomplete (unless `force=True` is passed after user confirmation).
  - **Idempotent Anchored Recurrence:** In `complete_task`, short-circuit if already completed; otherwise mark completed and insert the next anchored occurrence with `spawned_from_task_id = task.id` in the same transaction.
- **Soft overlap warnings:**
  - `add_task` and `update_task` return a non-blocking warning in the tool response if the task overlaps an existing scheduled task (allowing intentional overlaps like *"Laundry"* during *"Study"*), while `verify_plan` evaluates unresolved conflicts across the full turn.
- **Compact daily snapshot helper:**
  - Add `get_daily_snapshot(user_id: str, tz_name: str) -> str` returning a concise summary of today's tasks, overdue items, blocked dependencies, and total scheduled minutes.

### File 3: New `backend/server/skills.py` (Progressive Skill Registry)
Keep the skill registry independent of `agent.py` so skills can be reused by future subagents without redesign. Each skill entry contains:
- `name`: `str`
- `description`: `str`
- `instructions`: `str` (concise system guidance)
- `tools`: `list[BaseTool]` (optional domain-specific tools)
- `requires_context`: `list[str]` (e.g., `["allergies", "dietary_preferences"]`)
- `verification`: `list[str]` (e.g., `["ingredient_allergy_check"]`)

**Defined Skills:**
1. **`tasks`** *(core, always active)*: Task CRUD, conflict checking, dependencies, recurrence.
2. **`memory`** *(core, always active)*: Personal fact recall/storage (respecting Phase B privacy rules).
3. **`lifestyle`** *(on-demand)*: Outfit & daily decision guidance using stored wardrobe/color preferences, occasion, and weather context (supports user-provided weather or optional Open-Meteo tool if city/coords are known; zero hard dependency).
4. **`nutrition`** *(on-demand)*: Personalized meal planning grounded in stored allergies, dietary restrictions, fitness goals, prep time, and available ingredients (`user_memories`).
   - Includes lightweight tool `validate_meal_ingredients(meal: str, ingredients: list[str])` that checks structured ingredient lists against `user_memories` allergies before presenting recommendations.
   - Includes disclaimer that allergen checks are a guardrail, not a medical guarantee.
5. **`planner`** *(on-demand)*: Holistic daily/weekly organization balancing deadlines, priorities, energy/routines, and overloaded days.
   - **Safety rule:** Propose rescheduling changes and ask for user confirmation before moving existing appointments.

**Command-Based State Tools (always bound in `CORE_TOOLS`):**
- `activate_skill(skill_names: list[str], tool_call_id: Annotated[str, InjectedToolCallId]) -> Command`:
  - Validates requested skill names against the registry and idempotently merges them into `active_skills`.
  - Returns `Command(update={"active_skills": updated_skills, "messages": [ToolMessage(...)]})`.
  - Remains available throughout the execution loop for mid-turn activation.
- `set_execution_plan(steps: list[dict], tool_call_id: Annotated[str, InjectedToolCallId]) -> Command`:
  - Switches `workflow_mode = "planned"` and stores `plan_steps` with stable IDs and statuses so replanning preserves completed steps and avoids duplicating writes:
    ```json
    [
      {"id": "step_1", "description": "Add workout task", "status": "completed"},
      {"id": "step_2", "description": "Schedule dinner prep", "status": "pending"}
    ]
    ```
  - Returns `Command(update={"workflow_mode": "planned", "plan_steps": steps, "messages": [ToolMessage(...)]})`.

### File 4: `backend/server/agent.py`
- **Expand `AgentState`:**
  ```python
  class AgentState(TypedDict):
      messages: Annotated[Sequence[BaseMessage], add_messages]
      user_id: str
      context_summary: str
      active_skills: list[str]
      workflow_mode: Literal["direct", "planned"]
      plan_steps: list[dict]
      mutated_state: bool
      verify_attempts: int
  ```
- **`prepare_context` node (deterministic, 0 LLM calls):**
  - Explicitly returns replacement values for all per-turn fields: `active_skills=[]`, `workflow_mode="direct"`, `plan_steps=[]`, `mutated_state=False`, `verify_attempts=0`.
  - Builds `context_summary` from local date/time, character-budgeted `get_memory_summary(user_id)`, and `get_daily_snapshot(user_id, tz_name)`.
- **`agent_node` (dynamic prompt & tool binding):**
  - Assembles the system prompt from the base prompt, `context_summary`, and `instructions` for each skill in `active_skills`.
  - Binds `CORE_TOOLS + get_tools_for_skills(active_skills)` to the LLM—never removes core tools mid-turn.
- **`tool_executor` node:**
  - Executes tool calls (supporting `Command` return values from `activate_skill` and `set_execution_plan`).
  - Sets `mutated_state = True` whenever any write tool (`add_task`, `update_task`, `complete_task`, `delete_task`) succeeds.
- **`verify_plan` node (deterministic, 0 LLM calls):**
  - Triggered before `END` only when `(workflow_mode == "planned" or mutated_state) and verify_attempts < 2`.
  - Inspects **actual persisted database state** and runs deterministic checks:
    1. **Schedule overlaps:** Detects overlapping time windows among today's/affected tasks.
    2. **Dependency scheduling invariant:** If a dependency is incomplete *and* scheduled, flags if the dependent task starts before the dependency ends.
    3. **Allergen guardrail:** If `nutrition` is active and allergies exist in `user_memories`, verifies structured meal tool outputs (and falls back to scanning draft response text if no meal tool was called).
  - Returns structured validation output:
    ```json
    {
      "valid": false,
      "issues": [
        {
          "type": "schedule_overlap",
          "task_ids": ["uuid-1", "uuid-2"],
          "severity": "error",
          "requires_user_input": false,
          "message": "Tasks overlap between 15:00 and 15:30."
        }
      ]
    }
    ```
  - **Explicit Routing:**
    - `valid == True` → `END`.
    - `any(i["requires_user_input"] for i in issues)` → `END` (surface question to user without burning retries).
    - `valid == False` and `verify_attempts < 2` → append structured issues as feedback, increment `verify_attempts`, and route back to `agent_node` to fix only affected steps.
    - `verify_attempts >= 2` → `END` (surface unresolved warning cleanly without looping).

---

## 5. Implementation Milestones (C1–C5)

Implement and verify sequentially to isolate database, skill, and graph bugs:

| Milestone | Scope | Verification Gate |
| :--- | :--- | :--- |
| **C1: Task Schema & Tools** | `recurrence` + `spawned_from_task_id` (`UNIQUE`), `task_dependencies` table, idempotent `init_db()` migration, DFS cycle check, blocked completion, anchored idempotent recurrence, `get_daily_snapshot()`. | Unit tests for cycle rejection, duplicate-completion idempotency, anchored local-TZ recurrence (including month-end clamping), and snapshot output. |
| **C2: Skill Registry** | Create `backend/server/skills.py` with `lifestyle`, `nutrition` (+ `validate_meal_ingredients`), `planner`, lightweight metadata (`requires_context`, `verification`), and `Command`-based `activate_skill` / `set_execution_plan`. | Unit tests for idempotent activation, invalid skill handling, structured allergen check, and tool-list assembly. |
| **C3: State & Dynamic Binding** | Expand `AgentState`, add `prepare_context` explicit resets, dynamic prompt + tool binding in `agent_node`, and `mutated_state` tracking in `tool_executor`. | 3-turn `thread_id` state-reset test (`planned -> simple chat -> task`) confirming zero state leakage while `messages` persist. |
| **C4: Planned Execution & Replanning** | Wire `set_execution_plan` with stable step IDs into the graph loop; test mid-turn skill activation and replanning without duplicating completed steps. | Integration test for a cross-domain request (*"Plan my day around my 3pm deadline and suggest a healthy dinner"*). |
| **C5: Deterministic Verification** | Implement `verify_plan` inspecting persisted DB state, dependency scheduling invariant, structured allergen check, `requires_user_input` routing, and the `verify_attempts < 2` retry cap. | Tests for overlap catch, dependency-order catch, `requires_user_input` direct exit, self-correction loop, and retry-cap termination. |

---

## 6. Tests Needed for Phase C

1. **3-turn `thread_id` state isolation:** Run `planned turn → simple chat turn → task turn` on the same `thread_id`. Verify `prepare_context` runs with 0 LLM calls, preserves `messages`, and resets `active_skills`, `workflow_mode`, `plan_steps`, `mutated_state`, and `verify_attempts` every turn.
2. **Direct fast path:** Simple chat turn follows `prepare_context -> agent_node -> END` (`workflow_mode == "direct"`, `mutated_state == False`, `verify_plan` skipped).
3. **Mid-loop skill activation & replanning:** Agent activates `planner`, discovers a nutrition need mid-turn, calls `activate_skill(["nutrition"])` idempotently, and updates `plan_steps` while preserving `completed` step IDs and core tools.
4. **Deterministic verification & routing:**
   - `verify_plan` catches a persisted schedule overlap, dependency-order violation, or allergen conflict and routes back to `agent_node` to fix.
   - Issues with `requires_user_input: true` route straight to `END` without retrying.
   - Unresolved issues terminate cleanly at `END` after 2 attempts.
5. **Recurrence & dependencies:**
   - Completing a recurring task twice is idempotent (`spawned_from_task_id` prevents duplicates).
   - Overdue weekly/monthly tasks anchor to the original local schedule (with month-end clamping).
   - `task_dependencies` supports multiple parents, blocks completion when parents are incomplete, and rejects circular chains (`A -> B -> A`).