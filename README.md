<div align="center">
  <img src="frontend/public/favicon.svg" alt="Amica Logo" width="56" height="56" />
  <h1>Amica</h1>
  <p><strong>AI-powered personal life assistant for tasks, schedules, lifestyle decisions, and long-term personal memory.</strong></p>
  <p>
    <a href="#architecture">Architecture</a> •
    <a href="#prerequisites">Prerequisites</a> •
    <a href="#getting-started">Getting Started</a> •
    <a href="#configuration">Configuration</a> •
    <a href="#api-overview">API Overview</a> •
    <a href="#verification">Verification</a>
  </p>
</div>

---

Amica combines an async **LangGraph** agent, a **FastAPI** backend, **PostgreSQL** persistence, and a **TypeScript + Vite** HUD interface. It manages tasks with dependencies and recurrence, hydrates relevant personal context into every turn, extracts durable preferences asynchronously via **LangMem**, and routes LLM calls across multiple providers and API keys with automatic cooldowns and fallback.

## Key Capabilities

- **Conversational Agent with Deterministic Verification**: Streams responses over Server-Sent Events (`POST /chat/stream`) or standard JSON (`POST /chat`), and runs deterministic post-draft checks (`verify_plan`) for schedule overlaps, dependency ordering, and nutrition allergen safety before finalizing responses.
- **Progressive Skill Loading**: Keeps core task, memory, and vibe tools bound while dynamically activating specialized skills on demand (`activate_skill` and `set_execution_plan`):
  - `tasks` & `memory`: Procedural guidelines reusing core task and memory tools.
  - `lifestyle`: Outfit and daily decision guidance with live weather lookup via Open-Meteo (`get_weather`).
  - `nutrition`: Area-aware meal planning, macro calculation, diet plan management, meal logging, and ingredient-level allergen/clinical validation (`validate_meal_ingredients`, `save_diet_plan`).
  - `fitness`: Environmental readiness (`get_weather`, `get_air_quality`), MET-based workout calorie estimation, workout logging, and body/activity metrics.
  - `wellbeing`: Sleep/hydration/recovery tracking, readiness summaries, condition management (NIH Clinical Tables & MedlinePlus), and wellness entry edits.
  - `planner`: Holistic daily and weekly organization balancing deadlines, prerequisites, and energy routines.
  - `email`: Memory-first email retrieval, Gmail search, draft composition, follow-ups, task proposals, and staged send/draft approval flows.
- **Task & Schedule Management**: Supports priorities (`low`, `medium`, `high`), durations, time-slot conflict detection, anchored recurrence (`none`, `daily`, `weekly`, `monthly`), and directed task dependencies (`task_dependencies`) that block completion of dependent tasks unless explicitly overridden.
- **Two-Tier Memory & Privacy Guardrails**:
  - **Short-term thread state**: Checkpointed in PostgreSQL via LangGraph `AsyncPostgresSaver` (with `InMemorySaver` fallback).
  - **Long-term personal memory**: Stored in PostgreSQL (`user_memories`) across 8 categories (`preference`, `lifestyle`, `wardrobe`, `health`, `nutrition`, `routine`, `goal`, `fact`), injected via a character-budgeted summary, and updated post-turn in the background using LangMem's `create_memory_manager` Core API. Health records and sensitive personal attributes are excluded from automatic background extraction.
- **Proactive Daily Briefing**: `GET /briefing` evaluates overdue tasks, deadlines within 24 hours, schedule overlaps, and overloaded days without requiring an LLM call for signal detection, caching summaries per signal, memory, and vibe state.
- **Health, Nutrition, Fitness & Wellbeing Suite**: Area-aware wellness tracking for health profiles, conditions (with clinical diet guardrails), normalized metrics, workout sessions, active diet plans, and idempotent meal logging, backed by allowlisted external lookups (Open-Meteo, Open Food Facts, USDA FoodData Central, NIH Clinical Tables, MedlinePlus).
- **Gmail Email Integration & In-Chat Approval Cards**: OAuth2 Gmail connection with encrypted token storage, incremental sync, noise screening, structured email memory, follow-ups, task proposals, and human-in-the-loop **In-Chat Approval Cards** so no email is ever sent autonomously.
- **Voice-to-Text Transcription**: Browser `MediaRecorder` voice input routed to Groq Whisper (`POST /transcribe`) with key rotation, magic-byte validation, and optional auto-send.
- **Personality Vibes & Thread Overrides**: Six validated personality presets (`warm`, `tactical`, `calm`, `playful`, `professional`, `analytical`) with user defaults and per-thread overrides.
- **LLM Router (Model Roulette)**: Supports multiple API keys and fallback pools across `google`, `groq`, `openai`, `anthropic`, `openrouter`, and `openai_compatible` endpoints using `priority` or `round_robin` strategies, with runtime status, key management, and cooldown resets.
- **7-Panel TypeScript Frontend**: Interactive views for **Chat** (with proactive briefing card, `Shift+Enter` newlines, Stop Response button, voice input, and in-chat email approval cards), **Tasks**, **Schedule**, **Health** (Chart.js visualizations & quick-log), **Email** (inbox, search, thread memory, follow-ups, task proposals), **Memory** (browse, filter, edit, delete), and **Settings** (diagnostics, thread recovery by ID, personality vibes, Gmail OAuth, and LLM Router controls), with URL-hash tab persistence and a responsive mobile sidebar drawer.

