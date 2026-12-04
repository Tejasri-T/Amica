# Phase C — Dynamic Antigravity-Style Workflow & Domain Skills

> Parent plan: [`master_refactoring_plan.md`](./master_refactoring_plan.md)  
> Prerequisites: Phase A + Phase B complete  
> Vision Alignment: [`breif.txt`](../breif.txt) Sections 4A (Lifestyle), 4B (Dependencies & Recurrence), 4C (Health & Nutrition), 4D (Daily Planning), and 5 (Unified Experience)

## 1. Goal

Implement an Antigravity-inspired **dynamic workflow** where the agent's active skills, instructions, tools, and execution path (fast direct path vs. multi-step plan-execute-verify path) adapt automatically to the user's task—without building rigid multi-agent routers or bloating the default prompt.

---

## 2. Architecture Overview

```
                     ┌───────────────────────────────────────┐
                     │ prepare_context (Deterministic, 0 LLM)│
                     │ • Live date/time/weekday              │
                     │ • Memory snapshot (preferences/goals) │
                     │ • Today's + overdue tasks summary     │
                     └──────────────────┬────────────────────┘
                                        ▼
                     ┌───────────────────────────────────────┐
                     │ agent_node (Unified Async LLM)        │
                     │ • Core tools: tasks, memory,          │
                     │   activate_skill, create_plan         │
                     │ • Active skill tools/guidance injected│
                     └──────────┬────────────────┬───────────┘
                                │                │
              Direct / 1-step   │                │ Multi-step / Cross-domain
            (workflow="direct") ▼                ▼ (workflow="planned")
                     ┌──────────────────┐  ┌──────────────────────────┐
                     │  tool_executor   │  │ tool_executor            │
                     │ (loops to agent) │  │   → verify_plan (0 LLM)  │
                     └────────┬─────────┘  │   (conflicts, allergies) │
                              │            └─────────────┬────────────┘
                              └───────────┬──────────────┘
                                          ▼
                                         END
```

---

## 3. Detailed Changes

### File 1: `backend/server/database.py` & `backend/server/task_tools.py`
- **Extend `Task` model for `breif.txt` Sec. 4B:**
  - `recurrence`: `Column(String(50), nullable=True)` (`none`, `daily`, `weekly`, `monthly`)
  - `depends_on_id`: `Column(UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)`
- **Idempotent schema migration in `init_db()`:** Safely add `recurrence` and `depends_on_id` columns if upgrading an existing `tasks` table.
- **Update `task_tools.py`:**
  - Support `recurrence` and `depends_on_id` in `add_task` and `update_task` (prevent completing/scheduling conflicts cleanly, and when a recurring task is completed via `complete_task`, deterministically generate the next occurrence!).
  - Add `get_daily_snapshot()` helper returning today's schedule, overdue items, and total scheduled minutes (used by `prepare_context` and `planner`).

### File 2: New `backend/server/skills.py` (Progressive Skill Registry)
Define lightweight, focused domain skills instead of one giant monolithic prompt or separate sub-agents:
1. **`tasks`** *(core, always active)*: Task CRUD, conflict checking, dependencies, recurrence.
2. **`memory`** *(core, always active)*: Personal fact recall/storage.
3. **`lifestyle`** *(on-demand)*: Clothing/outfit & daily decision guidance using stored wardrobe/color preferences, occasion, and weather context (supports user-provided weather or optional Open-Meteo lookup if city/coords known, with zero hard dependency).
4. **`nutrition`** *(on-demand)*: Personalized meal planning & food suggestions grounded in stored allergies, dietary restrictions, fitness goals, prep time, and known available ingredients (`user_memories`).
5. **`planner`** *(on-demand)*: Holistic daily/weekly organization balancing deadlines, priorities, energy/routines, and overloaded-day adjustments (`breif.txt` Sec. 4D).

- **Dynamic loading tools:**
  - `activate_skill(skill_names: list[str])`: Appends the requested skill's concise instructions to `AgentState.active_skills` for the current run, dynamically shaping the LLM's system guidance on the next step.
  - Note: Keep all lightweight tools bound cleanly or filter tool schemas dynamically in `agent_node` based on `active_skills` so the model only sees relevant tools when activated (reduces tool-choice confusion and token usage).

### File 3: `backend/server/agent.py`
- **Expand `AgentState`:**
  - `messages`: `Annotated[Sequence[BaseMessage], add_messages]`
  - `context_summary`: `str` (populated fresh by `prepare_context` each turn—never persisted redundantly as duplicate messages)
  - `active_skills`: `list[str]` (reset per turn or updated via `activate_skill`)
  - `workflow_mode`: `Literal["direct", "planned"]`
  - `plan_steps`: `list[dict]` (e.g., `[{"step": "...", "status": "pending|done"}]`)
- **Add `prepare_context` node (deterministic, 0 LLM calls):**
  - Loads live date/time, `get_memory_summary()`, and `get_daily_snapshot()`.
  - Optionally auto-activates obvious skills from deterministic hints (or lets the agent call `activate_skill` dynamically when cross-domain needs emerge).
- **Add dynamic planning tool (`set_execution_plan`):**
  - For complex multi-step tasks (e.g., *"Plan my whole day around my 3pm deadline, gym routine, and healthy dinner"*), the agent calls `set_execution_plan(steps)` which switches `workflow_mode = "planned"`.
- **Add `verify_plan` node (deterministic, 0 LLM calls):**
  - Runs automatically before `END` **only when `workflow_mode == "planned"`** (or when tasks/meals were planned).
  - Checks: (a) any newly created tasks have no unresolved time overlaps or blocked dependencies; (b) if `nutrition` skill was active and allergies exist in `user_memories`, flags any allergen keyword match back to `agent_node` for immediate self-correction before finalizing!

---

## 4. Trade-offs & Why This Beats Static Multi-Agent Routing

- **Cross-domain fluency:** One agent can activate `lifestyle` + `tasks` + `nutrition` in the same conversation seamlessly.
- **No wasted calls on simple turns:** Greetings or single-task updates never enter planning or verification nodes.
- **Deterministic verification:** Allergy and schedule-collision checks happen in Python code (`verify_plan`), not by asking another expensive "critic LLM" to guess.

---

## 5. Tests Needed for Phase C

1. `prepare_context` populates date, memory snapshot, and daily task snapshot with 0 LLM calls.
2. Simple chat turn follows `prepare_context -> agent -> END` (`workflow_mode == "direct"`, `verify_plan` skipped).
3. Complex turn triggers `set_execution_plan` + `activate_skill` -> executes tools -> runs `verify_plan`.
4. `verify_plan` catches an allergen conflict or schedule overlap and routes back to `agent` to fix.
5. Completing a `daily`/`weekly` recurring task spawns the next task occurrence accurately; `depends_on_id` enforces valid parent UUIDs.
