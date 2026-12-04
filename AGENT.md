# Amica — Project Guide for AI Agents

Amica is a unified, conversational personal assistant that manages daily life, tasks, lifestyle, nutrition, and long-term personal memory.

## Repository Layout
- `backend/server/main.py` — FastAPI routes (`/chat`, `/chat/stream`, `/chat/history/{thread_id}`, `/memories`, tasks).
- `backend/server/agent.py` — LangGraph agent graph, tool binding, and context hydration.
- `backend/server/database.py` — SQLAlchemy models (`tasks`, `user_memories`) and DB helpers.
- `backend/server/memory_tools.py` — Foreground memory `@tool` functions and decoupled LangMem Core API background extraction.
- `frontend/src/main.ts` — TypeScript chat UI, thread persistence, and Memory sidebar.
- `frontend/src/style.css` — Application styling.

## Core Architecture Invariants
1. **Single Source of Truth:** PostgreSQL (`user_memories`) is the sole storage layer for long-term memory.
2. **LangMem Core API Only:** Use `langmem.create_memory_manager` strictly for structured extraction and conflict consolidation without side effects. Never persist directly to LangGraph Store for user memories.
3. **Two-Tier Memory:** LangGraph Checkpointer handles short-term conversational state; `user_memories` handles durable cross-thread personal facts.
4. **Prompt Hydration First:** Inject a character-budgeted `get_memory_summary()` into system context rather than forcing `recall_memories()` on every turn.
5. **Non-Blocking Background Work:** Post-turn memory extraction must run asynchronously (`BackgroundTasks` or logged `asyncio.create_task`) and never delay `/chat` or `/chat/stream`.

## Verification Commands
- **Backend tests:** `pytest`
- **Frontend build check:** `cd frontend && npm run build`

Always run the relevant verification command after modifying code. If `langmem`, `langgraph`, or `fastapi` APIs are uncertain, query Context7 before writing code.