## Architecture

```mermaid
flowchart LR
    UI["Frontend (TypeScript + Vite)"] -->|REST & SSE| API["FastAPI Server (main.py)"]
    API --> Agent["LangGraph Agent (agent.py)"]
    API -->|BackgroundTasks| Mem["LangMem Extractor (memory_tools.py)"]
    Agent -->|Tools & Skills| Skills["Skills Registry (skills.py, task_tools.py)"]
    Agent --> Router["LLM Router (llm_router/)"]
    Mem --> Router
    API --> DB[("PostgreSQL 16 (tasks, user_memories, checkpoints)")]
    Agent --> DB
    Mem --> DB
```

Agent execution follows a bounded loop in [`backend/server/agent.py`](backend/server/agent.py):

1. `prepare_context` — Resolves timezone, hydrates `Known User Context` from `user_memories`, and injects a deterministic daily task snapshot.
2. `agent_node` — Invokes the routed chat model bound with core tools and any active skill tools.
3. `tool_executor` — Executes tool calls and updates `active_skills`, `plan_steps`, or `mutated_state`.
4. `verify_plan` — Runs zero-LLM-call checks on schedule overlaps, dependency timing, and allergen safety, feeding structured correction context back to `agent_node` (up to 2 attempts) when fixable issues are found.

## Prerequisites

- **Python** 3.11+ (project virtual environment uses Python 3.14)
- **Node.js** and **npm**
- **Docker** and **Docker Compose** (for PostgreSQL 16)
- At least one supported LLM provider API key (for example, a Google Gemini API key)

## Getting Started

### 1. Start PostgreSQL

Start the PostgreSQL 16 container defined in [`docker-compose.yml`](docker-compose.yml) (exposed on host port `5433`):

```bash
docker compose up -d
```

### 2. Configure the Backend

Create `backend/.env` with your database connection strings and at least one LLM provider key:

```env
DATABASE_URL=postgresql+psycopg://amica:amica_secret@localhost:5433/amica_db
DATABASE_URL_RAW=postgresql://amica:amica_secret@localhost:5433/amica_db

# Single-provider legacy mode or Model Roulette keys
GOOGLE_API_KEYS=your_google_api_key
# LLM_STRATEGY=priority
# LLM_CHAT_MODELS=google:gemini-2.5-flash,groq:llama-3.3-70b-versatile
# LLM_MEMORY_MODELS=google:gemini-2.5-flash-lite
```

