# Amica — Master Refactoring & Alignment Plan

> Reference product vision: [`breif.txt`](../breif.txt)  
> Created: 2026-12-04

## 1. Purpose & Product Alignment Summary

Amica is an AI-powered personal assistant designed to understand the user's lifestyle, preferences, habits, responsibilities, and health/nutrition needs through a single unified conversational interface, backed by persistent memory and proactive assistance.

### Current Codebase State (Pre-Refactoring)
- **Implemented:** FastAPI backend (`main.py`), single-node-plus-tools LangGraph agent (`agent.py`), 6 task tools with interval conflict checking (`task_tools.py`), SQLAlchemy `Task` model (`database.py`), vanilla TypeScript HUD frontend (`frontend/src/main.ts`, `style.css`), PostgreSQL 16 via `docker-compose.yml`.
- **Aligned with `breif.txt`:** Unified conversational agent direction (no rigid chat/task router) and natural-language task capture + conflict detection.
- **Misaligned / Missing:**
  - Ephemeral `THREAD_ID` in `frontend/src/main.ts` prevents cross-reload conversation memory.
  - No current date/time grounding in `agent.py` (breaks relative date parsing).
  - `update_task` commits conflicting edits despite returning an error message.
  - Dual sync/async LangGraph + checkpointer split causes event-loop blocking and an invalid fallback (`_async_checkpointer or _checkpointer`).
  - No long-term user memory (`UserMemory`), lifestyle/wardrobe guidance, nutrition/health awareness, task dependencies/recurrence, or proactive briefings.
  - Dead UI tabs (`Memory`, `Settings`) and full-DOM `innerHTML` re-rendering on every state change.

---

## 2. Target Architecture (Antigravity-Style Dynamic Workflow)

Rather than building isolated sub-agents behind a static router (which breaks cross-domain requests and adds redundant LLM hops), Amica uses **one unified async LangGraph orchestrator** with dynamic task-adaptive flow:

1. **Deterministic Context Hydration (`prepare_context`, 0 LLM calls):** Injects current date/time/weekday, relevant user memories, and today's pending tasks summary before the model speaks.
2. **Progressive Skill Loading (`skills.py`):** Domain capabilities (`tasks`, `memory`, `lifestyle`, `nutrition`, `planner`) expose concise instructions and tools loaded on demand when the task needs them.
3. **Adaptive Execution Strategy:**
   - *Fast Path* (greetings, Q&A, single-step task actions): `prepare_context -> agent <-> tool_executor -> END`.
   - *Planned Multi-Step Path* (complex/cross-domain planning): `prepare_context -> agent (creates plan) -> step execution <-> tools -> verify_plan (deterministic conflict/allergy check) -> END`.
4. **Non-Blocking Memory Extraction:** Post-turn background extraction distinguishes durable user facts/preferences from temporary chat context and stores them in `user_memories`.
5. **Deterministic-First Proactive Briefings:** SQL queries check overdue tasks, upcoming deadlines, and overloaded schedules first; the LLM only phrases briefings when actionable items exist.

---

## 3. Phase Breakdown

Each phase is self-contained and documented in detail for execution in a dedicated conversation:

| Phase | Document | Scope | Key Outcome |
|---|---|---|---|
| **Phase A** | [`phase_a_core_stabilization.md`](./phase_a_core_stabilization.md) | Bug fixes, async unification, shared task helpers, live date injection, tests | Rock-solid, simplified core without sync/async duplication or DB bugs |
| **Phase B** | [`phase_b_memory_layer.md`](./phase_b_memory_layer.md) | `UserMemory` DB model, memory tools/API, post-turn extraction, `Memory` UI tab, persistent `thread_id` | Amica learns, recalls, and lets users control personal facts & preferences |
| **Phase C** | [`phase_c_dynamic_workflow.md`](./phase_c_dynamic_workflow.md) | `prepare_context`, `skills.py` progressive loading, `Plan-Execute-Verify` dynamic flow, task recurrence & dependencies | Workflow dynamically adapts per task across lifestyle, nutrition, tasks, and daily planning |
| **Phase D** | [`phase_d_frontend_proactive.md`](./phase_d_frontend_proactive.md) | Incremental DOM refactor in `main.ts`, `GET /briefing` proactive endpoint, safe streaming fallback, asset/doc cleanup | Responsive HUD UI, proactive briefings, clean repository |

---

## 4. Core Design Constraints Across All Phases

- **Simplicity first:** Prefer plain Python functions and deterministic checks over extra LLM calls or unnecessary abstractions.
- **No external dependencies for core features:** Keep lifestyle/nutrition/planning functional without requiring external hardware or third-party integrations (external weather APIs remain strictly optional).
- **Preserve API compatibility:** Keep existing REST routes (`/chat`, `/chat/stream`, `/tasks`, `/tasks/all`, `/schedule`, `/tasks/{id}/complete`, `/tasks/{id}`) working cleanly.
- **Verify every phase:** Run automated backend tests (`pytest`) and frontend build checks (`npm run build`) after each phase before moving on.