> [!NOTE]
> If no roulette environment variables or JSON config file are set, Amica runs in legacy mode using `GEMINI_MODEL` (default `gemini-3.5-flash-lite`) and `GOOGLE_API_KEYS` / `GOOGLE_API_KEY`. See [Configuration](#configuration) for full LLM Router options.

### 3. Install and Run the Backend

Create and activate a virtual environment, install dependencies, and start FastAPI:

```bash
cd backend
python -m venv myenv
```

**Windows (PowerShell):**

```powershell
.\myenv\Scripts\Activate.ps1
pip install -r requirements.txt
cd server
uvicorn main:app --host 0.0.0.0 --port 8000 --loop main:selector_loop_factory --reload
```

Or run [`start_backend.bat`](start_backend.bat) from the repository root, which starts PostgreSQL via Docker Compose, waits for the health check, and launches `uvicorn` using `backend\myenv`.

**macOS / Linux:**

```bash
source myenv/bin/activate
pip install -r requirements.txt
cd server
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

> [!IMPORTANT]
> On Windows, pass `--loop main:selector_loop_factory` to `uvicorn`. `psycopg` async requires `SelectorEventLoop`; without it, `agent.py` detects `ProactorEventLoop` and falls back to `InMemorySaver` instead of PostgreSQL thread checkpointing.

### 4. Install and Run the Frontend

In a separate terminal:

```bash
cd frontend
npm install
npm run dev
```

Open the Vite dev server URL (typically `http://localhost:5173`).

> [!TIP]
> To point the frontend to a non-default backend URL, set `VITE_API_BASE` in `frontend/.env` (defaults to `http://localhost:8000`) and ensure `ALLOWED_ORIGINS` on the backend includes your frontend origin.

## Configuration

### Core Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://amica:amica_secret@localhost:5433/amica_db` | SQLAlchemy database URL for `tasks`, `task_dependencies`, `user_memories`, and `llm_router_preferences`. |
| `DATABASE_URL_RAW` | `postgresql://amica:amica_secret@localhost:5433/amica_db` | Raw PostgreSQL URI used by LangGraph `AsyncPostgresSaver`. |
| `DEFAULT_TIMEZONE` | `Asia/Kolkata` | Default IANA timezone when no user timezone memory or query override is present. |
| `PROACTIVE_OVERLOAD_THRESHOLD_MINUTES` | `480` | Daily scheduled minutes threshold that triggers overloaded-day briefing signals. |
| `ALLOWED_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Comma-separated CORS origins allowed by FastAPI. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Default model used in legacy mode when Model Roulette is not configured. |
| `BRIEFING_LLM_TIMEOUT_SECONDS` | `15` | Timeout for the unbound LLM summarization call in `GET /briefing`. |
| `STT_MODEL` | `whisper-large-v3-turbo` | Groq Whisper model for `POST /transcribe` (`whisper-large-v3-turbo` or `whisper-large-v3`). |
| `STT_MAX_FILE_SIZE_MB` | `25` | Maximum audio upload size in MB for voice transcription. |
| `EMAIL_TOKEN_ENCRYPTION_KEY` | *(ephemeral if unset)* | Fernet key for encrypting Gmail OAuth tokens at rest across restarts. |

### LLM Router (Model Roulette)

The router in [`backend/server/llm_router/config.py`](backend/server/llm_router/config.py) loads configuration using the following precedence:

1. `LLM_ROULETTE_CONFIG_PATH` — Path to a JSON config file.
2. `LLM_ROULETTE_CONFIG` — Inline JSON configuration string.
3. `backend/llm_roulette.json` — Anchored default JSON file if present.
4. Multi-key / multi-model environment variables (`LLM_STRATEGY`, `LLM_CHAT_MODELS`, `LLM_MEMORY_MODELS`, plus provider keys).
5. Legacy fallback (`GEMINI_MODEL` + `GOOGLE_API_KEYS` / `GOOGLE_API_KEY`).

Supported provider key environment variables (comma-separated for multiple keys, with singular fallbacks such as `GOOGLE_API_KEY`):

- `GOOGLE_API_KEYS` (also checks `GEMINI_API_KEY`)
- `GROQ_API_KEYS`
- `OPENAI_API_KEYS`
- `ANTHROPIC_API_KEYS`
- `OPENROUTER_API_KEYS` (optional `OPENROUTER_BASE_URL`)
- `OPENAI_COMPATIBLE_API_KEYS` (optional `OPENAI_COMPATIBLE_BASE_URL`)

Model entries in `LLM_CHAT_MODELS` and `LLM_MEMORY_MODELS` use comma-separated `provider:model` pairs (for example, `google:gemini-2.5-flash,groq:llama-3.3-70b-versatile`).

## API Overview

| Method & Path | Description |
| --- | --- |
| `GET /` & `GET /health` | Service metadata, health status, and LLM router health summary. |
| `POST /chat` | Synchronous chat turn with optional `request_id` idempotency and background memory extraction. |
| `POST /chat/stream` | Token-by-token SSE streaming chat endpoint (`text/event-stream`). |
| `GET /chat/history/{thread_id}` | Retrieve ordered conversation messages from LangGraph checkpoints (supports `?must_exist=true`). |
| `PUT /chat/history/{thread_id}/vibe` | Set or clear a temporary per-thread personality vibe override. |
| `DELETE /chat/history/{thread_id}` | Clear checkpointed history for a conversation thread. |
| `GET /preferences/personality`, `PUT /preferences/personality` | Read or update the user's saved default personality vibe and preset catalog. |
| `GET /transcription/status`, `POST /transcribe` | Masked Groq Whisper readiness status and multipart audio transcription. |
| `GET /briefing` | Deterministic proactive briefing signals with memory- and vibe-aware TTL caching. |
| `GET /tasks`, `GET /tasks/all`, `GET /schedule` | List active tasks, all tasks, or chronologically ordered scheduled tasks. |
| `PATCH /tasks/{task_id}/complete` | Complete a task (validates dependencies and schedules next recurrence if applicable). |
| `DELETE /tasks/{task_id}` | Permanently delete a task. |
| `GET /memories`, `PATCH /memories/{memory_id}`, `DELETE /memories/{memory_id}` | List, update, or delete stored long-term memories. |
| `GET /llm/status`, `PUT /llm/models/order`, `POST /llm/keys`, `DELETE /llm/keys/{provider}/{key_label}`, `POST /llm/cooldowns/reset`, `POST /llm/reload` | Inspect and manage Model Roulette pools, runtime keys, and cooldowns. |
| `GET /wellness/context`, `GET/PUT /wellness/profile`, `GET/POST/PATCH/DELETE /wellness/conditions` | Level 2 readiness context, health profile, and condition management. |
| `GET/POST/PATCH/DELETE /wellness/metrics`, `/wellness/workouts`, `/wellness/diet-plan`, `/wellness/meals` | Health metrics, workout logging/summaries, diet plans, and idempotent meal logging. |
| `GET /email/status`, `GET /email/oauth/url`, `GET /email/oauth/callback`, `POST /email/sync`, `POST /email/disconnect` | Gmail OAuth connection, sync settings, and incremental inbox sync. |
| `GET /email/messages`, `POST /email/search`, `POST /email/drafts/*`, `POST /email/pending-actions/{id}/confirm\|cancel\|mark-sent` | Email retrieval, search, drafts, and human-in-the-loop staged send/draft approvals. |
| `GET/DELETE /email/memory/*`, `GET/PATCH /email/follow-ups/*`, `GET/POST /email/task-proposals/*`, `GET/PATCH /email/notifications/*` | Structured email memory, follow-ups, task proposals, and notifications. |

## Verification

Run the backend test suite (uses isolated SQLite/mocked LLMs where applicable, no Docker required):

```bash
cd backend
pytest
```

Verify the TypeScript compilation, unit tests, and production Vite bundle:

```bash
cd frontend
npm test
npm run build
```

## Project Structure

```text
Amica/
├── backend/
│   ├── requirements.txt
│   ├── server/
│   │   ├── main.py              # FastAPI app, REST routes, SSE streaming, lifespan
│   │   ├── agent.py             # LangGraph StateGraph, context hydration, verify_plan
│   │   ├── database.py          # SQLAlchemy models, DB helpers, proactive signals
│   │   ├── memory_tools.py      # Foreground memory tools & LangMem background extractor
│   │   ├── task_tools.py        # LangChain task CRUD & conflict tools
│   │   ├── skills.py            # Progressive skill registry, weather, allergen guardrails
│   │   ├── personalities.py     # Personality vibe loader & prompt block renderer
│   │   ├── external_services.py # Allowlisted HTTP client with TTL cache & redirects
│   │   ├── wellness_lookup.py   # Open-Meteo, Open Food Facts, USDA, NIH/MedlinePlus
│   │   ├── data/                # Curated personalities, condition rules, regional foods
│   │   ├── llm_router/          # Multi-provider/key fallback router & cooldown registry
│   │   ├── transcription/       # Groq Whisper STT service & credential rotation
│   │   └── email_service/       # Gmail OAuth, sync, screening, memory, pending actions
│   └── tests/                   # Pytest suites (LLM router, STT, wellness, email, Phase A–D)
├── frontend/
│   ├── index.html
│   ├── package.json
│   ├── public/favicon.svg
│   └── src/
│       ├── main.ts              # App shell, sidebar navigation, boot lifecycle
│       ├── state.ts             # Shared state, types, API base config
│       ├── dom.ts, icons.ts, markdown.ts, style.css
│       ├── components/          # Health charts/sub-views & email approval cards
│       ├── services/            # Wellness, transcription, and email API clients
│       └── panels/              # briefing, chat, tasks, schedule, health, email, memory, settings
├── docker-compose.yml           # PostgreSQL 16 service definition
└── start_backend.bat            # Windows helper to start Postgres + FastAPI backend
```
